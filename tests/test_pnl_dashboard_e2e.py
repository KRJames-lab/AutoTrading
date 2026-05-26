"""PnlDashboardAgent E2E 테스트 — HTTP 서버 모델 (intraday/monitor 통합 제거 후)

5/26 사용자 결정으로 monitor 사이클의 자동 generate 가 제거됨. 그 대신
scripts/pnl_dashboard_server.py 가 브라우저 새로고침 시점에 render_html() 호출.
TestUpdatePnlDashboard (monitor 통합) 는 기능 자체가 사라져 삭제.

남은 검증:
- 30일치 daily_summary 시드 후 render_html() 가 2초 이내
"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.database import Database


class TestPerformance(unittest.TestCase):
    """30일 daily_summary 시드 후 render_html() 시간 측정"""

    def setUp(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self._db_path = tmp.name
        self.db = Database(self._db_path)
        for d in range(30):
            self.db.save_daily_summary({
                "date": f"2026-04-{d+1:02d}",
                "total_asset": 30_000_000 + d * 10_000,
                "cash": 6_000_000,
                "stock_value": 24_000_000 + d * 10_000,
                "daily_pnl": None,
                "daily_pnl_pct": 0.001 * (1 if d % 2 == 0 else -1),
                "total_pnl": None,
                "total_pnl_pct": 0.0,
                "trades_count": 0,
                "report_path": None,
            })

        from agents.executors.pnl_dashboard import PnlDashboardAgent
        self.agent = PnlDashboardAgent(claude=MagicMock(), db=self.db)

    def tearDown(self):
        os.unlink(self._db_path)

    def test_render_html_under_2_seconds(self):
        """30일치 daily_summary 에서 render_html() 가 2초 이내 (HTTP 서버 응답 SLO)."""
        start = time.perf_counter()
        html = self.agent.render_html("2026-04-30")
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 2.0, f"render_html() 가 {elapsed:.3f}s 걸림 (목표 <2s)")
        # HTML 기본 마커
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("실시간 투자수익률 대시보드", html)


if __name__ == "__main__":
    unittest.main()
