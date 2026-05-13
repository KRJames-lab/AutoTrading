"""Holiday guard unit tests.

Covers:
- KISApiService.is_trading_day response parsing and caching
- scheduler._is_market_holiday (KIS path + weekend + fallback)
- scheduler._pause_daytime_jobs / _resume_daytime_jobs
- scheduler._safe_run_evening (holiday/weekday logic)
- scheduler._bootup_sync_holiday
"""
import logging
import threading
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import core.scheduler as scheduler
from services.kis_api import KISApiService


def _make_kis(client_get_side_effect=None, client_get_return_value=None):
    """Create a KISApiService instance without __init__ for unit testing."""
    from services.kis_api import _TR_IDS  # local import to avoid top-level coupling
    kis = KISApiService.__new__(KISApiService)
    kis._client = MagicMock()
    if client_get_side_effect is not None:
        kis._client.get = MagicMock(side_effect=client_get_side_effect)
    elif client_get_return_value is not None:
        kis._client.get = MagicMock(return_value=client_get_return_value)
    else:
        kis._client.get = MagicMock()
    kis._holiday_cache = {}
    kis._holiday_cache_lock = threading.Lock()
    kis._holiday_api_lock = threading.Lock()
    kis._rate_lock = threading.Lock()
    kis._last_request_time = 0.0
    kis._min_request_interval = 0.0
    kis._access_token = "test_token"
    kis._token_expires_at = datetime(2099, 1, 1)
    kis._token_lock = threading.Lock()
    kis._app_key = "test_key"
    kis._app_secret = "test_secret"
    # KIS 모드 분기 필드 (테스트는 demo 모드 가정)
    kis._mode = "demo"
    kis._tr_ids = _TR_IDS["demo"]
    return kis


def _ok_response(opnd_yn, date_str="20260504"):
    """Create mock response for is_trading_day (opnd_yn='Y'/'N')."""
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "rt_cd": "0",
        "msg1": "success",
        "output": [{"bass_dt": date_str, "opnd_yn": opnd_yn}],
    }
    return resp


class TestIsTradingDayResponseParsing(unittest.TestCase):
    """KIS API response parsing for is_trading_day."""

    def test_returns_true_when_opnd_yn_is_Y(self):
        """opnd_yn='Y' returns True (open)."""
        kis = _make_kis(client_get_return_value=_ok_response("Y"))
        self.assertTrue(kis.is_trading_day("20260504"))

    def test_returns_false_when_opnd_yn_is_N(self):
        """opnd_yn='N' returns False (holiday)."""
        kis = _make_kis(client_get_return_value=_ok_response("N"))
        self.assertFalse(kis.is_trading_day("20260501"))

    def test_normalizes_lowercase_opnd_yn(self):
        """opnd_yn='y' (lowercase) is normalized to 'Y' and returns True."""
        kis = _make_kis(client_get_return_value=_ok_response("y"))
        self.assertTrue(kis.is_trading_day("20260504"))

    def test_empty_opnd_yn_treated_as_holiday(self):
        """opnd_yn='' returns False (treated as holiday)."""
        kis = _make_kis(client_get_return_value=_ok_response(""))
        self.assertFalse(kis.is_trading_day("20260504"))


class TestIsTradingDayCache(unittest.TestCase):
    """is_trading_day cache behavior (race condition safe)."""

    def test_cache_hit_skips_api_call(self):
        """Cache hit skips API call for same date."""
        kis = _make_kis(client_get_return_value=_ok_response("Y"))
        kis.is_trading_day("20260504")
        kis.is_trading_day("20260504")  # second call
        self.assertEqual(kis._client.get.call_count, 1)

    def test_different_dates_call_api_separately(self):
        """Different dates each make separate API calls."""
        kis = _make_kis(client_get_return_value=_ok_response("Y"))
        kis.is_trading_day("20260504")
        kis.is_trading_day("20260505")
        self.assertEqual(kis._client.get.call_count, 2)


