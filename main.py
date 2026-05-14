"""자동매매 시스템 메인 진입점 - 정전/네트워크 장애 자동 복구 지원"""
import argparse
import logging
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

from config.settings import AppConfig, LOGS_DIR
from core.checkpoint import CheckpointManager
from core.claude_client import ClaudeClient
from core.database import Database
from core.retry import check_internet, wait_for_internet
from core.scheduler import TradingScheduler, _is_market_holiday
from pipeline import TradingPipeline


class DailyFileHandler(logging.FileHandler):
    """파일명에 날짜 포함 + 자정 자동 전환 + N일 초과 파일은 Archive 로 이동.

    활성 파일: logs/trading_YYYY-MM-DD.log
    Archive 시점: 자정 전환 후 첫 emit 호출 (다음 날 첫 로그).
    keep_days 이전 trading_*.log 가 logs/Archive/ 로 이동 (삭제하지 않고 보관).
    레거시 logs/trading.log 는 패턴(trading_*.log) 미일치라 영향 없음.
    """

    def __init__(self, log_dir, base_name="trading", encoding="utf-8", keep_days=14):
        self._log_dir = Path(log_dir)
        self._archive_dir = self._log_dir / "Archive"
        self._base_name = base_name
        self._keep_days = keep_days
        self._current_date = self._today()
        super().__init__(self._path_for(self._current_date), encoding=encoding)

    @staticmethod
    def _today():
        return datetime.now().strftime("%Y-%m-%d")

    def _path_for(self, date_str):
        return str(self._log_dir / f"{self._base_name}_{date_str}.log")

    def _archive_old_files(self):
        """current_date 기준 keep_days 이전 trading_*.log 를 Archive/ 로 이동."""
        try:
            self._archive_dir.mkdir(exist_ok=True)
        except OSError:
            return
        cutoff = datetime.strptime(self._current_date, "%Y-%m-%d") - timedelta(
            days=self._keep_days
        )
        for f in self._log_dir.glob(f"{self._base_name}_*.log"):
            try:
                date_part = f.stem.split("_", 1)[1]
                file_date = datetime.strptime(date_part, "%Y-%m-%d")
            except (IndexError, ValueError):
                continue
            if file_date < cutoff:
                try:
                    shutil.move(str(f), str(self._archive_dir / f.name))
                except OSError:
                    pass

    def emit(self, record):
        today = self._today()
        if today != self._current_date:
            self.close()
            self._current_date = today
            self.baseFilename = self._path_for(today)
            self.stream = self._open()
            self._archive_old_files()
        super().emit(record)


def setup_logging(log_level: str = "INFO"):
    """로깅 설정"""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    # Windows cp949 인코딩 문제 방지: stdout을 utf-8로 강제
    import io
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    logging.basicConfig(
        level=getattr(logging, log_level.upper()),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            DailyFileHandler(LOGS_DIR, keep_days=14),
        ],
    )


def main():
    parser = argparse.ArgumentParser(description="AI 자동매매 시스템")
    parser.add_argument(
        "--mode",
        choices=["schedule", "once", "test", "recover"],
        default="schedule",
        help="실행 모드: schedule(스케줄 자동), once(1회 전체 실행), test(테스트), recover(정전 복구)",
    )
    parser.add_argument("--log-level", default="INFO", help="로그 레벨")
    args = parser.parse_args()

    config = AppConfig()
    setup_logging(args.log_level)
    logger = logging.getLogger(__name__)

    logger.info("=== AI 자동매매 시스템 시작 ===")
    logger.info("모드: %s", args.mode)
    logger.info("초기 자금: %s원", f"{config.risk.initial_capital:,}")
    logger.info("모의투자 모드")

    # 인터넷 연결 대기 (정전 복구 시 네트워크가 아직 안 올라올 수 있음)
    if not check_internet():
        logger.warning("인터넷 연결 없음 - 복구 대기 중 (최대 5분)...")
        if not wait_for_internet(check_interval=10, max_wait=300):
            logger.error("인터넷 연결 실패 - 시스템 종료")
            sys.exit(1)
        logger.info("인터넷 연결 복구됨")

    # 핵심 컴포넌트 초기화
    claude = ClaudeClient()
    db = Database(config.db_path)
    pipeline = TradingPipeline(config, claude, db)

    if args.mode == "test":
        logger.info("테스트 모드 - 간단한 연결 확인")
        _run_test(claude)

    elif args.mode == "once":
        logger.info("1회 전체 파이프라인 실행")
        pipeline.run_full_cycle()

    elif args.mode == "recover":
        logger.info("복구 모드 - 미완료 단계부터 이어서 실행")
        _run_recovery(pipeline, db, logger)

    elif args.mode == "schedule":
        logger.info("스케줄 모드 - 자동 실행 시작")
        scheduler = TradingScheduler(config, pipeline)
        scheduler.setup()

        # 스케줄러 시작 후 백그라운드에서 복구 실행 (스케줄 작업 누락 방지)
        import threading
        recovery_thread = threading.Thread(
            target=_run_recovery, args=(pipeline, db, logger),
            name="recovery", daemon=True,
        )
        recovery_thread.start()

        try:
            scheduler.start()
        except KeyboardInterrupt:
            logger.info("사용자에 의해 중지됨")
            scheduler.stop()


