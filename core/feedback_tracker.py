"""성과 피드백 루프 - 에이전트 예측 정확도 추적 및 자동 조정

매일 장 마감 후:
1. 에이전트의 예측 vs 실제 결과 비교
2. 정확도 계산 및 DB 기록
3. 정확도 기반 가중치 자동 조정
"""
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class FeedbackTracker:
    """에이전트 성과 추적 및 피드백"""

    def __init__(self, db_path: str):
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self._db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_tables(self):
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS agent_accuracy (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    prediction TEXT,
                    actual TEXT,
                    correct INTEGER,
                    details TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE TABLE IF NOT EXISTS performance_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    win_count INTEGER DEFAULT 0,
                    loss_count INTEGER DEFAULT 0,
                    total_profit REAL DEFAULT 0,
                    total_loss REAL DEFAULT 0,
                    max_drawdown_pct REAL DEFAULT 0,
                    sharpe_ratio REAL,
                    consecutive_losses INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE TABLE IF NOT EXISTS trade_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    entry_price REAL,
                    exit_price REAL,
                    profit_pct REAL,
                    holding_days INTEGER,
                    strategy_reason TEXT,
                    result_analysis TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE INDEX IF NOT EXISTS idx_accuracy_date
                    ON agent_accuracy(date);
                CREATE INDEX IF NOT EXISTS idx_metrics_date
                    ON performance_metrics(date);
            """)

    def record_prediction(
        self,
        agent_name: str,
        prediction: str,
        actual: str,
        correct: bool,
        details: str = "",
    ):
        """에이전트 예측 기록"""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO agent_accuracy
                   (date, agent_name, prediction, actual, correct, details)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    datetime.now().strftime("%Y-%m-%d"),
                    agent_name,
                    prediction,
                    actual,
                    1 if correct else 0,
                    details,
                ),
            )

    def record_trade_result(
        self,
        stock_code: str,
        stock_name: str,
        action: str,
        entry_price: float,
        exit_price: float,
        holding_days: int,
        strategy_reason: str = "",
    ):
        """매매 결과 기록"""
        profit_pct = (exit_price / entry_price - 1) if entry_price > 0 else 0

        with self._connect() as conn:
            conn.execute(
                """INSERT INTO trade_feedback
                   (date, stock_code, stock_name, action, entry_price,
                    exit_price, profit_pct, holding_days, strategy_reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    datetime.now().strftime("%Y-%m-%d"),
                    stock_code, stock_name, action,
                    entry_price, exit_price, profit_pct,
                    holding_days, strategy_reason,
                ),
            )

    def record_daily_metrics(
        self,
        win_count: int,
        loss_count: int,
        total_profit: float,
        total_loss: float,
        max_drawdown_pct: float,
        consecutive_losses: int,
    ):
        """일일 성과 지표 기록"""
        total_trades = win_count + loss_count
        avg_win = total_profit / win_count if win_count > 0 else 0
        avg_loss = total_loss / loss_count if loss_count > 0 else 0

        # 간이 샤프 비율 (일일 수익률 / 변동성 근사)
        net_pnl = total_profit + total_loss  # total_loss는 음수
        sharpe = None
        if total_trades > 0:
            win_rate = win_count / total_trades
            if avg_loss != 0:
                profit_factor = abs(avg_win / avg_loss) if avg_loss != 0 else 0
                sharpe = (win_rate * avg_win + (1 - win_rate) * avg_loss) / max(abs(avg_loss), 0.001)

        with self._connect() as conn:
            conn.execute(
                """INSERT INTO performance_metrics
                   (date, win_count, loss_count, total_profit, total_loss,
                    max_drawdown_pct, sharpe_ratio, consecutive_losses)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    datetime.now().strftime("%Y-%m-%d"),
                    win_count, loss_count, total_profit, total_loss,
                    max_drawdown_pct, sharpe, consecutive_losses,
                ),
            )

    def get_agent_accuracy(self, agent_name: str, days: int = 20) -> dict:
        """에이전트의 최근 N일 정확도"""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT
                       COUNT(*) as total,
                       SUM(correct) as correct_count,
                       CAST(SUM(correct) AS REAL) / MAX(COUNT(*), 1) as accuracy
                   FROM (
                       SELECT correct FROM agent_accuracy
                       WHERE agent_name = ?
                       ORDER BY date DESC LIMIT ?
                   )""",
                (agent_name, days),
            ).fetchone()
            return dict(row) if row else {"total": 0, "correct_count": 0, "accuracy": 0}

    def get_recent_performance(self, days: int = 5) -> dict:
        """최근 N일 성과 요약"""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM performance_metrics
                   ORDER BY date DESC LIMIT ?""",
                (days,),
            ).fetchall()

            if not rows:
                return {"days": 0, "total_wins": 0, "total_losses": 0, "net_pnl": 0}

            total_wins = sum(r["win_count"] for r in rows)
            total_losses = sum(r["loss_count"] for r in rows)
            net_pnl = sum(r["total_profit"] + r["total_loss"] for r in rows)
            max_consecutive = max(r["consecutive_losses"] for r in rows)

            return {
                "days": len(rows),
                "total_wins": total_wins,
                "total_losses": total_losses,
                "win_rate": total_wins / max(total_wins + total_losses, 1),
                "net_pnl": net_pnl,
                "max_consecutive_losses": max_consecutive,
            }

    def get_performance_summary_text(self, days: int = 5) -> str:
        """전략 에이전트 프롬프트에 넣을 성과 요약 텍스트"""
        perf = self.get_recent_performance(days)

        if perf["days"] == 0:
            return "최근 성과 데이터 없음 (첫 거래)"

        return (
            f"최근 {perf['days']}거래일 성과: "
            f"승 {perf['total_wins']}회 / 패 {perf['total_losses']}회 "
            f"(승률 {perf['win_rate']:.0%}) | "
            f"순손익 {perf['net_pnl']:+,.0f}원 | "
            f"최대 연속 손실 {perf['max_consecutive_losses']}일"
        )

    def should_reduce_position(self, days: int = 10) -> dict:
        """연속 손실 기반 포지션 축소 판단

        가장 최근 날의 consecutive_losses를 기준으로 판단한다.
        과거에 7일 연속 손실이 있었더라도 이후 흑자가 나면 자동 해제된다.
        """
        perf = self.get_recent_performance(days)

        result = {"reduce": False, "factor": 1.0, "reason": ""}

        # 가장 최근 날의 연속 손실만 사용 (과거 기록은 무시)
        recent_consecutive = self._get_latest_consecutive_losses()

        if recent_consecutive >= 7:
            result = {
                "reduce": True,
                "factor": 0.0,  # 매매 중단
                "reason": f"{recent_consecutive}일 연속 손실 - 매매 중단, 수동 확인 필요",
            }
        elif recent_consecutive >= 5:
            result = {
                "reduce": True,
                "factor": 0.5,  # 포지션 50% 축소
                "reason": f"{recent_consecutive}일 연속 손실 - 포지션 50% 축소",
            }

        if result["reduce"]:
            logger.warning("[피드백] %s", result["reason"])

        return result

    def _get_latest_consecutive_losses(self) -> int:
        """가장 최근 거래일의 연속 손실 수 조회"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT consecutive_losses FROM performance_metrics ORDER BY date DESC LIMIT 1"
            ).fetchone()
            return row["consecutive_losses"] if row else 0
