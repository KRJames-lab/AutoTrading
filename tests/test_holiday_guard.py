"""휴장일 가드 단위 테스트.

대상:
- services.kis_api.KISApiService.is_trading_day
- core.scheduler._is_market_holiday

KISApiService.__init__는 .env의 KIS_APP_KEY를 검증하므로 단위 테스트에서는
KISApiService.__new__로 인스턴스만 만들어 필요한 속성만 직접 주입한다.
"""
import logging
import threading
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import core.scheduler as scheduler
from services.kis_api import KISApiService


def _make_kis(client_get_side_effect=None, client_get_return_value=None):
    """단위 테스트용 KISApiService 인스턴스 생성.

    __init__를 우회하여 .env 의존성 없이 메서드만 테스트 가능하게 한다.
    """
    kis = KISApiService.__new__(KISApiService)
    kis._client = MagicMock()
    if client_get_side_effect is not None:
        kis._client.get = MagicMock(side_effect=client_get_side_effect)
    elif client_get_return_value is not None:
        kis._client.get = MagicMock(return_value=client_get_return_value)
    else:
        kis._client.get = MagicMock()
    kis._wait_rate_limit = MagicMock()
    kis._headers = MagicMock(return_value={})
    kis._holiday_cache = {}
    kis._holiday_cache_lock = threading.Lock()
    return kis


def _ok_response(opnd_yn: str = "Y") -> MagicMock:
    """rt_cd=0 + opnd_yn 응답 mock"""
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "rt_cd": "0",
        "msg1": "정상처리 되었습니다.",
        "output": [{"bass_dt": "20260504", "opnd_yn": opnd_yn}],
    }
    return resp


class TestIsTradingDayResponseParsing(unittest.TestCase):
    """KIS 응답 파싱 분기 검증"""

    def test_returns_true_when_opnd_yn_is_Y(self):
        """opnd_yn='Y' → 개장일(True)"""
        kis = _make_kis(client_get_return_value=_ok_response("Y"))
        self.assertTrue(kis.is_trading_day("20260504"))

    def test_returns_false_when_opnd_yn_is_N(self):
        """opnd_yn='N' → 휴장일(False)"""
        kis = _make_kis(client_get_return_value=_ok_response("N"))
        self.assertFalse(kis.is_trading_day("20260501"))

    def test_normalizes_lowercase_opnd_yn(self):
        """opnd_yn='y' (소문자) → upper() 후 'Y' 매칭 → True"""
        kis = _make_kis(client_get_return_value=_ok_response("y"))
        self.assertTrue(kis.is_trading_day("20260504"))

    def test_empty_opnd_yn_treated_as_holiday(self):
        """opnd_yn='' → False (안전한 기본값: 휴장일 처리)"""
        kis = _make_kis(client_get_return_value=_ok_response(""))
        self.assertFalse(kis.is_trading_day("20260504"))


class TestIsTradingDayCache(unittest.TestCase):
    """캐시 동작 검증 (race condition 수정 포함)"""

    def test_cache_hit_skips_api_call(self):
        """동일 날짜 두 번째 호출은 API를 호출하지 않음"""
        kis = _make_kis(client_get_return_value=_ok_response("Y"))

        # 첫 호출 → API 호출
        self.assertTrue(kis.is_trading_day("20260504"))
        self.assertEqual(kis._client.get.call_count, 1)

        # 두 번째 호출 → 캐시 hit, API 호출 없음
        self.assertTrue(kis.is_trading_day("20260504"))
        self.assertEqual(kis._client.get.call_count, 1)

    def test_different_dates_call_api_separately(self):
        """다른 날짜는 각각 API 호출"""
        kis = _make_kis(client_get_return_value=_ok_response("Y"))
        kis.is_trading_day("20260504")
        kis.is_trading_day("20260505")
        self.assertEqual(kis._client.get.call_count, 2)


class TestIsTradingDayPermanentErrors(unittest.TestCase):
    """rt_cd != '0' 또는 output 비어있을 때 즉시 fallback (재시도 없음)"""

    @patch("services.kis_api.time.sleep")
    def test_rt_cd_error_raises_immediately_without_retry(self, mock_sleep):
        """rt_cd != '0'은 영구 오류로 보고 즉시 RuntimeError. sleep 호출 없음"""
        bad_resp = MagicMock()
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {
            "rt_cd": "1",
            "msg1": "모의투자 미지원",
            "output": [],
        }
        kis = _make_kis(client_get_return_value=bad_resp)

        with self.assertRaises(RuntimeError) as ctx:
            kis.is_trading_day("20260504")

        # 재시도 없이 1회 호출만, sleep 0회
        self.assertEqual(kis._client.get.call_count, 1)
        self.assertEqual(mock_sleep.call_count, 0)
        self.assertIn("rt_cd=1", str(ctx.exception))

    @patch("services.kis_api.time.sleep")
    def test_empty_output_raises_immediately_without_retry(self, mock_sleep):
        """rt_cd=0이지만 output 비어있으면 즉시 RuntimeError"""
        bad_resp = MagicMock()
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {"rt_cd": "0", "msg1": "ok", "output": []}
        kis = _make_kis(client_get_return_value=bad_resp)

        with self.assertRaises(RuntimeError) as ctx:
            kis.is_trading_day("20260504")

        self.assertEqual(kis._client.get.call_count, 1)
        self.assertEqual(mock_sleep.call_count, 0)
        self.assertIn("output", str(ctx.exception))

    def test_rt_cd_error_is_cached_and_reraised_without_api_call(self):
        """영구 오류 첫 발생 후 동일 날짜 재호출 시 API 호출 없이 즉시 재발생"""
        bad_resp = MagicMock()
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {
            "rt_cd": "1",
            "msg1": "해당 서비스를 찾을수 없습니다.",
            "output": [],
        }
        kis = _make_kis(client_get_return_value=bad_resp)

        # 1회차: API 호출 + 영구 오류 → 캐시 저장
        with self.assertRaises(RuntimeError):
            kis.is_trading_day("20260501")
        self.assertEqual(kis._client.get.call_count, 1)

        # 2~5회차: 캐시에 저장된 예외가 즉시 재발생 (API 호출 없음)
        for _ in range(4):
            with self.assertRaises(RuntimeError) as ctx:
                kis.is_trading_day("20260501")
            self.assertIn("rt_cd=1", str(ctx.exception))

        # 총 API 호출은 첫 1회뿐 — 캐시 적중률 4/5
        self.assertEqual(kis._client.get.call_count, 1)

    def test_empty_output_error_is_cached(self):
        """빈 output 영구 오류도 캐시됨"""
        bad_resp = MagicMock()
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {"rt_cd": "0", "output": []}
        kis = _make_kis(client_get_return_value=bad_resp)

        with self.assertRaises(RuntimeError):
            kis.is_trading_day("20260501")
        with self.assertRaises(RuntimeError):
            kis.is_trading_day("20260501")
        self.assertEqual(kis._client.get.call_count, 1)

    def test_permanent_error_does_not_affect_other_dates(self):
        """한 날짜의 영구 오류 캐시가 다른 날짜 조회에 영향을 주지 않음"""
        bad_resp = MagicMock()
        bad_resp.raise_for_status = MagicMock()
        bad_resp.json.return_value = {"rt_cd": "1", "output": []}
        good_resp = _ok_response("Y")

        # 5/1은 영구 오류, 5/4는 정상 응답
        responses = [bad_resp, good_resp]
        kis = _make_kis(client_get_side_effect=lambda *a, **kw: responses.pop(0))

        with self.assertRaises(RuntimeError):
            kis.is_trading_day("20260501")
        self.assertTrue(kis.is_trading_day("20260504"))
        self.assertEqual(kis._client.get.call_count, 2)


