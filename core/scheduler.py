"""APScheduler 기반 작업 스케줄러 - 장애 복원력 내장"""
import logging
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from config.settings import AppConfig

logger = logging.getLogger(__name__)

# 스케줄러 timezone — 모든 cron이 Asia/Seoul 기준으로 동작.
# datetime.now()를 timezone-naive로 사용하면 UTC 시스템(도커/CI)에서 잘못된
# 시각으로 계산되어 미스파이어 차단이 실패할 수 있어, KST를 명시적으로 부여한다.
_KST = ZoneInfo("Asia/Seoul")

# 2026년 한국 증시 휴장일 (KIS chk-holiday API 실패 시 fallback용)
# 매년 초에 KRX 휴장일 공시 확인 후 업데이트 필요.
# 주말과 겹치는 본 휴장일(현충일 6/6 토, 광복절 8/15 토, 추석 9/26 토,
# 개천절 10/3 토, 부처님오신날 5/24 일)은 _is_market_holiday()의
# weekday() 선체크에서 처리되므로 여기에 포함하지 않는다.
_KR_MARKET_HOLIDAYS_2026 = {
    "2026-01-01",  # 신정
    "2026-02-16",  # 설날 연휴
    "2026-02-17",  # 설날
    "2026-02-18",  # 설날 연휴
    "2026-03-01",  # 삼일절 (일요일 → 03-02 대체)
    "2026-03-02",  # 삼일절 대체공휴일
    "2026-05-01",  # 근로자의 날
    "2026-05-05",  # 어린이날
    "2026-05-25",  # 부처님오신날 대체공휴일 (5/24 일요일 → 월요일)
    "2026-06-03",  # 지방선거
    "2026-08-17",  # 광복절 대체공휴일 (8/15 토요일 → 월요일)
    "2026-09-24",  # 추석 연휴
    "2026-09-25",  # 추석
    "2026-09-28",  # 추석 대체공휴일 (9/26 토요일 → 월요일)
    "2026-10-05",  # 개천절 대체공휴일 (10/3 토요일 → 월요일)
    "2026-10-09",  # 한글날
    "2026-12-25",  # 크리스마스
    "2026-12-31",  # 연말 휴장
}

# fallback WARNING 중복 방지: 같은 날짜는 첫 호출에만 경고를 띄운다.
# (KIS chk-holiday는 모의투자 환경에서 미지원이라 매 cron마다 fallback이
# 호출되는데, 그때마다 WARNING을 찍으면 로그가 시끄러워짐.)
# Lock으로 check-then-add 임계 구간을 보호해 멀티스레드 cron에서도 정확히 1회.
_warned_holiday_fallback_dates: set[str] = set()
_warned_holiday_fallback_lock = threading.Lock()


def _is_market_holiday() -> bool:
    """오늘이 한국 증시 휴장일인지 확인.

    0차: 주말(토/일) 즉시 휴장 판정 — KIS 호출 없이 빠르게 차단
    1차: KIS chk-holiday API (1일 1회 캐시, 네트워크 오류 시 10초 간격 5회 재시도)
    2차 fallback: 하드코딩된 _KR_MARKET_HOLIDAYS_2026
    """
    today_dt = datetime.now()

    # 0차: 주말은 KIS 호출 없이 즉시 차단 (토/일 재시작 시 50초 블로킹 방지)
    if today_dt.weekday() >= 5:  # 5=토, 6=일
        return True

    today_iso = today_dt.strftime("%Y-%m-%d")
    today_compact = today_dt.strftime("%Y%m%d")

    # 1차: KIS API 우선
    try:
        from services.kis_api import KISApiService

        kis = KISApiService.get_instance()
        is_open = kis.is_trading_day(today_compact)
        return not is_open
    except Exception as e:
        # 같은 날 첫 호출만 WARNING (race condition 방지를 위해 lock 안에서 판정)
        with _warned_holiday_fallback_lock:
            should_warn = today_iso not in _warned_holiday_fallback_dates
            if should_warn:
                _warned_holiday_fallback_dates.add(today_iso)

        if should_warn:
            # 네트워크 5회 재시도 실패는 RuntimeError 메시지에 "재시도 모두 실패" 포함.
            # 그 외(rt_cd 영구 오류, 빈 output)는 모의투자 환경에서 발생하는 영구 오류.
            if "재시도 모두 실패" in str(e):
                logger.warning(
                    "[스케줄러] KIS 영업일 조회 실패 — 하드코딩된 휴장일 데이터로 영업일 여부를 판정합니다.\n"
                    "  사유: 네트워크 또는 KIS 서버 장애로 추정됩니다.\n"
                    "  오늘 1회만 표시. KIS 응답: %s",
                    e,
                )
            else:
                logger.warning(
                    "[스케줄러] KIS 영업일 조회 실패 — 하드코딩된 휴장일 데이터로 영업일 여부를 판정합니다.\n"
                    "  사유: 모의투자 서버는 chk-holiday API 미지원 (실전 전환 시 자동 해소).\n"
                    "  오늘 1회만 표시. KIS 응답: %s",
                    e,
                )
        else:
            logger.debug(
                "[스케줄러] KIS 영업일 조회 fallback (캐시 hit): %s", e,
            )

    # 2차 fallback: 하드코딩 휴장일 리스트
    return today_iso in _KR_MARKET_HOLIDAYS_2026