def _run_recovery(pipeline: TradingPipeline, db: Database, logger):
    """체크포인트 기반 복구 - 미완료 단계부터 이어서 실행.

    휴장일에는 복구 자체가 무의미하고 매매 의사결정으로 이어질 위험이 있다.
    cron은 _bootup_sync_holiday로 pause되지만 이 함수는 cron과 별개로 pipeline
    메서드를 직접 호출하므로 별도 가드가 필요. 미완료 단계가 있어도 다음
    영업일 정시 cron이 처리하도록 두는 것이 안전.
    """
    if _is_market_holiday():
        logger.info("[복구] 오늘은 휴장일 — 복구 스킵")
        return

    checkpoint = CheckpointManager(db)
    resume = checkpoint.get_resume_point()

    logger.info(checkpoint.get_today_summary())

    if resume["all_done"]:
        logger.info("[복구] 오늘 모든 단계 완료 - 복구 불필요")
        return

    if not resume["resume_from"]:
        logger.info("[복구] 실행할 단계 없음")
        return

    completed = resume["completed"]
    resume_from = resume["resume_from"]
    logger.info("[복구] 완료된 단계: %s", completed or "없음")
    logger.info("[복구] %s 단계부터 이어서 실행", resume_from)

    # 현재 시간 기반으로 실행 가능한 단계만 실행
    from datetime import datetime
    now = datetime.now()
    hour = now.hour

    stage_runners = {
        "evening_collection": pipeline.run_evening_collection,
        "morning_collection": pipeline.run_morning_collection,
        "morning_pipeline": pipeline.run_morning_pipeline,
        "morning_report": pipeline.run_morning_report,
        "report": pipeline.run_report,
    }

    # 각 단계는 내부에서 is_completed 체크하므로 순서대로 호출하면 됨
    # 체크포인트가 있는 단계는 자동으로 건너뜀
    from core.checkpoint import PIPELINE_STAGES

    started = False
    for stage in PIPELINE_STAGES:
        if stage == resume_from:
            started = True
        if not started:
            continue

        runner = stage_runners.get(stage)
        if not runner:
            continue

        # 시간대별 실행 가능 여부 체크 (실제 스케줄 시간 기준)
        if stage == "evening_collection" and hour < 22:
            logger.info("[복구] %s - 아직 시간 안 됨 (22시 이후)", stage)
            continue
        if stage == "morning_collection" and hour < 7:
            logger.info("[복구] %s - 아직 시간 안 됨 (7시 이후)", stage)
            continue
        if stage == "morning_pipeline" and hour < 8:
            logger.info("[복구] %s - 아직 시간 안 됨 (8시 이후)", stage)
            continue
        if stage == "morning_report" and hour < 8:
            logger.info("[복구] %s - 아직 시간 안 됨 (8시 이후)", stage)
            continue
        if stage == "report" and hour < 15:
            logger.info("[복구] %s - 아직 시간 안 됨 (15시 이후)", stage)
            continue

        try:
            logger.info("[복구] %s 실행 중...", stage)
            runner()
        except ConnectionError as e:
            logger.error("[복구] %s 네트워크 오류: %s", stage, e)
            break
        except Exception as e:
            logger.error("[복구] %s 실행 실패: %s", stage, e)
            checkpoint.mark_failed(stage, str(e))


def _run_test(claude: ClaudeClient):
    """간단한 연결 테스트"""
    logger = logging.getLogger(__name__)

    # 인터넷 연결 확인
    if check_internet():
        logger.info("인터넷 연결: OK")
    else:
        logger.error("인터넷 연결: FAIL")

    logger.info("Claude Code CLI 연결 테스트...")
    response = claude.ask("안녕? 간단히 '연결 성공'이라고만 답해줘.", model="haiku")

    if response.success:
        logger.info("Claude 연결 성공: %s", response.content[:50])
    else:
        logger.error("Claude 연결 실패: %s", response.error)


if __name__ == "__main__":
    main()
