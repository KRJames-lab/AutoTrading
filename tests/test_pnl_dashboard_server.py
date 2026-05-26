"""scripts/pnl_dashboard_server.py — HTTP 핸들러 테스트.

PnlHandler 의 4개 분기 검증:
- GET / → 200, text/html, render_html 본문 포함
- GET /healthz → 200, body "ok"
- GET /unknown → 404
- render_html 예외 → 500, 본문 = "500 Internal Server Error" (exception 메시지 노출 X, B-HIGH H2)

scripts/ 가 패키지가 아니라 importlib.util 로 동적 로드.
"""
import importlib.util
import threading
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import MagicMock

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "pnl_dashboard_server.py"
_spec = importlib.util.spec_from_file_location("pnl_dashboard_server", SCRIPT_PATH)
server_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server_mod)


class TestPnlHandler(unittest.TestCase):
    """임시 HTTPServer 띄우고 urllib 로 실제 GET 호출 → 분기 검증."""

    def setUp(self):
        # _agent 를 mock 으로 — render_html 만 가짜 응답
        self.mock_agent = MagicMock()
        self.mock_agent.render_html.return_value = "<!DOCTYPE html><html><body>TEST_BODY</body></html>"
        server_mod._agent = self.mock_agent
        server_mod._db = MagicMock()  # _ensure_agent 가 None 체크만 함

        # 임시 포트 (0 = OS 자동 할당)
        self.httpd = HTTPServer(("localhost", 0), server_mod.PnlHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        # 다음 테스트에 영향 안 가도록 정리
        server_mod._agent = None
        server_mod._db = None

    def _url(self, path: str) -> str:
        return f"http://localhost:{self.port}{path}"

    def test_get_root_returns_200_with_html(self):
        with urllib.request.urlopen(self._url("/")) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Content-Type"], "text/html; charset=utf-8")
            body = r.read().decode("utf-8")
            self.assertIn("TEST_BODY", body)

    def test_healthz_returns_ok(self):
        with urllib.request.urlopen(self._url("/healthz")) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.read(), b"ok")

    def test_favicon_returns_204(self):
        with urllib.request.urlopen(self._url("/favicon.ico")) as r:
            self.assertEqual(r.status, 204)

    def test_unknown_path_returns_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self._url("/some/unknown/path"))
        self.assertEqual(ctx.exception.code, 404)

    def test_render_failure_returns_500_without_exception_leak(self):
        """B-HIGH H2 — render_html 예외 시 500 응답 본문에 exception 메시지 노출 X"""
        self.mock_agent.render_html.side_effect = RuntimeError("secret DB path /etc/secrets/trading.db")

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self._url("/"))
        self.assertEqual(ctx.exception.code, 500)
        body = ctx.exception.read().decode("utf-8")
        self.assertEqual(body, "500 Internal Server Error")
        # exception 메시지/경로/비밀이 클라이언트에 노출되지 않아야 함
        self.assertNotIn("secret", body)
        self.assertNotIn("/etc/", body)


if __name__ == "__main__":
    unittest.main()