class TestIsTradingDayNetworkRetry(unittest.TestCase):
    """네트워크 오류 시 5회 재시도 후 RuntimeError"""

    @patch("services.kis_api.time.sleep")
    def test_network_error_retries_5_times_then_raises(self, mock_sleep):
        """네트워크 오류 5회 연속 → RuntimeError, sleep 4회 (마지막 시도 후 sleep 없음)"""
        kis = _make_kis(client_get_side_effect=ConnectionError("network down"))

        with self.assertRaises(RuntimeError) as ctx:
            kis.is_trading_day("20260504")

        self.assertEqual(kis._client.get.call_count, 5)
        self.assertEqual(mock_sleep.call_count, 4)  # 1,2,3,4번째 시도 후만 sleep
        # sleep 인자가 모두 10.0초인지
        for call in mock_sleep.call_args_list:
            self.assertEqual(call.args[0], 10.0)
        self.assertIn("5회 재시도 모두 실패", str(ctx.exception))

    @patch("services.kis_api.time.sleep")
    def test_network_recovers_on_second_try(self, mock_sleep):
        """첫 시도 실패 후 두 번째 시도 성공 → True 반환"""
        responses = [ConnectionError("transient"), _ok_response("Y")]
        kis = _make_kis(client_get_side_effect=responses)

        self.assertTrue(kis.is_trading_day("20260504"))
        self.assertEqual(kis._client.get.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)


class TestIsMarketHolidayWeekend(unittest.TestCase):
    """주말 선체크 — KIS 호출 없이 즉시 True"""

    def _patch_today(self, year, month, day):
        """scheduler.datetime.now()를 지정 날짜로 고정"""
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_saturday_returns_true_without_kis_call(self):
        """토요일 → True, KIS 호출 0회"""
        with self._patch_today(2026, 5, 2), \
             patch("services.kis_api.KISApiService") as MockKIS:
            self.assertTrue(scheduler._is_market_holiday())
            MockKIS.get_instance.assert_not_called()

    def test_sunday_returns_true_without_kis_call(self):
        """일요일 → True, KIS 호출 0회"""
        with self._patch_today(2026, 5, 3), \
             patch("services.kis_api.KISApiService") as MockKIS:
            self.assertTrue(scheduler._is_market_holiday())
            MockKIS.get_instance.assert_not_called()


class TestIsMarketHolidayKisPath(unittest.TestCase):
    """KIS API 경로 검증"""

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_kis_returns_open_means_not_holiday(self):
        """KIS is_trading_day=True → _is_market_holiday=False (영업일)"""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            self.assertFalse(scheduler._is_market_holiday())

    def test_kis_returns_closed_means_holiday(self):
        """KIS is_trading_day=False → _is_market_holiday=True (휴장일)"""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            self.assertTrue(scheduler._is_market_holiday())


class TestIsMarketHolidayFallback(unittest.TestCase):
    """KIS 실패 시 하드코딩 리스트 fallback"""

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_fallback_recognizes_hardcoded_holiday(self):
        """KIS 실패 + 하드코딩 휴장일 → True"""
        with self._patch_today(2026, 5, 1), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            self.assertTrue(scheduler._is_market_holiday())  # 근로자의 날

    def test_fallback_returns_false_for_regular_weekday(self):
        """KIS 실패 + 평일·비휴장일 → False"""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            self.assertFalse(scheduler._is_market_holiday())  # 월요일 영업일

    def test_fallback_recognizes_substitute_holidays(self):
        """8/17 광복절 대체공휴일, 9/28 추석 대체공휴일을 fallback이 인식"""
        for date_tuple, label in [
            ((2026, 8, 17), "광복절 대체공휴일"),
            ((2026, 9, 28), "추석 대체공휴일"),
            ((2026, 10, 5), "개천절 대체공휴일"),
            ((2026, 12, 31), "연말 휴장"),
        ]:
            with self.subTest(label=label), \
                 self._patch_today(*date_tuple), \
                 patch("services.kis_api.KISApiService") as MockKIS:
                MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                    RuntimeError("KIS down")
                self.assertTrue(
                    scheduler._is_market_holiday(),
                    f"{label} ({date_tuple})는 fallback에서 휴장일로 인식되어야 함",
                )


