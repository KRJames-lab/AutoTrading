"""pipeline._update_daily_summary 테스트.

B2 수정 이후 cash 역산은 services/kis_api.py 의 get_balance() 래퍼 내부에서 수행된다.
pipeline 은 get_balance() 가 이미 정제해 돌려준 cash 를 그대로 저장하는 역할만 한다.

원본 cash 편차 경고(이중계상 감지) 검증은 kis_api 레벨 테스트에서 다룬다.
"""
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")


def _make_pipeline():
    from pipeline import TradingPipeline
    from config.settings import AppConfig

    obj = object.__new__(TradingPipeline)
    obj._config = AppConfig()
    obj._db = MagicMock()
    obj._db.get_last_daily_summary_before.return_value = {
        "total_asset": 30_000_000,
    }
    obj._db.count_today_executions.return_value = 0
    return obj


class TestCashFromKisWrapper:
    """pipeline 은 kis_api.get_balance() 가 반환한 cash 를 그대로 저장한다."""

    def test_pipeline_saves_cash_as_returned_by_kis(self):
        from pipeline import TradingPipeline

        pipe = _make_pipeline()
        fake_kis = MagicMock()
        # get_balance 가 이미 역산한 가용 현금을 반환한다
        fake_kis.get_balance.return_value = {
            "cash": 9_365_119,        # max(0, total_asset - stock_value)
            "raw_cash": 19_709_475,   # 원본 dnca_tot_amt (참고용)
            "stock_value": 21_137_300,
            "total_asset": 30_502_419,
            "holdings": [],
        }

        with patch("services.kis_api.KISApiService.get_instance", return_value=fake_kis):
            TradingPipeline._update_daily_summary(pipe)

        saved = pipe._db.save_daily_summary.call_args[0][0]
        assert saved["total_asset"] == 30_502_419
        assert saved["stock_value"] == 21_137_300
        assert saved["cash"] == 9_365_119

    def test_pipeline_saves_zero_cash_when_kis_returned_zero(self):
        """stock > total 상태에서 kis_api 가 cash=0 을 반환하면 그대로 저장"""
        from pipeline import TradingPipeline

        pipe = _make_pipeline()
        fake_kis = MagicMock()
        fake_kis.get_balance.return_value = {
            "cash": 0,
            "raw_cash": 5_000_000,
            "stock_value": 35_000_000,
            "total_asset": 30_000_000,
            "holdings": [],
        }

        with patch("services.kis_api.KISApiService.get_instance", return_value=fake_kis):
            TradingPipeline._update_daily_summary(pipe)

        saved = pipe._db.save_daily_summary.call_args[0][0]
        assert saved["cash"] == 0


class TestFallbackPath:
    """KIS API 실패 시 pipeline 이 portfolio 기반으로 간이 계산한다."""

    def test_fallback_uses_prev_asset_minus_stock(self):
        from pipeline import TradingPipeline

        pipe = _make_pipeline()
        pipe._db.get_last_daily_summary_before.return_value = {"total_asset": 30_000_000}
        pipe._db.get_portfolio.return_value = [
            {"current_price": 100_000, "avg_price": 100_000, "quantity": 50},
        ]

        fake_kis = MagicMock()
        fake_kis.get_balance.return_value = {"error": "network timeout"}

        with patch("services.kis_api.KISApiService.get_instance", return_value=fake_kis):
            TradingPipeline._update_daily_summary(pipe)

        saved = pipe._db.save_daily_summary.call_args[0][0]
        assert saved["stock_value"] == 5_000_000
        assert saved["cash"] == 25_000_000
        assert saved["total_asset"] == 30_000_000

    def test_fallback_clamps_cash_to_zero_when_stock_exceeds_prev_asset(self):
        """fallback 경로에서 stock_value > prev_asset 이면 cash=0 클램프 (B안 H2)."""
        from pipeline import TradingPipeline

        pipe = _make_pipeline()
        pipe._db.get_last_daily_summary_before.return_value = {"total_asset": 30_000_000}
        pipe._db.get_portfolio.return_value = [
            # stock_value = 400_000 * 100 = 40_000_000 > prev_asset 30_000_000
            {"current_price": 400_000, "avg_price": 300_000, "quantity": 100},
        ]

        fake_kis = MagicMock()
        fake_kis.get_balance.return_value = {"error": "timeout"}

        with patch("services.kis_api.KISApiService.get_instance", return_value=fake_kis):
            TradingPipeline._update_daily_summary(pipe)

        saved = pipe._db.save_daily_summary.call_args[0][0]
        assert saved["cash"] == 0, (
            f"음수 cash 방지를 위해 max(0, prev - stock) 클램프 필요, got {saved['cash']}"
        )