def _next_weekday_is_holiday() -> bool:
    """오늘 이후 가장 가까운 평일이 휴장일인지 확인 (저녁 수집 가드용).

    저녁 수집은 cron이 mon-fri로 발화되지만, 다음 평일이 휴장이면 그날 거래
    자체가 없어 오늘 저녁 수집은 의미가 없다. 예: 월요일 저녁(다음 평일 화요일이
    어린이날 휴장) → 스킵. 단, 금요일 저녁의 다음 평일은 월요일이므로 정상 수행.

    KIS API가 실패하면 하드코딩된 _KR_MARKET_HOLIDAYS_2026로 fallback.
    매 5분 cron이 아니라 1일 1회(18:00)에만 호출되므로 별도 캐시 없이도
    KIS 호출은 충분히 적다.
    """
    next_day = datetime.now() + timedelta(days=1)
    while next_day.weekday() >= 5:  # 5=토, 6=일 → 다음 평일까지 전진
        next_day += timedelta(days=1)

    next_iso = next_day.strftime("%Y-%m-%d")
    next_compact = next_day.strftime("%Y%m%d")

    try:
        from services.kis_api import KISApiService

        kis = KISApiService.get_instance()
        is_open = kis.is_trading_day(next_compact)
        return not is_open
    except Exception:
        # _is_market_holiday가 같은 fallback 메시지를 매일 1회 표시하므로
        # 여기서는 조용히 처리 (중복 WARNING 회피).
        return next_iso in _KR_MARKET_HOLIDAYS_2026


