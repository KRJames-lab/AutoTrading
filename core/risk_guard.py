"""규칙 기반 리스크 가드 - LLM 판단과 무관하게 코드로 강제

이 모듈의 모든 검증은 if 조건문 기반이며, LLM에 위임하지 않는다.
LLM은 "조언"하고, 이 코드가 "강제"한다.
"""
import logging
from dataclasses import dataclass
from datetime import datetime

from config.settings import RiskConfig
from core.atr_calculator import adjust_trailing_pct
from core.database import Database

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GuardResult:
    """가드 검증 결과"""
    passed: bool
    blocked_trades: list
    approved_trades: list
    warnings: list
    circuit_breaker_active: bool = False


class RiskGuard:
    """주문 실행 전 최종 검증 레이어 (non-LLM)"""

    def __init__(self, risk_config: RiskConfig, db: Database):
        self._config = risk_config
        self._db = db

    def validate_trades(self, trades: list[dict]) -> GuardResult:
        """매매 목록을 규칙 기반으로 검증

        체크 항목:
        1. 서킷 브레이커 (일일 손실 한도)
        2. 1종목 최대 비중
        3. 최대 보유 종목 수
        4. 최소 현금 비중
        5. 주문 금액 유효성
        """
        warnings = []

        # 1. 서킷 브레이커 체크
        cb_result = self.check_circuit_breaker()
        if cb_result["hard_stop"]:
            logger.critical("[서킷 브레이커] 주간 손실 한도 초과 - 모든 매매 차단")
            return GuardResult(
                passed=False,
                blocked_trades=trades,
                approved_trades=[],
                warnings=[cb_result["reason"]],
                circuit_breaker_active=True,
            )

        if cb_result["soft_stop"]:
            logger.warning("[서킷 브레이커] 경고 수준 - 신규 매수 차단")
            warnings.append(cb_result["reason"])
            trades = [t for t in trades if t.get("action") != "BUY"]

        portfolio = self._db.get_portfolio()
        summary = self._db.get_daily_summary()
        cash = self._get_cash(summary)
        total_asset = self._get_total_asset(summary)

        approved = []
        blocked = []

        for trade in trades:
            result = self._validate_single_trade(
                trade, portfolio, cash, total_asset, warnings,
            )
            if result["passed"]:
                approved.append(trade)
                # 매수 시 예상 현금 차감
                if trade.get("action") == "BUY":
                    amount = trade.get("target_price", 0) * trade.get("quantity", 0)
                    cash -= amount
            else:
                blocked.append(trade)
                warnings.append(result["reason"])

        if blocked:
            logger.warning(
                "[하드 게이트] %d건 차단, %d건 승인", len(blocked), len(approved),
            )

        return GuardResult(
            passed=len(blocked) == 0,
            blocked_trades=blocked,
            approved_trades=approved,
            warnings=warnings,
        )

    def check_circuit_breaker(self) -> dict:
        """서킷 브레이커 체크 (코드 강제, 주간 기준)

        - 주간 손실 -8%: soft stop (신규 매수 차단)
        - 주간 손실 -15%: hard stop (전 포지션 청산)
        """
        weekly_pnl_pct = self._db.get_weekly_pnl_pct()

        soft_limit = self._config.weekly_loss_soft_pct   # -8%
        hard_limit = self._config.weekly_loss_hard_pct   # -15%

        if weekly_pnl_pct <= hard_limit:
            return {
                "hard_stop": True,
                "soft_stop": True,
                "reason": f"주간 손실 {weekly_pnl_pct:.1%} - 한도 {hard_limit:.1%} 초과. 전 매매 차단.",
                "weekly_pnl_pct": weekly_pnl_pct,
            }

        if weekly_pnl_pct <= soft_limit:
            return {
                "hard_stop": False,
                "soft_stop": True,
                "reason": f"주간 손실 {weekly_pnl_pct:.1%} - 경고 수준. 신규 매수 차단.",
                "weekly_pnl_pct": weekly_pnl_pct,
            }

        return {"hard_stop": False, "soft_stop": False, "reason": "", "weekly_pnl_pct": weekly_pnl_pct}

    # 구간별 트레일링 스탑: (수익률 하한, 트레일링 폭)
    # 중기 투자: 낮은 수익 구간은 미적용, 높을수록 수익 보호
    _TIERED_TRAILING = [
        (0.20, 0.08),   # +20% 이상 → 고점 대비 -8%에서 발동
        (0.15, 0.08),   # +15% ~ +20% → 고점 대비 -8%에서 발동
        (0.10, 0.10),   # +10% ~ +15% → 고점 대비 -10%에서 발동
    ]
    # 0%~+10%: 트레일링 미적용 (기본 손절 -15%만 작동)

    def check_trailing_stop(self, holding: dict) -> dict | None:
        """구간별 트레일링 스탑 체크 (코드 강제, 중기 투자용)

        수익률 구간에 따라 트레일링 폭이 달라짐:
        - 0%~+10%: 트레일링 미적용 (기본 손절만)
        - +10%~+15%: 고점 대비 -10%
        - +15%~+20%: 고점 대비 -8%
        - +20% 이상: 고점 대비 -8% (자동 익절 대체)

        H 옵션 — ATR 통합:
        atr_ratio 가 있으면 base_trailing 과 ATR×1.5 중 큰 값으로 확장.
        변동성 큰 종목(코스닥 테마주)이 정상 일중 흔들림에 매도되는 것을 방지.
        상한 15% 캡으로 손절선과의 정합성 유지.
        """
        highest_price = holding.get("highest_price") or holding.get("avg_price", 0)
        current_price = holding.get("current_price", 0)
        avg_price = holding.get("avg_price", 0)

        if highest_price <= 0 or current_price <= 0 or avg_price <= 0:
            return None

        # 구간 판정은 "고점 수익률" 기준.
        # 설계 철학: 한때 +10% 수익권에 들어간 종목은 그 지점을 방어해야 한다.
        # 현재가 기준으로 구간을 재판정하면 "수익권 진입 후 되돌림" 상태에서
        # 트레일링이 해제되어 중기 테마 투자 원칙(확보된 수익 보호)과 어긋남.
        profit_from_avg = (highest_price - avg_price) / avg_price

        # +10% 미만: 트레일링 미적용 (기본 손절에만 의존)
        base_trailing_pct = None
        for threshold, pct in self._TIERED_TRAILING:
            if profit_from_avg >= threshold:
                base_trailing_pct = pct
                break

        if base_trailing_pct is None:
            return None

        # H 옵션 — ATR 기반 보정. atr_ratio 0/None 이면 base 그대로.
        # ATR 자체는 매일 morning_pipeline 에서 갱신되며, monitor 자동 충원이 catch-up.
        # stale 검증(atr_updated_at 7일)은 충원 단계에서 처리하므로 여기서는 ratio 만 본다.
        atr_ratio = holding.get("atr_ratio") or 0
        trailing_pct = adjust_trailing_pct(base_trailing_pct, atr_ratio)

        drawdown_from_high = (current_price - highest_price) / highest_price

        if drawdown_from_high <= -trailing_pct:
            return {
                "type": "TRAILING_STOP",
                "stock_code": holding.get("stock_code"),
                "stock_name": holding.get("stock_name"),
                "highest_price": highest_price,
                "current_price": current_price,
                "drawdown_pct": drawdown_from_high,
                "trailing_pct_used": trailing_pct,
                "base_trailing_pct": base_trailing_pct,
                "atr_ratio": atr_ratio,
                "profit_from_avg": profit_from_avg,
            }

        return None

    def validate_watchlist(self, watchlist: list[dict]) -> GuardResult:
        """워치리스트를 규칙 기반으로 검증

        체크 항목:
        1. 서킷 브레이커
        2. 총 position_pct 합계 (현금 비중 확인)
        3. 포트폴리오 + watchlist BUY 합산 최대 6종목
        """
        warnings = []

        # 1. 서킷 브레이커 체크
        cb = self.check_circuit_breaker()
        if cb["hard_stop"]:
            return GuardResult(
                passed=False,
                blocked_trades=watchlist,
                approved_trades=[],
                warnings=[cb["reason"]],
                circuit_breaker_active=True,
            )
        if cb["soft_stop"]:
            warnings.append(cb["reason"])
            watchlist = [w for w in watchlist if w.get("action") != "BUY"]

        portfolio = self._db.get_portfolio()
        summary = self._db.get_daily_summary()
        total_asset = self._get_total_asset(summary)
        cash = self._get_cash(summary)

        # 2. 포트폴리오 + watchlist BUY 종목 수 체크
        portfolio_codes = {h.get("stock_code") for h in portfolio}
        approved_new_codes: set[str] = set()

        approved = []
        blocked = []

        # 3. 총 position_pct 합계 체크
        buy_items = [w for w in watchlist if w.get("action") == "BUY"]
        total_buy_pct = sum(w.get("position_pct", 0) for w in buy_items)
        remaining_cash_pct = cash / total_asset if total_asset > 0 else 1.0

        if total_buy_pct > remaining_cash_pct - self._config.min_cash_pct:
            warnings.append(
                f"워치리스트 총 비중 {total_buy_pct:.0%}가 가용 현금({remaining_cash_pct:.0%}) - "
                f"최소현금({self._config.min_cash_pct:.0%})을 초과"
            )

        for item in watchlist:
            stock_code = item.get("stock_code", "")
            action = item.get("action", "")

            if action == "BUY":
                is_new = stock_code not in portfolio_codes and stock_code not in approved_new_codes
                if is_new:
                    current_count = len(portfolio_codes) + len(approved_new_codes)
                    if current_count >= self._config.max_holdings:
                        blocked.append(item)
                        warnings.append(
                            f"[{item.get('stock_name')}] 종목 수 한도 도달: "
                            f"{current_count}개 (한도 {self._config.max_holdings}개)"
                        )
                        continue
                    approved_new_codes.add(stock_code)

                if item.get("position_pct", 0) > self._config.max_position_pct:
                    blocked.append(item)
                    warnings.append(
                        f"[{item.get('stock_name')}] 비중 초과: "
                        f"{item['position_pct']:.0%} (한도 {self._config.max_position_pct:.0%})"
                    )
                    continue

            approved.append(item)

        if blocked:
            logger.warning("[워치리스트 가드] %d건 차단, %d건 승인", len(blocked), len(approved))

        return GuardResult(
            passed=len(blocked) == 0,
            blocked_trades=blocked,
            approved_trades=approved,
            warnings=warnings,
        )

    def _validate_single_trade(
        self,
        trade: dict,
        portfolio: list[dict],
        cash: float,
        total_asset: float,
        warnings: list,
    ) -> dict:
        """단일 매매 규칙 검증"""
        action = trade.get("action", "")
        stock_code = trade.get("stock_code", "")
        quantity = trade.get("quantity", 0)
        target_price = trade.get("target_price", 0)
        trade_amount = target_price * quantity

        # 기본 유효성
        if not stock_code or quantity <= 0 or target_price <= 0:
            return {"passed": False, "reason": f"유효하지 않은 주문: {stock_code} {quantity}주 @ {target_price}원"}

        if action == "BUY":
            return self._validate_buy(
                trade, portfolio, cash, total_asset, trade_amount,
            )

        if action == "SELL":
            return self._validate_sell(trade, portfolio)

        return {"passed": False, "reason": f"알 수 없는 action: {action}"}

    def _validate_buy(
        self,
        trade: dict,
        portfolio: list[dict],
        cash: float,
        total_asset: float,
        trade_amount: float,
    ) -> dict:
        """매수 규칙 검증"""
        stock_code = trade.get("stock_code", "")
        stock_name = trade.get("stock_name", stock_code)

        # 1. 잔고 체크
        if trade_amount > cash:
            return {
                "passed": False,
                "reason": f"[{stock_name}] 잔고 부족: 필요 {trade_amount:,.0f}원, 가용 {cash:,.0f}원",
            }

        # 2. 최소 현금 비중 체크
        remaining_cash = cash - trade_amount
        remaining_cash_pct = remaining_cash / total_asset if total_asset > 0 else 0
        if remaining_cash_pct < self._config.min_cash_pct:
            return {
                "passed": False,
                "reason": (
                    f"[{stock_name}] 현금 비중 부족: 매수 후 {remaining_cash_pct:.1%} "
                    f"(최소 {self._config.min_cash_pct:.0%})"
                ),
            }

        # 3. 1종목 최대 비중 체크
        existing = next((h for h in portfolio if h.get("stock_code") == stock_code), None)
        existing_value = (existing.get("current_price", 0) * existing.get("quantity", 0)) if existing else 0
        new_total_value = existing_value + trade_amount
        position_pct = new_total_value / total_asset if total_asset > 0 else 0

        if position_pct > self._config.max_position_pct:
            return {
                "passed": False,
                "reason": (
                    f"[{stock_name}] 비중 초과: {position_pct:.1%} "
                    f"(한도 {self._config.max_position_pct:.0%})"
                ),
            }

        # 4. 최대 보유 종목 수 체크
        current_holdings = len(portfolio)
        is_new_stock = existing is None
        if is_new_stock and current_holdings >= self._config.max_holdings:
            return {
                "passed": False,
                "reason": (
                    f"[{stock_name}] 종목 수 한도: 현재 {current_holdings}개 "
                    f"(한도 {self._config.max_holdings}개)"
                ),
            }

        return {"passed": True, "reason": ""}

    def _validate_sell(self, trade: dict, portfolio: list[dict]) -> dict:
        """매도 규칙 검증"""
        stock_code = trade.get("stock_code", "")
        stock_name = trade.get("stock_name", stock_code)
        quantity = trade.get("quantity", 0)

        holding = next((h for h in portfolio if h.get("stock_code") == stock_code), None)
        if holding is None:
            return {"passed": False, "reason": f"[{stock_name}] 미보유 종목 매도 시도"}

        if quantity > holding.get("quantity", 0):
            return {
                "passed": False,
                "reason": (
                    f"[{stock_name}] 보유 수량 초과: 매도 {quantity}주, 보유 {holding.get('quantity', 0)}주"
                ),
            }

        return {"passed": True, "reason": ""}

    def _get_cash(self, summary: dict | None) -> float:
        if summary and summary.get("cash") is not None:
            return summary["cash"]
        return float(self._config.initial_capital)

    def _get_total_asset(self, summary: dict | None) -> float:
        if summary and summary.get("total_asset") is not None:
            return summary["total_asset"]
        return float(self._config.initial_capital)
