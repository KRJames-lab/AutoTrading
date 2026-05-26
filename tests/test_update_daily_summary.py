"""pipeline._update_daily_summary 의 prev_asset 강화 분기 테스트 (Phase 4 + 5/22 fix 후)

5/22 변경 — initial 30M fallback 폐기 + 메모리 #16 dict.get 함정 적용:
- prev_summary None or total_asset is None/0 → daily_pnl_pct=0 강제 + WARNING
- 정상 prev → daily_pnl = total - prev, daily_pnl_pct = daily_pnl/prev

`__new__` 우회 fixture (메모리 #22 동기화 주의):
self._db / self._config 만 set. _update_daily_summary 가 참조하는 필드가 늘면
_make_stub 도 갱신해야 함.
"""
import logging
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from core.database import Database
from pipeline import TradingPipeline


def _make_stub(initial_capital: int = 30_000_000):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db = Database(tmp.name)

    pipeline = TradingPipeline.__new__(TradingPipeline)
    pipeline._db = db
    config = MagicMock()
    config.risk.initial_capital = initial_capital
    pipeline._config = config
    return pipeline, db, tmp.name


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


class TestUpdateDailySummaryPrevAsset(unittest.TestCase):
    """_update_daily_summary 의 prev_asset 분기 — 5/22 강화 후"""

    def setUp(self):
        # KIS get_balance 를 실패시켜 fallback 경로 (간이 계산) 로 진입
        self._patcher = patch("services.kis_api.KISApiService.get_instance")
        mock_get = self._patcher.start()
        mock_kis = MagicMock()
        mock_kis.get_balance.side_effect = RuntimeError("KIS unavailable (test)")
        mock_get.return_value = mock_kis
        self._db_path = None

    def tearDown(self):
        self._patcher.stop()
        if self._db_path and os.path.exists(self._db_path):
            os.unlink(self._db_path)

    def test_no_prev_summary_forces_pnl_zero(self):
        """첫 가동일 (prev_summary 없음) → daily_pnl=0, daily_pnl_pct=0 (initial fallback 폐기)"""
        pipeline, db, self._db_path = _make_stub()

        pipeline._update_daily_summary()

        ds = db.get_daily_summary(_today())
        self.assertIsNotNone(ds)
        # 첫 가동일이므로 비교 불가 → 0 으로 강제
        self.assertEqual(ds["daily_pnl"], 0)
        self.assertEqual(ds["daily_pnl_pct"], 0)

    def test_prev_summary_with_zero_total_asset_warns_and_zeroes(self):
        """prev_summary 의 total_asset=0 (KIS 장애일 등) → daily_pnl_pct=0 + WARNING (메모리 #16)"""
        pipeline, db, self._db_path = _make_stub()
        # 어제 데이터에 total_asset=0 저장 (KIS 장애 simulating)
        # save_daily_summary 가 NOT NULL 검사 안 하니 그대로 저장됨
        with db._connect() as conn:
            conn.execute(
                """INSERT INTO daily_summary (date, total_asset, cash, stock_value)
                   VALUES ('2026-01-01', 0, 0, 0)"""
            )

        with self.assertLogs("pipeline", level="WARNING") as captured:
            pipeline._update_daily_summary()

        ds = db.get_daily_summary(_today())
        self.assertEqual(ds["daily_pnl"], 0)
        self.assertEqual(ds["daily_pnl_pct"], 0)
        # WARNING 로그에 손상 안내 포함
        warning_text = "\n".join(captured.output)
        self.assertIn("prev_summary.total_asset 손상", warning_text)

    def test_normal_prev_summary_calculates_pnl(self):
        """정상 prev → daily_pnl = total - prev (KIS fallback 경로에서 portfolio=empty 라 total=0)"""
        pipeline, db, self._db_path = _make_stub()
        # 어제 정상 데이터 — 30M
        with db._connect() as conn:
            conn.execute(
                """INSERT INTO daily_summary
                   (date, total_asset, cash, stock_value, daily_pnl, daily_pnl_pct,
                    total_pnl, total_pnl_pct, trades_count)
                   VALUES ('2026-01-01', 30000000, 30000000, 0, 0, 0, 0, 0, 0)"""
            )

        pipeline._update_daily_summary()

        ds = db.get_daily_summary(_today())
        # KIS 실패 + portfolio 비어있음 → stock_value=0, prev_asset=30M → cash=max(0, 30M-0)=30M, total=30M
        # daily_pnl = 30M - 30M = 0, daily_pnl_pct = 0
        self.assertEqual(ds["total_asset"], 30_000_000)
        self.assertEqual(ds["daily_pnl"], 0)
        self.assertAlmostEqual(ds["daily_pnl_pct"], 0, places=6)


if __name__ == "__main__":
    unittest.main()