# 휴장 점검 결과에 따라 일괄 pause/resume할 daytime 작업 ID들.
# 저녁 수집(`evening_collection`)은 다음 거래일 휴장 점검 트리거이자 daytime
# resume 트리거이므로 pause 대상에서 제외한다.
_DAYTIME_JOB_IDS = (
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


def _pause_daytime_jobs(sched) -> None:
    """daytime cron 8개를 일괄 pause. 잡 lookup 실패는 WARNING 후 계속.

    JobLookupError는 _DAYTIME_JOB_IDS와 setup() add_job id 불일치(코드 결함)를
    의미한다. 첫 잡 실패가 나머지 7개 처리를 막지 않도록 개별 try/except로 보호.
    그 외 예외는 의도치 않은 시스템 오류로 보고 그대로 raise한다.
    """
    for job_id in _DAYTIME_JOB_IDS:
        try:
            sched.pause_job(job_id)
        except JobLookupError as e:
            logger.warning(
                "[스케줄러] pause_job 실패 - 잡 ID 누락 가능성 (%s): %s", job_id, e
            )


def _resume_daytime_jobs(sched) -> None:
    """daytime cron 8개를 일괄 resume. 잡 lookup 실패는 WARNING 후 계속.

    Note: APScheduler의 resume_job은 호출 때마다 next_run_time을 재계산한다.
    즉 이미 active한 잡에 호출하면 다음 발화 시각이 갱신되므로 엄밀히 멱등은
    아니지만, CronTrigger의 다음 발화 시각은 결정론적이라 결과적으로 동일하다.
    """
    for job_id in _DAYTIME_JOB_IDS:
        try:
            sched.resume_job(job_id)
        except JobLookupError as e:
            logger.warning(
                "[스케줄러] resume_job 실패 - 잡 ID 누락 가능성 (%s): %s", job_id, e
            )


def _block_evening_misfire(sched) -> None:
    """휴장일 부팅 시 evening_collection의 미스파이어 보상 발화를 차단.

    APScheduler의 misfire_grace_time(3600초) 안에 부팅되면, 어제 23:00 cron의
    미스파이어가 보상으로 한 번 발화될 수 있다. 휴장일 새벽 부팅 시 이 보상
    발화는 _safe_run_evening을 호출하고, 그 안에서 _next_weekday_is_holiday()가
    내일(영업일)을 보고 daytime을 resume시켜 휴장일 매매를 유발한다.

    next_run_time을 다음 정상 발화 시각(다음 mon-fri 23:00)으로 강제 이동시키면
    APScheduler가 이 잡을 미스파이어로 판정하지 않으므로 보상 발화가 막힌다.
    영업일 부팅에서는 이 함수를 호출하지 않으므로 보상 발화는 정상 동작한다.
    """
    try:
        evening_job = sched.get_job("evening_collection")
        if evening_job is not None:
            # tz-aware now를 명시적으로 전달해 시스템 timezone(UTC 등)에 의존하지 않게 함.
            next_fire = evening_job.trigger.get_next_fire_time(
                None, datetime.now(tz=_KST)
            )
            sched.modify_job("evening_collection", next_run_time=next_fire)
    except JobLookupError as e:
        logger.warning(
            "[스케줄러] evening_collection 미스파이어 차단 실패: %s", e
        )


def _bootup_sync_holiday(sched) -> None:
    """부팅 시점에 휴장 상태와 cron pause 상태를 일치시킴.

    재시작 시점이 23시 점검 cron 발화 전/후 어디든 일관된 상태를 만든다.
    오늘이 휴장이면:
        1) daytime 8개를 pause한다.
        2) evening_collection의 미스파이어 보상 발화를 차단해(_block_evening_misfire),
           휴장일 새벽 부팅 시 어제 23:00 cron이 다시 발화되어 daytime을
           resume시키는 race를 사전 봉쇄한다.
    영업일이면 이전에 pause된 게 남아있을 가능성을 대비해 resume만 수행
    (영업일에는 별도 INFO 없음, 보상 발화도 차단하지 않음).
    """
    if _is_market_holiday():
        _pause_daytime_jobs(sched)
        _block_evening_misfire(sched)
        logger.info("[스케줄러] 부팅 점검 — 오늘은 휴장일, pause 처리 완료")
    else:
        _resume_daytime_jobs(sched)


def _safe_run(func, name: str):
    """daytime 작업 래퍼 - 예외 발생해도 스케줄러가 죽지 않도록 보호.

    휴장일에는 _bootup_sync_holiday + _safe_run_evening의 pause 처리로 cron
    자체가 발화하지 않으므로 별도 휴장 체크를 두지 않는다.
    """
    try:
        func()
    except Exception as e:
        logger.error("[스케줄러] %s 실행 중 오류 (스케줄러는 계속 동작): %s", name, e)


def _safe_run_evening(sched, func, name: str):
    """저녁 수집 cron(mon-fri) 래퍼 — 다음 거래일 휴장 점검 트리거 겸 본체 실행.

    1. 다음 거래일 휴장 → daytime 8개 pause + 안내 INFO 1줄
    2. 다음 거래일 영업 → daytime 8개 resume (조용히)
    3. 저녁 수집 본체는 평일 매일 실행. 휴장일에도 cron이 발화돼야 다음날
       점검 트리거가 유지되므로 본체 스킵 분기를 두지 않는다.
    """
    if _next_weekday_is_holiday():
        _pause_daytime_jobs(sched)
        logger.info(
            "[스케줄러] 내일은 휴장일 입니다. - 저녁 데이터 수집만 실행하고 "
            "이외의 작업은 pause 됩니다."
        )
    else:
        _resume_daytime_jobs(sched)
    try:
        func()
    except Exception as e:
        logger.error("[스케줄러] %s 실행 중 오류 (스케줄러는 계속 동작): %s", name, e)


class TradingScheduler:
    """자동매매 스케줄러 - 에이전트 파이프라인을 시간에 맞춰 실행"""

    def __init__(self, config: AppConfig, pipeline):
        self._config = config
        self._pipeline = pipeline
        self._scheduler = BlockingScheduler(timezone="Asia/Seoul")
        # misfire_grace_time: 정전 등으로 놓친 작업을 지정 시간 내 실행
        self._scheduler.configure(
            job_defaults={
                "misfire_grace_time": 3600,  # 1시간 이내 놓친 작업은 즉시 실행
                "coalesce": True,            # 여러 번 놓친 건 1회만 실행
                "max_instances": 1,          # 동시 실행 방지
            }
        )

    def setup(self):
        """스케줄 등록"""
        schedule = self._config.schedule

        # 저녁 정보 수집 - mon-fri 매일 발화. 다음 거래일 휴장 점검 트리거 겸 본체 실행.
        # 휴장 시 daytime 8개 pause + INFO 1줄, 영업이면 resume(조용히). 본체는 항상 실행.
        h, m = schedule.evening_collection.split(":")
        self._scheduler.add_job(
            lambda: _safe_run_evening(
                self._scheduler, self._pipeline.run_evening_collection, "저녁 수집"
            ),
            CronTrigger(hour=int(h), minute=int(m), day_of_week="mon-fri"),
            id="evening_collection",
            name="저녁 정보 수집",
        )

        # 아침 글로벌 수집 (07:00) - 평일만
        h, m = schedule.morning_collection.split(":")
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_morning_collection, "아침 수집"),
            CronTrigger(hour=int(h), minute=int(m), day_of_week="mon-fri"),
            id="morning_collection",
            name="아침 글로벌 수집",
        )

        # 아침 파이프라인 (08:10) - 테마발굴→정량검증→포폴매니저→리스크→전략→매매
        h, m = schedule.strategy_planning.split(":")
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_morning_pipeline, "아침 파이프라인"),
            CronTrigger(hour=int(h), minute=int(m), day_of_week="mon-fri"),
            id="morning_pipeline",
            name="아침 파이프라인 (테마→정량→매니저→리스크→전략→매매)",
        )

        # 동시호가 주문 (08:30) - pre_market=true 종목 지정가 주문
        h, m = schedule.premarket_order.split(":")
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_premarket_orders, "동시호가 주문"),
            CronTrigger(hour=int(h), minute=int(m), day_of_week="mon-fri"),
            id="premarket_orders",
            name="동시호가 주문",
        )

        # 오전 분석 보고서 (08:40) - 아침 파이프라인 완료 후 보고서 생성
        h, m = schedule.morning_report.split(":")
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_morning_report, "오전 보고서"),
            CronTrigger(hour=int(h), minute=int(m), day_of_week="mon-fri"),
            id="morning_report",
            name="오전 분석 보고서",
        )

        # 워치리스트 만료 (15:30) - 미체결 EXPIRED 처리
        h, m = schedule.watchlist_expiry.split(":")
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_expire_watchlist, "워치리스트 만료"),
            CronTrigger(hour=int(h), minute=int(m), day_of_week="mon-fri"),
            id="watchlist_expiry",
            name="워치리스트 만료",
        )

        # 장중 모니터링 (monitor_interval_minutes 간격) - 평일, 장중만
        # hour 9-14: monitor_interval_minutes 단위, hour 15: 0~25분만 (15:30 장 마감 전까지)
        interval = schedule.monitor_interval_minutes
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_monitor, "장중 모니터링"),
            CronTrigger(
                minute=f"*/{interval}",
                hour="9-14",
                day_of_week="mon-fri",
            ),
            id="market_monitor",
            name="장중 모니터링 (09~15시)",
        )
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_monitor, "장중 모니터링(15시)"),
            CronTrigger(
                minute=f"0-25/{interval}",
                hour="15",
                day_of_week="mon-fri",
            ),
            id="market_monitor_15",
            name="장중 모니터링 (15:00~15:25)",
        )

        # DART 공시 체크 (5분 간격 고정) - 모니터링과 분리된 잡
        # DART 외부 API 호출 빈도 제한이 있어 monitor_interval과 무관하게 5분 유지.
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_dart_check, "DART 공시 체크"),
            CronTrigger(
                minute="*/5",
                hour="9-14",
                day_of_week="mon-fri",
            ),
            id="dart_monitor",
            name="DART 공시 체크 (09~15시)",
        )
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_dart_check, "DART 공시 체크(15시)"),
            CronTrigger(
                minute="0-25/5",
                hour="15",
                day_of_week="mon-fri",
            ),
            id="dart_monitor_15",
            name="DART 공시 체크 (15:00~15:25)",
        )

        # 보고서 생성 (16:00)
        h, m = schedule.report_generation.split(":")
        self._scheduler.add_job(
            lambda: _safe_run(self._pipeline.run_report, "보고서 생성"),
            CronTrigger(hour=int(h), minute=int(m), day_of_week="mon-fri"),
            id="report_generation",
            name="보고서 생성",
        )

        logger.info("스케줄 등록 완료")

    def start(self):
        """스케줄러 시작 — 본격 시작 직전 휴장 상태 동기화로 daytime cron pause 보정"""
        logger.info("자동매매 스케줄러 시작 (%s)", datetime.now().strftime("%Y-%m-%d %H:%M"))
        self._print_schedule()
        _bootup_sync_holiday(self._scheduler)
        self._scheduler.start()

    def stop(self):
        """스케줄러 중지"""
        self._scheduler.shutdown()
        logger.info("스케줄러 중지")

    def _print_schedule(self):
        """등록된 스케줄 출력"""
        logger.info("=== 등록된 스케줄 ===")
        for job in self._scheduler.get_jobs():
            logger.info("  %s: %s", job.name, job.trigger)
