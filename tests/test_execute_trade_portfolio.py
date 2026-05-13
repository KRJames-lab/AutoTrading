"""_execute_single_trade + _update_portfolio_after_buy/sell 테스트

대상:
  - agents/executors/trading.py
  - _execute_single_trade() : 수량0/갭거부/자금부족/실제주문 분기
  - _update_portfolio_after_buy() : 신규/추가매수 평단 계산
  - _update_portfolio_after_sell() : 전량/부분 매도 후 잔량 처리
  - execute_sell() : 트랜잭션 + 포트폴리오 갱신 통합
"""
import sys
import pytest
from unittest.mock import MagicMock

sys.path.insert(0, "D:/01_Projects/04_AutoTrading")


def _make_risk_config(max_price_gap_pct=0.05):
    cfg = MagicMock()
    cfg.max_price_gap_pct = max_price_gap_pct
    return cfg


def _make_agent(portfolio=None, max_price_gap_pct=0.05):
    from agents.executors.trading import TradingAgent

    obj = object.__new__(TradingAgent)
    obj._order_fail_count = {}
    obj._MAX_ORDER_RETRIES = 3
    obj._DEFAULT_POSITION_PCT = 0.10

    db = MagicMock()
    db.get_portfolio.return_value = portfolio or []
    db.get_daily_summary.return_value = {"total_asset": 30_000_000}
    db.transaction.return_value.__enter__ = MagicMock(return_value=None)
    db.transaction.return_value.__exit__ = MagicMock(return_value=False)
    obj._db = db

    risk_guard = MagicMock()
    risk_guard._config = _make_risk_config(max_price_gap_pct)
    obj._risk_guard = risk_guard

    kis = MagicMock()
    obj._kis = kis

    return obj


def _make_trade(action="BUY", qty=10, price=50_000, code="005930"):
    return {
        "stock_code": code,
        "stock_name": "삼성전자",
        "action": action,
        "target_price": price,
        "quantity": qty,
    }


# ---------------------------------------------------------------------------
# _execute_single_trade 분기 테스트
# ---------------------------------------------------------------------------

