"""감사 추적 (Audit Trail) - LLM 호출 전량 기록

모든 LLM 호출의 입력 프롬프트, 출력 응답, 모델, 소요시간을 저장한다.
사후 분석, 환각 추적, 전략 개선에 활용한다.
"""
import json
import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# KIS 계좌번호 패턴 (8자리-2자리). audit_log 본문에 평문 저장 시 로컬 공격자에게
# 노출될 수 있어 저장 전 마스킹. API key/secret 는 프롬프트에 들어갈 일이 없어
# 별도 마스킹 패턴 도입은 보류 (정상 토큰/식별자 오인 마스킹 위험).
_ACCOUNT_NO_PATTERN = re.compile(r"\b\d{8}-\d{2}\b")


def _mask_pii(text: str) -> str:
    """audit_log 저장 전 PII 마스킹. 현재는 KIS 계좌번호만 대상."""
    if not text:
        return text
    return _ACCOUNT_NO_PATTERN.sub("********-**", text)


class AuditLogger:
    """LLM 호출 감사 로그"""

    def __init__(self, db_path: str):
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_table()

    def _set_journal_mode(self):
        """WAL 모드는 DB 파일 헤더에 영속되므로 1회만 설정한다.

        매 커넥션마다 PRAGMA journal_mode=WAL 을 재실행하면 사실상 no-op 이지만
        불필요한 호출이 누적된다 (core/database.py 패턴과 동일하게 통일).
        """
        conn = sqlite3.connect(self._db_path, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self._db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        # busy_timeout 은 connection-level 설정이라 매 커넥션마다 필요.
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_table(self):
        self._set_journal_mode()
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    model TEXT NOT NULL,
                    system_prompt TEXT,
                    user_prompt TEXT NOT NULL,
                    response TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    duration_ms INTEGER,
                    error TEXT,
                    metadata TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_audit_timestamp
                    ON audit_log(timestamp);
                CREATE INDEX IF NOT EXISTS idx_audit_agent
                    ON audit_log(agent_name);
            """)

    def log(
        self,
        agent_name: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        response: str,
        success: bool,
        duration_ms: int = 0,
        error: str = "",
        metadata: dict | None = None,
    ) -> int:
        """LLM 호출 기록 (PII 마스킹 적용)."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO audit_log
                   (timestamp, agent_name, model, system_prompt, user_prompt,
                    response, success, duration_ms, error, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    agent_name,
                    model,
                    _mask_pii(system_prompt),
                    _mask_pii(user_prompt[:10000]),  # 프롬프트 길이 제한 + 마스킹
                    _mask_pii(response[:10000]),
                    1 if success else 0,
                    duration_ms,
                    error,
                    json.dumps(metadata or {}, ensure_ascii=False),
                ),
            )
            return cursor.lastrowid

    def get_agent_logs(self, agent_name: str, date: str | None = None, limit: int = 20) -> list[dict]:
        """특정 에이전트의 최근 호출 기록"""
        target_date = date or datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM audit_log
                   WHERE agent_name = ? AND date(timestamp) = ?
                   ORDER BY timestamp DESC LIMIT ?""",
                (agent_name, target_date, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_daily_stats(self, date: str | None = None) -> dict:
        """일일 호출 통계"""
        target_date = date or datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            row = conn.execute(
                """SELECT
                       COUNT(*) as total_calls,
                       SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) as success_calls,
                       AVG(duration_ms) as avg_duration_ms,
                       COUNT(DISTINCT agent_name) as unique_agents
                   FROM audit_log
                   WHERE date(timestamp) = ?""",
                (target_date,),
            ).fetchone()
            return dict(row) if row else {}
