"""네트워크 재시도 및 연결 확인 유틸리티"""
import logging
import socket
import time
from functools import wraps

import httpx

logger = logging.getLogger(__name__)

# 연결 확인용 호스트 목록 (순서대로 시도)
CONNECTIVITY_HOSTS = [
    ("8.8.8.8", 53),         # Google DNS
    ("1.1.1.1", 53),         # Cloudflare DNS
    ("208.67.222.222", 53),  # OpenDNS
]


def check_internet(timeout: float = 3.0) -> bool:
    """인터넷 연결 상태 확인 (DNS 포트로 TCP 연결 시도)"""
    for host, port in CONNECTIVITY_HOSTS:
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
            sock.close()
            return True
        except (socket.timeout, OSError):
            continue
    return False


def wait_for_internet(
    check_interval: int = 10,
    max_wait: int = 600,
    on_waiting: callable = None,
) -> bool:
    """인터넷 연결이 복구될 때까지 대기

    Args:
        check_interval: 확인 간격 (초)
        max_wait: 최대 대기 시간 (초). 0이면 무제한
        on_waiting: 대기 중 호출되는 콜백 (경과 시간 전달)

    Returns:
        True: 연결 복구됨, False: 최대 대기 시간 초과
    """
    if check_internet():
        return True

    logger.warning("[네트워크] 인터넷 연결 끊김 - 복구 대기 중...")
    elapsed = 0

    while max_wait == 0 or elapsed < max_wait:
        time.sleep(check_interval)
        elapsed += check_interval

        if on_waiting:
            on_waiting(elapsed)

        if check_internet():
            logger.info("[네트워크] 인터넷 연결 복구됨 (%d초 후)", elapsed)
            return True

        logger.debug("[네트워크] 아직 연결 안 됨... %d초 경과", elapsed)

    logger.error("[네트워크] 최대 대기 시간 %d초 초과 - 연결 복구 실패", max_wait)
    return False


def _is_retryable(e: Exception) -> bool:
    """네트워크/연결 관련 일시 오류만 판별 (영구 오류는 즉시 raise).

    httpx.HTTPStatusError는 응답이 도달한 후의 HTTP 상태 오류이므로
    5xx (서버 일시 오류) 만 retry하고, 4xx (클라이언트 측 영구 오류, 토큰 만료
    401·잘못된 파라미터 400·권한 없음 403 등) 는 즉시 raise한다.
    httpx.RequestError 계열(ConnectError, ReadTimeout, RemoteProtocolError 등)
    은 진짜 네트워크 오류이므로 retry 대상이다.
    """
    # 표준 라이브러리 네트워크 예외
    if isinstance(e, (ConnectionError, TimeoutError, OSError, socket.timeout)):
        return True

    # httpx: 5xx만 retry, 4xx는 영구 오류로 즉시 raise
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code >= 500

    # httpx: 진짜 네트워크 오류 (ConnectError/ReadTimeout/RemoteProtocolError 등)
    if isinstance(e, httpx.RequestError):
        return True

    # 기타 서드파티: 클래스명에 connect/timeout/socket 키워드만 매칭
    # (모듈명 매칭은 httpx.InvalidURL 등 영구 오류까지 잡아서 폐기)
    type_name = type(e).__name__.lower()
    network_keywords = ("connect", "timeout", "socket")
    return any(kw in type_name for kw in network_keywords)


def retry_on_network_error(
    max_retries: int = 3,
    base_delay: float = 5.0,
    max_delay: float = 60.0,
    wait_for_connection: bool = True,
    max_connection_wait: int = 300,
):
    """네트워크 오류 시 지수 백오프 재시도 데코레이터

    Args:
        max_retries: 최대 재시도 횟수
        base_delay: 기본 대기 시간 (초)
        max_delay: 최대 대기 시간 (초)
        wait_for_connection: 재시도 전 인터넷 연결 대기 여부
        max_connection_wait: 인터넷 연결 최대 대기 시간 (초)
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            last_error = None

            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    # 네트워크 관련 예외만 재시도 (나머지는 즉시 raise)
                    if not _is_retryable(e):
                        raise
                    last_error = e
                    if attempt == max_retries:
                        break

                    delay = min(base_delay * (2 ** attempt), max_delay)
                    logger.warning(
                        "[재시도] %s 실패 (시도 %d/%d): %s - %s초 후 재시도",
                        func.__name__, attempt + 1, max_retries + 1,
                        e, delay,
                    )

                    if wait_for_connection:
                        if not wait_for_internet(
                            max_wait=max_connection_wait,
                        ):
                            logger.error("[재시도] 인터넷 복구 실패 - 중단")
                            break
                        time.sleep(delay)
                    else:
                        time.sleep(delay)

            logger.error(
                "[재시도] %s 최종 실패 (%d회 시도): %s",
                func.__name__, max_retries + 1, last_error,
            )
            raise last_error

        return wrapper
    return decorator
