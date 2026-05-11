"""G 옵션 (고점 확정 메커니즘) — compute_g_logic 순수 함수 테스트"""
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")

from core.price_tracker import (
    CONFIRMATION_MINUTES,
    TOLERANCE,
    compute_g_logic,
)


def _now(minute_offset: int = 0) -> datetime:
    """테스트 기준 시각 — 2026-05-08 10:00:00 + offset 분"""
    return datetime(2026, 5, 8, 10, 0, 0) + timedelta(minutes=minute_offset)


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


class TestCase1NoTentative:
    """케이스 1 — tentative_high 가 없는 상태"""

    def test_new_high_above_existing_starts_candidate(self):
        """현재가 > highest_price → 새 후보 시작 (highest 는 그대로)"""
        result = compute_g_logic(
            current_price=11_500,
            highest_price=11_000,
            tentative_high=None,
            tentative_high_at=None,
            now=_now(),
        )
        assert result.tentative_high == 11_500
        assert result.tentative_high_at == _fmt(_now())
        assert result.highest_price == 11_000  # 아직 승격 안 됨

    def test_below_existing_high_no_change(self):
        """현재가 <= highest_price → 갱신 없음"""
        result = compute_g_logic(
            current_price=10_500,
            highest_price=11_000,
            tentative_high=None,
            tentative_high_at=None,
            now=_now(),
        )
        assert result.tentative_high is None
        assert result.tentative_high_at is None
        assert result.highest_price == 11_000

    def test_first_ever_price_with_zero_highest(self):
        """매수 직후 highest_price 가 0/NULL 인 경우 — 새 후보 시작"""
        result = compute_g_logic(
            current_price=10_000,
            highest_price=None,
            tentative_high=None,
            tentative_high_at=None,
            now=_now(),
        )
        assert result.tentative_high == 10_000
        assert result.tentative_high_at == _fmt(_now())
        assert result.highest_price == 0


class TestCase2HigherPriceUpdatesCandidate:
    """케이스 2 — 더 높은 새 가격이 들어오면 후보 갱신 (시작 시각은 유지)"""

    def test_higher_price_updates_value_keeps_start_time(self):
        start_time = _fmt(_now())
        # 2분 뒤 더 높은 가격
        result = compute_g_logic(
            current_price=11_800,
            highest_price=10_000,
            tentative_high=11_500,
            tentative_high_at=start_time,
            now=_now(minute_offset=2),
        )
        assert result.tentative_high == 11_800
        # 시작 시각은 유지 — N분 검증의 기준점은 후보 시리즈가 시작된 시각
        assert result.tentative_high_at == start_time
        assert result.highest_price == 10_000  # 아직 승격 전


class TestCase3DropBelowToleranceDiscards:
    """케이스 3 — tentative_high 의 TOLERANCE 미만으로 떨어지면 폐기"""

    def test_drop_below_tolerance_discards(self):
        """11,800 의 97% = 11,446. 11,400 으로 떨어지면 폐기"""
        result = compute_g_logic(
            current_price=11_400,
            highest_price=10_000,
            tentative_high=11_800,
            tentative_high_at=_fmt(_now()),
            now=_now(minute_offset=1),
        )
        assert result.tentative_high is None
        assert result.tentative_high_at is None
        assert result.highest_price == 10_000

    def test_exactly_at_tolerance_keeps_candidate(self):
        """경계값 — TOLERANCE 와 정확히 같으면 폐기 안 함 (strict less than 기준)"""
        # 11,800 * 0.97 = 11,446
        result = compute_g_logic(
            current_price=11_446,
            highest_price=10_000,
            tentative_high=11_800,
            tentative_high_at=_fmt(_now()),
            now=_now(minute_offset=1),
        )
        assert result.tentative_high == 11_800  # 유지


class TestCase4PromotionAfterConfirmation:
    """케이스 4 — N분 이상 유지되면 highest_price 로 승격"""

    def test_promotes_after_5_minutes(self):
        start_time = _fmt(_now())
        result = compute_g_logic(
            current_price=11_700,  # 11,800 의 97% 위에서 유지
            highest_price=10_000,
            tentative_high=11_800,
            tentative_high_at=start_time,
            now=_now(minute_offset=CONFIRMATION_MINUTES),
        )
        assert result.highest_price == 11_800  # 승격
        assert result.tentative_high is None  # 후보 해소
        assert result.tentative_high_at is None

    def test_not_promoted_before_5_minutes(self):
        start_time = _fmt(_now())
        result = compute_g_logic(
            current_price=11_700,
            highest_price=10_000,
            tentative_high=11_800,
            tentative_high_at=start_time,
            now=_now(minute_offset=CONFIRMATION_MINUTES - 1),
        )
        assert result.highest_price == 10_000  # 아직 승격 안 됨
        assert result.tentative_high == 11_800  # 유지
        assert result.tentative_high_at == start_time

    def test_promotion_does_not_regress_highest(self):
        """이미 더 큰 highest_price 가 있으면 승격해도 그 값 유지 (방어적)"""
        result = compute_g_logic(
            current_price=11_700,
            highest_price=12_000,  # 이미 더 높음
            tentative_high=11_800,  # 이건 더 낮음
            tentative_high_at=_fmt(_now()),
            now=_now(minute_offset=CONFIRMATION_MINUTES + 1),
        )
        assert result.highest_price == 12_000  # 기존 값 유지


