"""scripts/fix_daily_pnl_pct_buggy_days.py — 멱등성 + delta 백업 테스트.

검증:
- 첫 실행: buggy 행 fix + 원본 백업
- 두 번째 실행: problems=0 (no-op)
- 새 buggy 일자 추가 후 재실행: delta 백업으로 원본 보존 (B-MEDIUM M2)

scripts/ 가 패키지가 아니라 importlib.util 로 동적 로드.
print 의 한글이 cp949 콘솔에서 죽지 않도록 stdout 을 StringIO 로 redirect.
"""
import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from core.database import Database

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "fix_daily_pnl_pct_buggy_days.py"
_spec = importlib.util.spec_from_file_location("fix_buggy_days", SCRIPT_PATH)
fix_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fix_mod)


def _run_main(db) -> int:
    """print 출력 캡처 후 main(db) 호출."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        return fix_mod.main(db=db)


class TestFixIdempotent(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self.db_path = tmp.name
        self.db = Database(self.db_path)

    def tearDown(self):
        os.unlink(self.db_path)

    def _save_daily(self, date, total_asset, daily_pnl_pct):
        self.db.save_daily_summary({
            "date": date,
            "total_asset": total_asset,
            "cash": 0,
            "stock_value": total_asset,
            "daily_pnl": None,
            "daily_pnl_pct": daily_pnl_pct,
            "total_pnl": None,
            "total_pnl_pct": 0,
            "trades_count": 0,
            "report_path": None,
        })

    def test_first_run_fixes_buggy_data_and_backs_up_originals(self):
        """첫 실행 → buggy 행 fix + daily_summary_backup 에 원본 보존"""
        self._save_daily("2026-05-01", 30_000_000, 0.0)
        # buggy: stored=+0.5%, actual=+1% (차이 0.5%p > 0.3%p)
        self._save_daily("2026-05-02", 30_300_000, 0.005)

        rc = _run_main(self.db)
        self.assertEqual(rc, 0)

        fixed = self.db.get_daily_summary("2026-05-02")
        self.assertAlmostEqual(fixed["daily_pnl_pct"], 0.01, places=4)

        # 백업 테이블에 원본 stored 값 (0.005) 보존
        with self.db._connect() as conn:
            row = conn.execute(
                "SELECT daily_pnl_pct FROM daily_summary_backup WHERE date = ?",
                ("2026-05-02",),
            ).fetchone()
            self.assertIsNotNone(row, "backup 테이블에 원본이 있어야 함")
            self.assertAlmostEqual(row["daily_pnl_pct"], 0.005, places=4)

    def test_rerun_is_noop(self):
        """fix 후 재실행 → 문제 없음 (problems=[]) + DB 변경 없음"""
        self._save_daily("2026-05-01", 30_000_000, 0.0)
        self._save_daily("2026-05-02", 30_300_000, 0.005)

        _run_main(self.db)
        fixed_after_first = self.db.get_daily_summary("2026-05-02")["daily_pnl_pct"]

        rc = _run_main(self.db)
        self.assertEqual(rc, 0)

        fixed_after_second = self.db.get_daily_summary("2026-05-02")["daily_pnl_pct"]
        self.assertEqual(fixed_after_first, fixed_after_second)

    def test_delta_backup_preserves_new_buggy_days(self):
        """B-MEDIUM M2 — 첫 실행 후 새 buggy 일자가 생기면 delta 백업으로 원본 보존"""
        self._save_daily("2026-05-01", 30_000_000, 0.0)
        self._save_daily("2026-05-02", 30_300_000, 0.005)
        _run_main(self.db)

        # 새 buggy 일자 추가
        self._save_daily("2026-05-03", 30_600_000, 0.005)  # actual ~+1%, stored 0.5%

        _run_main(self.db)

        # 5/3 의 원본도 백업에 있어야 함 (delta backup)
        with self.db._connect() as conn:
            row = conn.execute(
                "SELECT daily_pnl_pct FROM daily_summary_backup WHERE date = ?",
                ("2026-05-03",),
            ).fetchone()
            self.assertIsNotNone(row, "delta backup 으로 새 일자도 원본 보존되어야 함")
            self.assertAlmostEqual(row["daily_pnl_pct"], 0.005, places=4)


if __name__ == "__main__":
    unittest.main()
