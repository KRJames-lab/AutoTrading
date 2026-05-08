"""정량 지표 수집 테스트 - _collect_quant_metrics() 반환 구조 및 계산 검증"""
import sys
import pytest
from unittest.mock import MagicMock

sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")


def _make_30_day_prices(close_value=10000):
    """22거래일 이상의 가짜 일봉 데이터 생성."""
    return [
        {
            "date": f"202601{i:02d}",
            "open": close_value,
            "high": close_value + 100,
            "low": close_value - 100,
            "close": close_value,
            "volume": 100_000,
        }
        for i in range(1, 31)
    ]


def _build_pipeline(daily_prices, investor_trends=None):
    """TradingPipeline의 내부 메서드만 테스트하기 위한 최소 객체 생성."""
    import importlib
    import pipeline as pl_mod

    obj = object.__new__(pl_mod.TradingPipeline)

    kis = MagicMock()
    kis.get_daily_prices.return_value = daily_prices
    if investor_trends is not None:
        kis.get_investor_trends.return_value = investor_trends
    else:
        kis.get_investor_trends.return_value = {
            "foreign_net": 0,
            "institution_net": 0,
        }

    object.__setattr__(obj, "_kis", kis)
    return obj


def _run(daily_prices, price_info=None, sector_data=None, investor_trends=None, theme_name=""):
    import pipeline as pl_mod
    obj = _build_pipeline(daily_prices, investor_trends)
    if price_info is None:
        price_info = {"000000": {"market_cap": 0}}
    if sector_data is None:
        sector_data = {}
    return pl_mod.TradingPipeline._collect_quant_metrics(obj, "000000", price_info, sector_data, theme_name)


class TestCollectQuantMetricsStructure:
    def test_required_keys_present(self):
        """반환 dict에 5개 필수 키가 모두 존재해야 한다."""
        prices = _make_30_day_prices()
        result = _run(prices, {"000000": {"market_cap": 100_000_000_000}})

        required = {"market_cap", "return_30d", "volume_ratio", "inst_foreign_net", "excess_return"}
        assert result is not None, "_collect_quant_metrics가 None 반환"
        missing = required - set(result.keys())
        assert not missing, f"반환 dict 누락 키: {missing}"

    def test_returns_none_when_kis_none(self):
        """KIS API가 None이면 None 반환."""
        import pipeline as pl_mod
        obj = _build_pipeline([])
        obj._kis = None
        result = pl_mod.TradingPipeline._collect_quant_metrics(obj, "000000", {}, {})
        assert result is None

    def test_returns_none_on_insufficient_prices(self):
        """일봉 6건 미만이면 None 반환."""
        prices = [
            {"date": "20260101", "open": 10000, "high": 10100, "low": 9900, "close": 10000, "volume": 100}
        ]
        result = _run(prices)
        assert result is None

    def test_returns_none_on_fewer_than_22_valid_closes(self):
        """유효(종가>0 AND 거래량>0) 종가가 22개 미만이면 None 반환."""
        prices = [
            {"date": f"20260{i:03d}", "open": 10000, "high": 10100, "low": 9900,
             "close": 0, "volume": 100}
            for i in range(1, 15)
        ]
        result = _run(prices)
        assert result is None


class TestCollectQuantMetricsValues:
    def test_market_cap_eok_passthrough(self):
        """market_cap은 이미 억원 단위 (KIS hts_avls) — 변환 없이 그대로 전달."""
        prices = _make_30_day_prices()
        result = _run(prices, {"000000": {"market_cap": 10000}})
        assert result is not None
        assert result["market_cap"] == pytest.approx(10000.0, abs=1.0)

    def test_market_cap_zero_when_missing_stock(self):
        """price_info에 종목코드가 없으면 market_cap=0."""
        prices = _make_30_day_prices()
        result = _run(prices, {"999999": {"market_cap": 999}})
        assert result is not None
        assert result["market_cap"] == 0

    def test_return_30d_calculation(self):
        """22거래일 수익률: 10000 → 11000 = +10%."""
        prices = [
            {"date": f"202601{i:02d}", "open": 10000, "high": 10100, "low": 9900,
             "close": 10000, "volume": 100_000}
            for i in range(1, 23)
        ]
        prices.append({
            "date": "20260123", "open": 11000, "high": 11100, "low": 10900,
            "close": 11000, "volume": 100_000
        })
        result = _run(prices, {"000000": {"market_cap": 0}})
        assert result is not None
        assert result["return_30d"] == pytest.approx(0.1, abs=0.001), (
            f"30일 수익률 오류: {result['return_30d']} (기대: 0.1)"
        )

    def test_inst_foreign_net_sums_both(self):
        """inst_foreign_net = foreign_net + institution_net."""
        prices = _make_30_day_prices()
        result = _run(
            prices, {"000000": {"market_cap": 0}}, {},
            investor_trends={"foreign_net": 3000, "institution_net": 1500, "individual_net": -4500},
        )
        assert result is not None
        assert result["inst_foreign_net"] == 4500

    def test_excess_return_no_sector(self):
        """섹터 데이터 없으면 excess_return == return_30d."""
        prices = _make_30_day_prices()
        result = _run(prices, {"000000": {"market_cap": 0}})
        assert result is not None
        assert result["excess_return"] == pytest.approx(result["return_30d"], abs=1e-9)

    def test_excess_return_with_related_sector(self):
        """테마명으로 관련 섹터 매칭 후 excess_return = return_30d - 관련 섹터 수익률."""
        prices = _make_30_day_prices()
        sector_data = {
            "091160": {"name": "반도체", "30d_return": 0.05},
            "305720": {"name": "2차전지", "30d_return": 0.12},
        }
        result = _run(prices, {"000000": {"market_cap": 0}}, sector_data, theme_name="HBM 반도체 투자")
        assert result is not None
        assert result["excess_return"] == pytest.approx(result["return_30d"] - 0.05, abs=1e-9)

    def test_excess_return_fallback_to_average(self):
        """테마명 매칭 실패 시 섹터 평균과 비교."""
        prices = _make_30_day_prices()
        sector_data = {
            "091160": {"name": "반도체", "30d_return": 0.05},
            "305720": {"name": "2차전지", "30d_return": 0.12},
        }
        result = _run(prices, {"000000": {"market_cap": 0}}, sector_data, theme_name="매칭 안 되는 테마")
        assert result is not None
        avg_sector = (0.05 + 0.12) / 2
        assert result["excess_return"] == pytest.approx(result["return_30d"] - avg_sector, abs=1e-9)


class TestCollectQuantMetricsEdgeCases:
    def test_investor_trends_exception_yields_zero(self):
        """get_investor_trends 예외 시 inst_foreign_net=0으로 graceful 처리."""
        import pipeline as pl_mod
        obj = _build_pipeline(_make_30_day_prices())
        obj._kis.get_investor_trends.side_effect = Exception("API 오류")
        result = pl_mod.TradingPipeline._collect_quant_metrics(
            obj, "000000", {"000000": {"market_cap": 0}}, {}
        )
        assert result is not None
        assert result["inst_foreign_net"] == 0

    def test_no_zero_division_on_zero_volume(self):
        """거래량=0 데이터는 valid_days에서 제외 — ZeroDivisionError 없어야 한다."""
        prices = [
            {"date": f"202601{i:02d}", "open": 10000, "high": 10100, "low": 9900,
             "close": 10000, "volume": 0}
            for i in range(1, 31)
        ]
        try:
            result = _run(prices)
            if result is not None:
                assert "volume_ratio" in result
        except ZeroDivisionError:
            pytest.fail("거래량 0일 때 ZeroDivisionError 발생")