class TestCase5HoldDuringWindow:
    """케이스 5 — 검증 윈도우 안에서 임계 위에 머무는 경우 유지"""

    def test_keeps_candidate_within_window(self):
        start_time = _fmt(_now())
        result = compute_g_logic(
            current_price=11_500,  # 11,800 의 97% 위
            highest_price=10_000,
            tentative_high=11_800,
            tentative_high_at=start_time,
            now=_now(minute_offset=2),
        )
        assert result.tentative_high == 11_800
        assert result.tentative_high_at == start_time
        assert result.highest_price == 10_000


class TestRobustness:
    """엣지케이스 — 손상된 입력, 0/None 가격 등"""

    def test_corrupted_timestamp_resets_to_new_candidate(self):
        """tentative_high_at 파싱 실패 시 — 후보를 폐기하고 새로 시작"""
        result = compute_g_logic(
            current_price=11_500,
            highest_price=10_000,
            tentative_high=11_300,
            tentative_high_at="invalid-timestamp",
            now=_now(),
        )
        # 현재가가 highest 위라 새 후보 시작
        assert result.tentative_high == 11_500
        assert result.tentative_high_at == _fmt(_now())

    def test_corrupted_timestamp_below_highest_clears(self):
        """timestamp 손상 + 현재가 <= highest → 후보 폐기"""
        result = compute_g_logic(
            current_price=9_500,
            highest_price=10_000,
            tentative_high=11_300,
            tentative_high_at="invalid",
            now=_now(),
        )
        assert result.tentative_high is None
        assert result.highest_price == 10_000

    def test_zero_or_none_highest_treated_as_zero(self):
        """highest_price=None 일 때 새 후보가 정상 시작"""
        result = compute_g_logic(
            current_price=10_000,
            highest_price=0,
            tentative_high=None,
            tentative_high_at=None,
            now=_now(),
        )
        assert result.tentative_high == 10_000


class TestSpikeScenario:
    """통합 시나리오 — 단발 스파이크 + 안정 추세"""

    def test_spike_followed_by_normalization_then_real_high(self):
        """09:15 스파이크 후 정상화, 13:00 진짜 안정 고점 도달 시나리오"""
        avg = 10_000
        highest = 10_500  # 시초가가 이미 +5% 였다고 가정

        # 1. 09:00 → 새 후보 없음 (현재가 = 시초가)
        r = compute_g_logic(
            current_price=10_500, highest_price=highest,
            tentative_high=None, tentative_high_at=None,
            now=datetime(2026, 5, 8, 9, 0),
        )
        assert r.tentative_high is None

        # 2. 09:15 → 스파이크! 11,800 후보 시작
        r = compute_g_logic(
            current_price=11_800, highest_price=highest,
            tentative_high=None, tentative_high_at=None,
            now=datetime(2026, 5, 8, 9, 15),
        )
        assert r.tentative_high == 11_800
        tentative_at = r.tentative_high_at
        assert r.highest_price == 10_500  # 아직 승격 전

        # 3. 09:20 → 10,900 (97% 미만 = 11,446) → 폐기
        r = compute_g_logic(
            current_price=10_900, highest_price=10_500,
            tentative_high=11_800, tentative_high_at=tentative_at,
            now=datetime(2026, 5, 8, 9, 20),
        )
        assert r.tentative_high is None
        assert r.highest_price == 10_500  # 스파이크 무시됨

        # 4. 13:00 → 11,150 으로 새 후보 시작
        r = compute_g_logic(
            current_price=11_150, highest_price=10_500,
            tentative_high=None, tentative_high_at=None,
            now=datetime(2026, 5, 8, 13, 0),
        )
        assert r.tentative_high == 11_150
        tentative_at = r.tentative_high_at

        # 5. 13:05 → 11,200 으로 후보 갱신 (시각 유지)
        r = compute_g_logic(
            current_price=11_200, highest_price=10_500,
            tentative_high=11_150, tentative_high_at=tentative_at,
            now=datetime(2026, 5, 8, 13, 5),
        )
        assert r.tentative_high == 11_200
        assert r.tentative_high_at == tentative_at  # 시작 시각 유지

        # 6. 13:05+5분 (=13:10) → 5분 검증 충족, 11,180 으로 임계 위 유지 → 승격
        r = compute_g_logic(
            current_price=11_180, highest_price=10_500,
            tentative_high=11_200, tentative_high_at=tentative_at,
            now=datetime(2026, 5, 8, 13, 10),
        )
        assert r.highest_price == 11_200  # 승격됨!
        assert r.tentative_high is None


class TestConstants:
    """G 파라미터 상수 검증 (회귀 방지)"""

    def test_confirmation_window(self):
        assert CONFIRMATION_MINUTES == 5

    def test_tolerance_threshold(self):
        assert TOLERANCE == 0.97