class TestFallbackWarningDeduplication(unittest.TestCase):
    """_warned_holiday_fallback_dates 멱등성 검증.

    같은 날짜 N회 호출 시 WARNING은 첫 번째 1회만, 이후는 DEBUG로 강등된다.
    다른 날짜는 각각 WARNING 1회가 발생해야 한다.
    """

    def setUp(self):
        """각 테스트 시작 전 전역 set 초기화 — 테스트 간 상태 오염 방지."""
        scheduler._warned_holiday_fallback_dates.clear()

    def tearDown(self):
        """테스트 후 전역 set 정리."""
        scheduler._warned_holiday_fallback_dates.clear()

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_same_date_five_calls_warning_once_debug_four_times(self):
        """같은 날짜 5회 호출 → WARNING 1회 + DEBUG 4회."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.DEBUG) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")

            for _ in range(5):
                scheduler._is_market_holiday()

        warning_records = [r for r in log_ctx.records if r.levelno == logging.WARNING]
        debug_records = [r for r in log_ctx.records if r.levelno == logging.DEBUG]

        self.assertEqual(
            len(warning_records), 1,
            f"WARNING은 정확히 1회여야 함. 실제: {len(warning_records)}회\n"
            f"메시지: {[r.getMessage() for r in warning_records]}",
        )
        self.assertEqual(
            len(debug_records), 4,
            f"DEBUG는 정확히 4회여야 함. 실제: {len(debug_records)}회",
        )

    def test_different_dates_each_produce_one_warning(self):
        """서로 다른 날짜 각각 → 날짜마다 WARNING 1회씩."""
        test_dates = [
            (2026, 5, 4),   # 월요일 (비휴장)
            (2026, 5, 6),   # 수요일 (비휴장)
            (2026, 5, 7),   # 목요일 (비휴장)
        ]
        all_warning_records = []

        for date_tuple in test_dates:
            with self._patch_today(*date_tuple), \
                 patch("services.kis_api.KISApiService") as MockKIS, \
                 self.assertLogs("core.scheduler", level=logging.DEBUG) as log_ctx:
                MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                    RuntimeError("KIS down")
                scheduler._is_market_holiday()

            all_warning_records.extend(
                [r for r in log_ctx.records if r.levelno == logging.WARNING]
            )

        self.assertEqual(
            len(all_warning_records), len(test_dates),
            f"각 날짜마다 WARNING 1회씩, 총 {len(test_dates)}회 기대. "
            f"실제: {len(all_warning_records)}회",
        )

    def test_repeated_calls_same_date_no_duplicate_warning(self):
        """같은 날 10회 호출해도 _warned_holiday_fallback_dates에 날짜가 1개만 추가됨."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.DEBUG):
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")

            for _ in range(10):
                scheduler._is_market_holiday()

        self.assertEqual(
            len(scheduler._warned_holiday_fallback_dates), 1,
            "_warned_holiday_fallback_dates에 날짜가 1개만 존재해야 함",
        )
        self.assertIn("2026-05-04", scheduler._warned_holiday_fallback_dates)

    def test_second_date_produces_fresh_warning_after_first_date(self):
        """첫 날짜 경고 후 다른 날짜로 전환하면 새 WARNING이 발생한다."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.DEBUG) as log_ctx_1:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            scheduler._is_market_holiday()
            scheduler._is_market_holiday()  # 두 번째 호출 → DEBUG여야 함

        first_day_warnings = [r for r in log_ctx_1.records if r.levelno == logging.WARNING]
        self.assertEqual(len(first_day_warnings), 1, "첫 날짜 WARNING은 1회")

        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS2, \
             self.assertLogs("core.scheduler", level=logging.DEBUG) as log_ctx_2:
            MockKIS2.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            scheduler._is_market_holiday()

        second_day_warnings = [r for r in log_ctx_2.records if r.levelno == logging.WARNING]
        self.assertEqual(
            len(second_day_warnings), 1,
            "다른 날짜 첫 호출은 WARNING이어야 함",
        )


class TestFallbackWarningThreadSafety(unittest.TestCase):
    """A-1: 동시 호출 안전성 검증 (멀티스레드 cron 환경).

    APScheduler ThreadPoolExecutor에서 서로 다른 job이 같은 날짜에 동시 진입해도
    _warned_holiday_fallback_lock 보호로 set에는 날짜가 정확히 1개만 추가되어야
    한다. race condition 자체의 타이밍은 GIL 상황에서 비결정적이므로 set 크기로
    deterministic하게 검증한다.
    """

    def setUp(self):
        scheduler._warned_holiday_fallback_dates.clear()

    def tearDown(self):
        scheduler._warned_holiday_fallback_dates.clear()

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_concurrent_calls_same_date_set_size_is_one(self):
        """20스레드 동시 호출 후 set 크기는 정확히 1이어야 함."""
        from concurrent.futures import ThreadPoolExecutor

        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")

            with ThreadPoolExecutor(max_workers=20) as executor:
                futures = [
                    executor.submit(scheduler._is_market_holiday)
                    for _ in range(20)
                ]
                for f in futures:
                    f.result()

        self.assertEqual(
            len(scheduler._warned_holiday_fallback_dates), 1,
            "lock 보호로 set 크기는 정확히 1이어야 함 — race로 중복 추가되면 실패",
        )
        self.assertIn("2026-05-04", scheduler._warned_holiday_fallback_dates)


class TestFallbackWarningMessageBranching(unittest.TestCase):
    """A-2: 모의투자 미지원과 진짜 네트워크 장애 메시지 분기 검증.

    is_trading_day()는 두 종류 RuntimeError를 raise한다:
    - rt_cd != 0 영구 오류: 메시지에 'rt_cd=' 포함 (모의투자 chk-holiday 미지원)
    - 네트워크 5회 재시도 모두 실패: 메시지에 '재시도 모두 실패' 포함
    각각 다른 안내 문구가 출력되어야 진짜 장애를 모의투자 문제로 오인하지 않는다.
    """

    def setUp(self):
        scheduler._warned_holiday_fallback_dates.clear()

    def tearDown(self):
        scheduler._warned_holiday_fallback_dates.clear()

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 8, 30)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_permanent_error_message_mentions_demo_account(self):
        """rt_cd=1 영구 오류 → 모의투자 chk-holiday 미지원 안내."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError(
                    "[KIS] chk-holiday API 에러 rt_cd=1 "
                    "msg=해당 서비스를 찾을수 없습니다."
                )
            scheduler._is_market_holiday()

        warning_msgs = [
            r.getMessage() for r in log_ctx.records
            if r.levelno == logging.WARNING
        ]
        self.assertEqual(len(warning_msgs), 1)
        self.assertIn("모의투자", warning_msgs[0])
        self.assertIn("chk-holiday API 미지원", warning_msgs[0])
        self.assertIn("하드코딩된 휴장일 데이터", warning_msgs[0])

    def test_network_error_message_does_not_mention_demo_account(self):
        """네트워크 5회 실패 RuntimeError → 네트워크/서버 장애 추정 메시지."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError(
                    "[KIS] 영업일 조회 5회 재시도 모두 실패 "
                    "(20260504): ConnectionError(network down)"
                )
            scheduler._is_market_holiday()

        warning_msgs = [
            r.getMessage() for r in log_ctx.records
            if r.levelno == logging.WARNING
        ]
        self.assertEqual(len(warning_msgs), 1)
        # 모의투자 안내가 들어가면 진짜 장애를 오인할 수 있으므로 들어가면 안 됨
        self.assertNotIn("chk-holiday API 미지원", warning_msgs[0])
        self.assertNotIn("실전 전환 시 자동 해소", warning_msgs[0])
        self.assertIn("네트워크", warning_msgs[0])
        self.assertIn("하드코딩된 휴장일 데이터", warning_msgs[0])

    def test_empty_output_error_message_mentions_demo_account(self):
        """빈 output RuntimeError → 모의투자 분기로 라우팅.

        kis_api.py:849에서 `RuntimeError("[KIS] chk-holiday output 비어있음 ...")`
        가 발생하는데 이 메시지에는 '재시도 모두 실패' 키워드가 없으므로
        scheduler.py:88의 else 분기(모의투자 미지원 안내)로 가는 게 의도된 동작.
        """
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("[KIS] chk-holiday output 비어있음 (20260504)")
            scheduler._is_market_holiday()

        warning_msgs = [
            r.getMessage() for r in log_ctx.records
            if r.levelno == logging.WARNING
        ]
        self.assertEqual(len(warning_msgs), 1)
        # 빈 output도 영구 오류이므로 모의투자 분기로 가야 함
        self.assertIn("모의투자", warning_msgs[0])
        self.assertIn("chk-holiday API 미지원", warning_msgs[0])
        self.assertIn("하드코딩된 휴장일 데이터", warning_msgs[0])
        # 네트워크 분기 키워드는 없어야 함
        self.assertNotIn("네트워크 또는 KIS 서버 장애", warning_msgs[0])


class TestSafeRunNoHolidayCheck(unittest.TestCase):
    """_safe_run — 휴장 체크를 두지 않고 본체를 항상 실행한다.

    휴장일에는 _bootup_sync_holiday + _safe_run_evening의 pause로 cron 자체가
    발화하지 않으므로 _safe_run에 도달했다는 것은 영업일이거나 안전망 케이스.
    여기서는 본체 실행 + 예외 가드만 책임진다.

    주의: 이 클래스는 cron pause가 정상 작동한다는 전제 위에서 검증한다.
    _safe_run 자체에는 휴장 체크 안전망이 없으므로, 만약 어떤 경로로 pause가
    우회되면(예: pause_job이 JobLookupError로 실패) 휴장일에도 본체가 실행될
    수 있다. 따라서 _DAYTIME_JOB_IDS와 setup() 잡 ID 동기화가 중요하다.
    """

    def test_runs_function_unconditionally(self):
        """daytime cron이 발화되어 _safe_run이 호출되면 본체는 무조건 실행."""
        func = MagicMock()
        scheduler._safe_run(func, "장중 모니터링")
        func.assert_called_once()

    def test_no_holiday_log_emitted(self):
        """_safe_run은 휴장 관련 INFO/DEBUG를 남기지 않는다 (정상 경로 침묵)."""
        func = MagicMock()
        with self.assertNoLogs("core.scheduler", level=logging.DEBUG):
            scheduler._safe_run(func, "장중 모니터링")

    def test_function_exception_logged_as_error(self):
        """본체 예외 → ERROR 로그 + 스케줄러 동작 유지(예외 전파 안 함)."""
        func = MagicMock(side_effect=RuntimeError("boom"))
        with self.assertLogs("core.scheduler", level=logging.ERROR) as log_ctx:
            scheduler._safe_run(func, "장중 모니터링")  # raise 되면 안 됨

        func.assert_called_once()
        error_msgs = [r.getMessage() for r in log_ctx.records if r.levelno == logging.ERROR]
        self.assertEqual(len(error_msgs), 1)
        self.assertIn("장중 모니터링", error_msgs[0])
        self.assertIn("boom", error_msgs[0])


class TestNextWeekdayIsHoliday(unittest.TestCase):
    """_next_weekday_is_holiday — 다음 평일 휴장 여부 판정.

    저녁 수집 가드용. 토/일을 건너뛰며 다음 평일까지 전진 후, 그 평일이
    휴장인지를 KIS API + 하드코딩 fallback으로 판정한다.
    """

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 18, 0)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_tomorrow_is_weekday_holiday_returns_true(self):
        """월(5/4) 저녁 → 다음 평일=화(5/5, 어린이날) → True."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            self.assertTrue(scheduler._next_weekday_is_holiday())
            MockKIS.get_instance.return_value.is_trading_day.assert_called_with("20260505")

    def test_tomorrow_is_weekday_open_returns_false(self):
        """수(5/6) 저녁 → 다음 평일=목(5/7, 영업일) → False."""
        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            self.assertFalse(scheduler._next_weekday_is_holiday())
            MockKIS.get_instance.return_value.is_trading_day.assert_called_with("20260507")

    def test_friday_evening_skips_weekend_to_monday(self):
        """금(5/8) 저녁 → 토일 건너뛰고 월(5/11, 영업일) 체크 → False."""
        with self._patch_today(2026, 5, 8), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            self.assertFalse(scheduler._next_weekday_is_holiday())
            MockKIS.get_instance.return_value.is_trading_day.assert_called_with("20260511")

    def test_friday_before_monday_holiday_returns_true(self):
        """금(5/22) 저녁 → 다음 평일=월(5/25, 부처님오신날 대체) → True."""
        with self._patch_today(2026, 5, 22), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            self.assertTrue(scheduler._next_weekday_is_holiday())
            MockKIS.get_instance.return_value.is_trading_day.assert_called_with("20260525")

    def test_kis_failure_falls_back_to_hardcoded_holiday(self):
        """KIS 실패 + 다음 평일이 하드코딩 휴장일 셋에 포함 → True."""
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            self.assertTrue(scheduler._next_weekday_is_holiday())  # 5/5 어린이날

    def test_kis_failure_falls_back_to_hardcoded_open_day(self):
        """KIS 실패 + 다음 평일이 하드코딩 휴장일 셋에 미포함 → False(영업일로 가정)."""
        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                RuntimeError("KIS down")
            self.assertFalse(scheduler._next_weekday_is_holiday())  # 5/7 영업일


