monitor_test = """\"\"\"모니터 로직 테스트 - 손절/트레일링 스탑 조건 및 경계값\"\"\"
import sys
import pytest
from unittest.mock import MagicMock

sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")


def _make_monitor_agent():
    from agents.executors.monitor import MonitorAgent
    from config.settings import RiskConfig
    obj = object.__new__(MonitorAgent)
    obj._risk_config = RiskConfig()
    risk_guard = MagicMock()
    risk_guard.check_trailing_stop.return_value = None
    obj._risk_guard = risk_guard
    db = MagicMock()
    db.get_portfolio.return_value = []
    db.get_watchlist_item.return_value = None
    obj._db = db
    obj._sell_cooldowns = {}
    obj._cycle_count = 0
    obj._include_p2 = False
    obj._kis = MagicMock()
    return obj


def _make_risk_guard():
    from core.risk_guard import RiskGuard
    from config.settings import RiskConfig
    obj = object.__new__(RiskGuard)
    obj._config = RiskConfig()
    obj._db = MagicMock()
    return obj


class TestStopLossCheck:

    def _check(self, profit_pct):
        from agents.executors.monitor import MonitorAgent
        agent = _make_monitor_agent()
        holding = {
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "profit_pct": profit_pct,
        }
        return MonitorAgent._check_holding(agent, holding)

    def test_trigger_at_stop_loss_threshold(self):
        result = self._check(-0.15)
        assert result is not None
        assert result["type"] == "STOP_LOSS"

    def test_trigger_below_stop_loss(self):
        result = self._check(-0.20)
        assert result is not None

    def test_no_trigger_just_above_stop_loss(self):
        result = self._check(-0.149)
        assert result is None

    def test_no_trigger_on_zero_profit(self):
        result = self._check(0.0)
        assert result is None

    def test_stop_loss_alert_contains_required_fields(self):
        result = self._check(-0.20)
        assert result is not None
        for key in ("type", "stock_code", "stock_name", "profit_pct"):
            assert key in result


class TestTrailingStop:

    def _check(self, avg_price, highest_price, current_price):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard()
        holding = {
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "avg_price": avg_price,
            "highest_price": highest_price,
            "current_price": current_price,
        }
        return RiskGuard.check_trailing_stop(guard, holding)

    def test_no_trailing_below_10pct_profit(self):
        # avg=10000, highest=10990 (+9.9%), current=9000 (고점 -18%) -> 미적용 구간
        result = self._check(avg_price=10_000, highest_price=10_990, current_price=9_000)
        assert result is None

    def test_no_trailing_exactly_at_0pct_profit(self):
        result = self._check(avg_price=10_000, highest_price=10_000, current_price=8_000)
        assert result is None

    def test_trailing_triggers_at_10pct_profit_and_10pct_drawdown(self):
        # avg=10000, highest=11000 (+10%), current=9889 (고점 -10.1%) -> 트레일링 발동
        result = self._check(avg_price=10_000, highest_price=11_000, current_price=9_889)
        assert result is not None
        assert result["type"] == "TRAILING_STOP"

    def test_trailing_not_triggered_at_9pct_drawdown(self):
        # avg=10000, highest=11200 (+12%), current=10192 (고점 -9%) -> 미발동
        result = self._check(avg_price=10_000, highest_price=11_200, current_price=10_192)
        assert result is None

    def test_trailing_boundary_exactly_minus10pct_drawdown(self):
        # avg=10000, highest=11200 (+12%), current=10080 (고점 -10%) -> 발동 (<=)
        result = self._check(avg_price=10_000, highest_price=11_200, current_price=10_080)
        assert result is not None

    def test_trailing_triggers_at_15pct_profit_and_8pct_drawdown(self):
        # avg=10000, highest=11500 (+15%), current=10558 (고점 -8.1%) -> 발동
        result = self._check(avg_price=10_000, highest_price=11_500, current_price=10_558)
        assert result is not None

    def test_trailing_not_triggered_at_7pct_drawdown_15pct_profit(self):
        # avg=10000, highest=11500 (+15%), current=10695 (고점 -7%) -> 미발동
        result = self._check(avg_price=10_000, highest_price=11_500, current_price=10_695)
        assert result is None

    def test_trailing_boundary_exactly_minus8pct_drawdown(self):
        # avg=10000, highest=12000 (+20%), current=11040 (고점 -8%) -> 발동 (<=)
        result = self._check(avg_price=10_000, highest_price=12_000, current_price=11_040)
        assert result is not None

    def test_returns_none_on_zero_prices(self):
        result = self._check(avg_price=0, highest_price=11_000, current_price=10_000)
        assert result is None

    def test_trailing_stop_result_contains_required_fields(self):
        result = self._check(avg_price=10_000, highest_price=11_000, current_price=9_889)
        if result is not None:
            for key in ("type", "stock_code", "stock_name", "highest_price",
                        "current_price", "drawdown_pct", "trailing_pct_used"):
                assert key in result
"""

with open("D:/01_Projects/04_AutoTrading/tests/test_monitor_logic.py", "w", encoding="utf-8") as f:
    f.write(monitor_test)
print("done")
