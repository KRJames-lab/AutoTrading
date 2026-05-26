"""agents/executors/pnl_dashboard.py — generate() / HTML 렌더링 / 파일 저장 테스트 (Phase 3 smoke)

monitor 사이클에서 호출되는 generate() 가:
- HTML 파일을 생성한다
- 같은 경로에 덮어쓴다 (멱등)
- 빈 DB 일 때 '데이터 부족' 안내를 표시한다
- inline JSON 5종이 모두 유효한 JSON 이다 (Chart.js 호환)
- 5칸 KPI 카드가 모두 들어있다
"""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.database import Database


def _make_agent(reports_dir: Path):
    """REPORTS_DIR 을 임시 디렉토리로 patch 한 채 PnlDashboardAgent 생성"""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db = Database(tmp.name)
    claude = MagicMock()
    # patch 적용 후 import (모듈 로드 시점 캐싱 우회)
    with patch("agents.executors.pnl_dashboard.REPORTS_DIR", reports_dir):
        from agents.executors.pnl_dashboard import PnlDashboardAgent
        agent = PnlDashboardAgent(claude=claude, db=db)
    return agent, db, tmp.name


def _save_daily(db, date, total_asset, daily_pnl_pct=0.0, total_pnl_pct=0.0):
    db.save_daily_summary({
        "date": date,
        "total_asset": total_asset,
        "cash": total_asset * 0.2,
        "stock_value": total_asset * 0.8,
        "daily_pnl": None,
        "daily_pnl_pct": daily_pnl_pct,
        "total_pnl": None,
        "total_pnl_pct": total_pnl_pct,
        "trades_count": 0,
        "report_path": None,
    })


class TestDashboardGenerate(unittest.TestCase):
    """generate() 진입점 검증"""

    def setUp(self):
        self.reports_dir = Path(tempfile.mkdtemp(prefix="pnl_reports_"))
        self.agent, self.db, self.db_path = _make_agent(self.reports_dir)

    def tearDown(self):
        os.unlink(self.db_path)
        for f in self.reports_dir.glob("*"):
            f.unlink()
        self.reports_dir.rmdir()

    def test_generate_creates_html_file(self):
        with patch("agents.executors.pnl_dashboard.REPORTS_DIR", self.reports_dir):
            result = self.agent.generate()

        self.assertTrue(result.success)
        report_path = Path(result.data["report_path"])
        self.assertTrue(report_path.exists())
        self.assertEqual(report_path.name, "pnl_dashboard.html")
        # HTML 안의 핵심 마커
        html = report_path.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("실시간 투자수익률 대시보드", html)
        self.assertIn("chart.js", html.lower())  # Chart.js CDN 임베드 확인
        self.assertIn("<canvas", html)  # 캔버스 요소 1개 이상

    def test_generate_overwrites_existing(self):
        """같은 경로에 두 번 호출하면 두 번째 호출의 내용으로 덮어써져야 함"""
        with patch("agents.executors.pnl_dashboard.REPORTS_DIR", self.reports_dir):
            result1 = self.agent.generate()
            result2 = self.agent.generate()

        self.assertEqual(result1.data["report_path"], result2.data["report_path"])
        # 디렉토리 안에 html 파일은 1개만
        html_files = list(self.reports_dir.glob("*.html"))
        self.assertEqual(len(html_files), 1)

    def test_generate_first_day_shows_data_shortage(self):
        """daily_summary 가 1건만 있으면 has_enough_data=False → 안내 배너 표시"""
        _save_daily(self.db, "2026-05-22", 30_000_000)

        with patch("agents.executors.pnl_dashboard.REPORTS_DIR", self.reports_dir):
            self.agent.generate()

        html = (self.reports_dir / "pnl_dashboard.html").read_text(encoding="utf-8")
        self.assertIn("데이터 부족", html)
        self.assertIn("shortage-banner", html)

    def test_generate_chart_data_is_valid_json(self):
        """HTML 안에 inline 임베드된 JSON 4종이 모두 파싱 가능해야 함 (intraday 제거됨)"""
        _save_daily(self.db, "2026-05-21", 30_000_000, daily_pnl_pct=0.0)
        _save_daily(self.db, "2026-05-22", 30_300_000, daily_pnl_pct=0.01)

        with patch("agents.executors.pnl_dashboard.REPORTS_DIR", self.reports_dir):
            self.agent.generate()

        html = (self.reports_dir / "pnl_dashboard.html").read_text(encoding="utf-8")
        for var in ("DAILY", "MONTHLY", "YTD", "POSITION"):
            m = re.search(rf"const {var} = (\{{.*?\}});", html, re.DOTALL)
            self.assertIsNotNone(m, f"{var} JSON 변수 누락")
            try:
                json.loads(m.group(1))
            except json.JSONDecodeError as e:
                self.fail(f"{var} JSON 파싱 실패: {e}")

    def test_generate_kpi_card_has_5_slots(self):
        """KPI 카드 5칸 (총자산, 일, 월, 연, 누적) 모두 존재"""
        _save_daily(self.db, "2026-05-22", 30_000_000)

        with patch("agents.executors.pnl_dashboard.REPORTS_DIR", self.reports_dir):
            self.agent.generate()

        html = (self.reports_dir / "pnl_dashboard.html").read_text(encoding="utf-8")
        for label in ("총자산", "일 수익률", "월 수익률", "연 수익률", "누적 수익률"):
            self.assertIn(label, html, f"KPI 라벨 누락: {label}")

    def test_generate_has_filter_dropdowns_and_lookup_data(self):
        """드롭다운 2개 (연도/월) + KPI_LOOKUP/DAILY_ALL JSON 임베드 + KPI 카드 id"""
        _save_daily(self.db, "2026-04-30", 30_000_000, daily_pnl_pct=0.0)
        _save_daily(self.db, "2026-05-22", 31_500_000, daily_pnl_pct=0.005)

        with patch("agents.executors.pnl_dashboard.REPORTS_DIR", self.reports_dir):
            self.agent.generate()

        html = (self.reports_dir / "pnl_dashboard.html").read_text(encoding="utf-8")
        # 드롭다운 마크업
        self.assertIn('id="yearSelect"', html)
        self.assertIn('id="monthSelect"', html)
        # KPI 카드 id (드롭다운 변경 시 갱신 타겟)
        for elem_id in ("kpiMonthValue", "kpiMonthLabel", "kpiYearValue", "kpiYearLabel"):
            self.assertIn(f'id="{elem_id}"', html)
        # JS 임베드 변수
        self.assertIn("const KPI_LOOKUP", html)
        self.assertIn("const DAILY_ALL", html)
        # 핸들러 함수
        self.assertIn("setupFilterDropdowns", html)
        self.assertIn("updateKpiForSelection", html)


if __name__ == "__main__":
    unittest.main()
