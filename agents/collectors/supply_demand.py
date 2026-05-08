"""수급 분석 에이전트 - 외인/기관 집계, 공매도, 매수매도량, 투자의견"""
import logging

from agents.base import CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.kis_api import KISApiService

logger = logging.getLogger(__name__)


class SupplyDemandAgent(CollectorAgent):
    """시장 전체 수급 + 보유 종목 수급 심층 분석

    저녁 수집(23:00)에서 실행. 8개 KIS API 데이터를 수집하여
    LLM에게 수급 신호(매집/분산/중립)와 리스크 경고를 요청.

    추가 예정 API:
    - foreign_institution_total: 외인/기관 매매종목 집계
    - daily_short_sale: 공매도 일별추이
    - investor_trend_estimate: 추정가 집계
    - inquire_daily_trade_volume: 매수/매도 체결량
    - invest_opinion: 종목 투자의견/컨센서스
    - fluctuation: 등락률 순위 (MarketDataAgent에서 이관 예정)
    - inquire_index_price: 업종별 지수 (MarketDataAgent에서 이관 예정)
    - news_title: KIS 뉴스 (NewsAgent 보강 예정)
    """

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        try:
            self._kis = KISApiService.get_instance()
        except ValueError as e:
            logger.error("[수급분석] KIS API 초기화 실패: %s", e)
            self._kis = None

    @property
    def name(self) -> str:
        return "수급분석 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 한국 주식시장 수급 분석 전문가야. "
            "외국인/기관의 매매 패턴, 공매도 동향, 매집/분산 신호를 분석해. "
            "수급 데이터를 기반으로 종목별 매수/매도 압력을 판단하고 "
            "리스크 경고(공매도 급증 등)를 제시해."
        )

    def _has_meaningful_data(self, data: dict) -> bool:
        """API 데이터가 하나라도 있어야 LLM 호출 (target_stocks만으로는 불충분)"""
        api_keys = ("foreign_institution", "short_sale", "trade_volume", "trend_estimate", "opinion")
        return any(
            isinstance(data.get(k), (list, dict)) and len(data.get(k)) > 0
            for k in api_keys
        )

    def collect(self) -> dict:
        """보유 종목의 수급 심층 데이터 수집

        5개 KIS API를 호출하여 시장 전체 + 종목별 수급 데이터를 수집.
        각 API 호출은 개별 try/except로 감싸서 하나 실패해도 나머지 수집 계속.
        """
        if self._kis is None:
            logger.warning("[수급분석] KIS API 미초기화 - 수집 건너뜀")
            return {}

        portfolio = self._db.get_portfolio()
        if not portfolio:
            return {}

        data = {
            "target_stocks": [
                {
                    "stock_code": h.get("stock_code", ""),
                    "stock_name": h.get("stock_name", h.get("stock_code", "")),
                    "current_price": h.get("current_price", 0),
                }
                for h in portfolio
                if h.get("stock_code")
            ],
        }

        # 시장 전체 외인/기관 순매수 집계
        try:
            data["foreign_institution"] = self._kis.get_foreign_institution_total()
            logger.info(
                "[수급분석] 외인/기관 집계 %d건",
                len(data.get("foreign_institution", [])),
            )
        except Exception as e:
            logger.warning("[수급분석] 외인/기관 집계 조회 실패: %s", e)

        # 종목별 수급 데이터
        for h in portfolio:
            code = h.get("stock_code", "")
            if not code:
                continue
            stock_name = h.get("stock_name", code)

            # 공매도 일별 추이
            try:
                short_sale = self._kis.get_daily_short_sale(code)
                data.setdefault("short_sale", {})[code] = {
                    "stock_name": stock_name,
                    "data": short_sale,
                }
                logger.info("[수급분석] %s 공매도 %d건", stock_name, len(short_sale))
            except Exception as e:
                logger.warning("[수급분석] %s 공매도 조회 실패: %s", stock_name, e)

            # 매수/매도 체결량
            try:
                trade_volume = self._kis.get_daily_trade_volume(code)
                data.setdefault("trade_volume", {})[code] = {
                    "stock_name": stock_name,
                    "data": trade_volume,
                }
                logger.info("[수급분석] %s 체결량 %d건", stock_name, len(trade_volume))
            except Exception as e:
                logger.warning("[수급분석] %s 체결량 조회 실패: %s", stock_name, e)

            # 투자자 추정 수급
            try:
                trend_estimate = self._kis.get_investor_trend_estimate(code)
                data.setdefault("trend_estimate", {})[code] = {
                    "stock_name": stock_name,
                    "data": trend_estimate,
                }
                logger.info("[수급분석] %s 추정수급 조회 완료", stock_name)
            except Exception as e:
                logger.warning("[수급분석] %s 추정수급 조회 실패: %s", stock_name, e)

            # 투자의견/컨센서스
            try:
                opinion = self._kis.get_invest_opinion(code)
                data.setdefault("opinion", {})[code] = {
                    "stock_name": stock_name,
                    "data": opinion,
                }
                logger.info("[수급분석] %s 투자의견 조회 완료", stock_name)
            except Exception as e:
                logger.warning("[수급분석] %s 투자의견 조회 실패: %s", stock_name, e)

        return data

    def _build_analysis_prompt(self, data: dict) -> str:
        targets = data.get("target_stocks", [])
        if not targets:
            return "분석할 수급 데이터가 없습니다."

        # 종목별 현재가 조회용 매핑
        price_map = {
            t["stock_code"]: t.get("current_price", 0) for t in targets
        }
        count = len(targets)

        lines = [f"수급 분석 대상: {count}종목\n"]

        # --- 시장 전체 외인/기관 순매수 TOP5 ---
        fi_data = data.get("foreign_institution", [])
        if fi_data:
            lines.append("## 시장 전체 외인/기관 순매수 TOP5")
            foreign_top = sorted(
                [r for r in fi_data if r.get("foreign_net_amount", 0) > 0],
                key=lambda r: r.get("foreign_net_amount", 0),
                reverse=True,
            )[:5]
            inst_top = sorted(
                [r for r in fi_data if r.get("institution_net_amount", 0) > 0],
                key=lambda r: r.get("institution_net_amount", 0),
                reverse=True,
            )[:5]
            foreign_str = ", ".join(
                f"{r.get('stock_name', '?')} +{r.get('foreign_net_amount', 0):,}원"
                for r in foreign_top
            )
            inst_str = ", ".join(
                f"{r.get('stock_name', '?')} +{r.get('institution_net_amount', 0):,}원"
                for r in inst_top
            )
            lines.append(f"외인: {foreign_str or '데이터 없음'}")
            lines.append(f"기관: {inst_str or '데이터 없음'}")
            lines.append("")

        # --- 종목별 상세 ---
        short_sale_all = data.get("short_sale", {})
        trade_volume_all = data.get("trade_volume", {})
        trend_estimate_all = data.get("trend_estimate", {})
        opinion_all = data.get("opinion", {})

        for t in targets:
            code = t["stock_code"]
            name = t["stock_name"]
            current_price = price_map.get(code, 0)
            lines.append(f"## {name} ({code})")

            # 공매도
            ss_entry = short_sale_all.get(code, {})
            ss_data = ss_entry.get("data", [])
            if ss_data:
                latest = ss_data[0] if ss_data else {}
                prev = ss_data[1] if len(ss_data) > 1 else {}
                pct = float(latest.get("short_pct", 0))
                prev_pct = float(prev.get("short_pct", 0))
                warn = ""
                if pct >= 5 or (prev_pct > 0 and pct >= prev_pct * 2):
                    warn = " ⚠️ 급증"
                lines.append(
                    f"- 공매도: 비중 {pct:.1f}% (전일 {prev_pct:.1f}%){warn}"
                )
            else:
                lines.append("- 공매도: 데이터 없음")

            # 추정 수급
            te_entry = trend_estimate_all.get(code, {})
            te_data = te_entry.get("data", {})
            if te_data:
                f_amt = te_data.get("foreign_est_amount", 0)
                i_amt = te_data.get("institution_est_amount", 0)
                lines.append(
                    f"- 추정 수급: 외인 {f_amt:+,}, 기관 {i_amt:+,}"
                )
            else:
                lines.append("- 추정 수급: 데이터 없음")

            # 매수/매도 체결량
            tv_entry = trade_volume_all.get(code, {})
            tv_data = tv_entry.get("data", [])
            if tv_data:
                latest_tv = tv_data[0] if tv_data else {}
                buy_vol = int(latest_tv.get("buy_volume", 0))
                sell_vol = int(latest_tv.get("sell_volume", 0))
                ratio = buy_vol / sell_vol if sell_vol > 0 else 0
                warn = ""
                if ratio >= 1.5:
                    warn = " ⚠️ 매집 신호"
                lines.append(
                    f"- 매수/매도: 매수 {buy_vol:,}주 vs 매도 {sell_vol:,}주 "
                    f"(매수 우위 {ratio:.2f}배{warn})"
                )
            else:
                lines.append("- 매수/매도: 데이터 없음")

            # 컨센서스/투자의견
            op_entry = opinion_all.get(code, {})
            op_data = op_entry.get("data", {})
            if op_data:
                avg_target = op_data.get("avg_target_price", 0)
                opinions_count = op_data.get("opinions_count", 0)
                latest_opinion = op_data.get("latest_opinion", "")
                gap_warn = ""
                if current_price and avg_target:
                    gap_pct = (avg_target - current_price) / current_price * 100
                    if abs(gap_pct) >= 20:
                        gap_warn = f" ⚠️"
                    lines.append(
                        f"- 컨센서스: 목표가 {avg_target:,.0f}원 "
                        f"(현재가 대비 {gap_pct:+.0f}%{gap_warn}), "
                        f"투자의견 \"{latest_opinion}\" ({opinions_count}개사)"
                    )
                else:
                    lines.append(
                        f"- 컨센서스: 목표가 {avg_target:,.0f}원, "
                        f"투자의견 \"{latest_opinion}\" ({opinions_count}개사)"
                    )
            else:
                lines.append("- 컨센서스: 데이터 없음")

            lines.append("")

        # --- 분석 지시 ---
        lines.append(
            "위 수급 데이터를 종합해서:\n"
            "1. 종목별 수급 신호 (매집/분산/중립)\n"
            "2. 공매도 리스크 경고\n"
            "3. 시장 전체 자금 흐름 방향\n"
            "을 정리해줘.\n\n"
            "중요: 컨센서스와 다른 판단을 내릴 경우 그 이유를 구체적으로 설명해."
        )

        return "\n".join(lines)