class TestSafeRunEvening(unittest.TestCase):
    """_safe_run_evening — 다음 거래일 휴장 점검 트리거 + daytime pause/resume + 본체 실행.

    1. 다음 거래일 휴장 → daytime 8개 pause + INFO 1줄 + 본체 실행
    2. 다음 거래일 영업 → daytime 8개 resume + 본체 실행 (INFO 없음)
    3. 본체 예외 → ERROR 로그 + 스케줄러 계속 동작
    """

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 23, 0)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_next_weekday_holiday_pauses_daytime_and_runs_body_with_info(self):
        """다음 거래일 휴장 → daytime 8개 pause + INFO 1줄 + 본체 실행."""
        func = MagicMock()
        sched = MagicMock()
        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.INFO) as log_ctx:
            # 5/4(월) 영업, 다음 평일 5/5 어린이날 휴장
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._safe_run_evening(sched, func, "저녁 수집")

        # daytime 8개 pause 호출, resume은 호출 안 됨
        pause_ids = [c.args[0] for c in sched.pause_job.call_args_list]
        self.assertEqual(set(pause_ids), set(scheduler._DAYTIME_JOB_IDS))
        self.assertEqual(sched.resume_job.call_count, 0)

        # 본체는 휴장이어도 실행 (다음날 점검 트리거 유지)
        func.assert_called_once()

        # INFO 정확히 1줄, 사용자 지정 문구 포함
        info_msgs = [r.getMessage() for r in log_ctx.records if r.levelno == logging.INFO]
        self.assertEqual(len(info_msgs), 1)
        self.assertIn("내일은 휴장일", info_msgs[0])
        self.assertIn("저녁 데이터 수집만 실행", info_msgs[0])
        self.assertIn("이외의 작업은 pause", info_msgs[0])

    def test_next_weekday_open_resumes_daytime_silently_and_runs_body(self):
        """다음 거래일 영업 → daytime 8개 resume + 본체 실행 + INFO 없음."""
        func = MagicMock()
        sched = MagicMock()
        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertNoLogs("core.scheduler", level=logging.INFO):
            # 5/6(수) 영업, 다음 평일 5/7(목) 영업
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._safe_run_evening(sched, func, "저녁 수집")

        # daytime 8개 resume 호출, pause는 호출 안 됨
        resume_ids = [c.args[0] for c in sched.resume_job.call_args_list]
        self.assertEqual(set(resume_ids), set(scheduler._DAYTIME_JOB_IDS))
        self.assertEqual(sched.pause_job.call_count, 0)

        func.assert_called_once()

    def test_today_holiday_with_next_open_still_resumes_and_runs(self):
        """오늘 휴장이지만 다음 거래일 영업 → 5/5(화) 23시 시나리오.

        cron이 mon-fri로 발화되어 휴장일 23시에도 호출됨. 다음 거래일 영업이면
        daytime resume + 본체 실행 + INFO 없음.
        """
        func = MagicMock()
        sched = MagicMock()
        with self._patch_today(2026, 5, 5), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertNoLogs("core.scheduler", level=logging.INFO):
            # 5/5(화) 휴장, 5/6(수) 영업
            MockKIS.get_instance.return_value.is_trading_day.side_effect = \
                lambda d: d == "20260506"
            scheduler._safe_run_evening(sched, func, "저녁 수집")

        resume_ids = [c.args[0] for c in sched.resume_job.call_args_list]
        self.assertEqual(set(resume_ids), set(scheduler._DAYTIME_JOB_IDS))
        func.assert_called_once()

    def test_function_exception_does_not_propagate(self):
        """본체 예외 → ERROR 로그 + 스케줄러 계속 동작 (raise 안 됨)."""
        func = MagicMock(side_effect=RuntimeError("boom"))
        sched = MagicMock()
        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.ERROR) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._safe_run_evening(sched, func, "저녁 수집")

        func.assert_called_once()
        error_msgs = [r.getMessage() for r in log_ctx.records if r.levelno == logging.ERROR]
        self.assertEqual(len(error_msgs), 1)
        self.assertIn("저녁 수집", error_msgs[0])
        self.assertIn("boom", error_msgs[0])

    def test_body_exception_after_pause_leaves_daytime_paused(self):
        """다음날 휴장 → pause 완료 → 본체 raise → daytime은 paused 상태 유지.

        pause/resume은 본체 실행 *이전*에 끝나므로 본체 예외가 상태를 되돌리지
        않는다. 의도된 동작이지만, 다음날 evening cron이 정상 실행되어 resume
        역할을 해줄 때까지 daytime은 paused 상태로 남아있다.
        """
        sched = MagicMock()
        func = MagicMock(side_effect=RuntimeError("body crash"))

        with self._patch_today(2026, 5, 4), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.ERROR):
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._safe_run_evening(sched, func, "저녁 수집")

        # pause는 본체 실행 전 완료
        self.assertEqual(sched.pause_job.call_count, 8)
        self.assertEqual(sched.resume_job.call_count, 0)
        # 본체는 호출되었으나 raise됨
        func.assert_called_once()

    def test_body_exception_after_resume_leaves_daytime_resumed(self):
        """다음날 영업 → resume 완료 → 본체 raise → daytime은 resumed 상태 유지."""
        sched = MagicMock()
        func = MagicMock(side_effect=RuntimeError("body crash"))

        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.ERROR):
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._safe_run_evening(sched, func, "저녁 수집")

        self.assertEqual(sched.resume_job.call_count, 8)
        self.assertEqual(sched.pause_job.call_count, 0)
        func.assert_called_once()


