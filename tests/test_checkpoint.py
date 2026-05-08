"""core/checkpoint.py 테스트 - 체크포인트 저장/복원, crash recovery"""
import unittest
from unittest.mock import MagicMock, call, patch
from datetime import datetime

from core.checkpoint import CheckpointManager, PIPELINE_STAGES, MORNING_SUBSTAGES


class TestCheckpointMarkStarted(unittest.TestCase):
    """mark_started 메서드 테스트"""

    def setUp(self):
        self.mock_db = MagicMock()
        self.cp = CheckpointManager(self.mock_db)

    def test_mark_started_calls_set_state_with_running(self):
        """mark_started가 RUNNING 상태로 DB에 저장하는지 확인"""
        self.cp.mark_started("morning_collection")
        args = self.mock_db.set_state.call_args[0]
        # 키에 오늘 날짜와 단계명이 포함되어야 함
        self.assertIn("morning_collection", args[0])
        self.assertTrue(args[1].startswith("RUNNING|"), f"값이 RUNNING으로 시작해야 함: {args[1]}")

    def test_mark_started_key_includes_today_date(self):
        """체크포인트 키에 오늘 날짜가 포함되는지 확인"""
        today = datetime.now().strftime("%Y-%m-%d")
        self.cp.mark_started("evening_collection")
        args = self.mock_db.set_state.call_args[0]
        self.assertIn(today, args[0], "키에 오늘 날짜가 포함되어야 함")


class TestCheckpointMarkCompleted(unittest.TestCase):
    """mark_completed 메서드 테스트"""

    def setUp(self):
        self.mock_db = MagicMock()
        self.cp = CheckpointManager(self.mock_db)

    def test_mark_completed_calls_set_state_with_done(self):
        """mark_completed가 DONE 상태로 DB에 저장하는지 확인"""
        self.cp.mark_completed("morning_pipeline")
        args = self.mock_db.set_state.call_args[0]
        self.assertTrue(args[1].startswith("DONE|"), f"값이 DONE으로 시작해야 함: {args[1]}")

    def test_mark_completed_key_includes_stage(self):
        """완료 키에 단계명이 포함되는지 확인"""
        self.cp.mark_completed("report")
        args = self.mock_db.set_state.call_args[0]
        self.assertIn("report", args[0])


class TestCheckpointMarkFailed(unittest.TestCase):
    """mark_failed 메서드 테스트"""

    def setUp(self):
        self.mock_db = MagicMock()
        self.cp = CheckpointManager(self.mock_db)

    def test_mark_failed_calls_set_state_with_failed(self):
        """mark_failed가 FAILED 상태로 DB에 저장하는지 확인"""
        self.cp.mark_failed("trading", "ConnectionError")
        args = self.mock_db.set_state.call_args[0]
        self.assertTrue(args[1].startswith("FAILED|"), f"값이 FAILED로 시작해야 함: {args[1]}")

    def test_mark_failed_includes_error_message(self):
        """실패 시 에러 메시지가 저장되는지 확인"""
        self.cp.mark_failed("trading", "TimeoutError")
        args = self.mock_db.set_state.call_args[0]
        self.assertIn("TimeoutError", args[1], "에러 메시지가 저장값에 포함되어야 함")

    def test_mark_failed_truncates_long_error(self):
        """200자 초과 에러 메시지는 잘리는지 확인"""
        long_error = "E" * 300
        self.cp.mark_failed("trading", long_error)
        args = self.mock_db.set_state.call_args[0]
        # FAILED|타임스탬프|에러(200자) 구조
        parts = args[1].split("|", 2)
        self.assertLessEqual(len(parts[2]), 200, "에러 메시지는 200자로 잘려야 함")


