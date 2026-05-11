"""H 옵션 — ATR 계산 (Wilder smoothing) + trailing 조정 함수 테스트"""
import sys

import pytest

sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")

from core.atr_calculator import (
    ATR_STALE_DAYS,
    ATR_TRAILING_CAP,
    ATR_TRAILING_MULTIPLIER,
    DEFAULT_PERIOD,
    adjust_trailing_pct,
    compute_atr,
    compute_atr_ratio,
)


def _make_prices(daily: list[tuple[float, float, float]]) -> list[dict]:
    """편의 함수 — [(high, low, close), ...] → 일봉 dict 리스트 (시간순)"""
    return [
        {"date": f"2026-04-{i+1:02d}", "open": c, "high": h, "low": low, "close": c, "volume": 0}
        for i, (h, low, c) in enumerate(daily)
    ]


class TestComputeAtrDataInsufficient:
    """데이터 부족 시 0.0 반환"""

    def test_empty_prices(self):
        assert compute_atr([]) == 0.0

    def test_less_than_period_plus_one(self):
        # period=14 일 때 14일치만 있으면 TR 시리즈가 13개 → period 미만
        prices = _make_prices([(100, 90, 95)] * 14)
        assert compute_atr(prices, period=14) == 0.0

    def test_exactly_period_plus_one_is_sufficient(self):
        # 15일치면 TR 시리즈 14개 → 계산 가능 (단순 평균)
        prices = _make_prices([(100, 90, 95)] * 15)
        atr = compute_atr(prices, period=14)
        assert atr > 0  # 계산 성공

    def test_zero_or_negative_period(self):
        prices = _make_prices([(100, 90, 95)] * 20)
        assert compute_atr(prices, period=0) == 0.0
        assert compute_atr(prices, period=-1) == 0.0


class TestComputeAtrCorruptedData:
    """손상 데이터 방어 — 0/음수/역전된 high/low 등"""

    def test_zero_high(self):
        prices = _make_prices([(100, 90, 95)] * 20)
        prices[15]["high"] = 0  # 손상
        assert compute_atr(prices) == 0.0

    def test_zero_close(self):
        prices = _make_prices([(100, 90, 95)] * 20)
        prices[14]["close"] = 0  # prev_close 가 될 일봉 손상
        assert compute_atr(prices) == 0.0

    def test_high_below_low(self):
        prices = _make_prices([(100, 90, 95)] * 20)
        prices[16]["high"] = 80
        prices[16]["low"] = 90  # high < low
        assert compute_atr(prices) == 0.0


class TestComputeAtrWilderSmoothing:
    """Wilder 평활화 정확성 검증"""

    def test_constant_range_constant_atr(self):
        """매일 같은 폭(10원) → ATR 도 약 10원 근처"""
        # high=100, low=90, close=95. 다음날 prev_close=95, range=10, |high-95|=5, |low-95|=5 → TR=10
        prices = _make_prices([(100, 90, 95)] * 20)
        atr = compute_atr(prices, period=14)
        assert 9.5 < atr < 10.5  # ~10

    def test_known_value_simple_average_phase(self):
        """첫 14일 단순 평균 — 알려진 데이터셋"""
        # TR 시리즈가 정확히 [10,10,10,...,10] (14개) 이면 ATR=10
        prices = _make_prices([(100, 90, 95)] * 15)  # 15일 → TR 14개
        atr = compute_atr(prices, period=14)
        assert atr == pytest.approx(10.0, abs=0.1)

    def test_smoothing_dampens_spike(self):
        """평활화가 단발 스파이크 영향 약화 — TR 100 한 번이 ATR 에 1/14 만 반영"""
        prices = _make_prices([(100, 90, 95)] * 14 + [(150, 50, 95)])  # 마지막 TR=100
        # 첫 14일 단순 평균 후 마지막 TR=100 한 번 Wilder smoothing
        # 첫 14 평균: 10. 이후 마지막은 14 평균에 포함되어 (10+...+100)/14 ≈ 16.4
        # 그러나 15일치라 첫 13 평균(=10) 후 14번째 TR=100 으로 단순평균 시점에 포함됨
        atr = compute_atr(prices, period=14)
        # TR 시리즈 = [10]*13 + [100] → 단순 평균 = (130+100)/14 ≈ 16.4
        assert 15 < atr < 18


class TestComputeAtrRatio:
    """atr/current_price 비율 계산"""

    def test_normal_ratio(self):
        assert compute_atr_ratio(1500, 25_000) == pytest.approx(0.06, abs=0.001)

    def test_zero_atr(self):
        assert compute_atr_ratio(0, 25_000) == 0.0

    def test_negative_atr(self):
        assert compute_atr_ratio(-100, 25_000) == 0.0

    def test_zero_current_price(self):
        assert compute_atr_ratio(1500, 0) == 0.0


class TestAdjustTrailingPct:
    """ATR 기반 trailing_pct 조정 — base 우선/ATR 우선/상한 캡"""

    def test_low_volatility_keeps_base(self):
        """삼성전자급 — base 8%, ATR 1.7% × 1.5 = 2.55% → base 우선"""
        result = adjust_trailing_pct(base_trailing_pct=0.08, atr_ratio=0.017)
        assert result == 0.08

    def test_high_volatility_expands_to_atr(self):
        """코스닥 테마주 — base 8%, ATR 6% × 1.5 = 9% → ATR 우선"""
        result = adjust_trailing_pct(base_trailing_pct=0.08, atr_ratio=0.06)
        assert result == pytest.approx(0.09, abs=0.001)

    def test_extreme_volatility_capped_at_15pct(self):
        """매우 큰 변동성 — ATR 12% × 1.5 = 18% → 15% 상한 캡"""
        result = adjust_trailing_pct(base_trailing_pct=0.08, atr_ratio=0.12)
        assert result == 0.15

    def test_no_atr_ratio_returns_base(self):
        """atr_ratio 0 — base 그대로"""
        result = adjust_trailing_pct(base_trailing_pct=0.10, atr_ratio=0.0)
        assert result == 0.10

    def test_negative_atr_ratio_treated_as_zero(self):
        """방어적 — 음수 atr_ratio 는 0 으로 취급"""
        result = adjust_trailing_pct(base_trailing_pct=0.10, atr_ratio=-0.05)
        assert result == 0.10

    def test_base_exceeds_cap_still_capped(self):
        """base 자체가 0.20 이라도 상한 0.15"""
        result = adjust_trailing_pct(base_trailing_pct=0.20, atr_ratio=0.0)
        assert result == 0.15

    def test_atr_ratio_below_base(self):
        """ATR 가 base 보다 작으면 base 우선"""
        result = adjust_trailing_pct(base_trailing_pct=0.10, atr_ratio=0.03)
        assert result == 0.10


class TestConstants:
    """파라미터 상수 회귀 방지"""

    def test_default_period(self):
        assert DEFAULT_PERIOD == 14

    def test_multiplier(self):
        assert ATR_TRAILING_MULTIPLIER == 1.5

    def test_cap(self):
        assert ATR_TRAILING_CAP == 0.15

    def test_stale_days(self):
        assert ATR_STALE_DAYS == 7
