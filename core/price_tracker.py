"""G 옵션 — 고점 확정 메커니즘 (Confirmation Bar)

단발 스파이크가 portfolio.highest_price 를 오염시키는 문제를 막기 위한 순수 함수.
새 고점 후보를 tentative_high 에 임시 기록하고, N분 동안 일정 임계(현재가가 후보의
TOLERANCE 이상) 위에서 유지되면 정식 highest_price 로 승격한다.

설계 의도:
- highest_price 는 트레일링 스탑 발동 기준이므로 신뢰도가 매우 중요
- 일중 1분 미만의 스파이크가 highest_price 를 채우면 정상 변동성에도 매도 트리거됨
- 5분 검증 + 97% 임계 = 정상 추세에서 흔한 ±1~2% 흔들림은 허용, 3% 초과 하락은 폐기

5가지 분기:
1. 후보 없음 + 현재가 > highest_price → 새 후보 시작
2. 후보 있음 + 현재가 > tentative_high → 후보 갱신 (시작 시각은 유지)
3. 후보 있음 + 현재가 < tentative_high * TOLERANCE → 폐기
4. 후보 있음 + 후보가 N분 이상 유지됨 → highest_price 로 승격
5. 그 외 (후보 N분 유지 중, 임계 위에서 흔들림) → 유지
"""
from dataclasses import dataclass
from datetime import datetime

# G 파라미터 — 1분 주기 모니터링 기준
CONFIRMATION_MINUTES = 5    # tentative_high 가 5분 유지되면 highest_price 로 승격
TOLERANCE = 0.97            # tentative_high 의 97% 미만으로 떨어지면 폐기 (3% 폭 흔들림 허용)


@dataclass(frozen=True)
class GResult:
    """G 로직 결과 — 갱신할 portfolio 상태"""
    highest_price: float
    tentative_high: float | None
    tentative_high_at: str | None  # "YYYY-MM-DD HH:MM:SS" 형식 (DB TEXT 저장용)


def compute_g_logic(
    current_price: float,
    highest_price: float | None,
    tentative_high: float | None,
    tentative_high_at: str | None,
    now: datetime,
    confirmation_minutes: int = CONFIRMATION_MINUTES,
    tolerance: float = TOLERANCE,
) -> GResult:
    """G 옵션 로직 — 새 가격으로 tentative_high / highest_price 갱신.

    Args:
        current_price: 이번 사이클 KIS 조회 가격 (>0 보장. 0/error 는 호출자가 사전 필터)
        highest_price: 현재 확정 고점 (NULL 가능 — 첫 매수 직후)
        tentative_high: 현재 임시 고점 (NULL 가능 — 후보 없음 상태)
        tentative_high_at: tentative_high 가 처음 등장한 시각 (NULL 가능)
        now: 현재 시각 (datetime, naive 또는 aware 무관)
        confirmation_minutes: 유지 검증 기간 (기본 5분)
        tolerance: 유지 임계 비율 (기본 0.97)

    Returns:
        GResult — 다음 사이클에 저장할 상태
    """
    # 정규화: highest_price 가 NULL/0 인 경우 0 으로 처리 (비교 안전성)
    safe_highest = highest_price if (highest_price and highest_price > 0) else 0.0

    # 케이스 1: 후보 없음 상태
    if tentative_high is None or tentative_high <= 0:
        if current_price > safe_highest:
            # 새 후보 시작 — highest_price 는 그대로 (아직 확정 아님)
            return GResult(
                highest_price=safe_highest,
                tentative_high=current_price,
                tentative_high_at=_format(now),
            )
        # 현재가가 기존 highest 이하 → 갱신 없음
        return GResult(
            highest_price=safe_highest,
            tentative_high=None,
            tentative_high_at=None,
        )

    # 후보 있음 — 시각 파싱 (실패 시 보수적으로 폐기)
    started_at = _parse(tentative_high_at)
    if started_at is None:
        # 시각 정보 손상 — 후보 폐기 후 새 시작 검토
        if current_price > safe_highest:
            return GResult(
                highest_price=safe_highest,
                tentative_high=current_price,
                tentative_high_at=_format(now),
            )
        return GResult(
            highest_price=safe_highest,
            tentative_high=None,
            tentative_high_at=None,
        )

    # 케이스 2: 더 높은 새 가격 → 후보 갱신, 시작 시각은 유지
    if current_price > tentative_high:
        return GResult(
            highest_price=safe_highest,
            tentative_high=current_price,
            tentative_high_at=tentative_high_at,
        )

    # 케이스 3: 임계 미만으로 하락 → 후보 폐기
    if current_price < tentative_high * tolerance:
        return GResult(
            highest_price=safe_highest,
            tentative_high=None,
            tentative_high_at=None,
        )

    # 케이스 4: N분 이상 유지됨 → highest_price 로 승격
    elapsed_minutes = (now - started_at).total_seconds() / 60.0
    if elapsed_minutes >= confirmation_minutes:
        # 승격된 값이 기존 highest 보다 큰 경우에만 갱신 (방어적)
        new_highest = max(safe_highest, tentative_high)
        return GResult(
            highest_price=new_highest,
            tentative_high=None,
            tentative_high_at=None,
        )

    # 케이스 5: 유지 중 (임계 위에서 흔들림, N분 미충족)
    return GResult(
        highest_price=safe_highest,
        tentative_high=tentative_high,
        tentative_high_at=tentative_high_at,
    )


def _format(dt: datetime) -> str:
    """datetime → DB TEXT 형식"""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse(text: str | None) -> datetime | None:
    """DB TEXT → datetime (실패 시 None)"""
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
