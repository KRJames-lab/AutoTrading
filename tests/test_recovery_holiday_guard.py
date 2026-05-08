"""main._run_recovery — 휴장일 가드 단위 테스트.

체크포인트 복구 로직은 cron과 별개로 pipeline 메서드를 직접 호출한다.
따라서 _bootup_sync_holiday의 cron pause만으로는 복구 스레드를 막지 못하고,
_run_recovery 자체에 휴장일 가드가 필요하다.

이 테스트는 휴장일에 복구가 즉시 종료되어 어떤 pipeline 단계도 호출되지
않음을 검증한다. 또한 영업일 회귀(정상 복구 흐름)도 함께 본다.
"""
import logging
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import main


class TestRunRecoveryHolidayGuard(unittest.TestCase):
    """_run_recovery — 휴장일이면 즉시 return, 영업일이면 정상 복구."""

    def _patch_today(self, year, month, day, hour=8):
        """core.scheduler.datetime.now()를 지정 시각으로 고정."""
        target = datetime(year, month, day, hour, 0)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_holiday_skips_recovery_with_info(self):
        """평일 휴장(어린이날)에 복구 호출 → INFO 1줄 + pipeline 미호출."""
        pipeline = MagicMock()
        db = MagicMock()
        logger = logging.getLogger("test_recovery")

        with self._patch_today(2026, 5, 5), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("test_recovery", level=logging.INFO) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            main._run_recovery(pipeline, db, logger)

        # 복구 스킵 INFO 메시지
        info_msgs = [r.getMessage() for r in log_ctx.records if r.levelno == logging.INFO]
        self.assertTrue(
            any("휴장일" in m and "복구 스킵" in m for m in info_msgs),
            f"휴장일 스킵 INFO가 있어야 함. 실제: {info_msgs}",
        )
        # pipeline 단계는 하나도 호출되지 않아야 함
        pipeline.run_evening_collection.assert_not_called()
        pipeline.run_morning_collection.assert_not_called()
        pipeline.run_morning_pipeline.assert_not_called()
        pipeline.run_morning_report.assert_not_called()
        pipeline.run_report.assert_not_called()
        # CheckpointManager도 생성되지 않아야 함 (db 접근 없음)
        db.assert_not_called()

    def test_weekend_skips_recovery(self):
        """주말 부팅 → 휴장 판정 → 복구 스킵."""
        pipeline = MagicMock()
        db = MagicMock()
        logger = logging.getLogger("test_recovery")

        with self._patch_today(2026, 5, 2, hour=10), \
             patch("services.kis_api.KISApiService") as MockKIS:
            # 주말 선체크로 KIS 호출 없이 휴장 판정
            main._run_recovery(pipeline, db, logger)
            MockKIS.get_instance.assert_not_called()

        pipeline.run_morning_collection.assert_not_called()
        pipeline.run_morning_pipeline.assert_not_called()

    def test_workday_continues_to_checkpoint_logic(self):
        """영업일 부팅 → 휴장일 가드 통과 → 기존 체크포인트 복구 흐름 진입.

        복구 흐름 자체의 동작은 별도 영역이므로, 여기서는 가드를 통과한 뒤
        CheckpointManager가 호출되었다는 것만 회귀 방지로 확인한다.
        """
        pipeline = MagicMock()
        db = MagicMock()
        logger = logging.getLogger("test_recovery")

        with self._patch_today(2026, 5, 6, hour=18), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             patch("main.CheckpointManager") as MockCheckpoint:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            # 모든 단계 완료 상태로 설정 → 복구 즉시 종료
            MockCheckpoint.return_value.get_resume_point.return_value = {
                "all_done": True,
                "completed": ["evening_collection", "morning_collection"],
                "resume_from": None,
            }
            MockCheckpoint.return_value.get_today_summary.return_value = "summary"
            main._run_recovery(pipeline, db, logger)

        # 가드를 통과해 CheckpointManager가 생성되었는지
        MockCheckpoint.assert_called_once_with(db)
        # all_done이라 pipeline 호출은 없음(이건 가드 검증과 무관, 복구 로직 분기)
        pipeline.run_morning_collection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