class TestExecuteSingleTrade:

    def test_quantity_zero_returns_skipped(self):
        agent = _make_agent()
        trade = _make_trade(qty=0)
        from agents.executors.trading import TradingAgent
        result = TradingAgent._execute_single_trade(agent, trade, phase="P1")
        assert result["status"] == "SKIPPED"
        assert "수량 0" in result["reason"]

    def test_gap_rejected_returns_gap_rejected_status(self):
        # 목표가 50000원, 현재가 60000원 → 20% 갭 → 5% 제한 초과
        agent = _make_agent(max_price_gap_pct=0.05)
        agent._kis.get_current_price.return_value = {"price": 60_000}
        agent._db.save_trade_execution = MagicMock()

        trade = _make_trade(qty=10, price=50_000)
        from agents.executors.trading import TradingAgent
        result = TradingAgent._execute_single_trade(agent, trade)
        assert result["status"] == "GAP_REJECTED"
        agent._db.save_trade_execution.assert_called_once()

    def test_gap_within_limit_proceeds_to_order(self):
        # 목표가 50000원, 현재가 50500원 → 1% 갭 → 허용
        agent = _make_agent(max_price_gap_pct=0.05)
        agent._kis.get_current_price.return_value = {"price": 50_500}
        agent._kis.get_psbl_order.return_value = {"max_quantity": 100}
        agent._kis.buy_limit_order.return_value = {"success": True, "order_no": "ORD001", "message": ""}
        agent._db.save_trade_execution = MagicMock()

        trade = _make_trade(qty=10, price=50_000)
        from agents.executors.trading import TradingAgent
        result = TradingAgent._execute_single_trade(agent, trade)
        assert result["status"] not in ("GAP_REJECTED", "SKIPPED", "INSUFFICIENT_FUND")

    def test_insufficient_fund_zero_max_qty_skips(self):
        agent = _make_agent(max_price_gap_pct=0.05)
        agent._kis.get_current_price.return_value = {"price": 50_000}
        agent._kis.get_psbl_order.return_value = {"max_quantity": 0}

        trade = _make_trade(qty=10, price=50_000)
        from agents.executors.trading import TradingAgent
        result = TradingAgent._execute_single_trade(agent, trade)
        assert result["status"] == "INSUFFICIENT_FUND"

    def test_insufficient_fund_below_70pct_skips(self):
        # 계획 10주, 가용 6주 (60%) → 70% 미만 → 거부
        agent = _make_agent(max_price_gap_pct=0.05)
        agent._kis.get_current_price.return_value = {"price": 50_000}
        agent._kis.get_psbl_order.return_value = {"max_quantity": 6}

        trade = _make_trade(qty=10, price=50_000)
        from agents.executors.trading import TradingAgent
        result = TradingAgent._execute_single_trade(agent, trade)
        assert result["status"] == "INSUFFICIENT_FUND"

    def test_partial_fund_above_70pct_reduces_quantity(self):
        # 계획 10주, 가용 8주 (80%) → 수량 축소 허용
        agent = _make_agent(max_price_gap_pct=0.05)
        agent._kis.get_current_price.return_value = {"price": 50_000}
        agent._kis.get_psbl_order.return_value = {"max_quantity": 8}
        agent._kis.buy_limit_order.return_value = {"success": True, "order_no": "ORD001", "message": ""}
        agent._db.save_trade_execution = MagicMock()

        trade = _make_trade(qty=10, price=50_000)
        from agents.executors.trading import TradingAgent
        result = TradingAgent._execute_single_trade(agent, trade)
        assert result["status"] not in ("INSUFFICIENT_FUND", "GAP_REJECTED", "SKIPPED")

    def test_sell_skips_fund_check(self):
        """SELL은 가용자금 확인 없이 즉시 실행되어야 한다."""
        agent = _make_agent(max_price_gap_pct=0.05)
        agent._kis.get_current_price.return_value = {"price": 50_000}
        agent._kis.sell_limit_order.return_value = {"success": True, "order_no": "ORD002", "message": ""}
        agent._db.save_trade_execution = MagicMock()

        trade = _make_trade(action="SELL", qty=5, price=50_000)
        from agents.executors.trading import TradingAgent
        TradingAgent._execute_single_trade(agent, trade)
        agent._kis.get_psbl_order.assert_not_called()


# ---------------------------------------------------------------------------
# _update_portfolio_after_buy 테스트
# ---------------------------------------------------------------------------

class TestUpdatePortfolioAfterBuy:

    def _buy(self, portfolio, trade, filled_price=0):
        agent = _make_agent(portfolio=portfolio)
        from agents.executors.trading import TradingAgent
        TradingAgent._update_portfolio_after_buy(agent, trade, filled_price=filled_price)
        return agent._db.upsert_portfolio.call_args[0][0]

    def test_new_buy_sets_correct_avg_price(self):
        trade = {"stock_code": "005930", "stock_name": "삼성전자",
                 "target_price": 70_000, "quantity": 10}
        result = self._buy([], trade, filled_price=71_000)
        assert result["avg_price"] == pytest.approx(71_000)
        assert result["quantity"] == 10

    def test_additional_buy_recalculates_avg_price(self):
        """기존 보유 + 추가 매수 → 가중평균 평단가 계산"""
        existing = [{"stock_code": "005930", "stock_name": "삼성전자",
                     "avg_price": 60_000, "quantity": 10, "current_price": 65_000}]
        trade = {"stock_code": "005930", "stock_name": "삼성전자",
                 "target_price": 70_000, "quantity": 5}
        result = self._buy(existing, trade, filled_price=70_000)
        expected_avg = (60_000 * 10 + 70_000 * 5) / 15
        assert result["avg_price"] == pytest.approx(expected_avg)
        assert result["quantity"] == 15

    def test_uses_target_price_when_filled_price_is_zero(self):
        """filled_price=0이면 target_price를 사용해야 한다."""
        trade = {"stock_code": "000000", "stock_name": "테스트",
                 "target_price": 50_000, "quantity": 3}
        result = self._buy([], trade, filled_price=0)
        assert result["avg_price"] == pytest.approx(50_000)


