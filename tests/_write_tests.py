import os

risk_guard_test = """\"\"\"리스크 가드 테스트 - 서킷 브레이커 + 레짐별 현금 비율 + RiskConfig 상수\"\"\"
import sys
import pytest
from unittest.mock import MagicMock

sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")


def _make_risk_guard(weekly_pnl_pct=0.0):
    from core.risk_guard import RiskGuard
    from config.settings import RiskConfig
    obj = object.__new__(RiskGuard)
    obj._config = RiskConfig()
    db = MagicMock()
    db.get_weekly_pnl_pct.return_value = weekly_pnl_pct
    db.get_portfolio.return_value = []
    db.get_daily_summary.return_value = {"total_asset": 30_000_000, "cash": 30_000_000}
    obj._db = db
    return obj


class TestCircuitBreaker:

    def test_hard_stop_at_minus15pct(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=-0.15)
        result = RiskGuard.check_circuit_breaker(guard)
        assert result["hard_stop"] is True
        assert result["soft_stop"] is True

    def test_hard_stop_below_minus15pct(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=-0.20)
        result = RiskGuard.check_circuit_breaker(guard)
        assert result["hard_stop"] is True

    def test_no_hard_stop_just_above_minus15pct(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=-0.149)
        result = RiskGuard.check_circuit_breaker(guard)
        assert result["hard_stop"] is False

    def test_hard_stop_result_has_weekly_pnl_pct(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=-0.15)
        result = RiskGuard.check_circuit_breaker(guard)
        assert "weekly_pnl_pct" in result

    def test_soft_stop_at_minus8pct(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=-0.08)
        result = RiskGuard.check_circuit_breaker(guard)
        assert result["soft_stop"] is True
        assert result["hard_stop"] is False

    def test_soft_stop_between_minus8_and_minus15(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=-0.12)
        result = RiskGuard.check_circuit_breaker(guard)
        assert result["soft_stop"] is True
        assert result["hard_stop"] is False

    def test_no_soft_stop_just_above_minus8pct(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=-0.079)
        result = RiskGuard.check_circuit_breaker(guard)
        assert result["soft_stop"] is False

    def test_no_stop_on_zero_pnl(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=0.0)
        result = RiskGuard.check_circuit_breaker(guard)
        assert result["hard_stop"] is False
        assert result["soft_stop"] is False

    def test_no_stop_on_positive_pnl(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=0.05)
        result = RiskGuard.check_circuit_breaker(guard)
        assert result["hard_stop"] is False
        assert result["soft_stop"] is False

    def test_soft_stop_blocks_buy_in_validate_watchlist(self):
        from core.risk_guard import RiskGuard
        guard = _make_risk_guard(weekly_pnl_pct=-0.08)
        guard._db.get_portfolio.return_value = []
        guard._db.get_daily_summary.return_value = {"total_asset": 30_000_000, "cash": 30_000_000}
        watchlist = [
            {"stock_code": "005930", "stock_name": "삼성", "action": "BUY", "position_pct": 0.20},
            {"stock_code": "000660", "stock_name": "하이닉스", "action": "SELL", "position_pct": 0},
        ]
        result = RiskGuard.validate_watchlist(guard, watchlist)
        approved_codes = [t["stock_code"] for t in result.approved_trades]
        assert "005930" not in approved_codes
        assert "000660" in approved_codes


class TestQuantEngineRegime:

    def _classify(self, trend, vix=25, fear_greed=50, prices_count=120):
        from core.quant_engine import QuantEngine
        engine = QuantEngine()
        if trend == "strong_up":
            prices = [100 * (1 + 0.001 * i) for i in range(prices_count)]
        elif trend == "strong_down":
            prices = [100 * (1 - 0.001 * i) for i in range(prices_count)]
        else:
            prices = [100.0] * prices_count
        return engine.classify_regime({
            "kospi_prices": prices,
            "vix": vix,
            "fear_greed": fear_greed,
        })

    def test_bear_regime_higher_cash(self):
        bull = self._classify("strong_up", vix=15, fear_greed=70)
        bear = self._classify("strong_down", vix=35, fear_greed=20)
        assert bear.recommended_cash_pct >= bull.recommended_cash_pct

    def test_regime_result_has_required_fields(self):
        result = self._classify("strong_up")
        assert hasattr(result, "regime")
        assert hasattr(result, "recommended_cash_pct")
        assert hasattr(result, "recommended_max_position")
        assert hasattr(result, "allow_leverage")

    def test_high_volatility_increases_cash(self):
        low_vix = self._classify("strong_up", vix=15)
        high_vix = self._classify("strong_up", vix=35)
        assert high_vix.recommended_cash_pct >= low_vix.recommended_cash_pct


class TestRiskConfigConstants:

    def test_stop_loss_is_minus15pct(self):
        from config.settings import RiskConfig
        assert RiskConfig().stop_loss_pct == pytest.approx(-0.15)

    def test_weekly_soft_limit_is_minus8pct(self):
        from config.settings import RiskConfig
        assert RiskConfig().weekly_loss_soft_pct == pytest.approx(-0.08)

    def test_weekly_hard_limit_is_minus15pct(self):
        from config.settings import RiskConfig
        assert RiskConfig().weekly_loss_hard_pct == pytest.approx(-0.15)

    def test_max_holdings_is_6(self):
        from config.settings import RiskConfig
        assert RiskConfig().max_holdings == 6

    def test_max_price_gap_is_5pct(self):
        from config.settings import RiskConfig
        assert RiskConfig().max_price_gap_pct == pytest.approx(0.05)

    def test_intraday_band_is_3pct(self):
        from config.settings import RiskConfig
        assert RiskConfig().intraday_entry_band_pct == pytest.approx(0.03)
"""

with open("D:/01_Projects/04_AutoTrading/tests/test_risk_guard.py", "w", encoding="utf-8") as f:
    f.write(risk_guard_test)
print("done")
