"""파이프라인 체크포인트 - 정전/재시작 후 이어서 실행"""
import logging
from datetime import datetime

from core.database import Database

logger = logging.getLogger(__name__)

# 파이프라인 단계 정의 (순서대로)
# 주의: "monitor"는 반복 실행 작업이므로 여기 포함하지 않음
PIPELINE_STAGES = [
    "evening_collection",
    "morning_collection",
    "morning_pipeline",
    "morning_report",
    "report",
]

# 아침 파이프라인 내부 단계 (순서대로)
# 실제 파이프라인은 "morning:watchlist_saved" 마커만 set 한다.
# 세부 서브스테이지 복구 계획이 생기기 전까지는 실제 사용 키와 일치시킨다.
MORNING_SUBSTAGES = [
    "watchlist_saved",
]


class CheckpointManager:
    """파이프라인 진행 상태를 DB에 저장하여 복구 지원

    각 단계 시작/완료를 기록하고, 재시작 시 마지막 완료 지점부터
    이어서 실행할 수 있도록 정보를 제공합니다.
    """

    def __init__(self, db: Database):
        self._db = db

    def _today(self) -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _key(self, stage: str) -> str:
        return f"checkpoint:{self._today()}:{stage}"

    def mark_started(self, stage: str):
        """단계 시작 기록"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._db.set_state(self._key(stage), f"RUNNING|{now}")
        logger.debug("[체크포인트] %s 시작", stage)

    def mark_completed(self, stage: str):
        """단계 완료 기록"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._db.set_state(self._key(stage), f"DONE|{now}")
        logger.debug("[체크포인트] %s 완료", stage)

    def mark_failed(self, stage: str, error: str = ""):
        """단계 실패 기록"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._db.set_state(
            self._key(stage), f"FAILED|{now}|{error[:200]}"
        )
        logger.debug("[체크포인트] %s 실패: %s", stage, error[:100])

    def get_status(self, stage: str) -> dict:
        """특정 단계의 상태 조회

        Returns:
            {"status": "DONE"|"RUNNING"|"FAILED"|None, "timestamp": str, "error": str}
        """
        value = self._db.get_state(self._key(stage))
        if not value:
            return {"status": None, "timestamp": "", "error": ""}

        parts = value.split("|", 2)
        status = parts[0] if parts else None
        timestamp = parts[1] if len(parts) > 1 else ""
        error = parts[2] if len(parts) > 2 else ""

        return {"status": status, "timestamp": timestamp, "error": error}

    def is_completed(self, stage: str) -> bool:
        """해당 단계가 오늘 이미 완료되었는지 확인"""
        return self.get_status(stage)["status"] == "DONE"

    def is_active(self, stage: str, stale_threshold_minutes: int = 120) -> bool:
        """해당 단계가 완료됐거나(DONE) 진행 중(RUNNING)이면 True.

        파이프라인 진입 락으로 사용된다. RUNNING 상태가 stale_threshold_minutes
        이상 경과하면 프로세스 크래시로 남은 stale 상태로 간주해 False 를 반환해
        새 실행이 진입할 수 있게 한다.
        """
        info = self.get_status(stage)
        status = info["status"]

        if status == "DONE":
            return True

        if status == "RUNNING":
            try:
                started_at = datetime.strptime(
                    info["timestamp"], "%Y-%m-%d %H:%M:%S",
                )
                elapsed_sec = (datetime.now() - started_at).total_seconds()
                if elapsed_sec > stale_threshold_minutes * 60:
                    logger.warning(
                        "[체크포인트] %s RUNNING 상태가 %d분 경과 — stale 로 간주해 진입 허용",
                        stage, stale_threshold_minutes,
                    )
                    return False
            except (ValueError, TypeError):
                # 타임스탬프 파싱 실패 시 보수적으로 RUNNING 유지
                pass
            return True

        return False

    def get_resume_point(self) -> dict:
        """재시작 시 어디서부터 이어해야 하는지 판단

        Returns:
            {
                "resume_from": str | None,  # 이어할 단계 이름
                "completed": list[str],     # 완료된 단계 목록
                "all_done": bool,           # 오늘 모든 단계 완료 여부
            }
        """
        completed = []
        resume_from = None

        for stage in PIPELINE_STAGES:
            info = self.get_status(stage)

            if info["status"] == "DONE":
                completed.append(stage)
            elif info["status"] == "RUNNING":
                # 실행 중이었다면 정전으로 중단된 것 → 이 단계부터 재시작
                resume_from = stage
                break
            elif info["status"] == "FAILED":
                # 실패했던 단계 → 재시도
                resume_from = stage
                break
            else:
                # 아직 시작 안 한 단계
                resume_from = stage
                break

        all_done = len(completed) == len(PIPELINE_STAGES)

        return {
            "resume_from": resume_from,
            "completed": completed,
            "all_done": all_done,
        }

    def get_morning_resume_point(self) -> dict:
        """아침 파이프라인 내부 세부 복구 지점 판단

        Returns:
            {
                "resume_from": str | None,
                "completed": list[str],
                "all_done": bool,
            }
        """
        completed = []
        resume_from = None

        for substage in MORNING_SUBSTAGES:
            key = f"morning:{substage}"
            info = self.get_status(key)

            if info["status"] == "DONE":
                completed.append(substage)
            else:
                resume_from = substage
                break

        all_done = len(completed) == len(MORNING_SUBSTAGES)

        return {
            "resume_from": resume_from,
            "completed": completed,
            "all_done": all_done,
        }

    def get_today_summary(self) -> str:
        """오늘의 체크포인트 현황을 사람이 읽을 수 있는 형태로 반환"""
        lines = [f"=== 체크포인트 현황 ({self._today()}) ==="]

        for stage in PIPELINE_STAGES:
            info = self.get_status(stage)
            status = info["status"] or "대기"
            symbol = {"DONE": "V", "RUNNING": "~", "FAILED": "X"}.get(
                status, "-"
            )
            line = f"  [{symbol}] {stage}"
            if info["timestamp"]:
                line += f" ({info['timestamp']})"
            if info["error"]:
                line += f" - {info['error'][:50]}"
            lines.append(line)

        return "\n".join(lines)