# ---------------------------------------------------------------------------
# _update_portfolio_after_sell 테스트
# ---------------------------------------------------------------------------

class TestUpdatePortfolioAfterSell:

    def _sell(self, portfolio, trade):
        agent = _make_agent(portfolio=portfolio)
        from agents.executors.trading import TradingAgent
        TradingAgent._update_portfolio_after_sell(agent, trade)
        return agent._db

    def test_full_sell_removes_from_portfolio(self):
        existing = [{"stock_code": "005930", "stock_name": "삼성전자",
                     "avg_price": 60_000, "quantity": 10}]
        trade = {"stock_code": "005930", "quantity": 10}
        db = self._sell(existing, trade)
        db.remove_portfolio.assert_called_once_with("005930")
        db.upsert_portfolio.assert_not_called()

    def test_partial_sell_reduces_quantity(self):
        existing = [{"stock_code": "005930", "stock_name": "삼성전자",
                     "avg_price": 60_000, "quantity": 10}]
        trade = {"stock_code": "005930", "quantity": 3}
        db = self._sell(existing, trade)
        db.remove_portfolio.assert_not_called()
        upserted = db.upsert_portfolio.call_args[0][0]
        assert upserted["quantity"] == 7

    def test_sell_more_than_holding_removes(self):
        """보유량보다 매도 수량이 크면 remove_portfolio 호출"""
        existing = [{"stock_code": "005930", "stock_name": "삼성전자",
                     "avg_price": 60_000, "quantity": 5}]
        trade = {"stock_code": "005930", "quantity": 10}
        db = self._sell(existing, trade)
        db.remove_portfolio.assert_called_once()

    def test_sell_no_holding_is_noop(self):
        """포트폴리오에 없는 종목 매도 → 아무 것도 하지 않음"""
        trade = {"stock_code": "999999", "quantity": 5}
        db = self._sell([], trade)
        db.remove_portfolio.assert_not_called()
        db.upsert_portfolio.assert_not_called()


# ---------------------------------------------------------------------------
# execute_sell 통합: 트랜잭션 + 포트폴리오 갱신
# ---------------------------------------------------------------------------

class TestExecuteSell:

    def test_successful_sell_updates_portfolio_via_transaction(self):
        existing = [{"stock_code": "005930", "stock_name": "삼성전자",
                     "avg_price": 60_000, "quantity": 10}]
        agent = _make_agent(portfolio=existing, max_price_gap_pct=0.05)
        agent._kis.get_current_price.return_value = {"price": 65_000}
        agent._kis.sell_limit_order.return_value = {"success": True, "order_no": "S001", "message": ""}
        agent._db.save_trade_execution = MagicMock()

        trade = _make_trade(action="SELL", qty=10, price=65_000)
        from agents.executors.trading import TradingAgent
        result = TradingAgent.execute_sell(agent, trade, phase="P1")
        agent._db.transaction.assert_called_once()
        assert result["status"] not in ("FAILED", "GAP_REJECTED", "SKIPPED")

    def test_failed_sell_does_not_call_transaction(self):
        """주문 실패(FAILED) 시 포트폴리오 갱신 트랜잭션이 호출되지 않아야 한다."""
        agent = _make_agent(max_price_gap_pct=0.05)
        agent._kis.get_current_price.return_value = {"price": 65_000}
        agent._kis.sell_limit_order.return_value = {"success": False, "order_no": "", "message": "오류"}
        agent._db.save_trade_execution = MagicMock()

        trade = _make_trade(action="SELL", qty=10, price=65_000)
        from agents.executors.trading import TradingAgent
        result = TradingAgent.execute_sell(agent, trade)
        agent._db.transaction.assert_not_called()


