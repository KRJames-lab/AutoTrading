"""모니터링 에이전트 - 보유 종목 감시 + 워치리스트 진입 + DART 공시 대응"""
import logging
from datetime import datetime, timedelta

from agents.base import AgentResult, BaseAgent
from core.atr_calculator import ATR_STALE_DAYS, compute_atr, compute_atr_ratio
from core.claude_client import ClaudeClient
from core.database import Database
from core.price_tracker import compute_g_logic
from core.risk_guard import RiskGuard
from config.mode_params import get_param
from config.settings import RiskConfig
from services.kis_api import KISApiService

logger = logging.getLogger(__name__)

# 매도 실패 쿨다운: 같은 종목 재시도까지 최소 대기 사이클 수
# 모니터링 1분 주기 기준 — 주기 변경 시 함께 조정 필요
SELL_RETRY_COOLDOWN = 15  # 1분 x 15 = 15분
SELL_SUBMITTED_COOLDOWN = 360  # 1분 x 360 = 6시간 (장 마감까지 재처리 방지)
# 부분 체결 시 잔여분 재시도까지 대기 사이클 (옵션 B: 2분 안정화 후 재시도)
# 실전 모드의 _reconcile_via_ccld 가 부분 체결을 감지하면 적용.
FAST_RETRY_COOLDOWN = 2  # 1분 x 2 = 2분


