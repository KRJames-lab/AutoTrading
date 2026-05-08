import sys, pytest
from unittest.mock import MagicMock
sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")


class TestGetCashFalsyBug:

    def _make_guard(self):
        from core.risk_guard import RiskGuard
        from config.settings import RiskConfig
        obj = object.__new__(RiskGuard)
        obj._config = RiskConfig()
        obj._db = MagicMock()
        return obj

    def test_cash_zero_returns_zero(self):
        """cash=0이면 0 반환 (is not None 조건으로 이미 수정됨)."""
        from core.risk_guard import RiskGuard
        guard = self._make_guard()
        summary = {"cash": 0, "total_asset": 30_000_000}
        result = RiskGuard._get_cash(guard, summary)
        assert result == 0, (
            f"cash=0 -> 0 반환 기대. 실제: {result}. "
            "버그: initial_capital({}) 반환시 falsy 조건 미수정.".format(guard._config.initial_capital)
        )

    def test_total_asset_zero_returns_zero(self):
        """total_asset=0이면 0 반환 (is not None 조건으로 이미 수정됨)."""
        from core.risk_guard import RiskGuard
        guard = self._make_guard()
        summary = {"cash": 5_000_000, "total_asset": 0}
        result = RiskGuard._get_total_asset(guard, summary)
        assert result == 0, f"total_asset=0 -> 0 반환 기대. 실제: {result}"

    def test_cash_none_summary_returns_initial_capital(self):
        from core.risk_guard import RiskGuard
        guard = self._make_guard()
        assert RiskGuard._get_cash(guard, None) == float(guard._config.initial_capital)

    def test_cash_positive_ok(self):
        from core.risk_guard import RiskGuard
        guard = self._make_guard()
        assert RiskGuard._get_cash(guard, {"cash": 5_000_000, "total_asset": 30_000_000}) == 5_000_000

    def test_total_asset_positive_ok(self):
        from core.risk_guard import RiskGuard
        guard = self._make_guard()
        assert RiskGuard._get_total_asset(guard, {"cash": 5_000_000, "total_asset": 28_000_000}) == 28_000_000

    def test_falsy_bug_allows_buy_with_zero_cash(self):
        from core.risk_guard import RiskGuard
        from config.settings import RiskConfig
        guard = object.__new__(RiskGuard)
        guard._config = RiskConfig()
        db = MagicMock()
        db.get_weekly_pnl_pct.return_value = 0.0
        db.get_portfolio.return_value = []
        db.get_daily_summary.return_value = {"cash": 0, "total_asset": 30_000_000}
        guard._db = db
        watchlist = [{"stock_code": "005930", "stock_name": "Samsung", "action": "BUY", "position_pct": 0.20}]
        result = RiskGuard.validate_watchlist(guard, watchlist)
        approved_codes = [t["stock_code"] for t in result.approved_trades]
        # validate_watchlist 설계: 잔고 경고는 추가하되 차단 안 함 (워치리스트 레벨)
        # 실제 잔고 차단은 _validate_single_trade (validate_trades)에서 수행
        # cash=0이면 warnings에 경고가 추가되어야 함
        assert result.warnings, (
            "cash=0일 때 validate_watchlist에서 경고 메시지가 있어야 함"
        )
        # 잔고 부족 관련 경고 내용 확인
        cash_warning = any("현금" in w or "비중" in w for w in result.warnings)
        assert cash_warning, (
            f"cash=0 관련 경고 기대. 실제 경고: {result.warnings}"
        )


class TestWeeklyPnlCalculation:

    def test_simple_sum_minus3_times_2(self):
        assert sum([-0.03, -0.03]) == pytest.approx(-0.06, abs=1e-9)

    def test_compound_minus3_times_2(self):
        compound = (0.97 * 0.97) - 1
        assert compound == pytest.approx(-0.0591, abs=0.0001)

    def test_simple_more_conservative_near_soft_limit(self):
        simple = sum([-0.02] * 4)
        compound = (0.98 ** 4) - 1
        soft_limit = -0.08
        assert simple <= soft_limit
        assert compound > soft_limit

    def test_simple_vs_compound_diff_under_1pct(self):
        simple = sum([-0.02] * 4)
        compound = (0.98 ** 4) - 1
        assert abs(simple - compound) < 0.01


class TestTrailingStopExactBoundary:

    def _check(self, avg, high, cur):
        from core.risk_guard import RiskGuard
        from config.settings import RiskConfig
        obj = object.__new__(RiskGuard)
        obj._config = RiskConfig()
        obj._db = MagicMock()
        return RiskGuard.check_trailing_stop(obj, {
            "stock_code": "005930", "stock_name": "Samsung",
            "avg_price": avg, "highest_price": high, "current_price": cur,
        })

    def test_exactly_10pct_profit_triggers(self):
        result = self._check(10_000, 11_000, 9_900)
        assert result is not None
        assert result["trailing_pct_used"] == pytest.approx(0.10)

    def test_999_pct_profit_no_trigger(self):
        result = self._check(10_000, 10_999, 9_000)
        assert result is None


class TestDetermineRegimeSentiment:

    def _determine(self, trend, vix=25, fear_greed=50):
        from core.quant_engine import QuantEngine
        engine = QuantEngine()
        vol_level = engine._classify_volatility([], vix)
        return engine._determine_regime(trend, vol_level, fear_greed)

    def test_bull_high_fear_greed_no_upgrade(self):
        from core.quant_engine import MarketRegime
        assert self._determine("up", fear_greed=85) == MarketRegime.BULL

    def test_sideways_high_fear_greed_upgrades(self):
        from core.quant_engine import MarketRegime
        assert self._determine("neutral", fear_greed=85) == MarketRegime.BULL

    def test_strong_bull_low_fear_greed_downgraded(self):
        from core.quant_engine import MarketRegime
        assert self._determine("strong_up", fear_greed=15) == MarketRegime.BULL

    def test_bear_low_fear_greed_stays_bear(self):
        from core.quant_engine import MarketRegime
        assert self._determine("down", fear_greed=15) == MarketRegime.BEAR


class TestSectorEtfRet7dIndex:

    def test_minus6_is_5_trading_days_ago(self):
        closes = [10, 11, 12, 13, 14, 15, 16, 17]
        assert closes[-6] == 12
        assert closes[-1] / closes[-6] - 1 == pytest.approx(17/12 - 1, abs=1e-9)

    def test_minus6_means_5_intervals(self):
        closes = list(range(10, 20))
        assert closes.index(closes[-1]) - closes.index(closes[-6]) == 5

    def test_7td_would_use_minus8(self):
        closes = list(range(1, 11))
        ret_5td = closes[-1] / closes[-6] - 1
        ret_7td = closes[-1] / closes[-8] - 1
        assert abs(ret_5td - ret_7td) > 0.1
