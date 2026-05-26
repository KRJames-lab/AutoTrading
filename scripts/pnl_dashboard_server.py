"""실시간 PnL 대시보드 미니 HTTP 서버 (Python 표준 http.server, 외부 의존성 없음).

브라우저로 http://localhost:8888 접속/새로고침 시점마다 PnlDashboardAgent.render_html()
호출 → 그 순간 DB 데이터로 HTML 응답. monitor 사이클 부담 0.

실행:
  $ python scripts/pnl_dashboard_server.py
  $ python scripts/pnl_dashboard_server.py --port 9000
  $ python scripts/pnl_dashboard_server.py --host 0.0.0.0  # LAN 다른 기기에서 접근

종료: Ctrl+C

설계 메모:
- 매 GET / 마다 새 generate (DB 조회 + HTML 렌더링) → 사용자 새로고침 = 시점 데이터
- 단일 사용자 환경 가정 — 동시 요청 시 SQLite WAL 의 동시 읽기는 안전
- Agent / Database 는 모듈 로드 시 1회 초기화 (인스턴스 재사용)
- log_message 오버라이드로 access log 억제 (자동매매 main log 와 분리)
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# 프로젝트 루트를 sys.path 에 추가 (scripts/ 하위에서 직접 실행 가능하도록)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agents.executors.pnl_dashboard import PnlDashboardAgent  # noqa: E402
from config.settings import AppConfig  # noqa: E402
from core.database import Database  # noqa: E402

logger = logging.getLogger("pnl_dashboard_server")

# 모듈 전역 — main() 진입 시 eager init. lock 으로 ThreadingHTTPServer 전환 대비.
_db: Database | None = None
_agent: PnlDashboardAgent | None = None
_init_lock = threading.Lock()


def _ensure_agent() -> PnlDashboardAgent:
    """초기화 보장 — eager init 패턴이나 임시 호출에도 대비해 double-checked lock 유지.

    (메모리 패턴 #28: 싱글톤 race — ThreadingHTTPServer 로 교체되어도 안전)
    """
    global _db, _agent
    if _agent is None:
        with _init_lock:
            if _agent is None:
                _db = Database(AppConfig().db_path)
                _agent = PnlDashboardAgent(claude=None, db=_db)
    return _agent


class PnlHandler(BaseHTTPRequestHandler):
    """GET / 만 처리. 그 외 경로는 404."""

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._serve_dashboard()
        elif self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        elif self.path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Not Found — try /".encode("utf-8"))

    def _serve_dashboard(self):
        try:
            agent = _ensure_agent()
            today = datetime.now().strftime("%Y-%m-%d")
            html = agent.render_html(today)
        except Exception as exc:
            # 상세는 logger.exception 으로만 — 클라이언트 응답엔 노출하지 않음
            # (exception 메시지에 DB 경로/SQL 단편/환경변수 키 등이 들어갈 수 있음)
            logger.exception("PnL 대시보드 렌더링 실패: %s", exc)
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"500 Internal Server Error")
            return

        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # 브라우저 캐시 끔 — 새로고침마다 항상 시점 데이터
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        # access log 억제. 디버깅 필요 시 DEBUG 레벨로 logger 사용.
        logger.debug("%s - - %s", self.client_address[0], format % args)


def main():
    parser = argparse.ArgumentParser(description="PnL 대시보드 HTTP 서버")
    parser.add_argument("--host", default="localhost", help="바인드 호스트 (기본 localhost, LAN 공유는 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8888, help="포트 (기본 8888)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    # Windows cp949 콘솔 호환 위해 stdout 을 UTF-8 로 재설정 (가능한 경우)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

    # B1: localhost 외 바인드 시 LAN 노출 경고 (인증 없이 자산 정보 공개됨)
    if args.host not in ("localhost", "127.0.0.1"):
        print(
            "[WARN] LAN 노출 모드입니다 — 같은 네트워크의 다른 기기가 인증 없이 자산/포지션 정보에 접근 가능합니다.\n"
            "       실투자 계좌와 연결된 환경이라면 host=localhost 사용 권장.",
            file=sys.stderr,
        )

    # B2: eager init — 첫 요청 지연 + 부팅 시점 DB 오류 즉시 발견
    try:
        _ensure_agent()
    except Exception as e:
        print(f"[ERROR] PnL 대시보드 초기화 실패: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        httpd = HTTPServer((args.host, args.port), PnlHandler)
    except OSError as e:
        # B-LOW L1: 포트 충돌 친화 메시지 (Windows WSAEADDRINUSE=10048, POSIX EADDRINUSE=98)
        if getattr(e, "winerror", None) == 10048 or e.errno in (48, 98, 10048):
            print(
                f"[ERROR] 포트 {args.port} 이미 사용 중. --port 옵션으로 다른 포트 지정하세요.",
                file=sys.stderr,
            )
            sys.exit(1)
        raise

    url = f"http://{args.host}:{args.port}"
    print(f"PnL 대시보드 서버 시작 - {url}")
    print("브라우저에서 위 주소를 열면 새로고침마다 시점 데이터로 갱신됩니다. (Ctrl+C 로 종료)")

    # B3: SIGTERM 핸들러 — 서비스 관리자/Docker 등에서 깔끔하게 종료
    def _shutdown_handler(signum, _frame):
        # serve_forever 는 별도 스레드에서 shutdown 호출돼야 멈춤
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown_handler)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n종료 중...")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