def _normalize_tick_price(price: int, round_down: bool = True) -> int:
    """KRX 호가 단위에 맞춰 가격 정규화 (매도 시 round_down=True)"""
    tick_table = [
        (500_000, 1000),
        (200_000, 500),
        (50_000,  100),
        (20_000,  50),
        (5_000,   10),
        (2_000,   5),
        (0,       1),
    ]
    for threshold, tick in tick_table:
        if price >= threshold:
            if round_down:
                return (price // tick) * tick
            return -(-price // tick) * tick  # ceil
    return price

# DART 긴급 키워드 (즉시 매도)
DART_URGENT_KEYWORDS = [
    "상장폐지", "관리종목", "횡령", "배임", "분식회계",
    "감사의견거절", "감사의견한정", "투자주의", "투자경고",
    "파산", "회생", "부도",
]

# DART 주의 키워드 (Claude 1회 분석 후 판단)
DART_CAUTION_KEYWORDS = [
    "유상증자", "무상감자", "합병", "분할", "자사주처분",
    "대표이사변경", "최대주주변경", "전환사채", "신주인수권",
    "소송", "조사", "과징금",
]


class MonitorAgent(BaseAgent):
    """장중 3가지 감시: 보유 종목 + 워치리스트 진입 + DART 공시"""

    def __init__(
        self,
        claude: ClaudeClient,
        db: Database,
        risk_config: RiskConfig,
        risk_guard: RiskGuard,
        model: str = "sonnet",
    ):
        super().__init__(claude, db, model)
        self._risk_config = risk_config
        self._risk_guard = risk_guard
        try:
            self._kis = KISApiService.get_instance()
        except ValueError as e:
            logger.error("[모니터링] KIS API 초기화 실패: %s", e)
            self._kis = None
        self._sell_cooldowns: dict[str, int] = {}
        # 가격 갱신 실패 종목 (KIS 일시 오류) — 손절 판정 스킵용 (다음 사이클 재시도)
        self._stale_codes: set[str] = set()
        # DART: 이미 처리한 공시 접수번호 (같은 공시 반복 처리 방지)
        self._processed_disclosures: set[str] = set()
        # 사이클 카운터 — 장 시작 첫 사이클 감지용 (_check_holdings 쿨다운 클리어)
        # P2 호출 빈도는 datetime 기반(check()에서 minute % 5)으로 분리됨
        self._cycle_count = 0
        # 매도 주문 접수 후 체결 확인 대기 종목 (B7 — 즉시 portfolio 제거 금지).
        # 매 사이클 시작 시 _reconcile_pending_sells 가 KIS 잔고로 체결 확인.
        # {stock_code: {stock_name, ordered_qty, pre_sell_qty, order_no, submitted_at}}
        self._pending_sells: dict[str, dict] = {}

    @property
    def name(self) -> str:
        return "모니터링 에이전트"

    @property
    def role_prompt(self) -> str:
        return "장중 모니터링 에이전트 - 가격 감시, 워치리스트 진입, 공시 대응"

    def check(self, trading_agent=None) -> AgentResult:
        """현재 포트폴리오 상태 체크 + 워치리스트 진입 (DART 공시는 check_dart_only 별도 cron)"""
        self._cycle_count += 1
        # P2 API(분봉/체결/시간대별) 호출 빈도: 시각 기반 5분 그리드 (재시작에도 일관)
        # 현재 VI/분봉/체결 API 실사용처 없음 (event_monitor.py는 미연결 상태).
        # TODO: 실사용처 연결 시 아래 플래그로 호출 분기
        self._include_p2 = (datetime.now().minute % 5 == 0)

        # 장 시작 첫 사이클: 전날 잔여 쿨다운/매도 대기 초기화 (장 종료 후 잔류 방지)
        if self._cycle_count == 1:
            if self._sell_cooldowns:
                logger.info(
                    "[모니터링] 장 시작 — 전날 쿨다운 %d건 초기화",
                    len(self._sell_cooldowns),
                )
                self._sell_cooldowns.clear()
            if self._pending_sells:
                logger.info(
                    "[모니터링] 장 시작 — 전날 매도 대기 %d건 초기화 "
                    "(reconcile_orders 가 잔고 동기화 담당)",
                    len(self._pending_sells),
                )
                self._pending_sells.clear()

        # 매도 접수 종목의 체결 여부 확인 → 체결되면 portfolio 제거 (B7)
        self._reconcile_pending_sells()

        now = datetime.now()
        market_open = now.replace(hour=9, minute=0, second=0)
        market_close = now.replace(hour=15, minute=30, second=0)

        if not (market_open <= now <= market_close):
            return AgentResult(
                agent_name=self.name,
                success=True,
                data={"status": "MARKET_CLOSED"},
                summary="장 시간이 아닙니다.",
            )

        # 서킷 브레이커 체크 (코드 강제)
        cb = self._risk_guard.check_circuit_breaker()
        if cb["hard_stop"]:
            logger.critical("[서킷 브레이커] %s", cb["reason"])
            sell_results = self._emergency_liquidate()
            return AgentResult(
                agent_name=self.name,
                success=True,
                data={"status": "CIRCUIT_BREAKER", "liquidation": sell_results},
                summary=f"서킷 브레이커 발동 - 전 포지션 청산 {len(sell_results)}건",
            )

        # ① 보유 종목: 손절/익절/트레일링 + 종목별 목표가
        alerts, sell_orders = self._check_holdings()

        # ② 워치리스트: 진입 조건 체크 (trading_agent 필요)
        watchlist_entries = []
        if trading_agent:
            watchlist_entries = trading_agent.check_watchlist_entry()

        # 결과 요약
        summary_parts = []
        portfolio = self._db.get_portfolio()
        summary_parts.append(f"모니터링: {len(portfolio)}종목")
        if alerts:
            summary_parts.append(f"알림: {len(alerts)}건")
        if sell_orders:
            summary_parts.append(f"매도: {len(sell_orders)}건")
        if watchlist_entries:
            summary_parts.append(f"워치리스트 진입: {len(watchlist_entries)}건")

        summary = " | ".join(summary_parts)

        if sell_orders:
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="AutoSell",
                content=summary,
                summary=summary,
            )

        return AgentResult(
            agent_name=self.name,
            success=True,
            data={
                "portfolio": portfolio,
                "alerts": alerts,
                "sell_orders": sell_orders,
                "watchlist_entries": watchlist_entries,
            },
            summary=summary,
        )

    def check_dart_only(self) -> AgentResult:
        """DART 공시만 별도로 체크 (5분 주기 cron 전용 진입점)

        장중 모니터링(1분)과 분리되어 DART API 호출 빈도를 제한하기 위함.
        장 시간 밖에서는 즉시 종료한다.
        """
        now = datetime.now()
        market_open = now.replace(hour=9, minute=0, second=0)
        market_close = now.replace(hour=15, minute=30, second=0)

        if not (market_open <= now <= market_close):
            return AgentResult(
                agent_name=self.name,
                success=True,
                data={"status": "MARKET_CLOSED"},
                summary="장 시간이 아닙니다.",
            )

        dart_actions = self._check_dart_disclosures()
        summary = f"공시 체크: {len(dart_actions)}건 대응" if dart_actions else "공시 체크: 변화 없음"

        if dart_actions:
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="DartCheck",
                content=summary,
                summary=summary,
            )

        return AgentResult(
            agent_name=self.name,
            success=True,
            data={"dart_actions": dart_actions},
            summary=summary,
        )

    # ================================================================
    # ① 보유 종목 감시
    # ================================================================

    def _check_holdings(self) -> tuple[list[dict], list[dict]]:
        """보유 종목 현재가 갱신 + 손절/익절/트레일링/종목별 목표가 체크"""
        portfolio = self._db.get_portfolio()
        if not portfolio:
            return [], []

        self._update_current_prices(portfolio)
        portfolio = self._db.get_portfolio()

        alerts = []
        sell_orders = []

        # 쿨다운 카운터 감소 (감소 먼저 → 0 이하 만료 제거 순서로 정확히 N사이클 보장)
        for code in self._sell_cooldowns:
            self._sell_cooldowns[code] -= 1
        expired_codes = [
            code for code, remaining in self._sell_cooldowns.items() if remaining <= 0
        ]
        for code in expired_codes:
            del self._sell_cooldowns[code]

        today = datetime.now().strftime("%Y-%m-%d")

        for holding in portfolio:
            stock_code = holding.get("stock_code", "")

            if stock_code in self._sell_cooldowns:
                continue

            # KIS 가격 갱신 실패 종목은 stale 가격으로 손절 판정 방지
            if stock_code in self._stale_codes:
                continue

            # 기본 손절/익절 체크
            alert = self._check_holding(holding)

            # 트레일링 스탑 체크
            if alert is None:
                alert = self._risk_guard.check_trailing_stop(holding)

            # 종목별 목표가 체크 (워치리스트의 take_profit_price)
            if alert is None:
                alert = self._check_per_stock_target(holding, today)

            if alert:
                alerts.append(alert)
                sell_result = self._execute_sell(holding, alert)
                sell_orders.append(sell_result)

                # 매도 성공 시 워치리스트 SOLD 처리 (재매수 차단)
                if sell_result.get("status") == "EXECUTED":
                    self._db.update_watchlist_status(today, stock_code, "SOLD")
                elif sell_result.get("status") == "FAILED":
                    self._sell_cooldowns[stock_code] = SELL_RETRY_COOLDOWN

        return alerts, sell_orders

    def _check_holding(self, holding: dict) -> dict | None:
        """개별 종목 손절 체크 (규칙 기반, 익절은 트레일링으로 대체)"""
        profit_pct = holding.get("profit_pct", 0) or 0

        if profit_pct <= self._risk_config.stop_loss_pct:
            logger.warning("[손절 트리거] %s: %.1f%%", holding.get("stock_name"), profit_pct * 100)
            return {
                "type": "STOP_LOSS",
                "stock_code": holding.get("stock_code"),
                "stock_name": holding.get("stock_name"),
                "profit_pct": profit_pct,
            }

        return None

    def _check_per_stock_target(self, holding: dict, today: str) -> dict | None:
        """워치리스트에 설정된 종목별 목표가 체크 (BUY 항목 전용)

        SELL 워치리스트 항목의 매도는 Trading Executor가 담당한다.
        모니터는 BUY 항목의 take_profit_price / stop_loss_price만 감시한다.
        """
        stock_code = holding.get("stock_code", "")
        current_price = holding.get("current_price", 0)
        if current_price <= 0:
            return None

        item = self._db.get_watchlist_item(today, stock_code)
        if not item:
            return None

        # SELL 워치리스트는 Executor가 처리 — 모니터가 개입하지 않음
        if item.get("action") == "SELL":
            return None

        if item.get("status") == "SOLD":
            return None

        # 익절은 트레일링 스탑으로 대체 (take_profit_price 미사용)

        sl = item.get("stop_loss_price")
        if sl and current_price <= sl:
            logger.warning(
                "[종목별 손절] %s: 현재가 %s원 <= 손절가 %s원",
                holding.get("stock_name"), f"{current_price:,.0f}", f"{sl:,.0f}",
            )
            return {
                "type": "PER_STOCK_STOPLOSS",
                "stock_code": stock_code,
                "stock_name": holding.get("stock_name"),
                "current_price": current_price,
                "stop_loss_price": sl,
            }

        return None

    # ================================================================
    # ② DART 공시 체크
    # ================================================================

    def _check_dart_disclosures(self) -> list[dict]:
        """보유 종목 관련 DART 공시 체크 → 긴급 매도 or Claude 분석"""
        portfolio = self._db.get_portfolio()
        if not portfolio:
            return []

        try:
            from services.dart_api import DARTApiService
            dart = DARTApiService()
            disclosures = dart.get_recent_disclosures(days=1)
        except Exception as e:
            logger.warning("[DART] 공시 조회 실패: %s", e)
            return []

        if not disclosures:
            return []

        portfolio_codes = {h.get("stock_code"): h for h in portfolio}
        actions = []

        for disc in disclosures:
            stock_code = disc.get("stock_code", "")
            if stock_code not in portfolio_codes:
                continue

            # 이미 처리한 공시는 건너뜀
            rcept_no = disc.get("rcept_no", "")
            if rcept_no and rcept_no in self._processed_disclosures:
                continue

            report_nm = disc.get("report_nm", "")
            holding = portfolio_codes[stock_code]

            # 긴급 키워드 → 즉시 매도
            if any(kw in report_nm for kw in DART_URGENT_KEYWORDS):
                logger.critical(
                    "[DART 긴급] %s - %s → 즉시 매도",
                    holding.get("stock_name"), report_nm,
                )
                alert = {
                    "type": "DART_URGENT",
                    "stock_code": stock_code,
                    "stock_name": holding.get("stock_name"),
                    "disclosure": report_nm,
                }
                sell_result = self._execute_sell(holding, alert)
                actions.append({**alert, "action": "SELL", "result": sell_result})
                if rcept_no:
                    self._processed_disclosures.add(rcept_no)
                continue

            # 주의 키워드 → Claude 1회 분석 → SELL이면 즉시 매도
            if any(kw in report_nm for kw in DART_CAUTION_KEYWORDS):
                logger.warning(
                    "[DART 주의] %s - %s → Claude 분석 요청",
                    holding.get("stock_name"), report_nm,
                )
                analysis = self._analyze_disclosure_with_claude(holding, disc)
                action_entry = {
                    "type": "DART_CAUTION",
                    "stock_code": stock_code,
                    "stock_name": holding.get("stock_name"),
                    "disclosure": report_nm,
                    "analysis": analysis,
                }

                if analysis.get("recommendation") == "SELL":
                    logger.warning(
                        "[DART 분석→매도] %s - %s (urgency: %s)",
                        holding.get("stock_name"), analysis.get("reason", "?"),
                        analysis.get("urgency", "?"),
                    )
                    alert = {
                        "type": "DART_CAUTION_SELL",
                        "stock_code": stock_code,
                        "stock_name": holding.get("stock_name"),
                        "disclosure": report_nm,
                    }
                    sell_result = self._execute_sell(holding, alert)
                    action_entry["action"] = "SELL"
                    action_entry["result"] = sell_result

                actions.append(action_entry)
                if rcept_no:
                    self._processed_disclosures.add(rcept_no)

        return actions

    def _analyze_disclosure_with_claude(self, holding: dict, disclosure: dict) -> dict:
        """Claude로 공시 영향 1회 분석 → 다음 사이클에서 실행 여부 결정"""
        stock_name = holding.get("stock_name", "?")
        report_nm = disclosure.get("report_nm", "")

        market_ctx = self._db.get_state("market_context") or ""
        prompt = (
            f"현재 시장: {market_ctx}\n\n"
            f"보유 종목 '{stock_name}'에 대해 다음 공시가 나왔어:\n"
            f"공시 제목: {report_nm}\n"
            f"현재 수익률: {(holding.get('profit_pct', 0) or 0) * 100:.1f}%\n\n"
            "이 공시가 주가에 미치는 영향을 분석하고, "
            "매도/보유 중 하나를 추천해줘. JSON으로 응답:\n"
            '{"recommendation": "SELL/HOLD", "reason": "이유", "urgency": "HIGH/MEDIUM/LOW"}'
        )

        self._claude.set_caller(self.name)
        response = self._claude.ask_json(
            prompt=prompt,
            model=self._model,
            system_prompt="너는 한국 주식 공시 분석 전문가야. 보수적으로 판단해.",
        )

        if "error" in response:
            logger.error("[DART 분석] Claude 분석 실패: %s", response.get("error"))
            return {"recommendation": "HOLD", "reason": "분석 실패", "urgency": "LOW"}

        return response

    # ================================================================
    # 공통 유틸리티
    # ================================================================

    def _update_current_prices(self, portfolio: list[dict]):
        """보유 종목 현재가를 순차 조회하여 DB 갱신 — G 옵션 통합.

        KIS API의 글로벌 rate_lock으로 어차피 직렬화되므로 ThreadPool 효과 없음 →
        단순 루프로 처리. KIS 조회 실패(error 키 포함)는 DB에 저장하지 않으며,
        다음 사이클에서 재시도한다.

        G 옵션: 새 가격을 단순히 highest_price 로 덮어쓰지 않고, compute_g_logic 으로
        tentative_high 임시 후보를 거쳐 N분 검증 후 승격시킨다. 단발 스파이크가
        highest_price 를 오염시키는 것을 방지.
        """
        if self._kis is None:
            return

        # portfolio dict 를 stock_code → row 로 인덱싱 (G 로직에 기존 상태 전달용)
        holdings_by_code = {h.get("stock_code", ""): h for h in portfolio if h.get("stock_code", "")}
        codes = list(holdings_by_code.keys())
        if not codes:
            return

        now = datetime.now()
        stale: set[str] = set()
        updated = 0

        for code in codes:
            try:
                quote = self._kis.get_current_price(code)
                if "error" in quote:
                    stale.add(code)
                    continue
                price = quote.get("price", 0)
                if price <= 0:
                    stale.add(code)
                    continue

                holding = holdings_by_code[code]
                g_result = compute_g_logic(
                    current_price=price,
                    highest_price=holding.get("highest_price"),
                    tentative_high=holding.get("tentative_high"),
                    tentative_high_at=holding.get("tentative_high_at"),
                    now=now,
                )
                self._db.update_portfolio_g_state(
                    stock_code=code,
                    current_price=price,
                    highest_price=g_result.highest_price,
                    tentative_high=g_result.tentative_high,
                    tentative_high_at=g_result.tentative_high_at,
                )
                updated += 1
            except Exception as e:
                logger.warning("[모니터링] 현재가 조회 실패 (%s): %s", code, e)
                stale.add(code)

        # 이번 사이클에서 갱신 실패한 종목만 stale로 마킹 (이전 사이클 상태는 덮어씀)
        self._stale_codes = stale
        if stale:
            logger.warning("[모니터링] 가격 갱신 실패 %d종목 — 손절 판정 스킵 (다음 사이클 재시도)", len(stale))

        if updated:
            logger.debug("[모니터링] 현재가 갱신: %d종목", updated)

        # H 옵션 — ATR 자동 충원 (사이클당 1종목, rate limit 보호)
        # 신규 매수 직후 ATR 부재 또는 7일 stale 종목을 점진적으로 채움
        self._refill_one_stale_atr(portfolio)

    def _refill_one_stale_atr(self, portfolio: list[dict]):
        """ATR 이 NULL 이거나 7일 이상 stale 인 종목 1건만 갱신.

        매수 직후 ATR 자동 충원 + morning_pipeline 갱신 실패 종목 catch-up 역할.
        사이클당 1건만 처리하여 1분 사이클 시간 부담 최소화.
        """
        if self._kis is None:
            return

        threshold = datetime.now() - timedelta(days=ATR_STALE_DAYS)
        target = None
        for h in portfolio:
            stock_code = h.get("stock_code", "")
            if not stock_code or stock_code in self._stale_codes:
                continue
            atr_at = h.get("atr_updated_at")
            if not atr_at:
                target = h
                break
            try:
                last = datetime.strptime(atr_at, "%Y-%m-%d %H:%M:%S")
                if last < threshold:
                    target = h
                    break
            except (ValueError, TypeError):
                target = h
                break

        if target is None:
            return

        stock_code = target["stock_code"]
        stock_name = target.get("stock_name", stock_code)
        try:
            prices = self._kis.get_daily_prices(stock_code, days=30)
            if not prices or len(prices) < 15:
                logger.info(
                    "[ATR 충원] %s(%s) 일봉 부족 (%d건) — base trailing 사용",
                    stock_name, stock_code, len(prices) if prices else 0,
                )
                return
            atr = compute_atr(prices, period=14)
            if atr <= 0:
                logger.warning("[ATR 충원] %s(%s) ATR 계산 실패", stock_name, stock_code)
                return
            current_price = target.get("current_price") or prices[-1].get("close", 0)
            atr_ratio = compute_atr_ratio(atr, current_price)
            self._db.update_portfolio_atr(stock_code, atr, atr_ratio)
            logger.info(
                "[ATR 충원] %s(%s) ATR=%d원, ratio=%.2f%%",
                stock_name, stock_code, int(atr), atr_ratio * 100,
            )
        except Exception as e:
            logger.warning("[ATR 충원] %s(%s) 실패: %s", stock_name, stock_code, e)

    def _reconcile_pending_sells(self) -> None:
        """매도 접수 종목의 체결 여부 확인 → 체결되면 portfolio 제거 (B7).

        _execute_sell 이 접수 성공 시 _pending_sells 에 등록. 매 사이클 시작 시
        이 메서드가 모드별로 다른 방식으로 체결을 확인:

        - **실전 (KIS_MODE=live)**: get_daily_ccld(order_no) 로 주문번호별 체결
          내역을 직접 조회. 외부 거래(수동 매매)와 섞여도 정확. (1단계)
        - **모의 (KIS_MODE=demo)**: 잔고 비교로 추론. 단순하고 안전.

        체결 시 portfolio 제거 + _pending_sells/cooldown 해제. 미체결은 대기 유지
        (SELL_SUBMITTED_COOLDOWN 360 사이클 = 6시간 안에 체결되지 않으면 장 마감
        시점에 _reconcile_orders 가 미체결 주문 취소 담당).
        """
        if not self._pending_sells:
            return
        if self._kis is None:
            return
        mode = getattr(self._kis, "mode", "demo")
        if mode == "live":
            self._reconcile_via_ccld()
        else:
            self._reconcile_via_balance()

    def _reconcile_via_balance(self, only_codes: list[str] | None = None) -> None:
        """잔고 비교 방식 — 모의 모드 / 체결 내역 API 미가용 시.

        판정식: current_qty <= pre_sell_qty - ordered_qty 면 전량 체결.
        부분 체결은 미체결로 보수 판정 (다음 사이클 재확인).

        only_codes 지정 시 해당 종목만 처리 (CCLD 폴백 경로용 — order_no 누락 항목만
        제한적으로 잔고 비교, CCLD 에서 미체결로 판정된 종목은 다음 사이클 재시도).
        """
        try:
            balance = self._kis.get_balance()
        except Exception as e:
            logger.warning("[매도 정산] 잔고 조회 실패: %s", e)
            return
        if "error" in balance:
            logger.warning("[매도 정산] 잔고 응답 오류: %s", balance.get("error"))
            return
        holdings_map = {
            h["stock_code"]: int(h.get("quantity", 0) or 0)
            for h in balance.get("holdings", [])
        }
        cleared: list[str] = []
        only_set = set(only_codes) if only_codes is not None else None
        for stock_code, info in list(self._pending_sells.items()):
            if only_set is not None and stock_code not in only_set:
                continue
            current_qty = holdings_map.get(stock_code, 0)
            pre_sell_qty = info["pre_sell_qty"]
            ordered_qty = info["ordered_qty"]
            target_after = pre_sell_qty - ordered_qty
            if current_qty <= target_after:
                logger.info(
                    "[매도 정산] %s 체결 확인 (잔고 %d ≤ 매도전 %d - 주문 %d) → portfolio 제거",
                    info.get("stock_name", stock_code),
                    current_qty, pre_sell_qty, ordered_qty,
                )
                try:
                    self._db.remove_portfolio(stock_code)
                except Exception as e:
                    logger.error("[매도 정산] %s portfolio 제거 실패: %s", stock_code, e)
                cleared.append(stock_code)
            else:
                logger.debug(
                    "[매도 정산] %s 미체결 대기 (잔고 %d > 매도전 %d - 주문 %d)",
                    info.get("stock_name", stock_code),
                    current_qty, pre_sell_qty, ordered_qty,
                )
        for code in cleared:
            self._pending_sells.pop(code, None)
            self._sell_cooldowns.pop(code, None)

    def _reconcile_via_ccld(self) -> None:
        """체결 내역 API 방식 — 실전 모드 (주문번호별 정확 확인).

        주문번호별로 KIS get_daily_ccld(order_no) 를 호출해 체결 수량을 받는다.
        외부 수동 매매 등으로 잔고가 흔들려도 주문번호 기준이라 흔들리지 않음.

        분기:
        - filled_qty >= ordered_qty : 전량 체결 → portfolio 제거 + 정리
        - 0 < filled_qty < ordered_qty : 부분 체결 → 대기 (2단계에서 빠른 재시도 도입 예정)
        - filled_qty == 0 또는 응답 없음 : 완전 미체결 → 대기
        - order_no 누락 (구버전 등) : 잔고 비교로 폴백 (안전망)
        """
        cleared: list[str] = []          # 전량 체결 — pending pop + cooldown 해제
        partial_cleared: list[str] = []   # 부분 체결 — pending pop + cooldown 단축
        fallback_codes: list[str] = []
        for stock_code, info in list(self._pending_sells.items()):
            order_no = info.get("order_no") or ""
            if not order_no:
                # 주문번호 없음 — 구버전 _pending_sells 항목 또는 접수 실패 흔적.
                # 잔고 비교 폴백 대상으로 마킹해 본 루프 후 한 번에 처리.
                fallback_codes.append(stock_code)
                continue
            try:
                ccld = self._kis.get_daily_ccld(order_no=order_no)
            except Exception as e:
                logger.warning(
                    "[매도 정산][CCLD] %s 체결 내역 조회 실패: %s — 다음 사이클 재시도",
                    info.get("stock_name", stock_code), e,
                )
                continue
            rel = [c for c in ccld if c.get("stock_code") == stock_code]
            if not rel:
                logger.debug(
                    "[매도 정산][CCLD] %s 체결 내역 없음 (order_no=%s) — 미체결 대기",
                    info.get("stock_name", stock_code), order_no,
                )
                continue
            filled = sum(int(c.get("filled_qty", 0) or 0) for c in rel)
            ordered = info["ordered_qty"]
            if filled >= ordered:
                logger.info(
                    "[매도 정산][CCLD] %s 전량 체결 (%d/%d, order_no=%s) → portfolio 제거",
                    info.get("stock_name", stock_code), filled, ordered, order_no,
                )
                try:
                    self._db.remove_portfolio(stock_code)
                except Exception as e:
                    logger.error(
                        "[매도 정산][CCLD] %s portfolio 제거 실패: %s",
                        stock_code, e,
                    )
                cleared.append(stock_code)
            elif filled > 0:
                # 부분 체결 — portfolio 에서 체결된 수량만 차감(평균단가 유지),
                # _pending_sells 에서 제거(이번 주문은 끝남), cooldown 을 FAST_RETRY
                # 로 단축해 잔여분에 대한 매도 신호가 빠르게 재발생할 수 있도록 함.
                remaining = ordered - filled
                logger.warning(
                    "[매도 정산][CCLD] %s 부분 체결 %d/%d (order_no=%s) — "
                    "portfolio %d주 차감, 잔여 %d주 빠른 재시도 (cooldown %d 사이클)",
                    info.get("stock_name", stock_code),
                    filled, ordered, order_no, filled, remaining, FAST_RETRY_COOLDOWN,
                )
                try:
                    self._db.decrement_portfolio_qty(stock_code, filled)
                except Exception as e:
                    logger.error(
                        "[매도 정산][CCLD] %s portfolio 부분 차감 실패: %s",
                        stock_code, e,
                    )
                partial_cleared.append(stock_code)
            else:
                logger.debug(
                    "[매도 정산][CCLD] %s 미체결 (order_no=%s) — 대기",
                    info.get("stock_name", stock_code), order_no,
                )

        for code in cleared:
            self._pending_sells.pop(code, None)
            self._sell_cooldowns.pop(code, None)

        for code in partial_cleared:
            self._pending_sells.pop(code, None)
            # 잔여분 빠른 재시도 — cooldown 을 2 사이클로 단축 (덮어쓰기).
            # 손절/트레일링 평가는 portfolio 의 차감 후 수량 기준으로 계속 진행되며,
            # 매도 신호가 발생하면 cooldown 만료 후 _execute_sell 재호출됨.
            self._sell_cooldowns[code] = FAST_RETRY_COOLDOWN

        # order_no 누락 항목 — 잔고 비교 안전망 (실전 모드라도 fallback).
        # 반드시 fallback_codes 만 잔고 비교 — _pending_sells 전체로 호출하면
        # 같은 사이클에 CCLD 에서 미체결 판정된 종목도 잔고 비교로 재판정되어
        # 외부 수동 매매로 잔고가 흔들렸을 때 오판할 수 있음.
        if fallback_codes:
            logger.info(
                "[매도 정산][CCLD] order_no 누락 %d건 — 잔고 비교 폴백",
                len(fallback_codes),
            )
            self._reconcile_via_balance(only_codes=fallback_codes)

    def _execute_sell(self, holding: dict, alert: dict) -> dict:
        """알림 트리거 시 즉시 매도"""
        stock_code = holding.get("stock_code", "")
        stock_name = holding.get("stock_name", "")
        quantity = holding.get("quantity", 0)
        current_price = holding.get("current_price", 0)

        logger.warning(
            "[자동 매도] %s %s %s주 @ %s원 (사유: %s)",
            alert["type"], stock_name, quantity, current_price, alert["type"],
        )

        # 긴급 매도도 지정가 사용 (시장가 금지 원칙). 현재가 × (1 - discount)
        # 지정가로 체결 확실성 확보. discount 는 KIS_MODE 별 분기:
        # demo 2% / live 1% (live 는 손절/트레일링 발동 시점에 추가 슬리피지 최소화).
        emergency_discount = get_param("emergency_sell_discount")
        sell_price = _normalize_tick_price(int(round(current_price * (1 - emergency_discount)))) if current_price > 0 else 0

        if self._kis is None:
            order_result = {"success": False, "error": "KIS API 미초기화"}
        elif sell_price <= 0:
            order_result = {"success": False, "error": "매도가 산출 불가 (현재가 0)"}
        else:
            order_result = self._kis.sell_limit_order(stock_code, quantity, sell_price)

        status = "EXECUTED" if order_result.get("success") else "FAILED"

        execution = {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "action": "SELL",
            "price": sell_price,
            "quantity": quantity,
            "total_amount": sell_price * quantity,
            "status": status,
            "trigger": alert["type"],
            "order_no": order_result.get("order_no", ""),
            "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        if status == "EXECUTED":
            # B7: 매도 접수 성공 → 즉시 portfolio 제거하지 않고 체결 확인 후 제거.
            # 매도 주문은 가격 미도달/VI/장 마감 등으로 실제 체결되지 않을 수 있다.
            # 즉시 제거하면 미체결 시 다음 사이클의 손절/트레일링이 그 종목을 놓치고
            # 잔고-portfolio 불일치도 발생한다. _pending_sells 에 등록 후 매 사이클
            # 시작의 _reconcile_pending_sells 가 KIS 잔고로 체결 여부 확인.
            try:
                self._db.save_trade_execution(execution)
            except Exception as e:
                logger.error("[자동 매도] 실행 기록 저장 실패: %s", e)
            self._sell_cooldowns[stock_code] = SELL_SUBMITTED_COOLDOWN
            pre_sell_qty = int(holding.get("quantity", 0) or 0)
            self._pending_sells[stock_code] = {
                "stock_name": stock_name,
                "ordered_qty": int(quantity),
                "pre_sell_qty": pre_sell_qty,
                "order_no": order_result.get("order_no", ""),
                "submitted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            logger.info(
                "[매도 주문] %s 접수 완료 (%d주, 매도전 %d) — 체결 확인 후 portfolio 제거",
                stock_name, quantity, pre_sell_qty,
            )
        else:
            # 실패 시 실행 기록만 저장
            self._db.save_trade_execution(execution)

        return execution

    def _emergency_liquidate(self) -> list[dict]:
        """서킷 브레이커 발동 시 전 포지션 청산"""
        portfolio = self._db.get_portfolio()
        results = []

        for holding in portfolio:
            alert = {
                "type": "CIRCUIT_BREAKER",
                "stock_code": holding.get("stock_code"),
                "stock_name": holding.get("stock_name"),
            }
            result = self._execute_sell(holding, alert)
            results.append(result)

        logger.critical("[긴급 청산] %d종목 전량 매도", len(results))
        return results

    def collect(self) -> dict:
        return {}

    def analyze(self, data: dict) -> AgentResult:
        return self.check()
