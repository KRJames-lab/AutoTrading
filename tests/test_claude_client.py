"""ClaudeClient 단위 테스트.

변경 영역:
1. set_retry_delays — 빈 리스트 / 짧은 리스트 / 정상 리스트
2. _is_cli_timeout — "exit code:" startswith 확장 및 경계 케이스
3. _try_ask stdout fallback — stderr 빔/stdout 있음 → error 에 stdout[:500]
4. ask() retry sleep — time.sleep 이 retry_delays 값과 일치하는지 확인
"""
import subprocess
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, "D:/01_Projects/04_AutoTrading")

from core.claude_client import ClaudeClient, ClaudeResponse


def _make_client() -> ClaudeClient:
    """AuditLogger 없이 최소 ClaudeClient 생성."""
    with patch("shutil.which", return_value="/usr/local/bin/claude"):
        return ClaudeClient(working_dir="/tmp")


# ---------------------------------------------------------------------------
# 1. set_retry_delays
# ---------------------------------------------------------------------------

class TestSetRetryDelays(unittest.TestCase):

    def setUp(self):
        self.client = _make_client()

    def test_default_delays_are_5_5_5(self):
        self.assertEqual(self.client._retry_delays, [5.0, 5.0, 5.0])

    def test_set_normal_list(self):
        self.client.set_retry_delays([30.0, 90.0, 180.0])
        self.assertEqual(self.client._retry_delays, [30.0, 90.0, 180.0])

    def test_set_single_element(self):
        self.client.set_retry_delays([60.0])
        self.assertEqual(self.client._retry_delays, [60.0])

    def test_set_empty_list(self):
        """빈 리스트를 설정해도 AttributeError 없이 저장된다."""
        self.client.set_retry_delays([])
        self.assertEqual(self.client._retry_delays, [])

    def test_set_returns_none(self):
        result = self.client.set_retry_delays([10.0, 20.0])
        self.assertIsNone(result)

    def test_set_creates_copy(self):
        """원본 리스트 변경이 내부 상태에 영향 주지 않아야 함."""
        original = [1.0, 2.0, 3.0]
        self.client.set_retry_delays(original)
        original[0] = 999.0
        self.assertEqual(self.client._retry_delays[0], 1.0)


# ---------------------------------------------------------------------------
# 2. _is_cli_timeout
# ---------------------------------------------------------------------------

class TestIsCliTimeout(unittest.TestCase):

    def setUp(self):
        self.client = _make_client()

    def test_claude_cli_timeout_string(self):
        self.assertTrue(self.client._is_cli_timeout("Claude CLI timeout (600s)"))

    def test_claude_cli_timeout_lowercase(self):
        self.assertTrue(self.client._is_cli_timeout("claude cli timeout"))

    def test_exit_code_1_startswith(self):
        """'Exit code: 1' 은 startswith('exit code:') 이므로 True."""
        self.assertTrue(self.client._is_cli_timeout("Exit code: 1"))

    def test_exit_code_nonzero(self):
        self.assertTrue(self.client._is_cli_timeout("Exit code: 127"))

    def test_exit_code_lowercase(self):
        self.assertTrue(self.client._is_cli_timeout("exit code: 2"))

    def test_exit_code_with_leading_space(self):
        """앞뒤 공백은 strip() 처리 후 startswith 비교한다."""
        self.assertTrue(self.client._is_cli_timeout("  Exit code: 3  "))

    def test_api_error_with_exit_code_middle_false(self):
        """'Exit code:' 가 문자열 중간에 있으면 startswith 가 아니므로 False.
        단, 'claude cli timeout' 도 없으므로 False 여야 한다."""
        self.assertFalse(self.client._is_cli_timeout("API Error (Exit code: 1)"))

    def test_connection_refused_false(self):
        self.assertFalse(self.client._is_cli_timeout("Connection refused"))

    def test_network_timeout_false(self):
        """'timeout' 이 포함돼도 'claude cli timeout' 아니면 False."""
        self.assertFalse(self.client._is_cli_timeout("network timeout occurred"))

    def test_empty_string_false(self):
        self.assertFalse(self.client._is_cli_timeout(""))


# ---------------------------------------------------------------------------
# 3. stdout fallback in _try_ask
# ---------------------------------------------------------------------------