class TestPauseResumeDaytimeJobs(unittest.TestCase):
    """_DAYTIME_JOB_IDS 상수 + _pause_daytime_jobs / _resume_daytime_jobs.

    저녁 수집(`evening_collection`)은 점검·resume 트리거 자체이므로 pause 대상에
    포함되면 안 된다(다음날 깨우개가 사라져 시스템이 정지됨).
    """

    EXPECTED_JOB_IDS = (
        "morning_collection",
        "morning_pipeline",
        "premarket_orders",
        "morning_report",
        "watchlist_expiry",
        "market_monitor",
        "market_monitor_15",
        "report_generation",
    )

    def test_daytime_job_ids_excludes_evening_collection(self):
        """_DAYTIME_JOB_IDS는 정확히 8개이며 evening_collection은 미포함."""
        self.assertEqual(set(scheduler._DAYTIME_JOB_IDS), set(self.EXPECTED_JOB_IDS))
        self.assertEqual(len(scheduler._DAYTIME_JOB_IDS), 8)
        self.assertNotIn("evening_collection", scheduler._DAYTIME_JOB_IDS)

    def test_pause_calls_pause_job_for_each(self):
        """_pause_daytime_jobs는 8개 job_id 각각에 sched.pause_job을 1회씩 호출."""
        sched = MagicMock()
        scheduler._pause_daytime_jobs(sched)

        called_ids = [c.args[0] for c in sched.pause_job.call_args_list]
        self.assertEqual(set(called_ids), set(self.EXPECTED_JOB_IDS))
        self.assertEqual(len(called_ids), 8)
        self.assertEqual(sched.resume_job.call_count, 0)

    def test_resume_calls_resume_job_for_each(self):
        """_resume_daytime_jobs는 8개 job_id 각각에 sched.resume_job을 1회씩 호출."""
        sched = MagicMock()
        scheduler._resume_daytime_jobs(sched)

        called_ids = [c.args[0] for c in sched.resume_job.call_args_list]
        self.assertEqual(set(called_ids), set(self.EXPECTED_JOB_IDS))
        self.assertEqual(len(called_ids), 8)
        self.assertEqual(sched.pause_job.call_count, 0)

    def test_pause_continues_after_job_lookup_error(self):
        """첫 잡에서 JobLookupError 발생해도 나머지 7개 pause는 계속 시도한다.

        _DAYTIME_JOB_IDS와 setup() 잡 ID 불일치 등 코드 결함을 즉시 표면화하지
        않고 WARNING으로 기록한 뒤 가능한 만큼 일괄 처리한다.
        """
        from apscheduler.jobstores.base import JobLookupError
        sched = MagicMock()
        sched.pause_job.side_effect = [
            JobLookupError("morning_collection"),  # 첫 잡 실패
            None, None, None, None, None, None, None,  # 나머지 7개 성공
        ]

        with self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            scheduler._pause_daytime_jobs(sched)

        # 8개 모두 호출 시도 (첫 실패해도 진행)
        self.assertEqual(sched.pause_job.call_count, 8)
        warning_msgs = [
            r.getMessage() for r in log_ctx.records if r.levelno == logging.WARNING
        ]
        self.assertEqual(len(warning_msgs), 1)
        self.assertIn("morning_collection", warning_msgs[0])
        self.assertIn("pause_job 실패", warning_msgs[0])

    def test_resume_continues_after_job_lookup_error(self):
        """resume도 동일하게 첫 잡 실패가 나머지 7개 resume을 막지 않는다."""
        from apscheduler.jobstores.base import JobLookupError
        sched = MagicMock()
        sched.resume_job.side_effect = [
            JobLookupError("morning_collection"),
            None, None, None, None, None, None, None,
        ]

        with self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            scheduler._resume_daytime_jobs(sched)

        self.assertEqual(sched.resume_job.call_count, 8)
        warning_msgs = [
            r.getMessage() for r in log_ctx.records if r.levelno == logging.WARNING
        ]
        self.assertEqual(len(warning_msgs), 1)
        self.assertIn("morning_collection", warning_msgs[0])
        self.assertIn("resume_job 실패", warning_msgs[0])

    def test_pause_reraises_unexpected_exceptions(self):
        """JobLookupError가 아닌 예외는 그대로 raise하여 시스템 오류를 위로 알린다."""
        sched = MagicMock()
        sched.pause_job.side_effect = MemoryError("simulated OOM")

        with self.assertRaises(MemoryError):
            scheduler._pause_daytime_jobs(sched)


