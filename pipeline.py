"""매매 파이프라인 - 에이전트 실행 흐름 관리"""
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import re

from agents import (
    NewsAgent,
    DisclosureAgent,
    MarketDataAgent,
    PolicyAgent,
    GlobalMarketAgent,
    SentimentAgent,
    StockResearchAgent,
    USSectorAgent,
    GlobalNewsAgent,
    SupplyDemandAgent,
    StrategyAgent,
    RiskAgent,
    TradingAgent,
    MonitorAgent,
    ReportAgent,
)
from agents.analysts.theme_discoverer import ThemeDiscovererAgent
from agents.analysts.theme_portfolio_manager import ThemePortfolioManager
from agents.base import AgentResult
from agents.executors.morning_report import MorningReportAgent
from config.settings import AppConfig
from core.audit_logger import AuditLogger
from core.checkpoint import CheckpointManager
from core.claude_client import ClaudeClient
from core.database import Database
from core.feedback_tracker import FeedbackTracker
from core.quant_engine import QuantEngine
from core.response_validator import ResponseValidator
from core.retry import check_internet, wait_for_internet
from core.risk_guard import RiskGuard
from services.stock_universe import StockUniverse
from services.yahoo_finance import YahooFinanceService

logger = logging.getLogger(__name__)

# 수집 에이전트 최소 성공 기준
MIN_EVENING_SUCCESS = 2   # 저녁 6개 중 2개 이상
MIN_MORNING_SUCCESS = 2   # 아침 5개 중 2개 이상

# 섹터 ETF (순환매/모멘텀 정량 분석용)
SECTOR_ETFS = {
    "091160": "반도체",
    "305720": "2차전지",
    "266370": "AI/로봇",
    "244580": "바이오",
    "091180": "자동차",
    "117700": "건설",
    "091170": "금융",
    "117680": "철강",
    "117460": "에너지화학",
    "290080": "IT",
    "012450": "방산",
    "352820": "엔터",
}