class TestTryAskStdoutFallback(unittest.TestCase):

    def setUp(self):
        self.client = _make_client()

    def _run_result(self, returncode, stderr, stdout):
        mock_result = MagicMock()
        mock_result.returncode = returncode
        mock_result.stderr = stderr
        mock_result.stdout = stdout
        return mock_result

    def test_stderr_present_uses_stderr(self):
        """stderr 가 있으면 error 에 stderr 사용."""
        with patch("subprocess.run", return_value=self._run_result(1, "some error", "stdout content")):
            resp = self.client._try_ask("prompt", "sonnet", "", "text")
        self.assertFalse(resp.success)
        self.assertEqual(resp.error, "some error")

    def test_stderr_empty_stdout_present_uses_stdout(self):
        """stderr 비어 있고 stdout 있으면 error 에 '[partial stdout] ' + stdout[:500] 사용."""
        with patch("subprocess.run", return_value=self._run_result(1, "", "stdout error detail")):
            resp = self.client._try_ask("prompt", "sonnet", "", "text")
        self.assertFalse(resp.success)
        self.assertEqual(resp.error, "[partial stdout] stdout error detail")

    def test_stdout_truncated_at_500(self):
        """stdout 이 500자 초과이면 500자까지만 잘리고 prefix 가 붙는다."""
        long_stdout = "x" * 600
        with patch("subprocess.run", return_value=self._run_result(1, "", long_stdout)):
            resp = self.client._try_ask("prompt", "sonnet", "", "text")
        self.assertFalse(resp.success)
        self.assertEqual(resp.error, "[partial stdout] " + "x" * 500)

    def test_both_empty_uses_exit_code_fallback(self):
        """stderr 와 stdout 모두 비어 있으면 'Exit code: N' fallback."""
        with patch("subprocess.run", return_value=self._run_result(1, "", "")):
            resp = self.client._try_ask("prompt", "sonnet", "", "text")
        self.assertFalse(resp.success)
        self.assertEqual(resp.error, "Exit code: 1")

    def test_whitespace_only_stderr_treated_as_empty(self):
        """stderr 가 공백만 있으면 strip() → 빈 문자열 → stdout fallback (prefix 포함)."""
        with patch("subprocess.run", return_value=self._run_result(1, "   \n", "stdout msg")):
            resp = self.client._try_ask("prompt", "sonnet", "", "text")
        self.assertFalse(resp.success)
        self.assertEqual(resp.error, "[partial stdout] stdout msg")

    def test_success_returncode_0(self):
        """returncode 0 이면 success=True 이고 error 없음."""
        with patch("subprocess.run", return_value=self._run_result(0, "", "answer")):
            resp = self.client._try_ask("prompt", "sonnet", "", "text")
        self.assertTrue(resp.success)
        self.assertEqual(resp.content, "answer")
        self.assertEqual(resp.error, "")


# ---------------------------------------------------------------------------
# 4. retry sleep 이 retry_delays 와 일치하는지 확인
# ---------------------------------------------------------------------------

class TestRetrySleeUsesRetryDelays(unittest.TestCase):
    """ask() 내부의 time.sleep 이 retry_delays 를 참조하는지 검증."""

    def setUp(self):
        self.client = _make_client()

    def _cli_timeout_response(self):
        return ClaudeResponse(content="", success=False, error="Exit code: 1")

    def _ok_response(self):
        return ClaudeResponse(content="ok", success=True)

    def test_first_retry_uses_first_delay(self):
        """1차 재시도 sleep 이 retry_delays[0] 과 일치."""
        self.client.set_retry_delays([42.0, 99.0, 200.0])
        sleep_calls = []

        def fake_try_ask(*args, **kwargs):
            if len(sleep_calls) == 0:
                return self._cli_timeout_response()
            return self._ok_response()

        with patch.object(self.client, "_try_ask", side_effect=fake_try_ask):
            with patch("core.claude_client.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
                self.client.ask("prompt", max_retries=3)

        self.assertEqual(len(sleep_calls), 1)
        self.assertAlmostEqual(sleep_calls[0], 42.0)

    def test_second_retry_uses_second_delay(self):
        """2차 재시도 sleep 이 retry_delays[1] 과 일치."""
        self.client.set_retry_delays([10.0, 55.0, 200.0])
        sleep_calls = []
        call_count = [0]

        def fake_try_ask(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] < 3:
                return self._cli_timeout_response()
            return self._ok_response()

        with patch.object(self.client, "_try_ask", side_effect=fake_try_ask):
            with patch("core.claude_client.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
                self.client.ask("prompt", max_retries=3)

        self.assertEqual(len(sleep_calls), 2)
        self.assertAlmostEqual(sleep_calls[1], 55.0)

    def test_short_delays_list_repeats_last_value(self):
        """retry_delays 가 max_retries 보다 짧으면 마지막 값을 반복한다."""
        self.client.set_retry_delays([7.0])  # 리스트 길이 1, max_retries=3
        sleep_calls = []
        call_count = [0]

        def fake_try_ask(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] <= 3:
                return self._cli_timeout_response()
            return self._ok_response()

        with patch.object(self.client, "_try_ask", side_effect=fake_try_ask):
            with patch("core.claude_client.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
                self.client.ask("prompt", max_retries=3)

        # 3번 모두 7.0 이어야 함
        self.assertEqual(len(sleep_calls), 3)
        for s in sleep_calls:
            self.assertAlmostEqual(s, 7.0)

    def test_empty_delays_falls_back_to_5(self):
        """retry_delays 가 빈 리스트이면 sleep 5.0 (하드코딩 fallback)."""
        self.client.set_retry_delays([])
        sleep_calls = []

        def fake_try_ask(*args, **kwargs):
            if not sleep_calls:
                return self._cli_timeout_response()
            return self._ok_response()

        with patch.object(self.client, "_try_ask", side_effect=fake_try_ask):
            with patch("core.claude_client.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
                self.client.ask("prompt", max_retries=3)

        self.assertEqual(len(sleep_calls), 1)
        self.assertAlmostEqual(sleep_calls[0], 5.0)


if __name__ == "__main__":
    unittest.main()