class TestBootupSyncHoliday(unittest.TestCase):
    """_bootup_sync_holiday — 부팅 시 1회 휴장/영업 상태 동기화.

    오늘 휴장 → daytime 8개 pause + INFO 1줄.
    영업/주말 → 영업이면 resume(조용히), 주말이면 pause(주말도 휴장 처리).
    """

    def _patch_today(self, year, month, day):
        target = datetime(year, month, day, 6, 0)
        mock_dt = MagicMock()
        mock_dt.now.return_value = target
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt)

    def test_holiday_pauses_daytime_with_info(self):
        """평일 휴장(어린이날) 부팅 → pause + INFO 1줄."""
        sched = MagicMock()
        with self._patch_today(2026, 5, 5), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.INFO) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._bootup_sync_holiday(sched)

        pause_ids = [c.args[0] for c in sched.pause_job.call_args_list]
        self.assertEqual(set(pause_ids), set(scheduler._DAYTIME_JOB_IDS))
        self.assertEqual(sched.resume_job.call_count, 0)

        info_msgs = [r.getMessage() for r in log_ctx.records if r.levelno == logging.INFO]
        self.assertEqual(len(info_msgs), 1)
        self.assertIn("부팅 점검", info_msgs[0])
        self.assertIn("오늘은 휴장일", info_msgs[0])
        self.assertIn("pause 처리 완료", info_msgs[0])

    def test_workday_resumes_daytime_silently(self):
        """평일 영업 부팅 → resume + INFO 없음 (이전 pause 잔여 정리)."""
        sched = MagicMock()
        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertNoLogs("core.scheduler", level=logging.INFO):
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._bootup_sync_holiday(sched)

        resume_ids = [c.args[0] for c in sched.resume_job.call_args_list]
        self.assertEqual(set(resume_ids), set(scheduler._DAYTIME_JOB_IDS))
        self.assertEqual(sched.pause_job.call_count, 0)

    def test_weekend_pauses_without_kis_call(self):
        """주말 부팅 → KIS 호출 없이 휴장 판정 → pause + INFO 1줄."""
        sched = MagicMock()
        with self._patch_today(2026, 5, 2), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.INFO) as log_ctx:
            scheduler._bootup_sync_holiday(sched)

        # 토요일 → 주말 선체크로 KIS 호출 없음
        MockKIS.get_instance.assert_not_called()
        pause_ids = [c.args[0] for c in sched.pause_job.call_args_list]
        self.assertEqual(set(pause_ids), set(scheduler._DAYTIME_JOB_IDS))
        info_msgs = [r.getMessage() for r in log_ctx.records if r.levelno == logging.INFO]
        self.assertTrue(any("부팅 점검" in m and "오늘은 휴장일" in m for m in info_msgs))

    def test_holiday_blocks_evening_misfire(self):
        """휴장일 부팅 → evening_collection의 next_run_time을 다음 정시로 강제 갱신.

        이로써 APScheduler가 어제 23:00 cron의 미스파이어 보상 발화를 트리거하지
        못하게 된다. 보상 발화가 휴장일 daytime을 resume시키는 race를 사전 봉쇄.
        """
        sched = MagicMock()
        evening_job = MagicMock()
        # 5/5(화) 0:30에 부팅했다면 다음 정시 발화는 5/5 23:00
        next_fire_time = datetime(2026, 5, 5, 23, 0)
        evening_job.trigger.get_next_fire_time.return_value = next_fire_time
        sched.get_job.return_value = evening_job

        with self._patch_today(2026, 5, 5), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._bootup_sync_holiday(sched)

        # evening_collection 잡 조회 + next_run_time을 다음 정시로 갱신
        sched.get_job.assert_called_once_with("evening_collection")
        sched.modify_job.assert_called_once_with(
            "evening_collection", next_run_time=next_fire_time
        )

    def test_workday_does_not_block_evening_misfire(self):
        """영업일 부팅 → 미스파이어 보상은 정상 동작해야 하므로 미스파이어 차단 미적용.

        예: 5/4 23:30 부팅 시 5/4 23:00 cron의 미스파이어 보상이 정상 발화되어야
        그날 저녁 수집을 한 번 늦게라도 수행할 수 있다.
        """
        sched = MagicMock()
        with self._patch_today(2026, 5, 6), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = True
            scheduler._bootup_sync_holiday(sched)

        # 영업일에는 evening_collection을 건드리지 않음
        sched.modify_job.assert_not_called()
        sched.get_job.assert_not_called()

    def test_block_misfire_handles_missing_evening_job(self):
        """get_job이 None을 반환하면 modify_job 호출 없이 조용히 통과."""
        sched = MagicMock()
        sched.get_job.return_value = None  # 잡이 없는 경우

        with self._patch_today(2026, 5, 5), \
             patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._bootup_sync_holiday(sched)

        sched.get_job.assert_called_once_with("evening_collection")
        sched.modify_job.assert_not_called()

    def test_block_misfire_handles_job_lookup_error(self):
        """미스파이어 차단 도중 JobLookupError 발생 시 WARNING 후 부팅 계속.

        실제 APScheduler get_job은 JobLookupError를 잡아 None을 반환하므로
        예외가 raise될 수 있는 현실적 경로는 modify_job. side_effect를 그쪽에
        둬서 실제 가능 경로를 검증한다.
        """
        from apscheduler.jobstores.base import JobLookupError
        sched = MagicMock()
        evening_job = MagicMock()
        evening_job.trigger.get_next_fire_time.return_value = datetime(2026, 5, 5, 23, 0)
        sched.get_job.return_value = evening_job
        sched.modify_job.side_effect = JobLookupError("evening_collection")

        with self._patch_today(2026, 5, 5), \
             patch("services.kis_api.KISApiService") as MockKIS, \
             self.assertLogs("core.scheduler", level=logging.WARNING) as log_ctx:
            MockKIS.get_instance.return_value.is_trading_day.return_value = False
            scheduler._bootup_sync_holiday(sched)

        warning_msgs = [
            r.getMessage() for r in log_ctx.records if r.levelno == logging.WARNING
        ]
        self.assertTrue(
            any("미스파이어 차단 실패" in m for m in warning_msgs),
            f"미스파이어 차단 실패 WARNING이 있어야 함. 실제: {warning_msgs}",
        )
        # 부팅 동기화 자체는 계속 진행 (pause는 정상 처리됨)
        pause_ids = [c.args[0] for c in sched.pause_job.call_args_list]
        self.assertEqual(set(pause_ids), set(scheduler._DAYTIME_JOB_IDS))

    def test_weekend_also_blocks_evening_misfire(self):
        """주말 부팅도 휴장 판정이므로 _block_evening_misfire가 호출되어야 한다.

        토요일 부팅 시 _is_market_holiday()=True → _bootup_sync_holiday가
        _block_evening_misfire를 호출해야 한다. 주말에도 misfire 차단이 필요함:
        금요일 23:00 cron이 토요일 부팅 1시간 이내에 misfire 보상 발화될 수 있다.
        """
        sched = MagicMock()
        evening_job = MagicMock()
        next_fire_time = datetime(2026, 5, 4, 23, 0)  # 다음 평일(월) 23:00
        evening_job.trigger.get_next_fire_time.return_value = next_fire_time
        sched.get_job.return_value = evening_job

        with self._patch_today(2026, 5, 2), \
             patch("services.kis_api.KISApiService"), \
             self.assertLogs("core.scheduler", level=logging.INFO):
            scheduler._bootup_sync_holiday(sched)

        # 주말도 휴장이므로 misfire 차단을 위해 get_job 호출해야 함
        sched.get_job.assert_called_with("evening_collection")
        sched.modify_job.assert_called_once_with(
            "evening_collection", next_run_time=next_fire_time
        )


