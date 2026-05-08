"""core.retry._is_retryable 단위 테스트.

핵심 의도:
- httpx.HTTPStatusError는 5xx만 retry, 4xx는 영구 오류로 즉시 raise
- httpx.RequestError 계열(ConnectError/ReadTimeout 등)은 retry
- httpx.InvalidURL 등 영구 오류는 retry 안 함
- 표준 라이브러리 네트워크 예외(ConnectionError, TimeoutError 등)는 retry
- 무관한 예외(ValueError 등)는 retry 안 함
"""
import socket
import unittest

import httpx

from core.retry import _is_retryable


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    """주어진 status code의 HTTPStatusError를 만들어 반환."""
    req = httpx.Request("GET", "https://example.com")
    resp = httpx.Response(status_code, request=req)
    return httpx.HTTPStatusError(f"{status_code}", request=req, response=resp)


class TestIsRetryableHttpx5xxOnly(unittest.TestCase):
    """httpx.HTTPStatusError 분기: 5xx만 retry"""

    def test_500_internal_server_error_is_retryable(self):
        """500 → True (오늘 5/4에 본 KIS 서버 일시 장애 케이스)"""
        self.assertTrue(_is_retryable(_http_status_error(500)))

    def test_502_bad_gateway_is_retryable(self):
        """502 → True (게이트웨이 일시 장애)"""
        self.assertTrue(_is_retryable(_http_status_error(502)))

    def test_503_service_unavailable_is_retryable(self):
        """503 → True (서버 과부하 일시 장애)"""
        self.assertTrue(_is_retryable(_http_status_error(503)))


class TestIsRetryableHttpx4xxNotRetryable(unittest.TestCase):
    """httpx.HTTPStatusError 분기: 4xx는 영구 오류로 즉시 raise"""

    def test_400_bad_request_is_not_retryable(self):
        """400 → False (잘못된 파라미터, 재시도 무의미)"""
        self.assertFalse(_is_retryable(_http_status_error(400)))

    def test_401_unauthorized_is_not_retryable(self):
        """401 → False (토큰 만료/오설정, retry로 회복 불가)"""
        self.assertFalse(_is_retryable(_http_status_error(401)))

    def test_403_forbidden_is_not_retryable(self):
        """403 → False (권한 없음, 영구 오류)"""
        self.assertFalse(_is_retryable(_http_status_error(403)))

    def test_404_not_found_is_not_retryable(self):
        """404 → False (리소스 없음, 영구 오류)"""
        self.assertFalse(_is_retryable(_http_status_error(404)))


class TestIsRetryableHttpxRequestError(unittest.TestCase):
    """httpx.RequestError 계열 — 진짜 네트워크 오류는 retry"""

    def test_connect_error_is_retryable(self):
        """ConnectError → True (서버 연결 실패)"""
        self.assertTrue(_is_retryable(httpx.ConnectError("connection refused")))

    def test_read_timeout_is_retryable(self):
        """ReadTimeout → True (응답 지연)"""
        self.assertTrue(_is_retryable(httpx.ReadTimeout("read timeout")))

    def test_connect_timeout_is_retryable(self):
        """ConnectTimeout → True (연결 지연)"""
        self.assertTrue(_is_retryable(httpx.ConnectTimeout("connect timeout")))

    def test_remote_protocol_error_is_retryable(self):
        """RemoteProtocolError → True (서버가 끊은 연결)"""
        self.assertTrue(
            _is_retryable(httpx.RemoteProtocolError("remote disconnected"))
        )


class TestIsRetryableHttpxPermanentErrors(unittest.TestCase):
    """httpx 영구 오류 — retry 안 함"""

    def test_invalid_url_is_not_retryable(self):
        """InvalidURL → False (URL 자체가 잘못됨, retry해도 같은 결과).

        InvalidURL은 RequestError를 상속하지 않고 Exception 직속이므로
        isinstance 분기에 안 잡히고, 클래스명에도 connect/timeout/socket
        키워드가 없어 키워드 매칭에서도 제외 → 정확히 False.
        """
        self.assertFalse(_is_retryable(httpx.InvalidURL("invalid url")))


class TestIsRetryableStdlibExceptions(unittest.TestCase):
    """표준 라이브러리 네트워크 예외 — retry"""

    def test_connection_error_is_retryable(self):
        """ConnectionError → True"""
        self.assertTrue(_is_retryable(ConnectionError("connection lost")))

    def test_timeout_error_is_retryable(self):
        """TimeoutError → True"""
        self.assertTrue(_is_retryable(TimeoutError("timed out")))

    def test_os_error_is_retryable(self):
        """OSError → True (네트워크 I/O 실패 일반)"""
        self.assertTrue(_is_retryable(OSError("socket failure")))

    def test_socket_timeout_is_retryable(self):
        """socket.timeout → True"""
        self.assertTrue(_is_retryable(socket.timeout("socket timeout")))


class TestIsRetryableUnrelatedExceptions(unittest.TestCase):
    """무관한 예외 — retry 안 함"""

    def test_value_error_is_not_retryable(self):
        """ValueError → False (네트워크와 무관한 로직 오류)"""
        self.assertFalse(_is_retryable(ValueError("bad value")))

    def test_runtime_error_is_not_retryable(self):
        """RuntimeError → False"""
        self.assertFalse(_is_retryable(RuntimeError("runtime")))

    def test_key_error_is_not_retryable(self):
        """KeyError → False"""
        self.assertFalse(_is_retryable(KeyError("missing key")))


class TestIsRetryableKeywordMatching(unittest.TestCase):
    """클래스명 키워드 매칭 — connect/timeout/socket만 (httpx/requests 키워드 폐기)"""

    def test_class_with_connect_in_name_matches(self):
        """클래스명에 'Connect' 포함 시 True"""
        class CustomConnectError(Exception):
            pass
        self.assertTrue(_is_retryable(CustomConnectError("custom")))

    def test_class_with_timeout_in_name_matches(self):
        """클래스명에 'Timeout' 포함 시 True"""
        class CustomTimeoutError(Exception):
            pass
        self.assertTrue(_is_retryable(CustomTimeoutError("custom")))

    def test_arbitrary_module_no_longer_matches(self):
        """모듈명만 'httpx' 비슷해도 매칭되지 않음 (이전 버그 회귀 방지)"""
        # 클래스명에 키워드 없고, isinstance 분기에도 안 잡히는 일반 예외
        # → 이전엔 모듈명 매칭으로 True가 될 수 있었으나 이제 False
        class HttpxLikeError(Exception):
            """클래스명에 httpx 비슷해 보여도 키워드 매칭에서 제외"""
            pass
        # 클래스명 'httpxlikeerror' 안에 'connect'/'timeout'/'socket' 없음
        self.assertFalse(_is_retryable(HttpxLikeError("not network")))


if __name__ == "__main__":
    unittest.main()