class TestCheckPriceGapByMode:
    """KIS_MODE 별 _check_price_gap 임계값 분기 — live 3% vs demo 5% 경계."""

    def _check(self, monkeypatch, mode, current_price, target_price=10_000):
        monkeypatch.setenv("KIS_MODE", mode)
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        agent._kis.get_current_price.return_value = {"price": current_price}
        return TradingAgent._check_price_gap(
            agent, "005930", "테스트", "BUY", target_price,
        )

    def test_4pct_gap_rejected_in_live_mode(self, monkeypatch):
        """live 3% 제한: +4% 갭 거부."""
        result = self._check(monkeypatch, "live", current_price=10_400)
        assert not result["passed"]

    def test_4pct_gap_allowed_in_demo_mode(self, monkeypatch):
        """demo 5% 제한: +4% 갭 허용 (live 와 분기 다름)."""
        result = self._check(monkeypatch, "demo", current_price=10_400)
        assert result["passed"]

    def test_2pct_gap_allowed_in_both_modes(self, monkeypatch):
        """양 모드 모두 2% 갭 허용 (live 3% > 2%, demo 5% > 2%)."""
        live_result = self._check(monkeypatch, "live", current_price=10_200)
        demo_result = self._check(monkeypatch, "demo", current_price=10_200)
        assert live_result["passed"]
        assert demo_result["passed"]

    def test_6pct_gap_rejected_in_both_modes(self, monkeypatch):
        """양 모드 모두 6% 갭 거부 (live 3% < 6%, demo 5% < 6%)."""
        live_result = self._check(monkeypatch, "live", current_price=10_600)
        demo_result = self._check(monkeypatch, "demo", current_price=10_600)
        assert not live_result["passed"]
        assert not demo_result["passed"]

    def test_sell_immune_to_gap_in_live_mode(self, monkeypatch):
        """SELL 은 갭 검증 면제 (live 3% 초과 갭이어도 통과) — 손절/익절 즉시 실행 원칙."""
        monkeypatch.setenv("KIS_MODE", "live")
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        agent._kis.get_current_price.return_value = {"price": 6_000}  # -40% (극단)
        result = TradingAgent._check_price_gap(
            agent, "005930", "테스트", "SELL", 10_000,
        )
        assert result["passed"]