class TestBlockEveningMisfireDirect(unittest.TestCase):
    """_block_evening_misfire 직접 단위 테스트.

    _bootup_sync_holiday를 통하지 않고 함수 자체의 계약을 검증한다:
    - get_next_fire_time 호출 시 전달되는 인자가 (None, datetime.now()) 형태인지
    - trigger 속성이 없는 잡(AttributeError)도 WARNING 후 조용히 통과하는지
    - modify_job에 전달되는 next_run_time이 get_next_fire_time 반환값과 일치하는지
    """

    def _patch_now(self, year, month, day, hour, minute):
        now = datetime(year, month, day, hour, minute)
        mock_dt = MagicMock()
        mock_dt.now.return_value = now
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return patch("core.scheduler.datetime", mock_dt), now

    def test_get_next_fire_time_called_with_none_and_now(self):
        """_block_evening_misfire가 trigger.get_next_fire_time(None, now)로 호출하는지 검증.

        소스: evening_job.trigger.get_next_fire_time(None, datetime.now())
        mock의 return_value만 검증하는 기존 테스트와 달리, 호출 인자까지 검증한다.
        인자가 바뀌면(예: prev_fire_time이 None이 아닌 값으로 교체) 실제 APScheduler의
        get_next_fire_time 동작이 달라져 잘못된 next_run_time이 설정될 수 있다.
        """
        dt_patch, frozen_now = self._patch_now(2026, 5, 5, 0, 30)
        next_fire_time = datetime(2026, 5, 5, 23, 0)

        sched = MagicMock()
        evening_job = MagicMock()
        evening_job.trigger.get_next_fire_time.return_value = next_fire_time
        sched.get_job.return_value = evening_job

        with dt_patch:
            scheduler._block_evening_misfire(sched)

        # get_next_fire_time은 반드시 (None, frozen_now) 인자로 호출되어야 함
        evening_job.trigger.get_next_fire_time.assert_called_once_with(None, frozen_now)
        sched.modify_job.assert_called_once_with(
            "evening_collection", next_run_time=next_fire_time
        )

    def test_next_run_time_set_to_value_from_get_next_fire_time(self):
        """modify_job의 next_run_time이 get_next_fire_time의 반환값과 정확히 일치.

        중간에 값 변환이 없어야 한다. 만약 누군가 +1일 등 오프셋을 추가하면
        실제 misfire 차단이 의도와 다르게 작동한다.
        """
        sched = MagicMock()
        evening_job = MagicMock()
        # 금요일 부팅 → 다음 발화는 월요일 23:00 (주말 건너뜀)
        expected_next = datetime(2026, 5, 11, 23, 0)
        evening_job.trigger.get_next_fire_time.return_value = expected_next
        sched.get_job.return_value = evening_job

        scheduler._block_evening_misfire(sched)

        call_kwargs = sched.modify_job.call_args.kwargs
        self.assertEqual(
            call_kwargs["next_run_time"], expected_next,
            "modify_job의 next_run_time이 get_next_fire_time 반환값과 일치해야 함"
        )


if __name__ == "__main__":
    unittest.main()