class TestCheckpointGetStatus(unittest.TestCase):
    """get_status 메서드 테스트"""

    def setUp(self):
        self.mock_db = MagicMock()
        self.cp = CheckpointManager(self.mock_db)

    def test_get_status_returns_none_when_no_state(self):
        """상태 없을 때 status가 None인지 확인"""
        self.mock_db.get_state.return_value = None
        result = self.cp.get_status("evening_collection")
        self.assertIsNone(result["status"], "저장된 상태 없으면 status=None이어야 함")
        self.assertEqual(result["timestamp"], "")
        self.assertEqual(result["error"], "")

    def test_get_status_parses_done_value(self):
        """DONE|타임스탬프 형식을 올바르게 파싱하는지 확인"""
        self.mock_db.get_state.return_value = "DONE|2024-01-15 09:30:00"
        result = self.cp.get_status("morning_collection")
        self.assertEqual(result["status"], "DONE")
        self.assertEqual(result["timestamp"], "2024-01-15 09:30:00")
        self.assertEqual(result["error"], "")

    def test_get_status_parses_failed_with_error(self):
        """FAILED|타임스탬프|에러메시지 형식을 올바르게 파싱하는지 확인"""
        self.mock_db.get_state.return_value = "FAILED|2024-01-15 10:00:00|ConnectionError"
        result = self.cp.get_status("trading")
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["timestamp"], "2024-01-15 10:00:00")
        self.assertEqual(result["error"], "ConnectionError")

    def test_get_status_parses_running_value(self):
        """RUNNING 상태 파싱 확인"""
        self.mock_db.get_state.return_value = "RUNNING|2024-01-15 08:00:00"
        result = self.cp.get_status("evening_collection")
        self.assertEqual(result["status"], "RUNNING")


class TestCheckpointIsCompleted(unittest.TestCase):
    """is_completed 메서드 테스트"""

    def setUp(self):
        self.mock_db = MagicMock()
        self.cp = CheckpointManager(self.mock_db)

    def test_is_completed_true_when_done(self):
        """DONE 상태이면 True 반환하는지 확인"""
        self.mock_db.get_state.return_value = "DONE|2024-01-15 09:00:00"
        self.assertTrue(self.cp.is_completed("morning_pipeline"), "DONE 상태는 True이어야 함")

    def test_is_completed_false_when_running(self):
        """RUNNING 상태이면 False 반환하는지 확인"""
        self.mock_db.get_state.return_value = "RUNNING|2024-01-15 09:00:00"
        self.assertFalse(self.cp.is_completed("morning_pipeline"), "RUNNING 상태는 False이어야 함")

    def test_is_completed_false_when_none(self):
        """상태 없으면 False 반환하는지 확인"""
        self.mock_db.get_state.return_value = None
        self.assertFalse(self.cp.is_completed("morning_pipeline"), "상태 없으면 False이어야 함")

    def test_is_completed_false_when_failed(self):
        """FAILED 상태이면 False 반환하는지 확인"""
        self.mock_db.get_state.return_value = "FAILED|2024-01-15 09:00:00|Error"
        self.assertFalse(self.cp.is_completed("trading"), "FAILED 상태는 False이어야 함")