class TestIsTradingDayPermanentErrors(unittest.TestCase):
    """rt_cd != '0' or empty output raises immediately (no retry)."""

    @patch("services.kis_api.time.sleep")
    def test_rt_cd_error_raises_immediately_without_retry(self, mock_sleep):
        """rt_cd != '0' raises RuntimeError without sleep."""
        bad_resp = MagicMock()
        bad_resp.status_code = 200
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {
            "rt_cd": "1",
            "msg1": "error message",
            "output": [],
        }
        kis = _make_kis(client_get_return_value=bad_resp)

        with self.assertRaises(RuntimeError) as ctx:
            kis.is_trading_day("20260504")

        self.assertEqual(mock_sleep.call_count, 0)
        self.assertIn("rt_cd=1", str(ctx.exception))

    @patch("services.kis_api.time.sleep")
    def test_empty_output_raises_immediately_without_retry(self, mock_sleep):
        """rt_cd=0 but empty output raises RuntimeError without sleep."""
        bad_resp = MagicMock()
        bad_resp.status_code = 200
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {
            "rt_cd": "0",
            "msg1": "ok",
            "output": [],
        }
        kis = _make_kis(client_get_return_value=bad_resp)

        with self.assertRaises(RuntimeError) as ctx:
            kis.is_trading_day("20260504")

        self.assertEqual(mock_sleep.call_count, 0)
        self.assertIn("output", str(ctx.exception))

    @patch("services.kis_api.time.sleep")
    def test_rt_cd_error_is_cached_and_reraised_without_api_call(self, mock_sleep):
        """After permanent error, same date raises immediately from cache."""
        bad_resp = MagicMock()
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {
            "rt_cd": "1",
            "msg1": "error message",
            "output": [],
        }
        kis = _make_kis(client_get_return_value=bad_resp)

        try:
            kis.is_trading_day("20260501")
        except RuntimeError:
            pass

        with self.assertRaises(RuntimeError) as ctx:
            kis.is_trading_day("20260501")

        # Only 1 API call total (second call uses cache)
        self.assertEqual(kis._client.get.call_count, 1)
        self.assertIn("rt_cd=1", str(ctx.exception))

    @patch("services.kis_api.time.sleep")
    def test_empty_output_error_is_cached(self, mock_sleep):
        """Empty output error is cached: second call raises without API call."""
        bad_resp = MagicMock()
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {"rt_cd": "0", "output": []}
        kis = _make_kis(client_get_return_value=bad_resp)

        try:
            kis.is_trading_day("20260501")
        except RuntimeError:
            pass

        with self.assertRaises(RuntimeError):
            kis.is_trading_day("20260501")

        self.assertEqual(kis._client.get.call_count, 1)

    @patch("services.kis_api.time.sleep")
    def test_permanent_error_does_not_affect_other_dates(self, mock_sleep):
        """Permanent error on one date does not affect other dates."""
        bad_resp = MagicMock()
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {"rt_cd": "1", "output": []}

        good_resp = _ok_response("Y", "20260504")

        call_count = [0]

        def side_effect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return bad_resp
            return good_resp

        kis = _make_kis(client_get_side_effect=side_effect)

        try:
            kis.is_trading_day("20260501")
        except RuntimeError:
            pass

        result = kis.is_trading_day("20260504")
        self.assertTrue(result)


class TestIsTradingDayNetworkRetry(unittest.TestCase):
    """Network errors retry up to 5 times before RuntimeError."""

    @patch("services.kis_api.time.sleep")
    def test_network_error_retries_5_times_then_raises(self, mock_sleep):
        """5 network failures raise RuntimeError after 4 sleeps."""
        import httpx
        kis = _make_kis(client_get_side_effect=httpx.ConnectError("timeout"))

        with self.assertRaises(RuntimeError):
            kis.is_trading_day("20260504")

        self.assertEqual(mock_sleep.call_count, 4)  # sleep between retries

    @patch("services.kis_api.time.sleep")
    def test_network_error_is_not_cached(self, mock_sleep):
        """Network errors are not cached; next call retries API."""
        import httpx
        responses = [httpx.ConnectError("timeout"), _ok_response("Y")]
        call_idx = [0]

        def side_effect(*args, **kwargs):
            r = responses[min(call_idx[0], len(responses) - 1)]
            call_idx[0] += 1
            if isinstance(r, Exception):
                raise r
            return r

        kis = _make_kis(client_get_side_effect=side_effect)

        try:
            kis.is_trading_day("20260504")
        except RuntimeError:
            pass

        # Second attempt should succeed
        result = kis.is_trading_day("20260504")
        self.assertTrue(result)


class TestIsMarketHolidayWeekend(unittest.TestCase):
    """_is_market_holiday() returns True for weekends without KIS call."""

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_saturday_is_holiday(self):
        """Saturday returns True without KIS call."""
        with self._patch_today(2026, 5, 9):  # Saturday
            result = scheduler._is_market_holiday()
        self.assertTrue(result)

    def test_sunday_is_holiday(self):
        """Sunday returns True without KIS call."""
        with self._patch_today(2026, 5, 10):  # Sunday
            result = scheduler._is_market_holiday()
        self.assertTrue(result)

    def test_monday_calls_kis(self):
        """Monday calls KIS API (not short-circuited by weekend check)."""
        with self._patch_today(2026, 5, 11), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._is_market_holiday()
            MockKIS.get_instance.return_value.is_trading_day.assert_called_once()


