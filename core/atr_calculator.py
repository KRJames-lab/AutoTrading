"""H 옵션 — ATR(Average True Range) 변동성 계산 (Wilder smoothing)

종목별 일일 변동성을 정량화하여 트레일링 스탑 폭을 자동 적응시키기 위한 순수 함수.
변동성이 큰 종목은 정상 일중 흔들림에도 매도 트리거되지 않도록 보호 폭을 확장.

True Range (TR):
    TR_today = max(
        high_today - low_today,
        |high_today - close_yesterday|,
        |low_today - close_yesterday|,
    )

Wilder ATR (period=14):
    첫 14일: ATR_14 = sum(TR[0..13]) / 14
    이후: ATR_new = (ATR_prev × 13 + TR_today) / 14

설계 결정:
- period+1 일 미만 데이터 → 0.0 반환 (신규 상장 종목 fallback, 호출자가 base trailing 사용)
- close 가 0/음수인 일봉은 데이터 손상 → 0.0 반환
- 입력은 시간순(오래된 → 최신). KIS get_daily_prices 반환 형식과 일치
"""
from collections.abc import Sequence

# 표준 Wilder ATR 기간
DEFAULT_PERIOD = 14

# trailing_pct 결정 시 ATR 가중치 — ATR 의 1.5배가 최소 보장 폭
ATR_TRAILING_MULTIPLIER = 1.5

# trailing_pct 최종 상한 — 손절선(-15%)과 겹치지 않게
ATR_TRAILING_CAP = 0.15

# ATR 갱신 후 stale 판정 기간 (일) — 이 기간 초과 시 base trailing only
ATR_STALE_DAYS = 7


def compute_atr(prices: Sequence[dict], period: int = DEFAULT_PERIOD) -> float:
    """일봉 데이터로부터 Wilder ATR 계산.

    Args:
        prices: 시간순(오래된→최신) 일봉 dict 리스트. 각 dict 는 'high','low','close' 키 필수.
        period: ATR 계산 기간 (기본 14일 — Wilder 표준)

    Returns:
        ATR 값 (원화 절대값). 데이터 부족/손상 시 0.0.
    """
    if period < 1:
        return 0.0

    # period+1 일 미만이면 prev_close 가 1개도 안 생기므로 계산 불가
    if len(prices) < period + 1:
        return 0.0

    # True Range 시리즈 계산 (prices[i] 와 prices[i-1] 비교)
    trs: list[float] = []
    for i in range(1, len(prices)):
        today = prices[i]
        yesterday = prices[i - 1]

        high = today.get("high", 0)
        low = today.get("low", 0)
        prev_close = yesterday.get("close", 0)

        # 손상 데이터 방어
        if high <= 0 or low <= 0 or prev_close <= 0 or high < low:
            return 0.0

        tr = max(
            high - low,
            abs(high - prev_close),
            abs(low - prev_close),
        )
        trs.append(float(tr))

    if len(trs) < period:
        return 0.0

    # 첫 period 개 TR 의 단순 평균이 초기 ATR
    atr = sum(trs[:period]) / period

    # 이후 Wilder smoothing
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period

    return atr


def compute_atr_ratio(atr: float, current_price: float) -> float:
    """ATR 을 현재가로 나눈 비율 — trailing 적용 시 사용.

    Args:
        atr: compute_atr 결과 (원화)
        current_price: 현재가 (원화)

    Returns:
        atr/current_price (소수, 예: 0.06 = 6%). 입력 비정상 시 0.0.
    """
    if atr <= 0 or current_price <= 0:
        return 0.0
    return atr / current_price


def adjust_trailing_pct(
    base_trailing_pct: float,
    atr_ratio: float,
    multiplier: float = ATR_TRAILING_MULTIPLIER,
    cap: float = ATR_TRAILING_CAP,
) -> float:
    """ATR 기반 trailing_pct 보정.

    기본 trailing 과 ATR×multiplier 중 큰 값 → 상한 cap 으로 제한.
    변동성 작은 종목은 base 우선, 큰 종목은 ATR 우선으로 자동 적응.

    Args:
        base_trailing_pct: _TIERED_TRAILING 결과 (0.08, 0.10 등)
        atr_ratio: compute_atr_ratio 결과 (0 이면 base 그대로 반환)
        multiplier: ATR 가중치 (기본 1.5)
        cap: 최종 상한 (기본 0.15 — 손절선과 겹치지 않게)

    Returns:
        조정된 trailing_pct
    """
    if atr_ratio <= 0:
        return min(base_trailing_pct, cap)
    return min(max(base_trailing_pct, atr_ratio * multiplier), cap)