class TestCheckpointGetResumePoint(unittest.TestCase):
    """get_resume_point - crash recovery 핵심 로직 테스트"""

    def setUp(self):
        self.mock_db = MagicMock()
        self.cp = CheckpointManager(self.mock_db)

    def _mock_states(self, stage_statuses: dict):
        """단계별 상태를 mock하는 헬퍼"""
        today = datetime.now().strftime("%Y-%m-%d")

        def side_effect(key):
            for stage, status in stage_statuses.items():
                if stage in key:
                    if status == "DONE":
                        return f"DONE|{today} 09:00:00"
                    elif status == "RUNNING":
                        return f"RUNNING|{today} 09:00:00"
                    elif status == "FAILED":
                        return f"FAILED|{today} 09:00:00|Error"
                    else:
                        return None
            return None

        self.mock_db.get_state.side_effect = side_effect

    def test_resume_from_first_stage_when_all_pending(self):
        """모든 단계가 미시작이면 첫 번째 단계부터 재시작해야 함"""
        self.mock_db.get_state.return_value = None
        result = self.cp.get_resume_point()
        self.assertEqual(result["resume_from"], PIPELINE_STAGES[0], "첫 단계부터 시작해야 함")
        self.assertEqual(result["completed"], [], "완료된 단계가 없어야 함")
        self.assertFalse(result["all_done"])

    def test_resume_from_failed_stage(self):
        """FAILED 단계는 재시도 포인트가 되어야 함"""
        self._mock_states({
            "evening_collection": "DONE",
            "morning_collection": "FAILED",
        })
        result = self.cp.get_resume_point()
        self.assertEqual(result["resume_from"], "morning_collection", "실패 단계부터 재시도해야 함")
        self.assertIn("evening_collection", result["completed"])

    def test_resume_from_running_stage_after_crash(self):
        """RUNNING 상태이면 정전 중단으로 판단하고 그 단계부터 재시작"""
        self._mock_states({
            "evening_collection": "DONE",
            "morning_collection": "RUNNING",
        })
        result = self.cp.get_resume_point()
        self.assertEqual(result["resume_from"], "morning_collection", "RUNNING 단계부터 재시작해야 함")

    def test_all_done_when_all_stages_completed(self):
        """모든 단계 완료 시 all_done=True이고 resume_from=None이어야 함"""
        self.mock_db.get_state.return_value = "DONE|2024-01-15 09:00:00"
        result = self.cp.get_resume_point()
        self.assertTrue(result["all_done"], "모든 단계 완료 시 all_done=True이어야 함")
        self.assertIsNone(result["resume_from"], "all_done이면 resume_from=None이어야 함")
        self.assertEqual(len(result["completed"]), len(PIPELINE_STAGES))

    def test_completed_list_only_includes_done_stages(self):
        """completed 목록에는 DONE 상태만 포함되어야 함"""
        self._mock_states({
            "evening_collection": "DONE",
            "morning_collection": "DONE",
            "morning_pipeline": "FAILED",
        })
        result = self.cp.get_resume_point()
        self.assertIn("evening_collection", result["completed"])
        self.assertIn("morning_collection", result["completed"])
        self.assertNotIn("morning_pipeline", result["completed"], "FAILED 단계는 completed에 없어야 함")


class TestCheckpointMorningResumePoint(unittest.TestCase):
    """get_morning_resume_point 테스트"""

    def setUp(self):
        self.mock_db = MagicMock()
        self.cp = CheckpointManager(self.mock_db)

    def test_morning_resume_first_substage_when_none_done(self):
        """아침 파이프라인 미시작 시 첫 세부단계부터 시작해야 함"""
        self.mock_db.get_state.return_value = None
        result = self.cp.get_morning_resume_point()
        self.assertEqual(result["resume_from"], MORNING_SUBSTAGES[0], "첫 세부단계부터 시작해야 함")
        self.assertFalse(result["all_done"])

    def test_morning_all_done_when_all_completed(self):
        """모든 세부단계 완료 시 all_done=True이어야 함"""
        self.mock_db.get_state.return_value = "DONE|2024-01-15 09:00:00"
        result = self.cp.get_morning_resume_point()
        self.assertTrue(result["all_done"], "모든 세부단계 완료 시 all_done=True")
        self.assertIsNone(result["resume_from"])


class TestCheckpointGetTodaySummary(unittest.TestCase):
    """get_today_summary 텍스트 포맷 테스트"""

    def setUp(self):
        self.mock_db = MagicMock()
        self.cp = CheckpointManager(self.mock_db)

    def test_summary_contains_all_stages(self):
        """오늘 요약에 모든 파이프라인 단계가 포함되어야 함"""
        self.mock_db.get_state.return_value = None
        summary = self.cp.get_today_summary()
        for stage in PIPELINE_STAGES:
            self.assertIn(stage, summary, f"요약에 {stage} 단계가 포함되어야 함")

    def test_summary_shows_done_symbol(self):
        """DONE 단계는 [V] 심볼로 표시되어야 함"""
        self.mock_db.get_state.return_value = "DONE|2024-01-15 09:00:00"
        summary = self.cp.get_today_summary()
        self.assertIn("[V]", summary, "완료 단계는 [V]로 표시되어야 함")

    def test_summary_shows_failed_symbol(self):
        """FAILED 단계는 [X] 심볼로 표시되어야 함"""
        self.mock_db.get_state.return_value = "FAILED|2024-01-15 09:00:00|Error"
        summary = self.cp.get_today_summary()
        self.assertIn("[X]", summary, "실패 단계는 [X]로 표시되어야 함")


if __name__ == "__main__":
    unittest.main()
