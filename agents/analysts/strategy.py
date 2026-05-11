"""전략 에이전트 - 리스크 승인된 결정을 오늘의 구체적 주문으로 변환 (Sonnet)

파이프라인 위치:
  테마 발굴 → 1.8 정량검증 → 포트폴리오 매니저 → 리스크 → 코드로직
  → [전략] → 매매 실행

역할:
  - 리스크 에이전트의 final_decisions를 수신
  - 현재 시장가를 조회해서 구체적 주문(지정가, 긴급도)을 생성
  - 오늘의 주문만 생성 (다일간 계획 없음)
"""
import json
import logging
import re
from datetime import datetime

from agents.base import AgentResult, AnalystAgent
from core.claude_client import ClaudeClient
from core.database import Database
from core.sanitizer import sanitize_data_for_prompt

logger = logging.getLogger(__name__)


class StrategyAgent(AnalystAgent):
    """리스크 승인 결정 → 오늘의 구체적 주문 변환"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "sonnet"):
        super().__init__(claude, db, model)

        try:
            from services.kis_api import KISApiService
            self._kis = KISApiService.get_instance()
        except Exception as e:
            logger.warning("[전략] KIS API 초기화 실패: %s", e)
            self._kis = None

    @property
    def name(self) -> str:
        return "전략 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 한국 주식시장 주문 전략 전문가야.\n"
            "리스크 에이전트가 최종 승인한 매매 결정을 받아서,\n"
            "오늘 시장 상황에 맞는 구체적 주문을 생성하는 것이 너의 역할이다.\n\n"

            "## 주문 생성 원칙\n"
            "- 오늘의 주문만 생성. 내일 이후 계획은 만들지 마.\n"
            "- 지정가 주문 사용 (시장가 금지)\n"
            "- entry_price: 현재가 ±5% 이내에서 설정\n"
            "- chase_limit: entry_price보다 높게 (추격매수 상한)\n"
            "- cancel_below: entry_price보다 낮게 (매수 취소 하한)\n"
            "- pre_market: 동시호가 진입이 유리하면 true (08:30 주문)\n"
            "- 매도 주문: 현재가 기준 적정 매도가 설정\n\n"

            "## 출력 JSON 형식\n"
            "```json\n"
            "{\n"
            '  "orders": [\n'
            "    {\n"
            '      "stock_code": "6자리 코드",\n'
            '      "stock_name": "종목명",\n'
            '      "action": "BUY / SELL",\n'
            '      "position_pct": 비중(0.05~0.30),\n'
            '      "entry_price": 진입희망가격,\n'
            '      "chase_limit": 추격매수상한가,\n'
            '      "cancel_below": 매수취소하한가,\n'
            '      "take_profit_price": 목표익절가,\n'
            '      "stop_loss_price": 손절가,\n'
            '      "pre_market": true/false,\n'
            '      "reason": "주문 전략 근거"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n\n"
            "제약:\n"
            "- HOLD(action=NONE) 종목은 주문 생성하지 마\n"
            "- BUY/SELL만 주문으로 변환\n"
            "- entry_price는 반드시 현재가 ±5% 이내\n"
            "- position_pct는 리스크 에이전트가 승인한 값 그대로 사용"
        )

    def create_orders(self, risk_result: AgentResult, cached_prices: dict | None = None) -> AgentResult:
        """리스크 승인된 final_decisions를 구체적 주문으로 변환"""
        self._claude.set_caller(self.name)

        if not risk_result.success:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data={},
                summary="리스크 검증 실패로 주문 생성 불가",
            )

        risk_data = sanitize_data_for_prompt(risk_result.data)
        final_decisions = risk_data.get("final_decisions", [])

        # action이 BUY/SELL인 것만 주문 대상
        actionable = [
            d for d in final_decisions
            if d.get("action") in ("BUY", "SELL")
        ]

        if not actionable:
            return AgentResult(
                agent_name=self.name,
                success=True,
                data={"orders": [], "market_outlook": "횡보", "confidence": 0.5,
                      "watchlist": []},
                summary="주문 대상 없음 (전종목 HOLD)",
            )

        # 매니저 의사결정 정보 (type/action/position_pct/sell_target_pct) 를 코드가
        # stock_code 별 인덱싱해 보존. LLM 환각 변형 차단의 핵심 (V1+V2+V3+V4 정책).
        manager_meta_by_code: dict[str, dict] = {}
        for d in actionable:
            code = d.get("stock_code")
            if not code:
                continue
            dtype = d.get("type")
            manager_meta_by_code[code] = {
                "type": dtype,
                "action": d.get("action"),
                # BUY 만 매수 비중 의미, SELL 은 0 으로 강제 (워치리스트 합산 영향 없음)
                "position_pct": d.get("position_pct") if d.get("action") == "BUY" else 0,
                # REDUCE 만 잔존 목표 비중 의미, EXIT/ADD 는 None
                "sell_target_pct": d.get("position_pct") if dtype == "REDUCE" else None,
            }

        # 주문 대상 종목 현재가 (파이프라인 캐시 우선, 없으면 재조회)
        if cached_prices:
            prices = {
                d.get("stock_code", ""): cached_prices[d["stock_code"]]
                for d in actionable
                if d.get("stock_code", "") in cached_prices
            }
            # 캐시에 없는 종목만 추가 조회
            missing = [d for d in actionable if d.get("stock_code", "") not in prices]
            if missing:
                prices.update(self._fetch_prices(missing))
        else:
            prices = self._fetch_prices(actionable)

        # 현재가 텍스트 구성
        price_lines = []
        for d in actionable:
            code = d.get("stock_code", "")
            info = prices.get(code, {})
            price = info.get("price", 0)
            change_pct = info.get("change_pct", 0) * 100
            volume = info.get("volume", 0)
            price_lines.append(
                f"- {d.get('stock_name', code)}({code}): "
                f"현재가 {price:,}원 ({change_pct:+.2f}%), "
                f"거래량 {volume:,}"
            )
        price_text = "\n".join(price_lines) if price_lines else "현재가 조회 실패"

        # 포트폴리오/자산 정보
        daily_summary = self._db.get_daily_summary()
        total_asset = (daily_summary or {}).get("total_asset", 30_000_000)
        cash = (daily_summary or {}).get("cash", 30_000_000)

        # 시장 지수
        market_ctx = self._db.get_state("market_context") or ""

        # LLM 노출용 actionable: type 키 제거 (의사결정은 코드가 보존, LLM 은 가격만 결정)
        prompt_actionable = [
            {k: v for k, v in d.items() if k != "type"}
            for d in actionable
        ]
        prompt = (
            f"오늘 날짜: {datetime.now().strftime('%Y-%m-%d')}\n\n"
            f"=== 현재 시장 지수 ===\n{market_ctx}\n\n"
            f"=== 자산 현황 ===\n"
            f"총 자산: {total_asset:,.0f}원 | 현금: {cash:,.0f}원\n\n"
            f"=== 리스크 승인된 매매 결정 ===\n"
            f"{json.dumps(prompt_actionable, ensure_ascii=False, indent=2)}\n\n"
            f"=== 주문 대상 종목 현재가 (실시간) ===\n{price_text}\n\n"
            "위 결정을 구체적 주문으로 변환해.\n"
            "entry_price는 반드시 현재가 ±5% 이내로 설정해.\n"
            "stop_loss_price는 entry_price 대비 -15% 근처.\n"
            "take_profit_price는 설정하지 마 (트레일링 스탑으로 대체).\n"
            "각 종목의 시장 상황(등락률, 거래량)을 고려해 전략을 결정해.\n"
            "위 stock_code 목록을 누락 없이 모두 orders 에 포함해야 한다."
        )

        response = self._claude.ask_json(
            prompt=prompt,
            model=self._model,
            system_prompt=self.role_prompt,
            required_fields=["orders"],
        )

        if "error" in response:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data=response,
                summary=f"주문 생성 실패: {response.get('error')}",
            )

        orders = response.get("orders", [])

        # 코드 보존 정책: 매니저 의사결정 정보를 stock_code 매칭으로 watchlist 에
        # 직접 주입. LLM 의 type/action/position_pct 는 무시.
        watchlist = []
        seen_codes: set[str] = set()
        for o in orders:
            code = o.get("stock_code")
            meta = manager_meta_by_code.get(code)
            if not meta:
                # LLM 환각 — 매니저 결정에 없는 종목 무시
                logger.warning(
                    "[전략] LLM 환각 의심 종목 제외: %s (매니저 결정에 없음)", code,
                )
                continue
            if code in seen_codes:
                # LLM 이 같은 stock_code 를 중복 출력한 경우 → 첫 항목만 채택
                logger.warning(
                    "[전략] LLM 중복 종목 출력 무시: %s (이미 watchlist 에 추가됨)", code,
                )
                continue
            seen_codes.add(code)
            watchlist.append({
                "stock_code": code,
                "stock_name": o.get("stock_name"),
                "action": meta["action"],                  # 코드 보존
                "type": meta["type"],                      # 코드 보존
                "sell_target_pct": meta["sell_target_pct"],  # 코드 보존
                "entry_price": o.get("entry_price"),
                "chase_limit": o.get("chase_limit") or o.get("entry_price"),
                "cancel_below": o.get("cancel_below") or 0,
                "take_profit_price": o.get("take_profit_price"),
                "stop_loss_price": o.get("stop_loss_price"),
                "position_pct": meta["position_pct"],      # 매니저 매수 비중 (SELL 은 0)
                "pre_market": o.get("pre_market", False),
                "reason": o.get("reason", ""),
            })

        # V4-B: LLM 응답에 매니저 결정 종목이 누락 → 당일 매매 취소
        expected_codes = set(manager_meta_by_code.keys())
        missing_codes = expected_codes - seen_codes
        if missing_codes:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data={"orders": orders, "missing_stock_codes": sorted(missing_codes)},
                summary=(
                    f"LLM 응답에 매니저 결정 종목 누락: {sorted(missing_codes)} "
                    f"→ 당일 매매 취소"
                ),
            )

        summary = f"주문 {len(orders)}건 생성"
        if orders:
            order_parts = [
                f"{o.get('stock_name', '?')}({o.get('action')}) "
                f"{o.get('entry_price', 0):,.0f}원"
                for o in orders
            ]
            summary += ": " + ", ".join(order_parts)

        # 기존 파이프라인 호환: market_outlook, watchlist 포함
        result_data = {
            **response,
            "market_outlook": risk_result.data.get(
                "market_regime", "횡보"
            ) if hasattr(risk_result, 'data') else "횡보",
            "confidence": 0.7,
            "watchlist": watchlist,
        }

        return AgentResult(
            agent_name=self.name,
            success=True,
            data=result_data,
            summary=summary,
            executive_summary=summary,
        )

    def _fetch_prices(self, decisions: list[dict]) -> dict:
        """주문 대상 종목 현재가 조회"""
        if not self._kis:
            return {}

        prices = {}
        for d in decisions:
            code = d.get("stock_code", "")
            if not code:
                continue
            try:
                result = self._kis.get_current_price(code)
                if "error" not in result and result.get("price", 0) > 0:
                    prices[code] = result
            except Exception as e:
                logger.warning("[전략] 현재가 조회 실패 (%s): %s", code, e)

        return prices

    def collect(self) -> dict:
        """AnalystAgent 인터페이스 충족"""
        return {}

    def analyze(self, data: dict) -> AgentResult:
        """직접 사용하지 않음 - create_orders 사용"""
        return AgentResult(
            agent_name=self.name,
            success=False,
            data={},
            summary="create_orders()를 사용해주세요.",
        )
