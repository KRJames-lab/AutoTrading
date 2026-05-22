"""매매 실행 에이전트 - 워치리스트 기반 장중 능동 매매"""
import json
import logging
import time
from datetime import datetime

from agents.base import AgentResult, BaseAgent
from config.mode_params import get_param
from core.claude_client import ClaudeClient
from core.database import Database
from core.risk_guard import RiskGuard
from services.kis_api import KISApiService

logger = logging.getLogger(__name__)


class TradingAgent(BaseAgent):
    """워치리스트 기반 매매 실행 에이전트

    아침 파이프라인: save_watchlist() → DB 저장만
    동시호가(08:30): execute_premarket_orders()
    장중 모니터링: check_watchlist_entry() (1분마다)
    """

    def __init__(
        self,
        claude: ClaudeClient,
        db: Database,
        risk_guard: RiskGuard,
        model: str = "sonnet",
    ):
        super().__init__(claude, db, model)
        self._risk_guard = risk_guard
        try:
            self._kis = KISApiService.get_instance()
        except ValueError as e:
            logger.error("[매매] KIS API 초기화 실패: %s", e)
            self._kis = None

        # 종목별 주문 실패 횟수 (중복 주문 방지)
        # 1분 주기 기준 — 15회 연속 실패 = 약 15분 후 단념 (주기 변경 시 함께 조정)
        self._order_fail_count: dict[str, int] = {}
        self._MAX_ORDER_RETRIES = 15

        # INSUFFICIENT_FUND 전용 카운터 (타이밍 문제이므로 일반 실패와 분리)
        # SWAP/REDUCE+ADD 시나리오에서 SELL 체결 지연 시 30분(=30회)까지 PENDING 유지.
        # 그 이상 자금이 안 생기면 시스템 이상으로 판단하여 FAILED 마킹.
        self._insufficient_fund_count: dict[str, int] = {}
        self._MAX_INSUFFICIENT_FUND_RETRIES = 30

    def reset_fail_counts(self):
        """재분석 후 실패 카운터 초기화 (새 목표가로 재시도 허용).

        호출 상태(2026-05-12 기준):
        - 현재 재분석 기능(EventPriceMonitor, save_watchlist(reanalysis=True)) 은
          정의만 있고 활성화되지 않은 상태 → 이 메서드도 프로덕션에서 호출되지 않음.
        - 재분석 기능을 활성화할 경우 pipeline.py 의 재분석 워치리스트 저장 직후
          self._trading.reset_fail_counts() 호출을 반드시 연결할 것.
        """
        total = len(self._order_fail_count) + len(self._insufficient_fund_count)
        if total:
            logger.info(
                "[매매] 실패 카운터 초기화: order=%d, insufficient_fund=%d",
                len(self._order_fail_count), len(self._insufficient_fund_count),
            )
            self._order_fail_count.clear()
            self._insufficient_fund_count.clear()

    def reconcile_orders(self):
        """시스템 시작 시 미정산 주문 정리

        1. KIS에 남아있는 미체결 주문 전량 취소
        2. 미처리 동시호가 pending 상태 정리
        """
        # 1. KIS 미체결 주문 취소
        if self._kis:
            try:
                unfilled = self._kis.get_unfilled_orders()
                if unfilled:
                    logger.warning("[정산] KIS 미체결 주문 %d건 발견 — 전량 취소", len(unfilled))
                    for order in unfilled:
                        remain = order.get("remain_qty", 0)
                        if remain > 0:
                            try:
                                logger.warning(
                                    "[정산] 취소: %s %s주 (주문번호: %s)",
                                    order.get("stock_name", order.get("stock_code", "?")),
                                    remain, order.get("order_no", ""),
                                )
                                self._kis.cancel_order(
                                    order["order_no"], order.get("stock_code", ""), remain,
                                )
                            except Exception as cancel_err:
                                logger.error("[정산] 개별 주문 취소 실패 (%s): %s", order.get("order_no", "?"), cancel_err)
                else:
                    logger.info("[정산] KIS 미체결 주문 없음")
            except Exception as e:
                logger.error("[정산] KIS 미체결 주문 조회/취소 실패: %s", e)

        # 2. 미처리 동시호가 pending 상태 정리
        raw = self._db.get_state("premarket_pending_orders")
        if raw and raw.strip() not in ("", "[]"):
            logger.warning("[정산] 미처리 동시호가 주문 상태 발견 — 정리")
            self._db.set_state("premarket_pending_orders", "")

    @property
    def name(self) -> str:
        return "매매 에이전트"

    @property
    def role_prompt(self) -> str:
        return "매매 실행 에이전트 - 워치리스트 기반 주문 실행 및 결과 기록"

    # ================================================================
    # 아침 파이프라인 최종: 워치리스트 DB 저장
    # ================================================================

    def save_watchlist(self, pipeline_result: AgentResult, reanalysis: bool = False) -> AgentResult:
        """파이프라인 결정 → 워치리스트 가드 검증 → DB 저장 (주문 실행 없음)"""
        if not pipeline_result.success:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data={},
                summary="파이프라인 결정이 실패해서 워치리스트 저장 불가",
            )

        decision = pipeline_result.data.get("decision", "CANCEL")
        if decision in ("HOLD", "CANCEL"):
            return AgentResult(
                agent_name=self.name,
                success=True,
                data={"decision": decision, "watchlist_count": 0},
                summary=f"워치리스트 없음 (결정: {decision})",
            )

        watchlist = pipeline_result.data.get("final_watchlist", [])
        if not watchlist:
            return AgentResult(
                agent_name=self.name,
                success=True,
                data={"decision": decision, "watchlist_count": 0},
                summary="워치리스트가 비어있음",
            )

        # 워치리스트 가드 검증
        guard_result = self._risk_guard.validate_watchlist(watchlist)

        if guard_result.circuit_breaker_active:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data={"decision": "BLOCKED", "reason": "서킷 브레이커 발동"},
                summary="서킷 브레이커 발동 - 워치리스트 저장 차단",
            )

        if guard_result.warnings:
            for w in guard_result.warnings:
                logger.warning("[워치리스트 가드] %s", w)

        approved = guard_result.approved_trades
        if not approved:
            return AgentResult(
                agent_name=self.name,
                success=True,
                data={"decision": "ALL_BLOCKED", "blocked": len(guard_result.blocked_trades)},
                summary=f"워치리스트 전체 {len(guard_result.blocked_trades)}건 차단",
            )

        # DB 저장
        today = datetime.now().strftime("%Y-%m-%d")
        items = []
        for item in approved:
            items.append({
                "date": today,
                "stock_code": item["stock_code"],
                "stock_name": item.get("stock_name", ""),
                "action": item["action"],
                "entry_price": item["entry_price"],
                "chase_limit": item.get("chase_limit", item["entry_price"]),
                "cancel_below": item.get("cancel_below", item["entry_price"] * 0.95),
                "take_profit_price": item.get("take_profit_price"),
                "stop_loss_price": item.get("stop_loss_price"),
                "position_pct": item["position_pct"],
                "pre_market": item.get("pre_market", False),
                "reason": item.get("reason", ""),
                "type": item.get("type"),
                "sell_target_pct": item.get("sell_target_pct"),
            })

        if reanalysis:
            self._db.save_reanalysis_watchlist(items)
        else:
            self._db.save_watchlist(items)
        blocked_count = len(guard_result.blocked_trades)

        summary = (
            f"워치리스트 저장: {len(items)}종목 "
            f"(동시호가: {sum(1 for i in items if i['pre_market'])}종목) "
            f"| 차단: {blocked_count}건"
        )

        self._db.save_agent_report(
            agent_name=self.name,
            report_type="WatchlistSaved",
            content=summary,
            summary=summary,
        )

        return AgentResult(
            agent_name=self.name,
            success=True,
            data={
                "decision": decision,
                "watchlist_count": len(items),
                "blocked_count": blocked_count,
                "warnings": guard_result.warnings,
            },
            summary=summary,
        )

    # ================================================================
    # 동시호가 주문 (08:30)
    # ================================================================

    def execute_premarket_orders(self) -> list[dict]:
        """pre_market=true 종목에 대해 지정가 주문 접수 (체결 확인은 별도)

        주문 접수만 하고 포트폴리오/상태는 변경하지 않음.
        주문번호를 pipeline_state에 저장해두고,
        check_premarket_fills()에서 체결 여부를 확인한 후 반영.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        premarket_items = self._db.get_premarket_watchlist(today)

        if not premarket_items:
            logger.info("[동시호가] 대상 종목 없음")
            return []

        logger.info("[동시호가] %d종목 지정가 주문 접수 시작", len(premarket_items))

        # 주문 직전 KIS 잔고 한 번 조회 — pre_order_qty 기록용 (BUY 체결 판정 정확화).
        # 종목별 매수 전 보유량을 기록해 두면 체결 확인 시 "잔고 - pre_order_qty >= qty"
        # 비교로 "이미 보유 중인 종목의 미체결" 을 체결로 잘못 판정하는 버그를 차단한다.
        pre_holdings_map: dict[str, int] = {}
        if self._kis is not None:
            try:
                pre_balance = self._kis.get_balance()
                if "error" not in pre_balance:
                    pre_holdings_map = {
                        h["stock_code"]: int(h.get("quantity", 0) or 0)
                        for h in pre_balance.get("holdings", [])
                    }
            except Exception as e:
                logger.warning(
                    "[동시호가] 사전 잔고 조회 실패 (%s) — pre_order_qty 0 으로 진행 "
                    "(이미 보유 종목 BUY 체결 판정이 부정확할 수 있음)",
                    e,
                )

        executions = []
        pending_orders = []
        premarket_gap_limit = get_param("max_price_gap_pct")  # 동시호가도 동일 갭 허용 (모드별)

        for item in premarket_items:
            qty = self._calc_quantity(item)
            if qty <= 0:
                continue

            stock_code = item["stock_code"]
            stock_name = item["stock_name"]
            action = item["action"]
            entry_price = int(item["entry_price"])

            # 예상체결가 조회 → 주문 가격 보정 (매수만, 매도는 즉시 실행 원칙)
            order_price = entry_price
            if self._kis and action == "BUY":
                expected = self._kis.get_expected_price(stock_code)
                exp_price = expected.get("expected_price", 0)
                if exp_price > 0:
                    gap_pct = (exp_price - entry_price) / entry_price
                    if abs(gap_pct) > premarket_gap_limit:
                        logger.warning(
                            "[동시호가] %s 예상체결가 %s원이 목표가 %s원 대비 %+.1f%% (허용 ±%.0f%%) → 주문 건너뜀",
                            stock_name, f"{exp_price:,}", f"{entry_price:,}",
                            gap_pct * 100, premarket_gap_limit * 100,
                        )
                        executions.append({
                            "stock_code": stock_code, "stock_name": stock_name,
                            "action": action, "price": entry_price, "quantity": qty,
                            "total_amount": entry_price * qty, "status": "SKIPPED",
                            "phase": "동시호가(1차)",
                            "message": f"예상체결가 갭 초과 ({gap_pct:+.1%})",
                            "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        })
                        continue
                    order_price = exp_price
                    # 수량 재계산: 예상체결가 기준으로 투자금 초과 방지
                    if order_price > entry_price:
                        planned_amount = entry_price * qty
                        qty = planned_amount // order_price
                        if qty <= 0:
                            continue
                    logger.info(
                        "[동시호가] %s 예상체결가 %s원 반영 (목표가 %s원 → %+.1f%%, %d주)",
                        stock_name, f"{exp_price:,}", f"{entry_price:,}", gap_pct * 100, qty,
                    )

            logger.info(
                "[동시호가] %s %s %s주 @ %s원 (지정가)",
                action, stock_name, qty, f"{order_price:,}",
            )

            # 매수/매도 모두 pre_order_qty 기록 — 체결 판정에 매수전/매도전 보유량 차감 필요.
            # SELL 도 잔고 폴백 모드(_check_premarket_fills_via_balance) 의 부분/전량
            # 정확 판정에 pre_sell_qty 가 필요하다. 미기록 시 보수적으로 미체결로 떨어진다
            # (5/13 SELL 동시호가 부분 체결 오판 버그 수정).
            pre_order_qty = pre_holdings_map.get(stock_code, 0)
            try:
                self._db.set_pre_order_qty(today, stock_code, pre_order_qty)
            except Exception as e:
                logger.warning(
                    "[동시호가] %s pre_order_qty(%d) 기록 실패: %s",
                    stock_name, pre_order_qty, e,
                )

            if self._kis is None:
                order_result = {"success": False, "error": "KIS API 미초기화"}
            elif action == "BUY":
                order_result = self._kis.buy_limit_order(stock_code, qty, order_price)
            elif action == "SELL":
                order_result = self._kis.sell_limit_order(stock_code, qty, order_price)
            else:
                order_result = {"success": False, "error": f"알 수 없는 action: {action}"}

            order_no = order_result.get("order_no", "")
            status = "SUBMITTED" if order_result.get("success") else "FAILED"

            error_msg = order_result.get("message") or order_result.get("error", "")
            execution = {
                "stock_code": stock_code,
                "stock_name": stock_name,
                "action": action,
                "price": order_price,
                "quantity": qty,
                "total_amount": order_price * qty,
                "status": status,
                "phase": "동시호가(1차)",
                "order_no": order_no,
                "message": error_msg,
                "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            executions.append(execution)
            self._db.save_trade_execution(execution)

            if status == "FAILED":
                logger.error("[동시호가] 주문 접수 실패: %s - %s", stock_name, error_msg)
            else:
                logger.info("[동시호가] 주문 접수 완료: %s (주문번호: %s) - 체결 대기", stock_name, order_no)
                pending_orders.append({
                    "stock_code": stock_code,
                    "stock_name": stock_name,
                    "action": action,
                    "order_no": order_no,
                    "quantity": qty,
                    "entry_price": entry_price,
                    "order_price": order_price,
                    "pre_order_qty": pre_order_qty,  # BUY 체결 판정용 (이미 보유량 차감)
                })

        # 주문번호를 DB에 저장 → check_premarket_fills()에서 사용
        if pending_orders:
            self._db.set_state(
                "premarket_pending_orders",
                json.dumps(pending_orders, ensure_ascii=False),
            )

        if executions:
            submitted = sum(1 for e in executions if e["status"] == "SUBMITTED")
            premarket_summary = f"동시호가 주문 접수: {submitted}건 (체결 대기 중)"
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="PremarketOrder",
                content=premarket_summary,
                summary=premarket_summary,
            )

        return executions

    def check_premarket_fills(self) -> list[dict]:
        """동시호가 주문 체결 확인 → 체결 반영 / 미체결 취소

        1분 주기 모니터링에서 09:03 이후 첫 사이클에 처리.
        체결된 주문: 포트폴리오 반영 + FILLED
        미체결 주문: 취소 + PENDING 유지 (장중 진입으로 전환)
        """
        # 09:03 이전이면 KIS가 동시호가 체결 결과를 아직 반영 못 했을 수 있음
        # → 미체결로 오판해 취소 + 장중 재진입 시 중복 매수 위험 → 대기
        now = datetime.now()
        if now.hour == 9 and now.minute < 3:
            return []

        raw = self._db.get_state("premarket_pending_orders")
        if not raw:
            return []

        try:
            pending_orders = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            self._db.set_state("premarket_pending_orders", "")
            return []

        if not pending_orders:
            return []

        today = datetime.now().strftime("%Y-%m-%d")
        results = []

        # 한투 API에서 미체결 주문 조회
        # 모의투자는 미체결 조회 API 미지원 → RuntimeError 발생 → 잔고 조회로 대체
        unfilled_orders = {}
        use_balance_fallback = False

        if self._kis:
            try:
                for order in self._kis.get_unfilled_orders():
                    unfilled_orders[order["order_no"]] = order
            except Exception as e:
                logger.warning(
                    "[동시호가] 미체결 조회 실패: %s — 잔고 조회로 체결 확인 전환", e
                )
                use_balance_fallback = True

        # 잔고 조회 기반 체결 확인 (미체결 API 실패 시)
        if use_balance_fallback:
            return self._check_premarket_fills_via_balance(pending_orders, today)

        for pending in pending_orders:
            order_no = pending["order_no"]
            stock_code = pending["stock_code"]
            stock_name = pending["stock_name"]
            action = pending["action"]
            qty = pending["quantity"]
            entry_price = pending["entry_price"]
            order_price = pending.get("order_price", entry_price)

            unfilled = unfilled_orders.get(order_no)

            if unfilled and unfilled["remain_qty"] > 0:
                # 미체결 → 주문 취소
                filled_qty = unfilled.get("filled_qty", 0)

                if self._kis:
                    self._kis.cancel_order(order_no, stock_code, unfilled["remain_qty"])

                if filled_qty > 0:
                    # 부분 체결: 체결분 반영 + 잔여 수량은 PENDING 유지 → 장중 재진입
                    logger.info(
                        "[동시호가 체결확인] %s 부분체결: %d/%d주 @ %s원 → 체결분 반영, 나머지 장중 전환",
                        stock_name, filled_qty, qty, f"{order_price:,}",
                    )
                    with self._db.transaction():
                        if action == "BUY":
                            self._update_portfolio_after_buy(
                                {"stock_code": stock_code, "stock_name": stock_name,
                                 "target_price": order_price, "quantity": filled_qty},
                                filled_price=order_price,
                            )
                        elif action == "SELL":
                            self._update_portfolio_after_sell({"stock_code": stock_code, "quantity": filled_qty})
                        # 체결 수량 기록 → 장중 재시도 시 차감용
                        self._db.update_watchlist_status(
                            today, stock_code, "PENDING",
                            first_fill_qty=filled_qty, first_fill_price=order_price,
                            first_fill_at=datetime.now().strftime("%H:%M:%S"),
                        )
                    results.append({"stock_code": stock_code, "status": "PARTIAL_FILLED", "filled_qty": filled_qty})
                else:
                    # 완전 미체결 → PENDING 유지 → 장중 재진입
                    logger.info(
                        "[동시호가 체결확인] %s 미체결 → 주문 취소, 장중 진입 대기로 전환",
                        stock_name,
                    )
                    self._db.update_trade_execution_status(stock_code, today, "CANCELLED")
                    results.append({"stock_code": stock_code, "status": "UNFILLED_CANCELLED"})

                # 부분 체결·완전 미체결 공통: 현재가 기준으로 진입 밴드 재산정
                self._recalculate_entry_band(today, stock_code, stock_name)
            else:
                # 체결 완료 (미체결 목록에 없음 = 전량 체결)
                logger.info("[동시호가 체결확인] %s 전량 체결: %d주 @ %s원", stock_name, qty, f"{order_price:,}")
                with self._db.transaction():
                    if action == "BUY":
                        self._update_portfolio_after_buy(
                            {"stock_code": stock_code, "stock_name": stock_name,
                             "target_price": order_price, "quantity": qty},
                            filled_price=order_price,
                        )
                    elif action == "SELL":
                        self._update_portfolio_after_sell({"stock_code": stock_code, "quantity": qty})
                    self._db.update_watchlist_status(today, stock_code, "FILLED")
                    self._db.update_trade_execution_status(stock_code, today, "EXECUTED")
                results.append({"stock_code": stock_code, "status": "FILLED", "filled_qty": qty})

        # 처리 완료 후 DB에서 제거
        self._db.set_state("premarket_pending_orders", "")

        filled_count = sum(1 for r in results if r["status"] in ("FILLED", "PARTIAL_FILLED"))
        if results:
            fill_summary = f"동시호가 체결확인: 체결 {filled_count}건, 미체결 취소 {len(results) - filled_count}건"
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="PremarketFillCheck",
                content=fill_summary,
                summary=fill_summary,
            )

        return results

    def _check_premarket_fills_via_balance(
        self, pending_orders: list[dict], today: str
    ) -> list[dict]:
        """잔고 조회로 동시호가 체결 여부 확인 (미체결 API 미지원 시 대체).

        잔고에 해당 종목이 주문 수량 이상 있으면 체결로 판단.
        없으면 미체결로 판단하여 장중 재진입 대기로 전환.
        """
        if self._kis is None:
            logger.error("[동시호가] KIS API 미초기화 — 잔고 조회 불가")
            return []

        balance = self._kis.get_balance()
        if "error" in balance:
            logger.error("[동시호가] 잔고 조회 실패: %s — 체결 확인 불가", balance["error"])
            return []

        holdings_map = {h["stock_code"]: h for h in balance.get("holdings", [])}
        results = []

        for pending in pending_orders:
            stock_code = pending["stock_code"]
            stock_name = pending["stock_name"]
            action = pending["action"]
            qty = pending["quantity"]
            entry_price = pending["entry_price"]
            order_price = pending.get("order_price", entry_price)

            if action == "BUY":
                holding = holdings_map.get(stock_code)
                holding_qty = int(holding.get("quantity", 0) or 0) if holding else 0
                # 매수 전 보유량 (execute_premarket_orders 가 주문 직전 기록).
                # 누락(레거시 주문/조회 실패) 시 0 으로 fallback 하면 기존(잘못된) 판정과
                # 동일해지므로, 보수적으로 "잔고 >= 주문량" 만 으로는 체결 단정 금지.
                pre_order_qty = int(pending.get("pre_order_qty", 0) or 0)
                gained = holding_qty - pre_order_qty
                # 매수 전 보유량 + 주문량 ≤ 현재 잔고 인 경우만 체결 판정.
                # 부분 체결(gained < qty)은 미체결로 보수 판정 → 다음 사이클 재시도.
                if gained >= qty:
                    filled_price = holding.get("avg_price") or order_price
                    logger.info(
                        "[동시호가 체결확인] %s 전량 체결(잔고 증가 %d → 주문 %d): @ %s원",
                        stock_name, gained, qty, f"{int(filled_price):,}",
                    )
                    with self._db.transaction():
                        self._update_portfolio_after_buy(
                            {"stock_code": stock_code, "stock_name": stock_name,
                             "target_price": order_price, "quantity": qty},
                            filled_price=int(filled_price),
                        )
                        self._db.update_watchlist_status(today, stock_code, "FILLED")
                        self._db.update_trade_execution_status(stock_code, today, "EXECUTED")
                    results.append({"stock_code": stock_code, "status": "FILLED", "filled_qty": qty})
                else:
                    # 잔고 증가가 주문량 미만 → 미체결 또는 부분 체결 (보수적으로 미체결)
                    logger.info(
                        "[동시호가 체결확인] %s 미체결(잔고 증가 %d < 주문 %d, "
                        "보유 %d - 주문전 %d) → 장중 진입 대기",
                        stock_name, gained, qty, holding_qty, pre_order_qty,
                    )
                    self._db.update_trade_execution_status(stock_code, today, "CANCELLED")
                    self._recalculate_entry_band(today, stock_code, stock_name)
                    results.append({"stock_code": stock_code, "status": "UNFILLED_CANCELLED"})

            elif action == "SELL":
                holding = holdings_map.get(stock_code)
                remaining_qty = int(holding.get("quantity", 0) or 0) if holding else 0
                # 매도 전 보유량 (execute_premarket_orders 가 주문 직전 기록).
                # 누락 시 보수적으로 미체결 판정 — 잔고만으로 부분/전량 구분이 불가능하기 때문.
                # (이전: remaining_qty < qty 만으로 판정 → pre_sell_qty=qty 시나리오에서
                #  부분 체결이 전량 체결로 오판되어 portfolio 잔고가 실종되던 CRITICAL 버그)
                pre_sell_qty = int(pending.get("pre_order_qty", 0) or 0)
                sold = pre_sell_qty - remaining_qty if pre_sell_qty else 0
                # 매도전 - 현재 ≥ 주문량 인 경우만 전량 체결 판정 (monitor._reconcile_via_balance 와 동형).
                # 부분 체결(0 < sold < qty)은 미체결로 보수 판정 → 다음 사이클 재시도.
                if pre_sell_qty and sold >= qty:
                    logger.info(
                        "[동시호가 체결확인] %s 매도 전량 체결(잔고 감소 %d ≥ 주문 %d): %d주",
                        stock_name, sold, qty, qty,
                    )
                    with self._db.transaction():
                        self._update_portfolio_after_sell({"stock_code": stock_code, "quantity": qty})
                        self._db.update_watchlist_status(today, stock_code, "FILLED")
                        self._db.update_trade_execution_status(stock_code, today, "EXECUTED")
                    results.append({"stock_code": stock_code, "status": "FILLED", "filled_qty": qty})
                else:
                    logger.info(
                        "[동시호가 체결확인] %s 매도 미체결(잔고 감소 %d < 주문 %d, "
                        "보유 %d - 주문전 %d) → 장중 진입 대기",
                        stock_name, sold, qty, remaining_qty, pre_sell_qty,
                    )
                    self._db.update_trade_execution_status(stock_code, today, "CANCELLED")
                    self._recalculate_entry_band(today, stock_code, stock_name)
                    results.append({"stock_code": stock_code, "status": "UNFILLED_CANCELLED"})

        self._db.set_state("premarket_pending_orders", "")

        filled_count = sum(1 for r in results if r["status"] == "FILLED")
        if results:
            fill_summary = f"동시호가 체결확인(잔고): 체결 {filled_count}건, 미체결 {len(results) - filled_count}건"
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="PremarketFillCheck",
                content=fill_summary,
                summary=fill_summary,
            )

        return results

    # ================================================================
    # 장중 워치리스트 진입 체크 (1분마다 모니터링에서 호출)
    # ================================================================

    def check_watchlist_entry(self) -> list[dict]:
        """활성 워치리스트의 진입 조건 체크 (전량 일괄 매수)"""
        # 동시호가 미체결 확인 (첫 사이클에서 처리, 이후 no-op)
        premarket_results = self.check_premarket_fills()

        today = datetime.now().strftime("%Y-%m-%d")
        active_items = self._db.get_active_watchlist(today)

        # 09:03 이전엔 동시호가(pre_market=1) 항목 제외 — check_premarket_fills 가
        # 같은 가드로 status 미갱신이라, 함께 막지 않으면 [장중진입] 경로 중복 매수
        now = datetime.now()
        if now.hour == 9 and now.minute < 3:
            active_items = [it for it in active_items if not it.get("pre_market")]

        if not active_items:
            return premarket_results if premarket_results else []

        executions = list(premarket_results)

        # 사이클당 portfolio 1회 fetch (BUY 종목마다 반복 호출 방지 + 동일 사이클 내 일관성 보장)
        try:
            portfolio_cache = self._db.get_portfolio()
        except Exception as e:
            logger.warning("[워치리스트] portfolio 사전 조회 실패 — 빈 리스트 fallback: %s", e)
            portfolio_cache = []

        # 사이클당 daily_summary 1회 fetch (종목마다 반복 호출 방지).
        # 실패 시 빈 dict 로 fallback — None 으로 두면 _calc_quantity 가 DB 를 다시
        # 조회하므로 같은 사이클에서 같은 오류를 반복하게 됨. 빈 dict 면 .get("total_asset", 0)
        # 가 0 을 반환해 B6 차단 분기로 자연스럽게 들어감.
        try:
            summary_cache = self._db.get_daily_summary() or {}
        except Exception as e:
            logger.warning("[워치리스트] daily_summary 사전 조회 실패 — 빈 dict fallback: %s", e)
            summary_cache = {}

        for item in active_items:
            stock_code = item["stock_code"]
            stock_name = item["stock_name"]
            status = item["status"]

            if status != "PENDING":
                continue

            # 현재가 조회
            current_price = self.get_current_price(stock_code)
            if current_price <= 0:
                continue

            signal = self._check_entry_condition(item, current_price)
            if signal == "ENTER":
                # 재시도 제한: 일반 실패는 15회 / INSUFFICIENT_FUND 는 30회 (타이밍 문제)
                order_fail = self._order_fail_count.get(stock_code, 0)
                insf_fail = self._insufficient_fund_count.get(stock_code, 0)
                if order_fail >= self._MAX_ORDER_RETRIES:
                    logger.warning(
                        "[워치리스트] %s 주문 %d회 연속 실패 → 오늘 재시도 중단",
                        stock_name, order_fail,
                    )
                    self._db.update_watchlist_status(today, stock_code, "FAILED")
                    continue
                if insf_fail >= self._MAX_INSUFFICIENT_FUND_RETRIES:
                    logger.warning(
                        "[워치리스트] %s INSUFFICIENT_FUND %d회 누적 (>%d분) → 오늘 재시도 중단",
                        stock_name, insf_fail, self._MAX_INSUFFICIENT_FUND_RETRIES,
                    )
                    self._db.update_watchlist_status(today, stock_code, "FAILED")
                    continue

                qty = self._calc_quantity(
                    item, portfolio=portfolio_cache, daily_summary=summary_cache,
                )
                if qty <= 0:
                    # BUY qty=0: 이미 목표 비중 도달 또는 데이터 오류 → EXPIRED 마킹
                    # (SELL 의 qty=0 은 _calc_sell_quantity 내부에서 이미 EXPIRED 처리)
                    if item.get("action") == "BUY":
                        self._db.update_watchlist_status(today, stock_code, "EXPIRED")
                        logger.info(
                            "[워치리스트] %s BUY 수량 0 (목표 도달 또는 무효 데이터) — EXPIRED",
                            stock_name,
                        )
                    continue

                trade = {
                    "stock_code": stock_code,
                    "stock_name": stock_name,
                    "action": item["action"],
                    "target_price": item["entry_price"],
                    "quantity": qty,
                }

                execution = self._execute_single_trade(trade, phase="장중진입")
                executions.append(execution)

                # 상태별 분기:
                # - 성공: 포트폴리오 갱신 + FILLED + 카운터 리셋
                # - INSUFFICIENT_FUND: 타이밍 문제 → _insufficient_fund_count 증가 (30회 한도)
                # - FAILED / GAP_REJECTED: 일반 실패 → _order_fail_count 증가 (15회 한도)
                status_v = execution.get("status")
                if status_v not in ("FAILED", "GAP_REJECTED", "INSUFFICIENT_FUND"):
                    self._order_fail_count.pop(stock_code, None)
                    self._insufficient_fund_count.pop(stock_code, None)
                    with self._db.transaction():
                        if item["action"] == "BUY":
                            self._update_portfolio_after_buy(trade, filled_price=execution.get("price", 0))
                        elif item["action"] == "SELL":
                            self._update_portfolio_after_sell({"stock_code": stock_code, "quantity": qty})
                        self._db.update_watchlist_status(today, stock_code, "FILLED")
                elif status_v == "INSUFFICIENT_FUND":
                    new_insf = insf_fail + 1
                    self._insufficient_fund_count[stock_code] = new_insf
                    logger.warning(
                        "[워치리스트] %s 자금 부족 (%d/%d) — PENDING 유지, SELL 체결 대기",
                        stock_name, new_insf, self._MAX_INSUFFICIENT_FUND_RETRIES,
                    )
                else:
                    self._order_fail_count[stock_code] = order_fail + 1
                    logger.warning(
                        "[워치리스트] %s 주문 실패 (%d/%d) status=%s",
                        stock_name, order_fail + 1, self._MAX_ORDER_RETRIES, status_v,
                    )

            elif signal == "CANCEL":
                logger.info("[워치리스트] %s 진입 취소 (cancel_below 이탈)", stock_name)
                self._db.update_watchlist_status(today, stock_code, "CANCELLED")

        if executions:
            entry_summary = f"장중 진입: {len(executions)}건"
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="WatchlistEntry",
                content=entry_summary,
                summary=entry_summary,
            )

        return executions

    # ================================================================
    # 장중 재진입 밴드 재산정
    # ================================================================

    def _recalculate_entry_band(self, today: str, stock_code: str, stock_name: str):
        """동시호가 미체결/부분체결 시 현재가 기준으로 entry_price, chase_limit, cancel_below 갱신"""
        try:
            current_price = self.get_current_price(stock_code)
            if current_price <= 0:
                logger.warning("[밴드 재산정] %s 현재가 조회 실패 — 기존 가격 유지", stock_name)
                return

            band = self._risk_guard._config.intraday_entry_band_pct
            new_entry = current_price
            new_chase = int(current_price * (1 + band))
            new_cancel = int(current_price * (1 - band))

            self._db.update_watchlist_status(
                today, stock_code, "PENDING",
                entry_price=new_entry,
                chase_limit=new_chase,
                cancel_below=new_cancel,
            )
            logger.info(
                "[밴드 재산정] %s 장중 전환: entry %s원, chase %s원, cancel %s원 (±%.0f%%)",
                stock_name, f"{new_entry:,}", f"{new_chase:,}", f"{new_cancel:,}", band * 100,
            )
        except Exception as e:
            logger.error("[밴드 재산정] %s 실패 — 기존 가격 유지: %s", stock_name, e)

    # ================================================================
    # 진입 조건 판단
    # ================================================================

    def _check_entry_condition(self, item: dict, current_price: float) -> str:
        """진입 조건 체크 → ENTER / SKIP / CANCEL

        BUY 조건:
        - cancel_below 이하 → CANCEL
        - cancel_below 초과 & chase_limit 이하 → ENTER
        - chase_limit 초과 → SKIP (너무 올랐음)

        주의: entry_price 는 _recalculate_entry_band 에서 current_price 로
        재설정되는 "밴드 중심 앵커" 이므로 진입 조건 비교에는 사용하지 않는다.
        실제 허용 밴드는 cancel_below ~ chase_limit.
        """
        action = item.get("action", "")
        entry_price = item.get("entry_price", 0)
        chase_limit = item.get("chase_limit", entry_price)
        cancel_below = item.get("cancel_below", 0)

        if action == "BUY":
            if current_price <= cancel_below:
                return "CANCEL"
            if current_price <= chase_limit:
                return "ENTER"
            return "SKIP"

        if action == "SELL":
            return "ENTER"

        return "SKIP"

    # ================================================================
    # 수량 계산
    # ================================================================

    _DEFAULT_POSITION_PCT = 0.10

    def _calc_quantity(
        self,
        item: dict,
        portfolio: list[dict] | None = None,
        daily_summary: dict | None = None,
    ) -> int:
        """BUY: position_pct 기반 수량 계산 / SELL: type 별 분기.

        position_pct 의미: "총 목표 비중" (REDUCE 의 sell_target_pct 와 동일한 "최종 상태").
        - 신규 ADD (보유 0): target_pct 만큼 매수
        - 피라미딩 ADD (보유 있음): (target_pct - current_pct) 만큼만 추가 매수
        - 이미 목표 이상 보유: 0 반환

        current_pct 계산은 current_price 우선, 없으면 avg_price (sell_calculator 와 동형).

        Args:
            portfolio: 호출 측에서 사전 조회한 포트폴리오 리스트. None 이면 DB 조회.
                루프 내 반복 호출 시 사이클당 1회만 조회하도록 캐싱 지원.
            daily_summary: 호출 측에서 사전 조회한 일일 요약 dict. None 이면 DB 조회.
                루프 내 반복 호출 시 사이클당 1회만 조회하도록 캐싱 지원.
        """
        action = item.get("action", "")
        if action == "SELL":
            return self._calc_sell_quantity(
                item, portfolio=portfolio, daily_summary=daily_summary,
            )

        stock_code = item.get("stock_code", "")
        target_pct = item.get("position_pct", self._DEFAULT_POSITION_PCT)
        entry_price = item.get("entry_price", 0)
        stock_name = item.get("stock_name", stock_code)

        if entry_price <= 0:
            return 0

        summary = daily_summary if daily_summary is not None else self._db.get_daily_summary()
        # total_asset <= 0 → BUY 차단: 자산 정보 없이 비중 계산은 부정확하므로 안전하게 skip.
        # 다음 사이클(1분 후)에 daily_summary 가 들어와 있으면 자연 재시도됨.
        raw_total = summary.get("total_asset", 0) if summary else 0
        if raw_total <= 0:
            logger.warning(
                "[수량계산] %s total_asset 무효(%s) — BUY 차단, 다음 사이클 재시도",
                stock_name, raw_total,
            )
            return 0
        total_asset = raw_total

        # 현재 보유 금액 계산 (피라미딩 차감용). 신규 진입은 0.
        # 부동소수점 누적 오차 회피: target_amount - current_value 로 직접 계산
        # (target_pct - current_pct 후 곱셈하면 0.05 가 0.0499999... 로 굳어짐)
        if portfolio is None:
            try:
                portfolio = self._db.get_portfolio()
            except Exception as e:
                logger.warning(
                    "[수량계산] %s 보유 조회 실패 (%s) — 신규 진입으로 간주", stock_name, e,
                )
                portfolio = []
        existing = next(
            (h for h in portfolio if h.get("stock_code") == stock_code), None,
        )
        current_value = 0
        if existing:
            price = existing.get("current_price") or existing.get("avg_price") or 0
            quantity = existing.get("quantity", 0) or 0
            if price > 0:
                current_value = price * quantity

        target_amount = total_asset * target_pct
        additional_amount = target_amount - current_value
        if additional_amount <= 0:
            current_pct_log = (
                current_value / total_asset if total_asset > 0 else 0
            )
            logger.info(
                "[수량계산] %s 이미 목표 비중 도달 (현재 %.2f%% ≥ 목표 %.2f%%) — 매수 0",
                stock_name, current_pct_log * 100, target_pct * 100,
            )
            return 0

        # half-up 반올림 (SELL REDUCE 와 통일된 정책, 2026-05-22):
        # `int(x + 0.5)` 는 양수 x 에 대해 half-up 동등 (1.5→2, 2.5→3).
        # additional_amount > 0 이지만 raw_qty < 0.5 인 케이스는 max(1, 0)=1 가드로
        # 최소 1주 강제 진입 (SELL 의 0.5 미만 → EXIT 승격 과 대칭되는 진입 의사 보존).
        target_qty = max(1, int(additional_amount / entry_price + 0.5))

        if current_value > 0:
            current_pct_log = (
                current_value / total_asset if total_asset > 0 else 0
            )
            additional_pct_log = target_pct - current_pct_log
            logger.info(
                "[수량계산] %s 피라미딩: 현재 %.2f%% → 목표 %.2f%% "
                "(추가 %.2f%%, %d주)",
                stock_name, current_pct_log * 100, target_pct * 100,
                additional_pct_log * 100, target_qty,
            )

        # 부분체결 수량 차감 (동시호가에서 이미 체결된 분)
        # 피라미딩 (current_value > 0) 시에는 portfolio 가 이미 부분 체결분을 반영하므로
        # first_fill_qty 추가 차감 X — 이중 차감 방지.
        already_filled = item.get("first_fill_qty") or 0
        if already_filled > 0 and current_value == 0:
            remaining = target_qty - already_filled
            if remaining <= 0:
                logger.info("[수량계산] %s 이미 %d주 체결 — 추가 매수 불필요", stock_name, already_filled)
                return 0
            return remaining

        return target_qty

    def _calc_sell_quantity(
        self,
        item: dict,
        portfolio: list[dict] | None = None,
        daily_summary: dict | None = None,
    ) -> int:
        """SELL 분기 — type 별 부분/전량 매도 수량 결정.

        - type=EXIT: 보유 전량
        - type=REDUCE: (current_pct - sell_target_pct) × total_asset / current_price
          * 잔존 목표 ≥ 현재 비중 → EXPIRED + WARNING + 0
          * 0.5주 미만 → EXIT 승격 (holding_qty 전량 반환, 매니저 의사 보존)
          * 그 외 → half-up 반올림 (0.5→1, 1.5→2, 2.5→3)
          * 부동소수점 cap 으로 보유 수량 초과 방지
        - type=NULL/기타: 매도 차단 + WARNING (legacy 잔류 보호)

        Args:
            portfolio: 호출 측에서 사전 조회한 포트폴리오 리스트. None 이면 DB 조회.
                루프 내 SELL 종목별 반복 호출 시 사이클당 1회만 조회하도록 캐싱 지원.
            daily_summary: 호출 측에서 사전 조회한 일일 요약 dict. None 이면 DB 조회.
        """
        from core.sell_calculator import compute_sell_amount

        stock_code = item.get("stock_code", "")
        stock_name = item.get("stock_name", stock_code)

        if portfolio is None:
            try:
                portfolio = self._db.get_portfolio()
            except Exception as e:
                logger.error("[수량계산] %s 보유 조회 실패: %s", stock_name, e)
                return 0

        holding = next(
            (h for h in portfolio if h["stock_code"] == stock_code), None,
        )
        if not holding:
            logger.warning(
                "[수량계산] %s 보유 내역 없음 — 매도 불가 + EXPIRED", stock_name,
            )
            self._expire_sell_pending(stock_code, stock_name, "보유 없음")
            return 0

        holding_qty = holding["quantity"]
        sell_type = item.get("type")

        if sell_type is None:
            logger.warning(
                "[수량계산] %s SELL 인데 type 누락 (legacy 의심) — 매도 차단 + EXPIRED",
                stock_name,
            )
            self._expire_sell_pending(stock_code, stock_name, "type 누락")
            return 0

        if sell_type == "EXIT":
            return holding_qty

        if sell_type == "REDUCE":
            sell_target_pct = item.get("sell_target_pct")
            current_price = (
                holding.get("current_price") or holding.get("avg_price", 0)
            )
            if current_price <= 0:
                logger.warning(
                    "[수량계산] %s current_price 무효 (%s) — 매도 차단",
                    stock_name, current_price,
                )
                return 0

            summary = daily_summary if daily_summary is not None else self._db.get_daily_summary()
            # total_asset <= 0 → REDUCE 차단: 자산 정보 없이 매도 수량 계산은 부정확하므로
            # 안전하게 skip. 다음 사이클(1분 후)에 daily_summary 가 들어오면 자연 재시도됨.
            # (BUY 분기와 동일한 패턴 — fallback 30M 은 의도된 차단을 우회시키므로 제거)
            raw_total = summary.get("total_asset", 0) if summary else 0
            if raw_total <= 0:
                logger.warning(
                    "[수량계산] %s total_asset 무효(%s) — REDUCE 차단, 다음 사이클 재시도",
                    stock_name, raw_total,
                )
                return 0
            total_asset = raw_total
            current_pct = (current_price * holding_qty) / total_asset

            amount = compute_sell_amount(
                decision_type="REDUCE",
                sell_target_pct=sell_target_pct,
                position_pct=None,
                current_pct=current_pct,
                total_asset=total_asset,
            )

            today = datetime.now().strftime("%Y-%m-%d")
            if amount <= 0:
                # 두 가지 케이스 모두 EXPIRED 처리:
                #   (a) target ≥ current → 매도 무의미
                #   (b) target 무효 (None/bool/음수) → 다음 사이클에서도 같은 결과,
                #       PENDING 잔류 시 모니터링 사이클마다 무한 재시도되어 자원 낭비
                target_valid = (
                    isinstance(sell_target_pct, (int, float))
                    and not isinstance(sell_target_pct, bool)
                    and sell_target_pct >= 0
                )
                if target_valid and sell_target_pct >= current_pct:
                    logger.warning(
                        "[수량계산] %s 목표비중 %.2f%% ≥ 현재 %.2f%% — "
                        "매도 무의미, EXPIRED",
                        stock_name, sell_target_pct * 100, current_pct * 100,
                    )
                else:
                    logger.warning(
                        "[수량계산] %s REDUCE sell_target_pct 무효(%r) — "
                        "무한 재시도 방지를 위해 EXPIRED",
                        stock_name, sell_target_pct,
                    )
                try:
                    self._db.update_watchlist_status(
                        today, stock_code, "EXPIRED",
                    )
                except Exception as e:
                    logger.warning(
                        "[수량계산] %s EXPIRED 처리 실패: %s", stock_name, e,
                    )
                return 0

            raw_qty = amount / current_price
            # half-up 반올림: 0.5 이상은 무조건 올림 (1.5→2, 2.5→3, 0.8→1, 0.5→1).
            # Python `round()` 는 banker's rounding (round half to even) 이라
            # `round(0.5)=0`, `round(2.5)=2` 가 되어 사용자 정책과 어긋남.
            # `int(x + 0.5)` 는 양수 x 에 대해 half-up 동등 (음수는 결과 다르지만
            # raw_qty 는 항상 ≥ 0 이므로 안전).
            sell_qty = int(raw_qty + 0.5)
            sell_qty = min(sell_qty, holding_qty)  # 부동소수점 cap

            if sell_qty < 1:
                # 0.5 미만 (예: 0.16, 0.36) — REDUCE 비율이 너무 작아 의미 있는 부분 감축 불가.
                # 매니저의 매도 의사를 살려 EXIT 으로 승격 (전량 매도).
                # 운영 로그에 grep-able 이벤트 토큰을 남겨 audit 추적성 확보
                # (watchlist row 의 type 은 매니저 결정 보존을 위해 REDUCE 그대로 유지).
                logger.warning(
                    "[수량계산] %s [event=REDUCE_PROMOTED_TO_EXIT] "
                    "raw_qty=%.4f holding_qty=%d current_price=%.2f "
                    "sell_target_pct=%.4f → 전량 매도 승격",
                    stock_name, raw_qty, holding_qty, current_price, sell_target_pct,
                )
                return holding_qty

            return sell_qty

        # 알 수 없는 type — EXPIRED 마킹으로 매 사이클 PENDING 무한 재시도 방지
        logger.warning(
            "[수량계산] %s SELL 의 알 수 없는 type=%r — 매도 차단 + EXPIRED",
            stock_name, sell_type,
        )
        self._expire_sell_pending(stock_code, stock_name, f"unknown type={sell_type!r}")
        return 0

    def _expire_sell_pending(self, stock_code: str, stock_name: str, reason: str) -> None:
        """SELL 항목 EXPIRED 마킹 (PENDING 무한 재시도 차단).

        _calc_sell_quantity 가 0 을 반환하는 영구 상태(보유 없음, type 누락,
        unknown type 등) 시 호출. REDUCE amount≤0 분기와 동형 패턴.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        try:
            self._db.update_watchlist_status(today, stock_code, "EXPIRED")
        except Exception as e:
            logger.warning(
                "[수량계산] %s EXPIRED 처리 실패 (%s): %s",
                stock_name, reason, e,
            )

    def execute_sell(self, trade: dict, phase: str = "") -> dict:
        """매도 주문 실행 + 포트폴리오 갱신 (외부 호출용)

        _execute_single_trade()는 주문만 실행하고 포트폴리오를 갱신하지 않으므로,
        재분석 등 외부에서 직접 매도할 때는 이 메서드를 사용한다.
        """
        result = self._execute_single_trade(trade, phase=phase)
        if result.get("status") not in ("FAILED", "GAP_REJECTED", "SKIPPED"):
            with self._db.transaction():
                self._update_portfolio_after_sell({
                    "stock_code": trade["stock_code"],
                    "quantity": trade.get("quantity", 0),
                })
        return result

    def get_current_price(self, stock_code: str) -> float:
        """현재가 조회 (KIS 실패 시 0 반환, 다음 사이클에서 재시도)"""
        if not self._kis:
            return 0
        try:
            quote = self._kis.get_current_price(stock_code)
            if "error" in quote:
                return 0
            return quote.get("price", 0)
        except Exception as e:
            logger.warning("[매매] 현재가 조회 실패 (%s): %s", stock_code, e)
            return 0

    # ================================================================
    # 주문 실행 (기존 유지)
    # ================================================================

    def _check_price_gap(
        self, stock_code: str, stock_name: str, action: str, target_price: float,
    ) -> dict:
        """주문 전 현재가를 확인하고 목표가 대비 갭이 허용 범위 내인지 검증

        BUY: 현재가가 목표가 대비 max_price_gap_pct(KIS_MODE 별: demo 5% / live 3%)
             이상 괴리 시 거부
        SELL: 갭 검증 면제 (손절/익절은 즉시 실행되어야 함)
        """
        if not self._kis or target_price <= 0:
            return {"passed": True, "reason": "검증 불가 (API 없음 또는 목표가 0)"}

        try:
            quote = self._kis.get_current_price(stock_code)
            if "error" in quote:
                logger.warning("[매매] 현재가 조회 실패 (%s): %s - 진입 SKIP (다음 사이클 재시도)", stock_name, quote.get("error"))
                return {"passed": False, "reason": f"현재가 조회 실패: {quote.get('error', '')}"}
            current_price = quote.get("price", 0)
            if current_price <= 0:
                logger.warning("[매매] 현재가 0 (%s) - 진입 SKIP (다음 사이클 재시도)", stock_name)
                return {"passed": False, "reason": "현재가 0 반환"}
        except Exception as e:
            logger.warning("[매매] 현재가 조회 오류 (%s): %s - 진입 SKIP (다음 사이클 재시도)", stock_name, e)
            return {"passed": False, "reason": f"조회 오류: {e}"}

        gap_pct = (current_price - target_price) / target_price
        max_gap = get_param("max_price_gap_pct")

        logger.info(
            "[매매] 가격 검증 %s: 목표 %s원 → 현재 %s원 (갭 %+.1f%%, 허용 ±%.0f%%)",
            stock_name, f"{target_price:,.0f}", f"{current_price:,.0f}",
            gap_pct * 100, max_gap * 100,
        )

        # SELL은 갭 검증 면제 — 손절/익절은 현재가와 무관하게 즉시 실행
        if action == "SELL":
            return {"passed": True, "current_price": current_price}

        if action == "BUY" and abs(gap_pct) > max_gap:
            return {
                "passed": False,
                "current_price": current_price,
                "reason": (
                    f"매수 거부: 현재가 {current_price:,.0f}원이 목표가 {target_price:,.0f}원 대비 "
                    f"{gap_pct:+.1%} 상승 (허용: +{max_gap:.0%})"
                ),
            }

        return {"passed": True, "current_price": current_price}

    def _execute_single_trade(self, trade: dict, phase: str = "") -> dict:
        """단일 종목 주문 실행 (한투 API) — 주문 전 현재가 검증 포함"""
        stock_code = trade.get("stock_code", "")
        stock_name = trade.get("stock_name", "")
        action = trade.get("action", "")
        target_price = trade.get("target_price", 0)
        quantity = trade.get("quantity", 0)

        if quantity <= 0:
            logger.warning("[매매] 수량 0 - 스킵: %s", stock_name)
            return {"stock_code": stock_code, "status": "SKIPPED", "reason": "수량 0"}

        logger.info(
            "[매매][%s] %s %s %s주 @ %s원",
            phase, action, stock_name, quantity, f"{target_price:,.0f}",
        )

        # 주문 전 현재가 검증 (갭 보호)
        gap_check = self._check_price_gap(stock_code, stock_name, action, target_price)
        if not gap_check["passed"]:
            logger.warning("[매매] 가격 갭 초과 - 주문 취소: %s (%s)", stock_name, gap_check["reason"])
            rejected = {
                "stock_code": stock_code,
                "stock_name": stock_name,
                "action": action,
                "price": gap_check.get("current_price", 0),
                "quantity": quantity,
                "total_amount": 0,
                "status": "GAP_REJECTED",
                "phase": phase,
                "order_no": "",
                "message": gap_check["reason"],
                "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._db.save_trade_execution(rejected)
            return rejected

        # 매수 주문 전 가용자금 확인 (P1: 매수 직전에만)
        order_price = gap_check.get("current_price", target_price)
        if action == "BUY" and self._kis:
            try:
                psbl = self._kis.get_psbl_order(stock_code, int(order_price))
                max_qty = psbl.get("max_quantity", 0)
                if max_qty == 0:
                    logger.warning(
                        "[매매] 가용자금 없음 → 주문 건너뜀: %s", stock_name,
                    )
                    return {
                        "stock_code": stock_code, "stock_name": stock_name,
                        "action": action, "price": order_price, "quantity": quantity,
                        "total_amount": 0, "status": "INSUFFICIENT_FUND",
                        "phase": phase, "order_no": "",
                        "message": "매수가능 수량 0주 (가용자금 없음)",
                        "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
                if max_qty < quantity:
                    planned_amount = order_price * quantity
                    available_amount = order_price * max_qty
                    if available_amount >= planned_amount * 0.7:
                        logger.info(
                            "[매매] 가용자금 부족 → 수량 축소: %s %d주 → %d주",
                            stock_name, quantity, max_qty,
                        )
                        quantity = max_qty
                    else:
                        logger.warning(
                            "[매매] 가용자금 70%% 미만 → 주문 건너뜀: %s (가용 %d주 / 계획 %d주)",
                            stock_name, max_qty, quantity,
                        )
                        return {
                            "stock_code": stock_code, "stock_name": stock_name,
                            "action": action, "price": order_price, "quantity": quantity,
                            "total_amount": 0, "status": "INSUFFICIENT_FUND",
                            "phase": phase, "order_no": "",
                            "message": f"가용 {max_qty}주 < 계획 {quantity}주의 70%",
                            "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }
            except Exception as e:
                logger.warning("[매매] 매수가능 조회 실패 → DB 기반 진행: %s", e)

        # 한투 API로 실제 주문 (모의투자는 시장가 미지원 → 현재가 기준 지정가 주문)
        if self._kis is None:
            logger.error("[매매] KIS API 미초기화 - 주문 불가: %s", stock_name)
            order_result = {"success": False, "error": "KIS API 미초기화"}
        elif action == "BUY":
            order_result = self._kis.buy_limit_order(stock_code, quantity, order_price)
        elif action == "SELL":
            order_result = self._kis.sell_limit_order(stock_code, quantity, order_price)
        else:
            order_result = {"success": False, "error": f"알 수 없는 action: {action}"}

        status = "EXECUTED" if order_result.get("success") else "FAILED"
        error_msg = order_result.get("message") or order_result.get("error", "")

        # 체결가 조회
        actual_price = target_price
        if status == "EXECUTED":
            try:
                quote = self._kis.get_current_price(stock_code)
                if "error" not in quote:
                    filled_price = quote.get("price", 0)
                    if filled_price > 0:
                        actual_price = filled_price
            except Exception:
                pass

        execution = {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "action": action,
            "price": actual_price,
            "quantity": quantity,
            "total_amount": actual_price * quantity,
            "status": status,
            "phase": phase,
            "order_no": order_result.get("order_no", ""),
            "message": error_msg,
            "executed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        if status == "FAILED":
            logger.error("[매매] 주문 실패: %s - %s", stock_name, error_msg)

        self._db.save_trade_execution(execution)
        return execution

    # ================================================================
    # 포트폴리오 업데이트 (기존 유지)
    # ================================================================

    def _update_portfolio_after_buy(self, trade: dict, filled_price: float = 0):
        """매수 후 포트폴리오 갱신"""
        price = filled_price if filled_price > 0 else trade.get("target_price", 0)
        portfolio = self._db.get_portfolio()
        existing = next(
            (h for h in portfolio if h.get("stock_code") == trade["stock_code"]),
            None,
        )

        if existing:
            old_qty = existing["quantity"]
            old_avg = existing["avg_price"]
            new_qty = old_qty + trade["quantity"]
            new_avg = (old_avg * old_qty + price * trade["quantity"]) / new_qty if new_qty > 0 else price
        else:
            new_qty = trade["quantity"]
            new_avg = price

        self._db.upsert_portfolio({
            "stock_code": trade["stock_code"],
            "stock_name": trade.get("stock_name", ""),
            "avg_price": new_avg,
            "quantity": new_qty,
            "current_price": price,
        })

    def _update_portfolio_after_sell(self, trade: dict):
        """매도 후 포트폴리오 갱신"""
        portfolio = self._db.get_portfolio()
        existing = next(
            (h for h in portfolio if h.get("stock_code") == trade["stock_code"]),
            None,
        )

        if not existing:
            return

        remaining = existing["quantity"] - trade.get("quantity", 0)
        if remaining <= 0:
            self._db.remove_portfolio(trade["stock_code"])
        else:
            self._db.upsert_portfolio({
                **existing,
                "quantity": remaining,
            })

    def collect(self) -> dict:
        return {}

    def analyze(self, data: dict) -> AgentResult:
        return AgentResult(
            agent_name=self.name,
            success=False,
            data={},
            summary="save_watchlist()을 사용해주세요.",
        )