class TestPremarketFillsViaBalance:
    """잔고 폴백 모드 동시호가 체결 판정 회귀 — B3 pre_order_qty + 5/13 SELL 오판 수정."""

    def _make_pending(self, action="BUY", qty=10, pre_order_qty=0, code="005930"):
        return {
            "stock_code": code,
            "stock_name": "삼성전자",
            "action": action,
            "order_no": "ORD-1",
            "quantity": qty,
            "entry_price": 50_000,
            "order_price": 50_000,
            "pre_order_qty": pre_order_qty,
        }

    def _setup(self, agent, holdings):
        agent._kis.get_balance.return_value = {"holdings": holdings}
        agent._db.update_trade_execution_status = MagicMock()
        agent._db.update_watchlist_status = MagicMock()
        agent._db.save_agent_report = MagicMock()
        agent._db.set_state = MagicMock()
        agent._update_portfolio_after_buy = MagicMock()
        agent._update_portfolio_after_sell = MagicMock()
        agent._recalculate_entry_band = MagicMock()

    def test_buy_full_fill_no_prior_holding(self):
        """pre_order_qty=0, holding=10, qty=10 → gained=10 ≥ qty → FILLED."""
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        self._setup(agent, [{"stock_code": "005930", "quantity": 10, "avg_price": 50_000}])
        pending = [self._make_pending(action="BUY", qty=10, pre_order_qty=0)]
        results = TradingAgent._check_premarket_fills_via_balance(agent, pending, "2026-05-13")
        assert results[0]["status"] == "FILLED"
        agent._update_portfolio_after_buy.assert_called_once()

    def test_buy_unfilled_with_preexisting_holding(self):
        """이미 5주 보유 + 10주 추가 매수 주문, 잔고 10주 → gained=5 < qty → UNFILLED (B3 핵심)."""
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        self._setup(agent, [{"stock_code": "005930", "quantity": 10, "avg_price": 50_000}])
        pending = [self._make_pending(action="BUY", qty=10, pre_order_qty=5)]
        results = TradingAgent._check_premarket_fills_via_balance(agent, pending, "2026-05-13")
        assert results[0]["status"] == "UNFILLED_CANCELLED"
        agent._update_portfolio_after_buy.assert_not_called()

    def test_buy_full_fill_with_preexisting_holding(self):
        """5주 보유 + 10주 매수 주문, 잔고 15주 → gained=10 ≥ qty → FILLED."""
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        self._setup(agent, [{"stock_code": "005930", "quantity": 15, "avg_price": 50_000}])
        pending = [self._make_pending(action="BUY", qty=10, pre_order_qty=5)]
        results = TradingAgent._check_premarket_fills_via_balance(agent, pending, "2026-05-13")
        assert results[0]["status"] == "FILLED"

    def test_sell_full_fill_clears_position(self):
        """pre_sell_qty=10, remaining=0, qty=10 → sold=10 ≥ qty → FILLED."""
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        self._setup(agent, [])  # 전량 매도 완료
        pending = [self._make_pending(action="SELL", qty=10, pre_order_qty=10)]
        results = TradingAgent._check_premarket_fills_via_balance(agent, pending, "2026-05-13")
        assert results[0]["status"] == "FILLED"
        agent._update_portfolio_after_sell.assert_called_once()

    def test_sell_partial_fill_not_marked_filled_critical_bug_guard(self):
        """pre_sell_qty=10, remaining=5, qty=10 → sold=5 < qty → UNFILLED (자금 손실 차단).

        5/13 이전 코드는 remaining_qty(5) < qty(10) 만으로 전량 체결 오판해
        portfolio 10주 차감 → 5주 실종 (CRITICAL 버그). 이 테스트는 회귀 방어.
        """
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        self._setup(agent, [{"stock_code": "005930", "quantity": 5}])
        pending = [self._make_pending(action="SELL", qty=10, pre_order_qty=10)]
        results = TradingAgent._check_premarket_fills_via_balance(agent, pending, "2026-05-13")
        assert results[0]["status"] == "UNFILLED_CANCELLED", (
            "부분 체결을 전량 체결로 오판하면 portfolio 잔량 실종 → 자금 손실"
        )
        agent._update_portfolio_after_sell.assert_not_called()

    def test_sell_zero_fill_remains_unfilled(self):
        """pre_sell_qty=10, remaining=10, qty=10 → sold=0 < qty → UNFILLED."""
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        self._setup(agent, [{"stock_code": "005930", "quantity": 10}])
        pending = [self._make_pending(action="SELL", qty=10, pre_order_qty=10)]
        results = TradingAgent._check_premarket_fills_via_balance(agent, pending, "2026-05-13")
        assert results[0]["status"] == "UNFILLED_CANCELLED"

    def test_sell_pre_order_qty_missing_is_conservative_unfilled(self):
        """pre_sell_qty=0 (레거시/누락) → 보수적으로 미체결 판정 — 다음 사이클에서 정확 처리."""
        from agents.executors.trading import TradingAgent
        agent = _make_agent()
        self._setup(agent, [{"stock_code": "005930", "quantity": 0}])
        pending = [self._make_pending(action="SELL", qty=10, pre_order_qty=0)]
        results = TradingAgent._check_premarket_fills_via_balance(agent, pending, "2026-05-13")
        assert results[0]["status"] == "UNFILLED_CANCELLED", (
            "pre_sell_qty 누락 시 잔고만으로는 부분/전량 구분 불가 → 보수 미체결"
        )
        agent._update_portfolio_after_sell.assert_not_called()