class TestIsMarketHolidayKisPath(unittest.TestCase):
    """_is_market_holiday() KIS API integration (weekday)."""

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_trading_day_returns_false(self):
        """KIS returns is_trading_day=True -> _is_market_holiday returns False."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            result = scheduler._is_market_holiday()
        self.assertFalse(result)

    def test_holiday_returns_true(self):
        """KIS returns is_trading_day=False -> _is_market_holiday returns True."""
        with self._patch_today(2026, 5, 1), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            result = scheduler._is_market_holiday()
        self.assertTrue(result)


class TestIsMarketHolidayFallback(unittest.TestCase):
    """_is_market_holiday() fallback to static list when KIS fails."""

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def setUp(self):
        scheduler._warned_holiday_fallback_dates.clear()

    def tearDown(self):
        scheduler._warned_holiday_fallback_dates.clear()

    def test_fallback_list_holiday_returns_true(self):
        """Known holiday in fallback list returns True when KIS fails."""
        with self._patch_today(2026, 1, 1), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            result = scheduler._is_market_holiday()
        self.assertTrue(result)

    def test_fallback_non_holiday_returns_false(self):
        """Non-holiday weekday in fallback list returns False when KIS fails."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            result = scheduler._is_market_holiday()
        self.assertFalse(result)

    def test_fallback_logs_warning(self):
        """Fallback usage logs a WARNING."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            scheduler._is_market_holiday()

        warning_msgs = [r.getMessage() for r in log_ctx.records
                        if r.levelno == logging.WARNING]
        self.assertTrue(len(warning_msgs) >= 1)


class TestNextWeekdayIsHoliday(unittest.TestCase):
    """_next_weekday_is_holiday() checks next business day."""

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 23, 0)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_tomorrow_is_weekday_holiday_returns_true(self):
        """Next weekday is holiday -> returns True."""
        with self._patch_today(2026, 4, 30), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            result = scheduler._next_weekday_is_holiday()
        self.assertTrue(result)

    def test_tomorrow_is_weekday_open_returns_false(self):
        """Next weekday is open -> returns False."""
        with self._patch_today(2026, 5, 7), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            result = scheduler._next_weekday_is_holiday()
        self.assertFalse(result)


class TestSafeRunEvening(unittest.TestCase):
    """_safe_run_evening() pause/resume and body execution."""

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 23, 0)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_next_weekday_holiday_pauses_daytime_and_runs_body_with_info(self):
        """Next weekday holiday: pause all daytime jobs then run body."""
        sched = MagicMock()
        func = MagicMock()

        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.INFO):
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._safe_run_evening(sched, func, "evening")

        self.assertEqual(sched.pause_job.call_count, 10)
        self.assertEqual(sched.resume_job.call_count, 0)
        func.assert_called_once()

    def test_next_weekday_open_resumes_daytime_silently_and_runs_body(self):
        """Next weekday open: resume all daytime jobs then run body."""
        sched = MagicMock()
        func = MagicMock()

        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._safe_run_evening(sched, func, "evening")

        self.assertEqual(sched.resume_job.call_count, 10)
        self.assertEqual(sched.pause_job.call_count, 0)
        func.assert_called_once()

    def test_today_holiday_with_next_open_still_resumes_and_runs(self):
        """Today is holiday but next weekday open: still resumes."""
        sched = MagicMock()
        func = MagicMock()

        with self._patch_today(2026, 5, 1), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._safe_run_evening(sched, func, "evening")

        self.assertEqual(sched.resume_job.call_count, 10)
        func.assert_called_once()

    def test_function_exception_does_not_propagate(self):
        """Body exception is caught and logged, not propagated."""
        sched = MagicMock()
        func = MagicMock(side_effect=RuntimeError("test error"))

        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.ERROR):
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            # Should NOT raise
            scheduler._safe_run_evening(sched, func, "evening")

        func.assert_called_once()

    def test_body_exception_after_pause_leaves_daytime_paused(self):
        """Next day holiday: pause completes before body; body exception leaves jobs paused."""
        sched = MagicMock()
        func = MagicMock(side_effect=RuntimeError("body crash"))

        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.ERROR):
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._safe_run_evening(sched, func, "evening")

        self.assertEqual(sched.pause_job.call_count, 10)
        self.assertEqual(sched.resume_job.call_count, 0)
        func.assert_called_once()

    def test_body_exception_after_resume_leaves_daytime_resumed(self):
        """Next day open: resume completes before body; body exception leaves jobs resumed."""
        sched = MagicMock()
        func = MagicMock(side_effect=RuntimeError("body crash"))

        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.ERROR):
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._safe_run_evening(sched, func, "evening")

        self.assertEqual(sched.resume_job.call_count, 10)
        self.assertEqual(sched.pause_job.call_count, 0)
        func.assert_called_once()


class TestPauseResumeDaytimeJobs(unittest.TestCase):
    """_DAYTIME_JOB_IDS constant + _pause/_resume_daytime_jobs.

    evening_collection must NOT be in _DAYTIME_JOB_IDS (it's the resume trigger).
    dart_monitor and dart_monitor_15 were added by the 1-minute interval migration.
    """

    EXPECTED_JOB_IDS = (
        "morning_collection",
        "morning_pipeline",
        "premarket_orders",
        "morning_report",
        "watchlist_expiry",
        "market_monitor",
        "market_monitor_15",
        "dart_monitor",
        "dart_monitor_15",
        "report_generation",
    )

    def test_daytime_job_ids_excludes_evening_collection(self):
        """_DAYTIME_JOB_IDS is exactly 10 items and excludes evening_collection."""
        self.assertEqual(set(scheduler._DAYTIME_JOB_IDS), set(self.EXPECTED_JOB_IDS))
        self.assertEqual(len(scheduler._DAYTIME_JOB_IDS), 10)
        self.assertNotIn("evening_collection", scheduler._DAYTIME_JOB_IDS)

    def test_pause_calls_pause_job_for_each(self):
        """_pause_daytime_jobs calls sched.pause_job once for each of 10 job IDs."""
        sched = MagicMock()
        scheduler._pause_daytime_jobs(sched)

        called_ids = [c.args[0] for c in sched.pause_job.call_args_list]
        self.assertEqual(set(called_ids), set(self.EXPECTED_JOB_IDS))
        self.assertEqual(len(called_ids), 10)
        self.assertEqual(sched.resume_job.call_count, 0)

    def test_resume_calls_resume_job_for_each(self):
        """_resume_daytime_jobs calls sched.resume_job once for each of 10 job IDs."""
        sched = MagicMock()
        scheduler._resume_daytime_jobs(sched)

        called_ids = [c.args[0] for c in sched.resume_job.call_args_list]
        self.assertEqual(set(called_ids), set(self.EXPECTED_JOB_IDS))
        self.assertEqual(len(called_ids), 10)
        self.assertEqual(sched.pause_job.call_count, 0)

    def test_pause_continues_after_job_lookup_error(self):
        """First job JobLookupError does not stop remaining 9 pause attempts."""
        from apscheduler.jobstores.base import JobLookupError
        sched = MagicMock()
        sched.pause_job.side_effect = [
            JobLookupError("morning_collection"),  # first fails
            None, None, None, None, None, None, None, None, None,  # remaining 9 succeed
        ]

        with self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            scheduler._pause_daytime_jobs(sched)

        self.assertEqual(sched.pause_job.call_count, 10)
        warning_msgs = [r.getMessage() for r in log_ctx.records
                        if r.levelno == logging.WARNING]
        self.assertEqual(len(warning_msgs), 1)
        self.assertIn("morning_collection", warning_msgs[0])
        self.assertIn("pause_job", warning_msgs[0])

    def test_resume_continues_after_job_lookup_error(self):
        """First job JobLookupError does not stop remaining 9 resume attempts."""
        from apscheduler.jobstores.base import JobLookupError
        sched = MagicMock()
        sched.resume_job.side_effect = [
            JobLookupError("morning_collection"),
            None, None, None, None, None, None, None, None, None,
        ]

        with self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            scheduler._resume_daytime_jobs(sched)

        self.assertEqual(sched.resume_job.call_count, 10)
        warning_msgs = [r.getMessage() for r in log_ctx.records
                        if r.levelno == logging.WARNING]
        self.assertEqual(len(warning_msgs), 1)
        self.assertIn("morning_collection", warning_msgs[0])
        self.assertIn("resume_job", warning_msgs[0])

    def test_pause_reraises_unexpected_exceptions(self):
        """Non-JobLookupError exceptions are re-raised immediately."""
        sched = MagicMock()
        sched.pause_job.side_effect = MemoryError("simulated OOM")

        with self.assertRaises(MemoryError):
            scheduler._pause_daytime_jobs(sched)


class TestBootupSyncHoliday(unittest.TestCase):
    """_bootup_sync_holiday() behavior on startup."""

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_holiday_pauses_daytime_with_info(self):
        """Today is holiday: all daytime jobs paused."""
        sched = MagicMock()

        with self._patch_today(2026, 5, 1), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.INFO):
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._bootup_sync_holiday(sched)

        self.assertEqual(sched.pause_job.call_count, 10)
        self.assertEqual(sched.resume_job.call_count, 0)

    def test_workday_resumes_daytime_silently(self):
        """Today is workday: all daytime jobs resumed."""
        sched = MagicMock()

        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._bootup_sync_holiday(sched)

        self.assertEqual(sched.resume_job.call_count, 10)
        self.assertEqual(sched.pause_job.call_count, 0)

    def test_weekend_pauses_without_kis_call(self):
        """Saturday: paused without KIS API call."""
        sched = MagicMock()

        with self._patch_today(2026, 5, 9), \
             patch("services.kis_api.KISApiService") as MockKIS:
            scheduler._bootup_sync_holiday(sched)
            MockKIS.get_instance.assert_not_called()

        self.assertEqual(sched.pause_job.call_count, 10)

    def test_workday_does_not_block_evening_misfire(self):
        """Workday: evening_collection is NOT blocked."""
        sched = MagicMock()

        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._bootup_sync_holiday(sched)

        # modify_job should NOT have been called (no misfire block)
        sched.modify_job.assert_not_called()

    def test_holiday_blocks_evening_misfire(self):
        """Holiday: evening_collection next_run_time is advanced to prevent misfire."""
        sched = MagicMock()
        mock_job = MagicMock()
        sched.get_job.return_value = mock_job

        with self._patch_today(2026, 5, 1), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.INFO):
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._bootup_sync_holiday(sched)

        sched.modify_job.assert_called()

    def test_weekend_also_blocks_evening_misfire(self):
        """Saturday: evening_collection misfire also blocked."""
        sched = MagicMock()
        mock_job = MagicMock()
        sched.get_job.return_value = mock_job

        with self._patch_today(2026, 5, 9):
            scheduler._bootup_sync_holiday(sched)

        sched.modify_job.assert_called()

    def test_block_misfire_handles_missing_evening_job(self):
        """Missing evening_collection job is handled gracefully."""
        sched = MagicMock()
        sched.get_job.return_value = None  # job not found

        with self._patch_today(2026, 5, 1), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.INFO):
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._bootup_sync_holiday(sched)  # should not raise

    def test_block_misfire_handles_job_lookup_error(self):
        """get_job raising exception is handled gracefully."""
        sched = MagicMock()
        from apscheduler.jobstores.base import JobLookupError
        sched.get_job.side_effect = JobLookupError("evening_collection")

        with self._patch_today(2026, 5, 1), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.INFO):
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._bootup_sync_holiday(sched)  # should not raise


class TestBlockEveningMisfireDirect(unittest.TestCase):
    """_block_evening_misfire() updates next_run_time correctly."""

    def test_get_next_fire_time_called_with_none_and_now(self):
        """trigger.get_next_fire_time is called with (None, now)."""
        sched = MagicMock()
        mock_job = MagicMock()
        mock_trigger = MagicMock()
        next_time = datetime(2026, 5, 11, 23, 0)
        mock_trigger.get_next_fire_time.return_value = next_time
        mock_job.trigger = mock_trigger
        sched.get_job.return_value = mock_job

        scheduler._block_evening_misfire(sched)

        mock_trigger.get_next_fire_time.assert_called_once()
        args = mock_trigger.get_next_fire_time.call_args[0]
        self.assertIsNone(args[0])

    def test_next_run_time_set_to_value_from_get_next_fire_time(self):
        """next_run_time is set to the value returned by trigger.get_next_fire_time."""
        sched = MagicMock()
        mock_job = MagicMock()
        mock_trigger = MagicMock()
        next_time = datetime(2026, 5, 11, 23, 0)
        mock_trigger.get_next_fire_time.return_value = next_time
        mock_job.trigger = mock_trigger
        sched.get_job.return_value = mock_job

        scheduler._block_evening_misfire(sched)

        call_kwargs = sched.modify_job.call_args[1]
        self.assertEqual(call_kwargs.get("next_run_time"), next_time)


if __name__ == "__main__":
    unittest.main()