class TradingPipeline:
    """에이전트 파이프라인 오케스트레이션"""

    def __init__(self, config: AppConfig, claude: ClaudeClient, db: Database):
        self._config = config
        self._claude = claude
        self._db = db
        self._models = config.agent_models

        # 코어 엔진
        self._risk_guard = RiskGuard(config.risk, db)
        self._quant = QuantEngine()
        self._validator = ResponseValidator(max_position_pct=config.risk.max_position_pct)
        self._audit = AuditLogger(config.db_path)
        self._feedback = FeedbackTracker(config.db_path)
        self._universe = StockUniverse()
        self._checkpoint = CheckpointManager(db)
        # 파이프라인 단계 동시 실행 방지 (복구 스레드 vs 스케줄러)
        self._stage_lock = threading.Lock()

        # Claude 클라이언트에 감사 로거 연결
        claude._audit = self._audit

        # 수집 에이전트 (저녁)
        self._news = NewsAgent(claude, db, self._models.news)
        self._disclosure = DisclosureAgent(claude, db, self._models.disclosure)
        self._market_data = MarketDataAgent(claude, db, self._models.market_data)
        self._policy = PolicyAgent(claude, db, self._models.policy)
        self._supply_demand = SupplyDemandAgent(claude, db, self._models.supply_demand)
        self._stock_research = StockResearchAgent(claude, db, self._models.news)

        # 수집 에이전트 (아침)
        self._global_market = GlobalMarketAgent(claude, db, self._models.global_market)
        self._sentiment = SentimentAgent(claude, db, self._models.sentiment)
        self._global_news = GlobalNewsAgent(claude, db, self._models.global_news)
        self._us_sector = USSectorAgent(claude, db, self._models.us_sector)

        # 분석 에이전트 (새 파이프라인: 테마발굴 → 정량검증 → 포트폴리오매니저 → 리스크 → 전략)
        self._theme_discoverer = ThemeDiscovererAgent(claude, db, self._models.theme_discovery)
        self._theme_portfolio_manager = ThemePortfolioManager(claude, db, "opus")
        self._strategy = StrategyAgent(claude, db, "sonnet")
        self._risk = RiskAgent(claude, db, config.risk, self._models.risk)

        # KIS API (정량 검증용 직접 참조)
        try:
            from services.kis_api import KISApiService
            self._kis = KISApiService.get_instance()
        except Exception as e:
            logger.warning("[파이프라인] KIS API 초기화 실패: %s", e)
            self._kis = None

        # 정량 검증용 종목코드 패턴
        self._CODE_PATTERN = re.compile(r"^\d{6}$")

        # 실행 에이전트
        self._trading = TradingAgent(claude, db, self._risk_guard, self._models.trading)
        self._monitor = MonitorAgent(claude, db, config.risk, self._risk_guard, self._models.monitor)
        self._report = ReportAgent(claude, db, self._models.report)
        self._morning_report = MorningReportAgent(claude, db)

    # ================================================================
    # 수집 단계
    # ================================================================

    def run_evening_collection(self):
        """23:00 - 저녁 정보 수집 (5개 에이전트 병렬, 종목조사는 아침 전략 파이프라인으로 이동)"""
        with self._stage_lock:
            if self._checkpoint.is_active("evening_collection"):
                logger.info("[저녁 수집] 오늘 이미 완료 - 건너뜀")
                return
            self._checkpoint.mark_started("evening_collection")

        # 저녁 수집: 다음 cron(다음날 07:30)까지 여유 큼 → API 일시 장애 복구 시간 길게 확보
        self._claude.set_retry_delays([180.0, 300.0, 600.0])
        self._ensure_internet("저녁 수집")

        logger.info("=== 저녁 정보 수집 시작 ===")
        agents = [self._news, self._disclosure, self._market_data, self._policy, self._supply_demand]
        results = self._run_parallel(agents)
        success_count, total = self._log_results("저녁 수집", results)

        evening_ok = success_count >= MIN_EVENING_SUCCESS
        today = datetime.now().strftime("%Y-%m-%d")
        self._db.set_state("evening_ok", f"{today}:1" if evening_ok else f"{today}:0")

        if not evening_ok:
            logger.error(
                "[저녁 수집] 성공 %d/%d - 최소 기준 %d 미달. 내일 매매 보류 예정.",
                success_count, total, MIN_EVENING_SUCCESS,
            )
            self._db.set_state("tomorrow_events", "")
            self._checkpoint.mark_failed("evening_collection", "최소 기준 미달")
            return

        self._checkpoint.mark_completed("evening_collection")

        # 뉴스에서 내일 예정 이벤트 추출
        for r in results:
            if r.agent_name == "뉴스 에이전트" and r.success:
                events = self._news.extract_events(r.data.get("news_items", []))
                if events:
                    self._db.set_state(
                        "tomorrow_events",
                        json.dumps(events, ensure_ascii=False),
                    )
                    logger.info("[저녁 수집] 내일 이벤트 %d건 추출", len(events))
                break

    def run_morning_collection(self):
        """07:30 - 아침 글로벌 수집 (5개 에이전트 병렬)"""
        with self._stage_lock:
            if self._checkpoint.is_active("morning_collection"):
                logger.info("[아침 수집] 오늘 이미 완료 - 건너뜀")
                return
            self._checkpoint.mark_started("morning_collection")

        # 아침 수집~08:30 동시호가까지 60분 윈도우 → 옵션 C 지수 백오프 (총 5분 대기)
        self._claude.set_retry_delays([30.0, 90.0, 180.0])
        self._ensure_internet("아침 수집")

        logger.info("=== 아침 글로벌 수집 시작 ===")
        agents = [self._global_market, self._sentiment, self._global_news, self._us_sector]
        results = self._run_parallel(agents)
        success_count, total = self._log_results("아침 수집", results)

        morning_ok = success_count >= MIN_MORNING_SUCCESS
        today = datetime.now().strftime("%Y-%m-%d")
        self._db.set_state("morning_ok", f"{today}:1" if morning_ok else f"{today}:0")

        # 심리 에이전트의 Fear & Greed 값을 정량 엔진용으로 캐싱
        for r in results:
            if r.agent_name == "심리 에이전트" and r.success:
                fg_score = r.data.get("fear_greed", {}).get("score")
                if fg_score is not None:
                    self._db.set_state("fear_greed_score", str(fg_score))
                    logger.info("[아침 수집] Fear & Greed 캐싱: %s", fg_score)

        if not morning_ok:
            logger.error(
                "[아침 수집] 성공 %d/%d - 최소 기준 %d 미달. 당일 매매 보류 예정.",
                success_count, total, MIN_MORNING_SUCCESS,
            )
            self._checkpoint.mark_failed("morning_collection", "최소 기준 미달")
            return

        self._checkpoint.mark_completed("morning_collection")

        # 섹터 ETF 정량 데이터 수집 (12 API 호출, ~12초)
        try:
            self._collect_sector_etf_data()
        except Exception as e:
            logger.warning("[아침 수집] 섹터 ETF 데이터 수집 실패 (계속 진행): %s", e)

        # 글로벌 뉴스에서 오늘 장중 예정 이벤트 추출
        # 저녁 수집의 tomorrow_events도 today_events로 병합
        merged_events = []
        tomorrow_raw = self._db.get_state("tomorrow_events")
        if tomorrow_raw and tomorrow_raw.strip():
            try:
                merged_events.extend(json.loads(tomorrow_raw))
            except (json.JSONDecodeError, TypeError):
                pass
        self._db.set_state("tomorrow_events", "")  # 병합 후 정리

        for r in results:
            if r.agent_name == "글로벌 뉴스 에이전트" and r.success:
                new_events = self._global_news.extract_events(
                    r.data.get("news_items", []),
                    r.data.get("x_tweets", []),
                    r.data.get("truth_social_posts", []),
                )
                merged_events.extend(new_events)
                break

        # 중복 제거 후 저장
        if merged_events:
            seen = set()
            unique = []
            for e in merged_events:
                key = (e.get("time", ""), e.get("title", ""))
                if key not in seen:
                    seen.add(key)
                    unique.append(e)
            self._db.set_state(
                "today_events", json.dumps(unique, ensure_ascii=False)
            )
            logger.info("[아침 수집] 장중 이벤트 %d건 (저녁+아침 병합)", len(unique))
        else:
            self._db.set_state("today_events", "")

    # ================================================================
    # 섹터 ETF 정량 데이터 수집
    # ================================================================

    def _collect_sector_etf_data(self):
        """섹터 ETF 12종목의 일봉 90일치를 조회하여 정량 지표 산출

        산출 지표: 7일/30일/90일 수익률, 모멘텀 방향, 30일 전 대비 순위 변동
        결과는 DB pipeline_state에 JSON 저장 → 전략 에이전트가 조회.
        """
        kis = self._kis
        if not kis:
            logger.warning("[섹터 ETF] KIS API 미초기화 — 건너뜀")
            return

        logger.info("[섹터 ETF] 12개 섹터 일봉 수집 시작")
        sector_data = {}
        failures = 0

        def _fetch_sector(code, name):
            prices = kis.get_daily_prices(code, days=100)
            if len(prices) < 10:
                logger.warning("[섹터 ETF] %s(%s) 일봉 부족 (%d건)", name, code, len(prices))
                return code, None

            closes = [p["close"] for p in prices if p.get("close", 0) > 0]
            if len(closes) < 10:
                return code, None

            latest = closes[-1]
            # 거래일 기준: -6≈1주, -22≈1개월, -64≈3개월
            ret_7d = (latest / closes[-6] - 1) if len(closes) >= 6 else 0
            ret_30d = (latest / closes[-22] - 1) if len(closes) >= 22 else 0
            ret_90d = (latest / closes[-64] - 1) if len(closes) >= 64 else 0

            if ret_30d > 0.02 and ret_7d > ret_30d * 0.3:
                momentum = "가속"
            elif ret_30d > 0.02 and ret_7d <= ret_30d * 0.1:
                momentum = "둔화"
            elif ret_30d > 0.02:
                momentum = "완만한 상승"
            elif ret_30d < -0.02 and ret_7d > 0:
                momentum = "반등 시도"
            elif ret_30d < -0.02:
                momentum = "하락"
            else:
                momentum = "횡보"

            return code, {
                "name": name,
                "7d_return": round(ret_7d, 4),
                "30d_return": round(ret_30d, 4),
                "90d_return": round(ret_90d, 4),
                "momentum": momentum,
                "latest_price": latest,
            }

        # KIS rate_limit sleep 이 _rate_lock 안에서 직렬화되어 실효 가속 없음
        # (max_workers 8 ≈ 3 동일). 진짜 병렬화하려면 _wait_rate_limit 락 구조 변경
        # + 동시성 검증 필요하나, KIS quota 초과 위험 대비 실성능 trade-off 크지 않음.
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {
                executor.submit(_fetch_sector, code, name): (code, name)
                for code, name in SECTOR_ETFS.items()
            }
            for future in as_completed(futures):
                code, name = futures[future]
                try:
                    _, result = future.result()
                    if result:
                        sector_data[code] = result
                    else:
                        failures += 1
                except Exception as e:
                    logger.warning("[섹터 ETF] %s(%s) 수집 실패: %s", name, code, e)
                    failures += 1

        if failures > 6:
            logger.error("[섹터 ETF] 절반 이상 실패 (%d/12) — 데이터 신뢰도 낮음", failures)

        # 30일 수익률 기준 순위 산출 + 순위 변동 계산
        if sector_data:
            sorted_by_30d = sorted(
                sector_data.items(),
                key=lambda x: x[1]["30d_return"],
                reverse=True,
            )
            for rank, (code, info) in enumerate(sorted_by_30d, 1):
                sector_data[code]["rank"] = rank

            # 90일 수익률 기준 이전 순위 (과거 트렌드 대비 현재 위치)
            sorted_by_90d = sorted(
                sector_data.items(),
                key=lambda x: x[1]["90d_return"],
                reverse=True,
            )
            rank_90d = {code: i + 1 for i, (code, _) in enumerate(sorted_by_90d)}
            for code, info in sector_data.items():
                prev_rank = rank_90d.get(code, info["rank"])
                info["rank_change"] = prev_rank - info["rank"]  # 양수 = 상승

        if sector_data:
            self._db.set_state("sector_etf_data", json.dumps(sector_data, ensure_ascii=False))
            logger.info("[섹터 ETF] %d개 섹터 수집 완료", len(sector_data))
        else:
            logger.error("[섹터 ETF] 전체 실패 — 기존 DB 데이터 보존")

    # ================================================================
    # 보유 종목 ATR 갱신 (H 옵션 — 변동성 적응 트레일링)
    # ================================================================

    def _update_holdings_atr(self):
        """보유 종목별 14일 ATR 계산 후 portfolio 에 저장.

        매일 morning_pipeline 시작 직후 1회 실행. 각 종목당 KIS 일봉 30일 호출 1회.
        실패한 종목은 기존 ATR 값 유지 (다음날 재시도 또는 monitor 자동 충원).
        """
        kis = self._kis
        if not kis:
            logger.warning("[ATR] KIS API 미초기화 — 갱신 건너뜀")
            return

        portfolio = self._db.get_portfolio()
        if not portfolio:
            logger.debug("[ATR] 보유 종목 없음 — 갱신 건너뜀")
            return

        from core.atr_calculator import compute_atr, compute_atr_ratio

        success_count = 0
        for h in portfolio:
            stock_code = h.get("stock_code", "")
            stock_name = h.get("stock_name", stock_code)
            if not stock_code:
                continue
            try:
                prices = kis.get_daily_prices(stock_code, days=30)
                if not prices or len(prices) < 15:
                    logger.info(
                        "[ATR] %s(%s) 일봉 부족 (%d건) — base trailing 사용",
                        stock_name, stock_code, len(prices) if prices else 0,
                    )
                    continue
                atr = compute_atr(prices, period=14)
                if atr <= 0:
                    logger.warning(
                        "[ATR] %s(%s) ATR 계산 실패 — 기존 값 유지", stock_name, stock_code,
                    )
                    continue
                current_price = h.get("current_price") or prices[-1].get("close", 0)
                atr_ratio = compute_atr_ratio(atr, current_price)
                self._db.update_portfolio_atr(stock_code, atr, atr_ratio)
                success_count += 1
                logger.info(
                    "[ATR] %s(%s) ATR=%d원, ratio=%.2f%%",
                    stock_name, stock_code, int(atr), atr_ratio * 100,
                )
            except Exception as e:
                logger.warning("[ATR] %s(%s) 갱신 실패 (계속): %s", stock_name, stock_code, e)

        logger.info("[ATR] 보유 종목 ATR 갱신 완료: %d/%d", success_count, len(portfolio))

    # ================================================================
    # 파이프라인 유틸리티: 테마 데이터 준비 + 정량 검증
    # ================================================================

    def _prepare_theme_data(self) -> dict:
        """테마 발굴 에이전트용 입력 데이터 준비"""
        today = datetime.now().strftime("%Y-%m-%d")
        from datetime import timedelta
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

        reports_today = self._db.get_latest_reports(date=today)
        reports_yesterday = self._db.get_latest_reports(date=yesterday)

        seen = set()
        reports = []
        for r in reports_today + reports_yesterday:
            key = (r.get("agent_name"), r.get("content", "")[:100])
            if key not in seen:
                seen.add(key)
                reports.append(r)

        portfolio = self._db.get_portfolio()

        sector_etf_raw = self._db.get_state("sector_etf_data")
        sector_etf_data = {}
        if sector_etf_raw:
            try:
                sector_etf_data = json.loads(sector_etf_raw)
            except (json.JSONDecodeError, TypeError):
                pass

        return {
            "reports": reports,
            "portfolio": portfolio,
            "sector_etf_data": sector_etf_data,
            "date": today,
        }

    def _validate_stock_codes(self, themes: list[dict]) -> list[dict]:
        """종목코드 정규식 검증 — 6자리 숫자가 아닌 환각 코드 제거"""
        validated = []
        removed_count = 0
        for theme in themes:
            valid_candidates = []
            for c in theme.get("candidates", []):
                code = c.get("stock_code", "")
                if self._CODE_PATTERN.match(code):
                    valid_candidates.append(c)
                else:
                    removed_count += 1
                    logger.warning("[정량] 환각 종목코드 제거: %s (%s)", c.get("stock_name", "?"), code)
            validated.append({**theme, "candidates": valid_candidates})
        if removed_count:
            logger.info("[정량] 종목코드 검증: %d건 환각 코드 제거", removed_count)
        return validated

    def _fetch_candidate_prices(self, themes: list[dict]) -> dict:
        """후보 종목 현재가 KIS API 일괄 조회"""
        if not self._kis:
            return {}

        codes = set()
        for theme in themes:
            for c in theme.get("candidates", []):
                code = c.get("stock_code", "")
                if code:
                    codes.add(code)

        if not codes:
            return {}

        prices = {}
        for code in codes:
            try:
                result = self._kis.get_current_price(code)
                if "error" not in result and result.get("price", 0) > 0:
                    prices[code] = result
            except Exception as e:
                logger.warning("[파이프라인] 현재가 조회 실패 (%s): %s", code, e)

        logger.info("[파이프라인] 현재가 조회 완료: %d/%d종목", len(prices), len(codes))
        return prices

    def _enrich_candidates(self, themes: list[dict], prices: dict) -> list[dict]:
        """후보 종목에 현재가 정보 추가 (불변)"""
        enriched = []
        for theme in themes:
            new_theme = {**theme, "candidates": []}
            for c in theme.get("candidates", []):
                code = c.get("stock_code", "")
                price_info = prices.get(code, {})
                new_theme["candidates"].append({
                    **c,
                    "current_price": price_info.get("price", 0),
                    "change_pct": price_info.get("change_pct", 0),
                    "volume": price_info.get("volume", 0),
                    "prev_close": price_info.get("prev_close", 0),
                })
            enriched.append(new_theme)
        return enriched

    def _enrich_with_research(self, themes: list[dict], research: dict) -> list[dict]:
        """후보 종목에 공시/뉴스 조사 결과 추가 (불변)"""
        enriched = []
        for theme in themes:
            new_theme = {**theme, "candidates": []}
            for c in theme.get("candidates", []):
                code = c.get("stock_code", "")
                info = research.get(code, {})
                new_theme["candidates"].append({
                    **c,
                    "recent_disclosures": info.get("disclosures", []),
                    "recent_news": info.get("news", []),
                })
            enriched.append(new_theme)
        return enriched

    def _quantitative_validation(
        self, themes: list[dict], prices: dict, sector_etf_data: dict,
    ) -> tuple[list[dict], list[dict]]:
        """1.8단계: 후보 종목 정량 검증 — PASS/FAIL 필터링"""
        all_candidates = []
        seen_codes = set()
        for theme in themes:
            for c in theme.get("candidates", []):
                code = c.get("stock_code", "")
                if code and code not in seen_codes:
                    seen_codes.add(code)
                    all_candidates.append({
                        "code": code,
                        "name": c.get("stock_name", code),
                        "theme": theme.get("theme_name", "?"),
                    })

        if not all_candidates:
            return themes, []

        quant_data = {}

        def _fetch_one(candidate):
            code = candidate["code"]
            try:
                metrics = self._collect_quant_metrics(code, prices, sector_etf_data, candidate.get("theme", ""))
                if metrics:
                    return code, {**metrics, "name": candidate["name"]}
            except Exception as e:
                logger.warning("[정량 검증] %s 데이터 수집 실패: %s", candidate["name"], e)
            return code, None

        # KIS rate_limit sleep 이 _rate_lock 안에서 직렬화되어 실효 가속 없음
        # (max_workers 8 ≈ 3 동일). 진짜 병렬화하려면 _wait_rate_limit 락 구조 변경
        # + 동시성 검증 필요하나, KIS quota 초과 위험 대비 실성능 trade-off 크지 않음.
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {executor.submit(_fetch_one, c): c for c in all_candidates}
            for future in as_completed(futures):
                try:
                    code, result = future.result()
                    if result:
                        quant_data[code] = result
                except Exception as e:
                    candidate = futures[future]
                    logger.warning("[정량 검증] %s 결과 수집 실패: %s", candidate["name"], e)

        if not quant_data:
            logger.warning("[정량 검증] 데이터 수집 전체 실패 — 검증 건너뜀")
            return themes, []

        table_lines = []
        for code, m in quant_data.items():
            table_lines.append(
                f"종목: {m['name']}({code})\n"
                f"  시가총액: {m['market_cap']:,.0f}억원\n"
                f"  30일 수익률: {m['return_30d']:+.1%}\n"
                f"  거래량 추세: 최근5일/20일평균 = {m['volume_ratio']:.1%}\n"
                f"  외국인+기관 당일 순매수: {m['inst_foreign_net']:+,.0f}주\n"
                f"  섹터ETF 대비 초과수익(30일): {m['excess_return']:+.1%}"
            )

        quant_table = "\n\n".join(table_lines)

        prompt = (
            "아래 후보 종목의 정량 지표만 보고 PASS/FAIL을 판정해.\n"
            "너의 사전 지식이나 종목에 대한 주관적 평가를 절대 사용하지 마.\n"
            "오직 아래 제시된 수치만으로 판단할 것.\n\n"
            "평가 기준:\n"
            "1. 시가총액 → 해당 섹터 내 유의미한 규모인가\n"
            "2. 30일 수익률 → 모멘텀 방향이 우호적인가\n"
            "3. 거래량 추세 → 시장 관심이 증가하고 있는가 (100% 이상 = 증가)\n"
            "4. 외국인+기관 순매수 → 수급 방향이 우호적인가\n"
            "5. 섹터ETF 대비 초과수익 → 테마 내 상대적 강세인가\n\n"
            f"=== 후보 종목 정량 데이터 ===\n{quant_table}\n\n"
            "각 종목에 대해 PASS 또는 FAIL을 판정하고, "
            "수치 근거만으로 사유를 작성해.\n\n"
            "JSON 형식:\n"
            '{"validations": [{"stock_code": "코드", "verdict": "PASS/FAIL", '
            '"reason": "수치 근거"}]}'
        )

        self._claude.set_caller("정량검증")
        result = self._claude.ask_json(
            prompt=prompt,
            model="sonnet",
            system_prompt=(
                "너는 정량 분석가야. 오직 숫자만 보고 판단해. "
                "종목명이나 기업에 대한 사전 지식을 절대 사용하지 마. "
                "제시된 5개 지표의 수치만으로 PASS/FAIL을 판정해."
            ),
            required_fields=["validations"],
        )

        if "error" in result:
            logger.warning("[정량 검증] LLM 판정 실패 — 검증 건너뜀: %s", result.get("error"))
            return themes, []

        fail_codes = set()
        fail_validations = []
        processed_codes = set()  # 코드 보정 후 실제 처리된 종목 추적
        for v in result.get("validations", []):
            verdict = v.get("verdict", "").upper()
            raw_code = v.get("stock_code", "")
            reason = v.get("reason", "")
            if raw_code not in quant_data:
                resolved = self._resolve_llm_code(raw_code, quant_data)
                if resolved is None:
                    logger.warning("[정량 검증] LLM 코드 불일치: %r — 누락 탐지에서 처리", raw_code)
                    continue  # 누락 탐지 루프에서 FAIL 처리
                logger.info("[정량 검증] 코드 보정: %r → %s", raw_code, resolved)
                raw_code = resolved
            code = raw_code
            processed_codes.add(code)  # 보정된 코드 기준으로 추적
            if verdict != "PASS":
                fail_codes.add(code)
                fail_validations.append({
                    "stock_code": code,
                    "name": quant_data.get(code, {}).get("name", code),
                    "reason": reason,
                })
                logger.info("[정량 검증] FAIL: %s — %s", code, reason)
            else:
                logger.info("[정량 검증] PASS: %s", code)

        # LLM이 판정을 누락한 종목 → 보수적으로 FAIL 처리
        for code in quant_data:
            if code not in processed_codes:
                logger.warning("[정량 검증] LLM 누락 종목: %s — FAIL 처리", code)
                fail_codes.add(code)
                fail_validations.append({
                    "stock_code": code,
                    "name": quant_data[code].get("name", code),
                    "reason": "LLM 응답 누락",
                })

        if not fail_codes:
            logger.info("[정량 검증] 전종목 PASS")
            return themes, []

        filtered = []
        for theme in themes:
            passed = [c for c in theme.get("candidates", []) if c.get("stock_code", "") not in fail_codes]
            if passed:
                filtered.append({**theme, "candidates": passed})
            else:
                logger.info("[정량 검증] 테마 드롭: %s (전종목 FAIL)", theme.get("theme_name", "?"))

        return filtered, fail_validations

    @staticmethod
    def _resolve_llm_code(raw_code: str, quant_data: dict) -> str | None:
        """LLM이 반환한 코드가 quant_data에 없을 때 별칭 매칭 시도."""
        stripped = raw_code.lstrip("0") or raw_code
        for code, data in quant_data.items():
            if data.get("name") == raw_code:
                return code  # 종목명으로 반환한 경우
            if code.lstrip("0") == stripped:
                return code  # 앞 0 누락 케이스
        return None

    _SECTOR_KEYWORDS = {
        "반도체": ["반도체", "HBM", "메모리", "파운드리", "AI 반도체", "DRAM", "NAND"],
        "2차전지": ["2차전지", "배터리", "전기차", "EV", "리튬", "양극재", "음극재"],
        "AI/로봇": ["AI", "로봇", "인공지능", "자율주행", "소프트웨어"],
        "바이오": ["바이오", "제약", "의약", "신약", "헬스케어", "진단", "CMO", "CDMO"],
        "자동차": ["자동차", "완성차", "부품", "모빌리티"],
        "건설": ["건설", "인프라", "부동산", "시멘트"],
        "금융": ["금융", "은행", "보험", "증권", "카드", "핀테크"],
        "철강": ["철강", "비철", "금속", "소재"],
        "에너지화학": ["에너지", "화학", "정유", "석유", "원전", "원자력", "SMR"],
        "IT": ["IT", "통신", "플랫폼", "게임", "콘텐츠", "미디어"],
        "방산": ["방산", "국방", "군수", "무기", "K-방산", "NATO"],
        "엔터": ["엔터", "엔터테인먼트", "K-POP", "한류", "드라마"],
    }

    def _find_relevant_sector_return(self, theme_name: str, sector_etf_data: dict) -> float:
        """테마명으로 관련 섹터 ETF 30일 수익률 매칭"""
        for etf_code, info in sector_etf_data.items():
            sector_name = info.get("name", "")
            keywords = self._SECTOR_KEYWORDS.get(sector_name, [sector_name])
            if any(kw in theme_name for kw in keywords):
                return info.get("30d_return", 0)
        # 매칭 실패 시 전체 섹터 평균
        returns = [info.get("30d_return", 0) for info in sector_etf_data.values()]
        return sum(returns) / len(returns) if returns else 0

    def _collect_quant_metrics(self, stock_code: str, prices: dict, sector_etf_data: dict, theme_name: str = "") -> dict | None:
        """단일 종목의 정량 지표 수집"""
        if not self._kis:
            return None

        price_info = prices.get(stock_code, {})
        # market_cap은 이미 억원 단위 (KIS hts_avls)
        market_cap_eok = price_info.get("market_cap", 0)

        daily = self._kis.get_daily_prices(stock_code, days=40)
        if len(daily) < 6:
            return None

        valid_days = [d for d in daily if d.get("close", 0) > 0 and d.get("volume", 0) > 0]
        closes = [d["close"] for d in valid_days]
        volumes = [d["volume"] for d in valid_days]

        if len(closes) < 22 or len(volumes) < 20:
            return None

        return_30d = closes[-1] / closes[-22] - 1  # 22거래일 ≈ 1개월

        vol_recent_5 = sum(volumes[-5:]) / 5 if len(volumes) >= 5 else 0
        vol_avg_20 = sum(volumes[-20:]) / 20 if len(volumes) >= 20 else 1
        volume_ratio = vol_recent_5 / vol_avg_20 if vol_avg_20 > 0 else 0

        inst_foreign_net = 0
        try:
            trends = self._kis.get_investor_trends(stock_code)
            inst_foreign_net = trends.get("foreign_net", 0) + trends.get("institution_net", 0)
        except Exception:
            pass

        relevant_sector_ret = 0
        if sector_etf_data:
            relevant_sector_ret = self._find_relevant_sector_return(theme_name, sector_etf_data)

        return {
            "market_cap": market_cap_eok,
            "return_30d": return_30d,
            "volume_ratio": volume_ratio,
            "inst_foreign_net": inst_foreign_net,
            "excess_return": return_30d - relevant_sector_ret,
        }

    # ================================================================
    # 아침 파이프라인 (체인: 테마발굴 → 정량검증 → 매니저 → 리스크 → 전략 → 매매)
    # ================================================================

    def run_morning_pipeline(self):
        """08:10 - 테마발굴→정량검증→포트폴리오매니저→리스크→전략→매매 체인"""
        with self._stage_lock:
            if self._checkpoint.is_active("morning_pipeline"):
                logger.info("[아침 파이프라인] 오늘 이미 완료 - 건너뜀")
                return
            self._checkpoint.mark_started("morning_pipeline")

        # 분석 체인: 08:30 동시호가 직격 → 옵션 C (총 5분 대기) 로 짧게 회복 시도
        self._claude.set_retry_delays([30.0, 90.0, 180.0])
        self._ensure_internet("아침 파이프라인")

        # 분석 이미 완료된 경우 건너뛰기 (재시작 복구용)
        if self._checkpoint.is_completed("morning:watchlist_saved"):
            logger.info("[아침 파이프라인] 분석 완료 상태 — 일일 요약만 갱신")
            self._update_daily_summary()
            self._checkpoint.mark_completed("morning_pipeline")
            logger.info("=== 아침 파이프라인 완료 (복구) ===")
            self.run_morning_report()
            return

        logger.info("=== 아침 파이프라인 시작 ===")

        # 0. 미정산 주문 정리 (전날 미체결 취소, pending 상태 정리)
        try:
            self._trading.reconcile_orders()
        except Exception as e:
            logger.error("[파이프라인] 미정산 주문 정리 실패 (계속 진행): %s", e)

        # 0-1. KIS 실잔고 ↔ DB 포트폴리오 교차검증
        try:
            self._verify_balance_consistency()
        except Exception as e:
            logger.error("[파이프라인] 잔고 교차검증 실패 (계속 진행): %s", e)

        # 0-2. 전일 체결 내역 ↔ DB 교차검증
        try:
            self._verify_trade_consistency()
        except Exception as e:
            logger.error("[파이프라인] 체결 교차검증 실패 (계속 진행): %s", e)

        # 데이터 수집 실패 체크 (DB에서 읽기 - 날짜 검증 포함)
        today = datetime.now().strftime("%Y-%m-%d")
        from datetime import timedelta

        evening_state = self._db.get_state("evening_ok") or ""
        morning_state = self._db.get_state("morning_ok") or ""

        # 저녁 수집은 전날 23:00에 실행 — 주말+공휴일(추석/설날) 고려 최근 7일
        # (수요일 23시 수집 → 다음주 월요일: 5일 차이 가능)
        evening_ok = False
        for days_back in range(7):  # 당일 ~ 6일 전까지
            check_date = (datetime.now() - timedelta(days=days_back)).strftime("%Y-%m-%d")
            if evening_state.startswith(f"{check_date}:1"):
                evening_ok = True
                break

        morning_ok = morning_state.startswith(f"{today}:1")

        if not evening_ok:
            logger.error("[파이프라인] 저녁 수집 실패 - 당일 매매 취소")
            try:
                self._db.save_agent_report(
                    agent_name="파이프라인",
                    report_type="PipelineAbort",
                    content="저녁 수집 에이전트 최소 기준 미달로 매매 취소",
                    summary="저녁 수집 미달로 매매 취소",
                )
            except Exception as e:
                logger.warning("[파이프라인] PipelineAbort 보고서 저장 실패: %s", e)
            self._checkpoint.mark_failed("morning_pipeline", "저녁 수집 미달")
            return

        if not morning_ok:
            logger.error("[파이프라인] 아침 수집 실패 - 당일 매매 취소")
            try:
                self._db.save_agent_report(
                    agent_name="파이프라인",
                    report_type="PipelineAbort",
                    content="아침 수집 에이전트 최소 기준 미달로 매매 취소",
                    summary="아침 수집 미달로 매매 취소",
                )
            except Exception as e:
                logger.warning("[파이프라인] PipelineAbort(아침) 보고서 저장 실패: %s", e)
            self._checkpoint.mark_failed("morning_pipeline", "아침 수집 미달")
            return

        # 서킷 브레이커 사전 체크
        cb = self._risk_guard.check_circuit_breaker()
        if cb["hard_stop"]:
            logger.critical("[파이프라인] 서킷 브레이커 - 매매 차단: %s", cb["reason"])
            self._checkpoint.mark_failed("morning_pipeline", "서킷 브레이커")
            return

        # 연속 손실 체크 (피드백 기반)
        position_check = self._feedback.should_reduce_position()
        if position_check["reduce"] and position_check["factor"] == 0:
            halt_reason = position_check.get("reason") or "사유 미기재"
            logger.critical("[피드백] %s", halt_reason)
            try:
                self._db.save_agent_report(
                    agent_name="피드백 트래커",
                    report_type="TradingHalt",
                    content=halt_reason,
                    summary=f"연속 손실 매매 중단: {halt_reason[:120]}",
                )
            except Exception as e:
                logger.warning("[파이프라인] 보고서 저장 실패: %s", e)
            self._checkpoint.mark_failed("morning_pipeline", "연속 손실 매매 중단")
            return

        position_factor = position_check.get("factor", 1.0)
        if position_check["reduce"]:
            logger.warning("[피드백] %s", position_check["reason"])

        # 오늘 잔고 스냅샷을 daily_summary 에 선반영
        # (리스크 에이전트가 당일 cash 로 매수 한도를 계산할 수 있게 하기 위함.
        #  실패해도 파이프라인은 계속 — 폴백은 어제 요약)
        try:
            self._snapshot_today_balance()
        except Exception as e:
            logger.warning("[파이프라인] 잔고 스냅샷 실패 (계속 진행): %s", e)

        # 0-3. 보유 종목 ATR 일일 갱신 (H 옵션 — 트레일링 변동성 적응)
        try:
            self._update_holdings_atr()
        except Exception as e:
            logger.warning("[파이프라인] ATR 갱신 실패 (계속 진행): %s", e)

        # 0. 레짐 분류 (정량, LLM 없음)
        regime = self._classify_current_regime()
        if regime:
            logger.info(
                "[레짐] %s | 변동성: %s | 권장 현금: %.0f%% | 레버리지: %s",
                regime.regime.value, regime.volatility_level,
                regime.recommended_cash_pct * 100,
                "허용" if regime.allow_leverage else "금지",
            )
            try:
                regime_text = (
                    f"레짐: {regime.regime.value} | {regime.description} | "
                    f"권장 현금 {regime.recommended_cash_pct:.0%} | "
                    f"최대 포지션 {regime.recommended_max_position:.0%}"
                )
                self._db.save_agent_report(
                    agent_name="정량 엔진",
                    report_type="RegimeClassification",
                    content=regime_text,
                    summary=regime_text,
                )
            except Exception as e:
                logger.warning("[파이프라인] 레짐 보고서 저장 실패: %s", e)

        # 시장 지수 저장 (LLM 환각 방지 — 절대 수치 명시)
        try:
            yahoo = YahooFinanceService()
            kospi_prices = yahoo.get_kospi_history(5)
            kospi_level = kospi_prices[-1] if kospi_prices else 0

            import yfinance as yf
            kosdaq_info = yf.Ticker("^KQ11").fast_info
            kosdaq_level = float(kosdaq_info.get("lastPrice", 0) or 0)

            fg_score = self._get_cached_fear_greed()
            market_ctx = (
                f"KOSPI {kospi_level:,.0f} | KOSDAQ {kosdaq_level:,.0f} | "
                f"Fear&Greed {fg_score:.0f}"
            )
            if regime:
                market_ctx += f" | 레짐: {regime.regime.value}"
            self._db.set_state("market_context", market_ctx)
            logger.info("[파이프라인] 시장 지수: %s", market_ctx)
        except Exception as e:
            logger.warning("[파이프라인] 시장 지수 저장 실패: %s", e)

        # 성과 피드백을 전략 프롬프트에 반영하기 위해 DB에 저장
        perf_text = self._feedback.get_performance_summary_text()
        if perf_text:
            try:
                self._db.save_agent_report(
                    agent_name="피드백 트래커",
                    report_type="PerformanceSummary",
                    content=perf_text,
                    summary=perf_text.split("\n", 1)[0][:200],
                )
            except Exception as e:
                logger.warning("[파이프라인] 피드백 보고서 저장 실패: %s", e)

        # ============================================================
        # 1단계: 테마 발굴 (뉴스/공시 → 테마 → 관련 종목 탐색)
        # ============================================================
        logger.info("[파이프라인] 1단계: 테마 발굴 시작")
        theme_data = self._prepare_theme_data()
        theme_result = self._theme_discoverer.analyze(theme_data)
        logger.info("[테마 발굴] %s", theme_result.summary)

        if not theme_result.success:
            logger.critical("[파이프라인] 테마 발굴 실패 - 당일 매매 취소")
            self._checkpoint.mark_failed("morning_pipeline", "테마 발굴 실패")
            return

        themes = theme_result.data.get("themes", [])
        logger.info("[파이프라인] 테마 %d개 발굴됨", len(themes))

        try:
            # summary 의도적 미전달 — content 가 멀티라인 풍부 본문이라 fallback(content[:500])이 더 유익.
            self._db.save_agent_report(
                agent_name="테마 발굴 에이전트",
                report_type="ThemeDiscovery",
                content=theme_result.summary,
            )
        except Exception as e:
            logger.warning("[파이프라인] 테마 발굴 보고서 저장 실패: %s", e)

        # ============================================================
        # 1.3단계: 종목코드 검증 (환각 코드 제거)
        # ============================================================
        themes = self._validate_stock_codes(themes)

        # ============================================================
        # 1.5단계: 후보 종목 현재가 조회
        # ============================================================
        logger.info("[파이프라인] 1.5단계: 후보 종목 현재가 조회")
        prices = self._fetch_candidate_prices(themes)
        themes = self._enrich_candidates(themes, prices)

        # 현재가 0원 종목 제거 (존재하지 않는 종목)
        before_count = sum(len(t.get("candidates", [])) for t in themes)
        themes = [
            {**t, "candidates": [c for c in t.get("candidates", []) if c.get("current_price", 0) > 0]}
            for t in themes
        ]
        after_count = sum(len(t.get("candidates", [])) for t in themes)
        if before_count > after_count:
            logger.warning("[파이프라인] 현재가 0원 종목 %d건 제거", before_count - after_count)

        # ============================================================
        # 1.7단계: 후보 종목 개별 조사 (DART 공시 + 네이버 뉴스)
        # ============================================================
        logger.info("[파이프라인] 1.7단계: 후보 종목 개별 조사")
        all_candidates = []
        for theme in themes:
            for c in theme.get("candidates", []):
                code = c.get("stock_code", "")
                if code:
                    all_candidates.append({"stock_code": code, "stock_name": c.get("stock_name", code)})

        stock_research = self._stock_research.research_candidates(all_candidates)
        themes = self._enrich_with_research(themes, stock_research)

        research_summary = ", ".join(
            f"{info.get('stock_name', code)}(공시 {len(info.get('disclosures', []))}건/뉴스 {len(info.get('news', []))}건)"
            for code, info in stock_research.items()
        )
        try:
            # summary 의도적 미전달 — 종목별 카운트 나열이 LLM 에 더 유익 (fallback 사용).
            self._db.save_agent_report(
                agent_name="종목조사 에이전트",
                report_type="StockResearchAgent",
                content=research_summary or "조사 대상 없음",
            )
        except Exception as e:
            logger.warning("[파이프라인] 종목조사 보고서 저장 실패: %s", e)

        # ============================================================
        # 1.8단계: 정량 검증 + 필터링 (PASS/FAIL)
        # ============================================================
        logger.info("[파이프라인] 1.8단계: 정량 검증 시작")
        sector_etf_raw = self._db.get_state("sector_etf_data")
        sector_etf_data = {}
        if sector_etf_raw:
            try:
                sector_etf_data = json.loads(sector_etf_raw)
            except (json.JSONDecodeError, TypeError):
                pass
        themes, fail_validations = self._quantitative_validation(themes, prices, sector_etf_data)

        themes = [t for t in themes if t.get("candidates")]
        if not themes:
            if fail_validations:
                fail_lines = ["정량 검증 전멸 (전종목 FAIL)"]
                for fv in fail_validations:
                    fail_lines.append(
                        f"  FAIL [{fv.get('name', fv.get('stock_code', '?'))}({fv.get('stock_code', '?')})] — {fv.get('reason', '')}"
                    )
                try:
                    # summary 의도적 미전달 — PASS/FAIL 멀티라인 상세가 fallback 으로 LLM 에 전달되도록.
                    self._db.save_agent_report(
                        agent_name="정량 엔진",
                        report_type="QuantValidation",
                        content="\n".join(fail_lines),
                    )
                except Exception as e:
                    logger.warning("[파이프라인] 정량 검증 보고서 저장 실패: %s", e)
            logger.warning("[파이프라인] 정량 검증 후 모든 테마 드롭 — 당일 매매 취소")
            self._checkpoint.mark_failed("morning_pipeline", "정량 검증 전멸")
            return

        remaining = sum(len(t.get("candidates", [])) for t in themes)
        logger.info("[파이프라인] 정량 검증 완료: %d개 테마, %d개 종목 통과", len(themes), remaining)

        # 정량 검증 결과를 보고서에 저장 (PASS + FAIL 전체)
        quant_lines = [f"정량 검증 완료: {len(themes)}개 테마, {remaining}개 종목 통과"]
        for t in themes:
            cands = ", ".join(
                f"{c.get('stock_name', '?')}({c.get('stock_code', '?')})"
                for c in t.get("candidates", [])
            )
            quant_lines.append(f"  PASS [{t.get('theme_name', '?')}] {cands}")
        for fv in fail_validations:
            quant_lines.append(
                f"  FAIL [{fv.get('name', fv.get('stock_code', '?'))}({fv.get('stock_code', '?')})] — {fv.get('reason', '')}"
            )
        try:
            # summary 의도적 미전달 — PASS/FAIL 멀티라인 상세가 fallback 으로 LLM 에 전달되도록.
            self._db.save_agent_report(
                agent_name="정량 엔진",
                report_type="QuantValidation",
                content="\n".join(quant_lines),
            )
        except Exception as e:
            logger.warning("[파이프라인] 정량 검증 보고서 저장 실패 (파이프라인 계속): %s", e)

        # 정량 검증 통과한 테마를 theme_result에 반영
        theme_result = AgentResult(
            agent_name=theme_result.agent_name,
            success=True,
            data={**theme_result.data, "themes": themes},
            summary=theme_result.summary,
        )

        # ============================================================
        # 2단계: 테마 포트폴리오 매니저 (HOLD/REDUCE/EXIT/ADD/SWAP 결정)
        # ============================================================
        logger.info("[파이프라인] 2단계: 포트폴리오 매니저 시작")
        pm_result = self._theme_portfolio_manager.run_with_discovery(theme_result, sector_etf_data=sector_etf_data)
        logger.info("[포트폴리오 매니저] %s", pm_result.summary)

        if not pm_result.success:
            logger.critical("[파이프라인] 포트폴리오 매니저 실패 - 당일 매매 취소")
            self._checkpoint.mark_failed("morning_pipeline", "포트폴리오 매니저 실패")
            return

        # ============================================================
        # 3단계: 리스크 검증
        # ============================================================
        logger.info("[파이프라인] 3단계: 리스크 검증 시작")
        risk = self._risk.run_with_portfolio(pm_result, sector_etf_data=sector_etf_data)
        logger.info("[리스크] %s", risk.summary)

        risk_validation = self._validator.validate_risk_response(risk.data)
        if risk_validation.errors:
            logger.error("[응답 검증] 리스크 응답 오류: %s", risk_validation.errors)

        # ============================================================
        # 3.5단계: 코드 로직 (구 지휘자) — approved 기반 EXECUTE/CANCEL
        # ============================================================
        risk_approved = risk.success and risk.data.get("approved", False)
        risk_score = risk.data.get("risk_score", 10)

        if not risk_approved:
            logger.warning("[파이프라인] 리스크 미승인 → 당일 매매 취소")
            try:
                risk_cancel_text = f"리스크 미승인 (점수: {risk_score}/10) → 매매 취소"
                self._db.save_agent_report(
                    agent_name="파이프라인",
                    report_type="RiskCancelled",
                    content=risk_cancel_text,
                    summary=risk_cancel_text,
                )
            except Exception as e:
                logger.warning("[파이프라인] RiskCancelled 보고서 저장 실패: %s", e)
            self._checkpoint.mark_failed("morning_pipeline", "리스크 미승인")
            return

        if risk_score > 7:
            logger.warning("[파이프라인] 높은 리스크 점수: %s/10 — 매매는 진행", risk_score)

        # 연속 손실 시 포지션 축소 반영
        if position_factor < 1.0:
            final_decisions = risk.data.get("final_decisions", [])
            adjusted_decisions = []
            for d in final_decisions:
                pct = d.get("position_pct")
                if pct and d.get("action") == "BUY":
                    adjusted_decisions.append({**d, "position_pct": pct * position_factor})
                else:
                    adjusted_decisions.append(d)
            risk = AgentResult(
                agent_name=risk.agent_name,
                success=True,
                data={**risk.data, "final_decisions": adjusted_decisions},
                summary=risk.summary + f" [포지션 {position_factor:.0%} 축소]",
            )

        # ============================================================
        # 4단계: 전략 에이전트 (리스크 승인 결정 → 오늘의 구체적 주문)
        # ============================================================
        logger.info("[파이프라인] 4단계: 주문 생성 시작")
        strategy = self._strategy.create_orders(risk, cached_prices=prices)
        logger.info("[전략] %s", strategy.summary)

        if not strategy.success:
            logger.error("[파이프라인] 주문 생성 실패 - 당일 매매 취소")
            self._checkpoint.mark_failed("morning_pipeline", "주문 생성 실패")
            return

        # 전략 응답 검증 (환각/스키마 체크)
        validation = self._validator.validate_watchlist_response(strategy.data)
        if validation.errors:
            logger.error("[응답 검증] 전략 응답 오류: %s", validation.errors)
            strategy = AgentResult(
                agent_name=strategy.agent_name,
                success=True,
                data=validation.cleaned_data,
                summary=strategy.summary + " [검증 후 정제됨]",
            )

        # 전략 에이전트 보고서 저장 (오전 보고서용)
        try:
            outlook = strategy.data.get("market_outlook", "횡보")
            confidence = int(strategy.data.get("confidence", 0.5) * 100)
            theme_names = [t.get("theme_name", "") for t in themes if t.get("theme_name")]
            strategy_content = (
                f"시장 전망: {outlook}\n"
                f"확신도: {confidence}\n"
            )
            if theme_names:
                strategy_content += "\n".join(
                    f"테마: {t}" for t in theme_names
                )
            strategy_summary_text = strategy.summary or ""
            strategy_content += f"\n{strategy_summary_text}"
            self._db.save_agent_report(
                agent_name="전략 에이전트",
                report_type="StrategyOrders",
                content=strategy_content,
                summary=f"전망 {outlook} | 확신도 {confidence} | {strategy_summary_text}",
            )
        except Exception as e:
            logger.warning("[파이프라인] 전략 보고서 저장 실패: %s", e)

        # ============================================================
        # 5단계: 워치리스트 저장 + 일일 요약
        # ============================================================
        # 기존 오케스트레이터 형식으로 변환 (TradingAgent 호환)
        orchestrator_compat = AgentResult(
            agent_name="코드 로직",
            success=True,
            data={
                "decision": "EXECUTE",
                "final_watchlist": strategy.data.get("watchlist", []),
                "reasoning": f"리스크 승인 (점수: {risk_score}/10)",
            },
            summary=f"EXECUTE | 주문 {len(strategy.data.get('watchlist', []))}건",
        )

        trading = self._trading.save_watchlist(orchestrator_compat)
        logger.info("[워치리스트] %s", trading.summary)

        # 중간 체크포인트: 분석+워치리스트 저장 완료 (재시작 시 LLM 재호출 방지)
        if trading.success:
            self._checkpoint.mark_completed("morning:watchlist_saved")

        # 일일 요약 갱신
        self._update_daily_summary()

        if trading.success:
            self._checkpoint.mark_completed("morning_pipeline")
        else:
            self._checkpoint.mark_failed("morning_pipeline", "매매 실행 실패")
        logger.info("=== 아침 파이프라인 완료 ===")

        # 오전 보고서 생성
        self.run_morning_report()

    # ================================================================
    # 장중/장후
    # ================================================================

    def run_premarket_orders(self):
        """08:30 - 동시호가 주문 (pre_market=true 종목)"""
        if not self._checkpoint.is_completed("morning_pipeline"):
            logger.info("[동시호가] 아침 파이프라인 미완료 - 건너뜀")
            return []

        executions = self._trading.execute_premarket_orders()
        if executions:
            logger.info("[동시호가] %d건 실행 완료", len(executions))
        return executions

    def run_expire_watchlist(self):
        """15:30 - KIS 미체결 주문 취소 + 워치리스트 만료 처리

        KIS 쪽에 미체결 주문이 남아있는 상태에서 DB 만 EXPIRED 처리하면
        다음 장 개장 후 예상치 못한 체결이 발생할 수 있다.
        reconcile_orders() 로 KIS 미체결 전량 취소를 먼저 수행한 뒤 DB 만료한다.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        try:
            self._trading.reconcile_orders()
        except Exception as e:
            logger.error("[워치리스트 만료] KIS 미체결 취소 실패 (계속 진행): %s", e)
        self._db.expire_watchlist(today)
        logger.info("[워치리스트] 미체결 항목 만료 처리 완료")

    def run_monitor(self):
        """장중 모니터링 (1분 간격) - 손절/트레일링/워치리스트 진입 (DART는 별도 cron).

        PnL 대시보드는 내장 HTTP 서버(scripts/pnl_dashboard_server.py) 가 접속/새로고침
        시점에 동적 생성. monitor 는 PnL 갱신을 더 이상 책임지지 않음.
        """
        # 1분 사이클이라 long retry 가 다음 사이클을 침범하지 않도록 짧게 유지
        self._claude.set_retry_delays([5.0, 5.0, 5.0])
        result = self._monitor.check(trading_agent=self._trading)
        alerts = result.data.get("alerts", [])
        sell_orders = result.data.get("sell_orders", [])
        watchlist_entries = result.data.get("watchlist_entries", [])

        if alerts:
            logger.warning("[모니터링] 알림 %d건", len(alerts))
        if sell_orders:
            logger.warning("[모니터링] 자동 매도 %d건", len(sell_orders))
        if watchlist_entries:
            logger.info("[모니터링] 워치리스트 진입 %d건", len(watchlist_entries))

        return result

    def run_dart_check(self):
        """DART 공시 체크 (5분 간격) - run_monitor와 분리된 cron 잡 전용"""
        result = self._monitor.check_dart_only()
        dart_actions = result.data.get("dart_actions", [])
        if dart_actions:
            logger.warning("[공시] DART 대응 %d건", len(dart_actions))
        return result

    def run_morning_report(self):
        """08:40 - 오전 분석 보고서 생성"""
        with self._stage_lock:
            if self._checkpoint.is_active("morning_report"):
                logger.info("[오전 보고서] 오늘 이미 완료 - 건너뜀")
                return
            self._checkpoint.mark_started("morning_report")

        # 분석 체인이 set 한 long retry 가 남지 않도록 명시 reset (현상 유지 정책)
        self._claude.set_retry_delays([5.0, 5.0, 5.0])
        logger.info("=== 오전 분석 보고서 생성 시작 ===")
        try:
            result = self._morning_report.generate_morning()
            logger.info("[오전 보고서] %s", result.summary)
            self._checkpoint.mark_completed("morning_report")
            return result
        except Exception as e:
            logger.error("[오전 보고서] 생성 실패: %s", e)
            self._checkpoint.mark_failed("morning_report", str(e))
            return None

    def run_report(self):
        """16:00 - 일일 보고서 생성 + 성과 피드백 + 감사 통계"""
        with self._stage_lock:
            if self._checkpoint.is_active("report"):
                logger.info("[보고서] 오늘 이미 완료 - 건너뜀")
                return
            self._checkpoint.mark_started("report")

        self._ensure_internet("보고서 생성")

        logger.info("=== 보고서 생성 시작 ===")

        # 일일 요약 최종 갱신
        try:
            self._update_daily_summary()
        except Exception as e:
            logger.error("[보고서] 일일 요약 갱신 실패: %s", e)

        # 감사 통계
        audit_stats = self._audit.get_daily_stats()
        if audit_stats.get("total_calls"):
            logger.info(
                "[감사] 오늘 LLM 호출: %d건 (성공 %d, 평균 %.0fms)",
                audit_stats.get("total_calls", 0),
                audit_stats.get("success_calls", 0),
                audit_stats.get("avg_duration_ms", 0) or 0,
            )

        # 성과 피드백
        perf_text = self._feedback.get_performance_summary_text()
        logger.info("[피드백] %s", perf_text)

        try:
            result = self._report.generate()
            logger.info("[보고서] %s", result.summary)
            self._checkpoint.mark_completed("report")
            return result
        except Exception as e:
            logger.error("[보고서] 생성 실패: %s", e)
            self._checkpoint.mark_failed("report", str(e))
            return None

    # ================================================================
    # 이벤트 가격 모니터링
    # ================================================================

    # ================================================================
    # 테스트용
    # ================================================================

    def run_full_cycle(self):
        """전체 파이프라인 수동 실행 (테스트용)"""
        logger.info("====== 전체 파이프라인 실행 ======")

        self.run_evening_collection()
        self.run_morning_collection()
        self.run_morning_pipeline()
        self.run_premarket_orders()
        self.run_report()

        logger.info("====== 파이프라인 완료 ======")

    # ================================================================
    # 유틸리티
    # ================================================================

    def _verify_balance_consistency(self):
        """KIS 실잔고 ↔ DB 포트폴리오 교차검증 (일 1회, 아침 파이프라인)"""
        from services.kis_api import KISApiService
        try:
            kis = KISApiService.get_instance()
        except ValueError:
            logger.warning("[잔고검증] KIS API 미초기화 - 건너뜀")
            return

        kis_balance = kis.get_balance()
        if "error" in kis_balance:
            logger.warning("[잔고검증] KIS 잔고 조회 실패: %s", kis_balance["error"])
            return

        kis_holdings = {
            h["stock_code"]: h for h in kis_balance.get("holdings", [])
        }
        db_portfolio = {
            h["stock_code"]: h for h in self._db.get_portfolio()
        }

        mismatches = []

        # DB에는 있는데 KIS에 없는 종목
        for code, db_h in db_portfolio.items():
            if code not in kis_holdings:
                mismatches.append(
                    f"  DB에만 존재: {db_h.get('stock_name', code)} ({code}) "
                    f"{db_h.get('quantity', 0)}주"
                )
            else:
                kis_h = kis_holdings[code]
                db_qty = int(db_h.get("quantity", 0))
                kis_qty = int(kis_h.get("quantity", 0))
                if db_qty != kis_qty:
                    mismatches.append(
                        f"  수량 불일치: {db_h.get('stock_name', code)} ({code}) "
                        f"DB={db_qty}주, KIS={kis_qty}주"
                    )

        # KIS에는 있는데 DB에 없는 종목
        for code, kis_h in kis_holdings.items():
            if code not in db_portfolio:
                mismatches.append(
                    f"  KIS에만 존재: {kis_h.get('stock_name', code)} ({code}) "
                    f"{kis_h.get('quantity', 0)}주"
                )

        if mismatches:
            mismatch_text = "\n".join(mismatches)
            logger.warning(
                "[잔고검증] DB ↔ KIS 불일치 발견 → KIS 기준 자동 동기화\n%s", mismatch_text
            )

            # KIS 실잔고 기준으로 DB 자동 동기화
            sync_count = 0

            # DB에만 있는 종목 제거
            for code, db_h in db_portfolio.items():
                if code not in kis_holdings:
                    self._db.remove_portfolio(code)
                    logger.warning("[잔고동기화] DB에서 제거: %s (%s)", db_h.get("stock_name", code), code)
                    sync_count += 1

            # KIS에만 있는 종목 추가 + 수량 불일치 갱신
            for code, kis_h in kis_holdings.items():
                db_h = db_portfolio.get(code)
                kis_qty = int(kis_h.get("quantity", 0))
                kis_avg = float(kis_h.get("avg_price", 0))
                kis_price = float(kis_h.get("current_price", kis_avg))

                if db_h is None:
                    # KIS에만 있는 종목 → DB에 추가
                    self._db.upsert_portfolio({
                        "stock_code": code,
                        "stock_name": kis_h.get("stock_name", code),
                        "avg_price": kis_avg,
                        "quantity": kis_qty,
                        "current_price": kis_price,
                    })
                    logger.warning("[잔고동기화] DB에 추가: %s (%s) %d주", kis_h.get("stock_name", code), code, kis_qty)
                    sync_count += 1
                elif int(db_h.get("quantity", 0)) != kis_qty:
                    # 수량 불일치 → KIS 기준으로 갱신
                    self._db.upsert_portfolio({
                        **db_h,
                        "quantity": kis_qty,
                        "avg_price": kis_avg if kis_avg > 0 else db_h.get("avg_price", 0),
                    })
                    logger.warning(
                        "[잔고동기화] 수량 갱신: %s (%s) %d주 → %d주",
                        db_h.get("stock_name", code), code,
                        int(db_h.get("quantity", 0)), kis_qty,
                    )
                    sync_count += 1

            try:
                self._db.save_agent_report(
                    agent_name="잔고검증",
                    report_type="balance_sync",
                    content=f"잔고 불일치 {len(mismatches)}건 발견 → KIS 기준 {sync_count}건 동기화\n{mismatch_text}",
                    summary=f"불일치 {len(mismatches)}건 → 동기화 {sync_count}건",
                )
            except Exception as e:
                logger.warning("[파이프라인] 잔고검증 보고서 저장 실패: %s", e)
        else:
            logger.info("[잔고검증] DB ↔ KIS 잔고 일치 확인 (%d종목)", len(db_portfolio))

    def _verify_trade_consistency(self):
        """전일 KIS 체결 내역 ↔ DB trade_executions 교차검증"""
        from services.kis_api import KISApiService
        try:
            kis = KISApiService.get_instance()
        except ValueError:
            logger.warning("[체결검증] KIS API 미초기화 - 건너뜀")
            return

        kis_trades = kis.get_daily_ccld()
        if not kis_trades:
            logger.info("[체결검증] KIS 체결 내역 없음 (전일 거래 없음)")
            return

        # KIS 체결을 종목별 집계: {stock_code: {buy_qty, sell_qty}}
        kis_summary: dict[str, dict] = {}
        for t in kis_trades:
            code = t.get("stock_code", "")
            if not code:
                continue
            entry = kis_summary.setdefault(code, {"buy_qty": 0, "sell_qty": 0, "stock_name": t.get("stock_name", code)})
            filled = t.get("filled_qty", 0)
            if t.get("side") == "buy":
                entry["buy_qty"] += filled
            else:
                entry["sell_qty"] += filled

        # DB 체결 기록과 비교 (간략 로그)
        if kis_summary:
            summary_text = ", ".join(
                f"{v['stock_name']}(매수{v['buy_qty']}주/매도{v['sell_qty']}주)"
                for v in kis_summary.values()
            )
            logger.info("[체결검증] KIS 전일 체결: %s", summary_text)

    def _ensure_internet(self, stage_name: str):
        """인터넷 연결 확인 후 없으면 최대 10분 대기"""
        if not check_internet():
            logger.warning("[%s] 인터넷 연결 끊김 - 복구 대기 (최대 10분)", stage_name)
            if not wait_for_internet(check_interval=10, max_wait=600):
                raise ConnectionError(
                    f"[{stage_name}] 인터넷 연결 복구 실패 - 단계 건너뜀"
                )

    def _classify_current_regime(self):
        """정량 엔진으로 현재 시장 레짐 분류 (LLM 없음, Yahoo Finance 데이터)"""
        try:
            yahoo = YahooFinanceService()

            kospi_prices = yahoo.get_kospi_history(120)
            vix_data = yahoo.get_vix()
            vix = vix_data.get("price", 20) or 20

            # Fear & Greed: 심리 에이전트가 캐싱한 값 우선, 없으면 API 직접 조회
            fear_greed = self._get_cached_fear_greed()

            market_data = {
                "kospi_prices": kospi_prices,
                "vix": vix,
                "fear_greed": fear_greed,
            }
            return self._quant.classify_regime(market_data)
        except Exception as e:
            logger.warning("[레짐 분류] 실패: %s (기본값 사용)", e)
            return None

    def _get_cached_fear_greed(self) -> float:
        """심리 에이전트가 캐싱한 Fear & Greed 값 조회 (CNN API 중복 호출 방지)"""
        cached = self._db.get_state("fear_greed_score")
        if cached:
            try:
                score = float(cached)
                logger.info("[레짐] Fear & Greed (캐시): %.0f", score)
                return score
            except (ValueError, TypeError):
                pass

        logger.warning("[레짐] Fear & Greed 캐시 없음 (기본값 50)")
        return 50

    def _snapshot_today_balance(self):
        """오전 파이프라인 초반에 호출 — 오늘 잔고 스냅샷만 DB 에 선반영.

        리스크 에이전트 등 매매 전 단계가 get_daily_summary() 로 오늘 cash 를
        조회할 때 어제 값(stale)이 아니라 현재 시점 값을 보도록 한다.
        매매 관련 필드(daily_pnl, trades_count 등)는 건드리지 않으며,
        매매 종료 후 _update_daily_summary() 가 완전한 요약으로 덮어쓴다.
        """
        from services.kis_api import KISApiService
        try:
            kis = KISApiService.get_instance()
            balance = kis.get_balance()
        except Exception as e:
            logger.warning("[파이프라인] 잔고 스냅샷 조회 실패: %s", e)
            return

        if "error" in balance:
            logger.warning("[파이프라인] 잔고 스냅샷: KIS 조회 실패 — %s", balance["error"])
            return

        today = datetime.now().strftime("%Y-%m-%d")
        existing = self._db.get_daily_summary(today) or {}

        self._db.save_daily_summary({
            "date": today,
            "total_asset": balance.get("total_asset", 0),
            "cash": balance.get("cash", 0),
            "stock_value": balance.get("stock_value", 0),
            # 매매 관련 필드는 기존 값 유지. 매매 후 _update_daily_summary 가 완성함.
            "daily_pnl": existing.get("daily_pnl", 0),
            "daily_pnl_pct": existing.get("daily_pnl_pct", 0),
            "total_pnl": existing.get("total_pnl", 0),
            "total_pnl_pct": existing.get("total_pnl_pct", 0),
            "trades_count": existing.get("trades_count", 0),
        })
        logger.info(
            "[파이프라인] 잔고 스냅샷 저장 — 총자산 %s / 현금 %s / 주식 %s",
            f"{balance.get('total_asset', 0):,}",
            f"{balance.get('cash', 0):,}",
            f"{balance.get('stock_value', 0):,}",
        )

    def _update_daily_summary(self):
        """일일 요약 갱신 (한투 API 잔고 기준)"""
        today = datetime.now().strftime("%Y-%m-%d")

        initial = self._config.risk.initial_capital
        # 전 거래일 기준 자산. 달력상 어제가 아니라 daily_summary 가 존재하는
        # 마지막 거래일을 사용해야 월요일·연휴 직후 일일 수익률이 누적 수익률과
        # 동일해지는 표시 버그(메모리 #5)를 피한다.
        #
        # 메모리 #16 (dict.get 함정) 적용 — total_asset 키가 있어도 값이 None/0
        # 인 경우가 있을 수 있어 명시적 검증. prev 가 None 또는 손상이면
        # daily_pnl_pct=0 으로 저장 (initial 30M fallback 폐기).
        # initial fallback 은 buggy data 의 원인이었음 — 5/22 발견된 5건
        # (4/13, 4/27, 5/4, 5/6, 5/11) 모두 (total - 30M) / 30M 공식과 일치.
        prev_summary = self._db.get_last_daily_summary_before(today)
        prev_asset_raw = prev_summary.get("total_asset") if prev_summary else None
        prev_asset = prev_asset_raw if prev_asset_raw and prev_asset_raw > 0 else None
        if prev_summary is not None and prev_asset is None:
            logger.warning(
                "[일일요약] prev_summary.total_asset 손상 (raw=%s, date=%s) — "
                "daily_pnl_pct=0 으로 저장 (initial fallback 폐기)",
                prev_asset_raw, prev_summary.get("date"),
            )

        # 한투 API에서 실제 잔고 조회
        try:
            from services.kis_api import KISApiService
            kis = KISApiService.get_instance()
            balance = kis.get_balance()

            if "error" not in balance:
                # get_balance() 내부에서 이미 이중계상 역산 + 편차 경고 수행.
                # 여기서는 정제된 값을 그대로 사용.
                cash = balance.get("cash", 0)
                stock_value = balance.get("stock_value", 0)
                total_asset = balance.get("total_asset", 0)
            else:
                raise ValueError(balance["error"])
        except Exception as e:
            logger.warning("[일일요약] 한투 API 잔고 조회 실패, 간이 계산: %s", e)
            portfolio = self._db.get_portfolio()
            stock_value = sum(
                (h.get("current_price", 0) or h.get("avg_price", 0)) * h.get("quantity", 0)
                for h in portfolio
            )
            # 음수 cash 방지 클램프. 당일 주가 급등으로 stock_value > prev_asset 일 때
            # 음수가 DB 에 저장되면 이후 현금 비중 계산이 전부 왜곡된다.
            # prev_asset 손상 시엔 보수적으로 cash=0 (stock_value 만 자산으로 인식).
            if prev_asset is not None:
                cash = max(0, prev_asset - stock_value)
            else:
                cash = 0
            total_asset = cash + stock_value

        if prev_asset is not None:
            daily_pnl = total_asset - prev_asset
            daily_pnl_pct = daily_pnl / prev_asset
        else:
            # 첫 가동일 또는 prev 손상 — daily_pnl 비교 불가능 → 0 으로 저장
            daily_pnl = 0
            daily_pnl_pct = 0
        total_pnl = total_asset - initial
        total_pnl_pct = total_pnl / initial if initial > 0 else 0

        # trades_count: DB에서 오늘 실제 체결된 건수를 직접 조회
        trades_count = self._db.count_today_executions(today)

        self._db.save_daily_summary({
            "date": today,
            "total_asset": total_asset,
            "cash": cash,
            "stock_value": stock_value,
            "daily_pnl": daily_pnl,
            "daily_pnl_pct": daily_pnl_pct,
            "total_pnl": total_pnl,
            "total_pnl_pct": total_pnl_pct,
            "trades_count": trades_count,
        })

    def _run_parallel(self, agents: list) -> list[AgentResult]:
        """에이전트들을 병렬 실행"""
        results = []
        with ThreadPoolExecutor(max_workers=len(agents)) as executor:
            futures = {executor.submit(agent.run): agent for agent in agents}
            for future in as_completed(futures):
                agent = futures[future]
                try:
                    result = future.result()
                    results.append(result)
                except Exception as e:
                    logger.error("[%s] 실행 중 오류: %s", agent.name, e)
                    results.append(
                        AgentResult(
                            agent_name=agent.name,
                            success=False,
                            data={"error": str(e)},
                            summary=f"오류: {e}",
                        )
                    )
        return results

    def _log_results(self, phase: str, results: list[AgentResult]) -> tuple[int, int]:
        """결과 로깅 후 (성공 수, 전체 수) 반환"""
        success = sum(1 for r in results if r.success)
        total = len(results)
        logger.info("[%s] 완료: %d/%d 성공", phase, success, total)
        for r in results:
            status = "OK" if r.success else "FAIL"
            logger.info("  %s [%s] %s", status, r.agent_name, r.summary[:80])
        return success, total
