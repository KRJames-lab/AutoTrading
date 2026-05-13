"""KIS_MODE 환경변수 기반 모드별 파라미터 중앙 매핑.

services/kis_api.py 의 _TR_IDS / _RATE_LIMITS 패턴을 KIS API 호출 이외
영역(긴급 매도가, 동시호가 갭 등)으로 확장한다. 모드 분기 항목 추가 시
demo/live 양쪽 동시 작성을 강제해 누락을 막는다.

사용 예:
    from config.mode_params import get_param
    discount = get_param("emergency_sell_discount")

KIS_MODE 누락 시 demo 로 fallback (조용히), 오타 시 demo fallback + WARNING
(kis_api.py 와 동일 정책으로 운영자가 인지 가능하도록).
"""
import logging
import os


logger = logging.getLogger(__name__)


_PARAMS = {
    "demo": {
        # 긴급 매도(손절/트레일링/서킷 브레이커) 지정가 할인율.
        # 현재가 × (1 - discount) 로 주문 → 데모는 -2% 로 체결 확실성 우선.
        "emergency_sell_discount": 0.02,
        # 동시호가/장중 매매 가격 갭 허용 (목표가 대비).
        # 데모는 5% 로 진입 기회 우선 (RiskConfig 기본값과 동일).
        "max_price_gap_pct": 0.05,
    },
    "live": {
        # 실전 슬리피지 최소화: -1% (현재가 × 0.99). 손절/트레일링이
        # 이미 -15% / -8% 발동 시점이라 추가 슬리피지를 최소화.
        "emergency_sell_discount": 0.01,
        # 실전 첫 발 보수적: 3% (운영 데이터 1~2주 누적 후 재튜닝).
        "max_price_gap_pct": 0.03,
    },
}


def get_mode() -> str:
    """현재 KIS_MODE 를 'demo' 또는 'live' 로 반환.

    누락 → 조용히 demo (default 안내).
    오타 → demo + WARNING (kis_api.py 와 동일 정책).
    """
    raw = os.getenv("KIS_MODE", "demo").strip().lower()
    if raw in ("demo", "live"):
        return raw
    if raw:  # 빈 문자열은 누락이므로 WARNING 불필요
        logger.warning(
            "[mode_params] KIS_MODE=%r 가 demo/live 가 아님 — demo 로 fallback", raw,
        )
    return "demo"


def get_param(key: str):
    """모드별 파라미터 조회. 존재하지 않는 키는 KeyError (의도된 fail-fast)."""
    return _PARAMS[get_mode()][key]
