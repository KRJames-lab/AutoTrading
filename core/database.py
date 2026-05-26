"""SQLite 데이터베이스 관리 (WAL 모드 - 동시 읽기/쓰기 안전)"""
import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class Database:
    """거래 기록 및 에이전트 보고서 저장"""

    def __init__(self, db_path: str):
        self._db_path = db_path
        self._lock = threading.RLock()  # 재진입 가능 (transaction() 내부 중첩 호출)
        self._tx_conn = threading.local()  # 트랜잭션 공유 커넥션
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    @contextmanager
    def transaction(self):
        """여러 DB 작업을 하나의 트랜잭션으로 묶기

        with db.transaction():
            db.save_trade_execution(exec_data)
            db.upsert_portfolio(holding)
            db.update_watchlist_status(...)
        # 모두 성공해야 commit, 하나라도 실패하면 전체 rollback
        """
        # 이미 트랜잭션 안이면 기존 커넥션 재사용 (중첩 방어)
        if getattr(self._tx_conn, "conn", None) is not None:
            yield self._tx_conn.conn
            return

        with self._lock:
            conn = sqlite3.connect(self._db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            # journal_mode=WAL 은 DB 파일 헤더에 영속되므로 _init_tables 에서 1회만 설정.
            # busy_timeout 은 connection-level 설정이라 매 커넥션마다 필요.
            conn.execute("PRAGMA busy_timeout=10000")
            self._tx_conn.conn = conn
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                self._tx_conn.conn = None
                conn.close()

    @contextmanager
    def _connect(self):
        # 외부 transaction() 안이면 공유 커넥션 사용 (commit/rollback은 외부가 담당)
        shared = getattr(self._tx_conn, "conn", None)
        if shared is not None:
            yield shared
            return

        with self._lock:
            conn = sqlite3.connect(self._db_path, timeout=30)
            conn.row_factory = sqlite3.Row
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
            # journal_mode=WAL 은 DB 파일 헤더에 영속 — 첫 init 시 1회만 설정해도
            # 이후 모든 커넥션이 WAL 모드로 열림. busy_timeout 은 _connect 에서 매번.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS agent_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent_name TEXT NOT NULL,
                    report_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE TABLE IF NOT EXISTS trade_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('BUY', 'SELL', 'HOLD')),
                    reason TEXT,
                    target_price REAL,
                    quantity INTEGER,
                    position_pct REAL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE TABLE IF NOT EXISTS trade_executions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    decision_id INTEGER REFERENCES trade_decisions(id),
                    stock_code TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    price REAL NOT NULL,
                    quantity INTEGER NOT NULL,
                    total_amount REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    executed_at TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE TABLE IF NOT EXISTS portfolio (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    stock_code TEXT NOT NULL UNIQUE,
                    stock_name TEXT NOT NULL,
                    avg_price REAL NOT NULL,
                    quantity INTEGER NOT NULL,
                    current_price REAL,
                    highest_price REAL,
                    profit_pct REAL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE TABLE IF NOT EXISTS daily_summary (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL UNIQUE,
                    total_asset REAL NOT NULL,
                    cash REAL NOT NULL,
                    stock_value REAL NOT NULL,
                    daily_pnl REAL,
                    daily_pnl_pct REAL,
                    total_pnl REAL,
                    total_pnl_pct REAL,
                    trades_count INTEGER DEFAULT 0,
                    report_path TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE TABLE IF NOT EXISTS pipeline_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                );

                CREATE TABLE IF NOT EXISTS watchlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('BUY', 'SELL')),
                    entry_price REAL NOT NULL,
                    chase_limit REAL NOT NULL,
                    cancel_below REAL NOT NULL,
                    take_profit_price REAL,
                    stop_loss_price REAL,
                    position_pct REAL NOT NULL,
                    split_ratio TEXT NOT NULL DEFAULT '50:50',
                    split_trigger TEXT NOT NULL DEFAULT 'IMMEDIATE',
                    pre_market INTEGER NOT NULL DEFAULT 0,
                    reason TEXT,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK(status IN ('PENDING','FIRST_FILLED','FULLY_FILLED','EXPIRED','PARTIAL_EXPIRED','CANCELLED','FAILED','GAP_REJECTED')),
                    first_fill_qty INTEGER,
                    first_fill_price REAL,
                    first_fill_at TEXT,
                    second_fill_qty INTEGER,
                    second_fill_price REAL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                    UNIQUE(date, stock_code)
                );

                CREATE INDEX IF NOT EXISTS idx_watchlist_date_status
                    ON watchlist(date, status);

                CREATE INDEX IF NOT EXISTS idx_agent_reports_date
                    ON agent_reports(created_at);
                CREATE INDEX IF NOT EXISTS idx_agent_reports_agent_type
                    ON agent_reports(agent_name, report_type, created_at);
                CREATE INDEX IF NOT EXISTS idx_trade_executions_date
                    ON trade_executions(created_at);
            """)

            # 마이그레이션: agent_reports에 summary 컬럼 추가
            try:
                conn.execute("ALTER TABLE agent_reports ADD COLUMN summary TEXT")
            except sqlite3.OperationalError:
                pass  # 컬럼이 이미 존재하면 무시 (정상 동작)

            # 마이그레이션: watchlist CHECK 제약에 FAILED/GAP_REJECTED 추가
            # SQLite는 CHECK 변경 불가 → 테이블 재생성
            try:
                row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE name='watchlist' AND type='table'"
                ).fetchone()
                if row and "PARTIAL_EXPIRED" not in row[0]:
                    conn.executescript("""
                        ALTER TABLE watchlist RENAME TO watchlist_old;

                        CREATE TABLE watchlist (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            date TEXT NOT NULL,
                            stock_code TEXT NOT NULL,
                            stock_name TEXT NOT NULL,
                            action TEXT NOT NULL CHECK(action IN ('BUY', 'SELL')),
                            entry_price REAL NOT NULL,
                            chase_limit REAL NOT NULL,
                            cancel_below REAL NOT NULL,
                            take_profit_price REAL,
                            stop_loss_price REAL,
                            position_pct REAL NOT NULL,
                            split_ratio TEXT NOT NULL DEFAULT '50:50',
                            split_trigger TEXT NOT NULL DEFAULT 'IMMEDIATE',
                            pre_market INTEGER NOT NULL DEFAULT 0,
                            reason TEXT,
                            status TEXT NOT NULL DEFAULT 'PENDING'
                                CHECK(status IN ('PENDING','FIRST_FILLED','FULLY_FILLED',
                                                 'EXPIRED','PARTIAL_EXPIRED','CANCELLED','FAILED','GAP_REJECTED')),
                            first_fill_qty INTEGER,
                            first_fill_price REAL,
                            first_fill_at TEXT,
                            second_fill_qty INTEGER,
                            second_fill_price REAL,
                            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                            UNIQUE(date, stock_code)
                        );

                        INSERT INTO watchlist SELECT * FROM watchlist_old;
                        DROP TABLE watchlist_old;

                        CREATE INDEX IF NOT EXISTS idx_watchlist_date_status
                            ON watchlist(date, status);
                    """)
            except sqlite3.OperationalError:
                pass  # 이미 마이그레이션 완료 or 새 DB

            # 마이그레이션: FILLED/SOLD 상태 추가 (분할매수 제거 + 매도 상태)
            try:
                row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE name='watchlist' AND type='table'"
                ).fetchone()
                if row and ("'FILLED'" not in row[0] or "'SOLD'" not in row[0]):
                    conn.executescript("""
                        ALTER TABLE watchlist RENAME TO watchlist_old2;

                        CREATE TABLE watchlist (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            date TEXT NOT NULL,
                            stock_code TEXT NOT NULL,
                            stock_name TEXT NOT NULL,
                            action TEXT NOT NULL CHECK(action IN ('BUY', 'SELL')),
                            entry_price REAL NOT NULL,
                            chase_limit REAL NOT NULL,
                            cancel_below REAL NOT NULL,
                            take_profit_price REAL,
                            stop_loss_price REAL,
                            position_pct REAL NOT NULL,
                            split_ratio TEXT NOT NULL DEFAULT '100',
                            split_trigger TEXT NOT NULL DEFAULT 'IMMEDIATE',
                            pre_market INTEGER NOT NULL DEFAULT 0,
                            reason TEXT,
                            status TEXT NOT NULL DEFAULT 'PENDING'
                                CHECK(status IN ('PENDING','FILLED','SOLD','FIRST_FILLED','FULLY_FILLED',
                                                 'EXPIRED','PARTIAL_EXPIRED','CANCELLED','FAILED','GAP_REJECTED')),
                            first_fill_qty INTEGER,
                            first_fill_price REAL,
                            first_fill_at TEXT,
                            second_fill_qty INTEGER,
                            second_fill_price REAL,
                            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                            UNIQUE(date, stock_code)
                        );

                        INSERT INTO watchlist SELECT * FROM watchlist_old2;
                        DROP TABLE watchlist_old2;

                        CREATE INDEX IF NOT EXISTS idx_watchlist_date_status
                            ON watchlist(date, status);
                    """)
            except sqlite3.OperationalError:
                pass

            # 마이그레이션: type, sell_target_pct, pre_order_qty 컬럼 추가
            # - type/sell_target_pct: REDUCE 부분 매도 지원 (매니저 잔존 목표 비중 보존)
            # - pre_order_qty: 동시호가 주문 직전 보유량 기록. 매수 전 보유량 + 주문량 ≤
            #   현재 잔고 인지 판정해 "이미 보유 중인 종목의 신규 주문" 을 미체결로
            #   잘못 판정하는 케이스를 차단 (예: 50주 보유 + 30주 신규 → 50 ≥ 30 오판).
            # - 기존 PENDING 워치리스트는 type 정보가 없어 안전하지 않으므로 1회만 EXPIRED 처리
            #
            # NOTE (트랜잭션 경계): _init_tables 의 첫 executescript 와 이후 ALTER 들은
            # sqlite3 의 isolation_level 동작으로 인해 implicit commit 으로 끊어진다.
            # 따라서 _init_tables 전체가 하나의 원자 트랜잭션은 아니다. ALTER 실패 후
            # 가드 키 INSERT 만 성공하는 silent fail 시나리오를 막기 위해 ALTER 실패는
            # 명시적으로 raise 하고, "duplicate column name" 메시지만 무시한다.
            for col_def in ("type TEXT", "sell_target_pct REAL", "pre_order_qty INTEGER"):
                try:
                    conn.execute(f"ALTER TABLE watchlist ADD COLUMN {col_def}")
                except sqlite3.OperationalError as e:
                    # duplicate column name 외 (disk full, readonly, lock 등) 는 raise
                    if "duplicate column" not in str(e).lower():
                        raise
            guard_key = "migration:type_column:expired_pending_v1"
            already_done = conn.execute(
                "SELECT value FROM pipeline_state WHERE key = ?", (guard_key,),
            ).fetchone()
            # 가드 키 존재 여부만 체크. value 의 truthiness 가 아니라 row 의 존재성.
            if already_done is None:
                conn.execute(
                    "UPDATE watchlist SET status='EXPIRED' WHERE status='PENDING'"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO pipeline_state (key, value) VALUES (?, '1')",
                    (guard_key,),
                )

            # 마이그레이션: portfolio 에 tentative_high, tentative_high_at 컬럼 추가
            # - G 옵션(고점 확정 메커니즘) 지원: 새 고점 후보를 N분 검증 후 highest_price 로 승격
            # - 단발 스파이크가 highest_price 를 오염시키는 것을 방지
            # - 기존 portfolio row 는 NULL 로 시작 → 첫 가격 갱신 사이클에서 자연스럽게 채워짐
            for col_def in ("tentative_high REAL", "tentative_high_at TEXT"):
                try:
                    conn.execute(f"ALTER TABLE portfolio ADD COLUMN {col_def}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():
                        raise

            # 마이그레이션: portfolio 에 atr, atr_ratio, atr_updated_at 컬럼 추가
            # - H 옵션(ATR 변동성 적응) 지원: 종목별 일일 변동성에 trailing_pct 비례 확장
            # - atr: True Range 의 14일 Wilder 이동평균 (원화 절대값)
            # - atr_ratio: atr / current_price (백분율 비교용)
            # - atr_updated_at: 마지막 계산 시각 (7일 초과 stale 시 base trailing only)
            # - NULL 로 시작 → morning_pipeline 또는 monitor 자동 충원으로 채워짐
            for col_def in ("atr REAL", "atr_ratio REAL", "atr_updated_at TEXT"):
                try:
                    conn.execute(f"ALTER TABLE portfolio ADD COLUMN {col_def}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():
                        raise

    # ================================================================
    # agent_reports
    # ================================================================

    def save_agent_report(
        self, agent_name: str, report_type: str, content: str, summary: str | None = None,
    ) -> int:
        """에이전트 보고서 저장 (같은 날 같은 에이전트+타입이면 최신으로 갱신)

        summary 인자 사용 가이드:
        - content 가 짧은 한 줄(<200자)이면 summary 에도 같은 텍스트 또는 헤드라인을 넘겨라.
        - content 가 멀티라인/풍부한 본문이면 summary 를 비워(None) 둬라.
          downstream(morning_report._build_executive_briefing, theme_discoverer)
          은 `summary or content[:500]` fallback 으로 본문 앞 500자를 사용한다.
          여기에 첫 줄만 자른 짧은 summary 를 넘기면 fallback 이 무력화되어
          LLM 컨텍스트가 빈약해진다 (정보 손실 회귀).
        """
        today = datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            conn.execute(
                """DELETE FROM agent_reports
                   WHERE agent_name = ? AND report_type = ? AND date(created_at) = ?""",
                (agent_name, report_type, today),
            )
            cursor = conn.execute(
                "INSERT INTO agent_reports (agent_name, report_type, content, summary) VALUES (?, ?, ?, ?)",
                (agent_name, report_type, content, summary),
            )
            return cursor.lastrowid

    def get_latest_reports(self, date: str | None = None) -> list[dict]:
        target_date = date or datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT agent_name, report_type, content, summary, created_at
                   FROM agent_reports
                   WHERE date(created_at) = ?
                   ORDER BY created_at DESC""",
                (target_date,),
            ).fetchall()
            return [dict(row) for row in rows]

    # ================================================================
    # trade_decisions
    # ================================================================

    def save_trade_decision(self, decision: dict) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO trade_decisions
                   (date, stock_code, stock_name, action, reason, target_price, quantity, position_pct)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    decision["date"],
                    decision["stock_code"],
                    decision["stock_name"],
                    decision["action"],
                    decision.get("reason", ""),
                    decision.get("target_price"),
                    decision.get("quantity"),
                    decision.get("position_pct"),
                ),
            )
            return cursor.lastrowid

    # ================================================================
    # trade_executions
    # ================================================================

    def save_trade_execution(self, execution: dict) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO trade_executions
                   (decision_id, stock_code, stock_name, action, price, quantity, total_amount, status, executed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    execution.get("decision_id"),
                    execution["stock_code"],
                    execution["stock_name"],
                    execution["action"],
                    execution["price"],
                    execution["quantity"],
                    execution["total_amount"],
                    execution.get("status", "EXECUTED"),
                    execution.get("executed_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                ),
            )
            return cursor.lastrowid

    def get_trade_executions(self, date: str) -> list[dict]:
        """당일 매매 실행 로그 전체 조회 (시간순)"""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM trade_executions
                   WHERE executed_at LIKE ?
                   ORDER BY executed_at""",
                (f"{date}%",),
            ).fetchall()
            return [dict(row) for row in rows]

    def count_today_executions(self, date: str) -> int:
        """오늘 실제 체결(EXECUTED)된 매매 건수"""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) FROM trade_executions
                   WHERE status = 'EXECUTED' AND executed_at LIKE ?""",
                (f"{date}%",),
            ).fetchone()
            return row[0] if row else 0

    def update_trade_execution_status(
        self,
        stock_code: str,
        date: str,
        new_status: str,
        from_status: str = "SUBMITTED",
    ) -> int:
        """09:00 동시호가 체결확인 결과를 trade_executions에 반영.

        SUBMITTED → EXECUTED (체결 확인) / SUBMITTED → CANCELLED (미체결 취소).
        stock_code + date + from_status로 매칭해 status만 UPDATE.
        반환: 갱신된 행 수.
        """
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE trade_executions
                   SET status = ?
                   WHERE stock_code = ? AND status = ?
                   AND executed_at LIKE ?""",
                (new_status, stock_code, from_status, f"{date}%"),
            )
            return cursor.rowcount

    # ================================================================
    # portfolio (UPSERT)
    # ================================================================

    def upsert_portfolio(self, holding: dict):
        """포트폴리오 종목 추가/갱신 (매수 시)"""
        with self._connect() as conn:
            current_price = holding.get("current_price") or holding["avg_price"]
            # falsy 함정 회피: None / 0 / 음수는 모두 current_price (신규 매수가)
            # 를 초기 고점으로 사용. `or` 단독은 명시적 0.0 도 우회 처리하지만
            # 양수 체크를 명시해 의도 명확화 (G 메커니즘이 이후 사이클 승격 담당).
            highest_raw = holding.get("highest_price")
            highest = (
                highest_raw
                if isinstance(highest_raw, (int, float))
                and not isinstance(highest_raw, bool)
                and highest_raw > 0
                else current_price
            )
            avg = holding["avg_price"]
            profit_pct = (current_price / avg - 1) if avg > 0 else 0

            conn.execute(
                """INSERT INTO portfolio (stock_code, stock_name, avg_price, quantity, current_price, highest_price, profit_pct)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(stock_code) DO UPDATE SET
                       stock_name = excluded.stock_name,
                       avg_price = excluded.avg_price,
                       quantity = excluded.quantity,
                       current_price = excluded.current_price,
                       -- highest_price 는 G 메커니즘이 monitor 사이클에서 검증 후 처리.
                       -- 추가 매수 / 잔고 동기화에서 단순 MAX 패턴으로 덮어쓰면 단발 스파이크가
                       -- 트레일링 발동가를 비정상적으로 끌어올리는 G 우회가 발생할 수 있어 제외함.
                       profit_pct = excluded.profit_pct,
                       updated_at = datetime('now', 'localtime')""",
                (
                    holding["stock_code"],
                    holding["stock_name"],
                    avg,
                    holding["quantity"],
                    current_price,
                    highest,
                    profit_pct,
                ),
            )

    def remove_portfolio(self, stock_code: str):
        """포트폴리오에서 종목 제거 (전량 매도 시)"""
        with self._connect() as conn:
            conn.execute("DELETE FROM portfolio WHERE stock_code = ?", (stock_code,))

    def decrement_portfolio_qty(self, stock_code: str, sold_qty: int):
        """부분 매도 시 portfolio 수량 차감 (평균단가 유지).

        매도는 보유 평균단가에 영향을 주지 않으므로 quantity 만 감소시킨다.
        차감 결과 0 이하가 되면 (이론상 발생 X) 안전망으로 행 자체를 제거한다.
        SELECT + UPDATE/DELETE 가 동일 _connect 트랜잭션 안이라 race 가 없다.
        """
        if sold_qty <= 0:
            return
        with self._connect() as conn:
            row = conn.execute(
                "SELECT quantity FROM portfolio WHERE stock_code = ?",
                (stock_code,),
            ).fetchone()
            if row is None:
                return
            new_qty = int(row["quantity"]) - int(sold_qty)
            if new_qty <= 0:
                # 방어적 처리 — 부분 체결 분기에서는 이 케이스가 발생하면 안 되지만
                # (전량 체결 분기가 별도 처리), 잘못된 입력 대비 안전망.
                conn.execute(
                    "DELETE FROM portfolio WHERE stock_code = ?", (stock_code,),
                )
            else:
                conn.execute(
                    """UPDATE portfolio SET
                           quantity = ?,
                           updated_at = datetime('now', 'localtime')
                       WHERE stock_code = ?""",
                    (new_qty, stock_code),
                )

    def update_portfolio_prices(self, prices: dict[str, float]):
        """현재가 일괄 갱신 (G 옵션 미적용 — 단순 highest_price MAX 패턴)

        ⚠ 운영 코드(agents/executors/*)에서 호출 금지.
        이 메서드는 G(고점 확정) 메커니즘을 우회하는 단순 MAX 패턴이라
        호출 시 단발 스파이크가 트레일링 발동가를 오염시킨다.
        모니터링/매매 흐름에서는 반드시 update_portfolio_g_state 를 사용할 것.
        (현재 호출처: tests/test_database.py 뿐 — 회귀 검증 목적)

        Args:
            prices: {"005930": 72000, "000660": 148000, ...}
        """
        with self._connect() as conn:
            for code, price in prices.items():
                conn.execute(
                    """UPDATE portfolio SET
                           current_price = ?,
                           highest_price = MAX(COALESCE(highest_price, 0), ?),
                           profit_pct = (? / avg_price) - 1,
                           updated_at = datetime('now', 'localtime')
                       WHERE stock_code = ?""",
                    (price, price, price, code),
                )

    def update_portfolio_g_state(
        self,
        stock_code: str,
        current_price: float,
        highest_price: float,
        tentative_high: float | None,
        tentative_high_at: str | None,
    ):
        """G 옵션 — 가격 + tentative_high + highest_price 일괄 갱신.

        compute_g_logic 의 결과를 그대로 받아 DB 에 반영한다.
        - current_price: 이번 사이클 KIS 조회 가격
        - highest_price: G 로직 결과 (승격 시 갱신, 아니면 기존 값)
        - tentative_high, tentative_high_at: G 로직 결과 (승격/폐기 시 NULL, 유지 시 값)
        """
        with self._connect() as conn:
            conn.execute(
                """UPDATE portfolio SET
                       current_price = ?,
                       highest_price = ?,
                       tentative_high = ?,
                       tentative_high_at = ?,
                       profit_pct = CASE WHEN avg_price > 0 THEN (? / avg_price) - 1 ELSE 0 END,
                       updated_at = datetime('now', 'localtime')
                   WHERE stock_code = ?""",
                (
                    current_price,
                    highest_price,
                    tentative_high,
                    tentative_high_at,
                    current_price,
                    stock_code,
                ),
            )

    def update_portfolio_atr(
        self,
        stock_code: str,
        atr: float,
        atr_ratio: float,
    ):
        """H 옵션 — 종목별 ATR 및 atr_ratio 갱신.

        atr_updated_at 은 localtime 으로 자동 설정 (stale 판정용).
        매일 morning_pipeline 또는 monitor 자동 충원에서 호출.
        """
        with self._connect() as conn:
            conn.execute(
                """UPDATE portfolio SET
                       atr = ?,
                       atr_ratio = ?,
                       atr_updated_at = datetime('now', 'localtime')
                   WHERE stock_code = ?""",
                (atr, atr_ratio, stock_code),
            )

    def get_portfolio(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM portfolio ORDER BY stock_code"
            ).fetchall()
            return [dict(row) for row in rows]

    # ================================================================
    # daily_summary (UPSERT)
    # ================================================================

    def save_daily_summary(self, summary: dict):
        """일일 요약 저장/갱신"""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO daily_summary
                   (date, total_asset, cash, stock_value, daily_pnl, daily_pnl_pct,
                    total_pnl, total_pnl_pct, trades_count, report_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(date) DO UPDATE SET
                       total_asset = excluded.total_asset,
                       cash = excluded.cash,
                       stock_value = excluded.stock_value,
                       daily_pnl = excluded.daily_pnl,
                       daily_pnl_pct = excluded.daily_pnl_pct,
                       total_pnl = excluded.total_pnl,
                       total_pnl_pct = excluded.total_pnl_pct,
                       trades_count = excluded.trades_count,
                       report_path = COALESCE(excluded.report_path, daily_summary.report_path),
                       created_at = datetime('now', 'localtime')""",
                (
                    summary["date"],
                    summary["total_asset"],
                    summary["cash"],
                    summary["stock_value"],
                    summary.get("daily_pnl", 0),
                    summary.get("daily_pnl_pct", 0),
                    summary.get("total_pnl", 0),
                    summary.get("total_pnl_pct", 0),
                    summary.get("trades_count", 0),
                    summary.get("report_path"),
                ),
            )

    def get_daily_summary(self, date: str | None = None) -> dict | None:
        target_date = date or datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM daily_summary WHERE date = ?",
                (target_date,),
            ).fetchone()
            return dict(row) if row else None

    def get_last_daily_summary_before(self, date: str) -> dict | None:
        """date(미포함) 이전 가장 최근 daily_summary 1건 반환. 없으면 None.

        Why: 달력상 어제(`yesterday`) 기준으로 prev_asset 을 찾으면 월요일/연휴 직후엔
        주말·휴장일 레코드가 없어 prev_asset 이 initial 로 fallback → 일일 수익률이
        누적 수익률과 동일해지는 표시 버그 발생 (메모리 #5 패턴). 마지막 거래일 자산을
        직접 가져오는 게 의미 정합적.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM daily_summary WHERE date < ? ORDER BY date DESC LIMIT 1",
                (date,),
            ).fetchone()
            return dict(row) if row else None

    def get_weekly_pnl_pct(self) -> float:
        """최근 5거래일 누적 손익률 계산 (서킷 브레이커용, 복합수익률)"""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT daily_pnl_pct FROM daily_summary
                   WHERE strftime('%w', date) NOT IN ('0', '6')
                   ORDER BY date DESC LIMIT 5""",
            ).fetchall()
            if not rows:
                return 0.0
            import math
            return math.prod(1 + (r["daily_pnl_pct"] or 0) for r in rows) - 1

    # ================================================================
    # PnL 대시보드 — daily_summary 기반 집계 메서드
    # ================================================================

    def get_recent_daily_summaries(self, limit: int = 30) -> list[dict]:
        """최근 N건의 daily_summary 를 최신순으로 반환 (PnL 대시보드 일별 차트용)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM daily_summary
                   ORDER BY date DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_monthly_pnl(self, months: int = 12) -> list[dict]:
        """월 단위 그룹핑 복합 수익률.

        반환 dict: {month: 'YYYY-MM', end_total_asset, monthly_pnl_pct, days}
        monthly_pnl_pct 단위는 daily_pnl_pct 와 동일 (소수, 0.01 = 1%).
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT substr(date, 1, 7) AS month,
                          date,
                          total_asset,
                          daily_pnl_pct
                   FROM daily_summary
                   ORDER BY date ASC""",
            ).fetchall()
            if not rows:
                return []

            grouped: dict[str, list] = {}
            for r in rows:
                grouped.setdefault(r["month"], []).append(r)

            result = []
            for month, items in sorted(grouped.items()):
                cum = 1.0
                for it in items:
                    cum *= 1 + (it["daily_pnl_pct"] or 0)
                result.append({
                    "month": month,
                    "end_total_asset": items[-1]["total_asset"],
                    "monthly_pnl_pct": cum - 1,
                    "days": len(items),
                })
            return result[-months:]

    def get_ytd_daily_summaries(self, year: str) -> list[dict]:
        """지정 연도(YYYY) 의 daily_summary 를 날짜 오름차순으로 반환 (연간 누적 차트용)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM daily_summary
                   WHERE date LIKE ?
                   ORDER BY date ASC""",
                (f"{year}-%",),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_position_contribution(self) -> list[dict]:
        """현재 보유 종목 (portfolio) 의 미실현 손익 기여도. 절대값 차순.

        반환 dict: {stock_code, stock_name, realized, unrealized, contribution}.
        - unrealized = contribution = (current_price - avg_price) * quantity
        - realized 는 0 (보유 종목만 다룸 — 매도된 종목은 KPI 의 누적 수익률에 합산되어 있음)

        Why 보유 종목만: 매도 완료된 종목의 실현 손익을 trade_executions 에서 정확히
        계산하려면 BUY/SELL 이력이 완전해야 하는데, 모의투자 초기 시드된 portfolio 가
        trade_executions 에 BUY 기록 없이 매도만 들어가는 케이스가 발견되어
        (5/22, 삼성전자/대한항공 등) 잘못된 큰 값이 차트에 표시되는 사고가 있었음.
        단순화하여 portfolio 의 미실현만 표시 → 정확성 보장.
        """
        with self._connect() as conn:
            portfolio_rows = conn.execute(
                """SELECT stock_code, stock_name, avg_price, quantity, current_price
                   FROM portfolio"""
            ).fetchall()

        contributions: list[dict] = []
        for r in portfolio_rows:
            current = r["current_price"] or 0
            avg = r["avg_price"] or 0
            qty = r["quantity"] or 0
            unrealized = (current - avg) * qty
            contributions.append({
                "stock_code": r["stock_code"],
                "stock_name": r["stock_name"],
                "realized": 0.0,
                "unrealized": unrealized,
                "contribution": unrealized,
            })

        return sorted(
            contributions,
            key=lambda x: abs(x["contribution"]),
            reverse=True,
        )

    # ================================================================
    # pipeline_state (수집 성공 여부 영속)
    # ================================================================

    def set_state(self, key: str, value: str):
        """파이프라인 상태 저장 (프로세스 재시작에도 유지)"""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO pipeline_state (key, value)
                   VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                       value = excluded.value,
                       updated_at = datetime('now', 'localtime')""",
                (key, value),
            )

    def get_state(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM pipeline_state WHERE key = ?", (key,),
            ).fetchone()
            return row["value"] if row else None

    # ================================================================
    # target_cash_anchor (클리핑 앵커 - 어제 확정된 target_cash_pct 저장)
    # ================================================================

    def save_target_cash_anchor(
        self, date: str, target_cash_pct: float, market_regime: str,
    ) -> None:
        """당일 클리핑 후 최종 target_cash_pct 를 앵커로 저장 (다음날 참조용)"""
        payload = json.dumps({
            "date": date,
            "target_cash_pct": target_cash_pct,
            "market_regime": market_regime,
        })
        self.set_state("target_cash_anchor", payload)

    def get_last_target_cash_anchor(
        self, today: str, max_age_days: int = 7,
    ) -> dict | None:
        """가장 최근 앵커 조회. today - anchor.date > max_age_days 면 None (bypass).
        JSON 손상·필드 결손·날짜 파싱 실패 시 방어적으로 None.
        """
        raw = self.get_state("target_cash_anchor")
        if not raw:
            return None
        try:
            anchor = json.loads(raw)
            anchor_date = datetime.strptime(anchor["date"], "%Y-%m-%d")
            today_date = datetime.strptime(today, "%Y-%m-%d")
            age = (today_date - anchor_date).days
            if age < 0 or age > max_age_days:
                return None
            return {
                "date": anchor["date"],
                "target_cash_pct": float(anchor["target_cash_pct"]),
                "market_regime": anchor["market_regime"],
            }
        except (json.JSONDecodeError, KeyError, ValueError, TypeError):
            return None

    # ================================================================
    # watchlist
    # ================================================================

    def save_watchlist(self, items: list[dict]):
        """당일 워치리스트 벌크 저장 (기존 당일 데이터 삭제 후 삽입).

        진입점 dedup: 같은 (date, stock_code) 쌍이 두 번 이상 들어오면
        UNIQUE(date, stock_code) 위반으로 트랜잭션 전체 롤백되어 당일
        워치리스트가 통째로 사라지는 침묵 실패가 발생한다 (패턴 #17).
        risk.py 의 _resolve_same_code_conflicts 는 분석 체인 내부 호출만
        보호하므로, 다른 경로(재분석/직접 호출 등) 대비 마지막 방어선을 둠.
        정책: 마지막 항목 유지(가장 최근 결정이 가장 정확하다는 가정).
        """
        if not items:
            return
        date = items[0].get("date", datetime.now().strftime("%Y-%m-%d"))

        # (date, stock_code) 중복 제거 — 마지막 항목 유지. dict 의 setitem 이
        # 기존 키 갱신 시 삽입 순서를 유지하므로 OrderedDict 불필요.
        deduped: dict[tuple[str, str], dict] = {}
        dup_count = 0
        for item in items:
            code = item.get("stock_code", "")
            if not code:
                logger.warning("[DB] save_watchlist: stock_code 없는 항목 스킵: %r", item)
                continue
            key = (item.get("date", date), code)
            if key in deduped:
                dup_count += 1
                logger.warning(
                    "[DB] save_watchlist 중복 (date=%s, stock_code=%s) — 마지막 항목 유지 "
                    "(UNIQUE 침묵 롤백 방어)",
                    key[0], code,
                )
            deduped[key] = item
        if dup_count > 0 or len(deduped) != len(items):
            items = list(deduped.values())

        with self._connect() as conn:
            conn.execute("DELETE FROM watchlist WHERE date = ?", (date,))
            for item in items:
                conn.execute(
                    """INSERT INTO watchlist
                       (date, stock_code, stock_name, action, entry_price, chase_limit,
                        cancel_below, take_profit_price, stop_loss_price, position_pct,
                        split_ratio, split_trigger, pre_market, reason,
                        type, sell_target_pct, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
                    (
                        item["date"],
                        item["stock_code"],
                        item["stock_name"],
                        item["action"],
                        item["entry_price"],
                        item["chase_limit"],
                        item["cancel_below"],
                        item.get("take_profit_price"),
                        item.get("stop_loss_price"),
                        item["position_pct"],
                        item.get("split_ratio", "100"),
                        item.get("split_trigger", "IMMEDIATE"),
                        1 if item.get("pre_market") else 0,
                        item.get("reason", ""),
                        item.get("type"),
                        item.get("sell_target_pct"),
                    ),
                )

    def save_reanalysis_watchlist(self, items: list[dict]):
        """재분석 워치리스트 저장 — FAILED/GAP_REJECTED만 삭제 후 신규 추가

        기존 체결(FILLED/SOLD) 항목은 보존하고,
        이미 동일 종목이 체결 상태로 존재하면 중복 추가하지 않는다.
        진입점 dedup: save_watchlist 와 동일하게 (date, stock_code) 중복 제거.
        """
        if not items:
            return
        date = items[0].get("date", datetime.now().strftime("%Y-%m-%d"))

        # (date, stock_code) 중복 제거 — 마지막 항목 유지 (save_watchlist 와 동형).
        deduped: dict[tuple[str, str], dict] = {}
        for item in items:
            code = item.get("stock_code", "")
            if not code:
                logger.warning("[DB] save_reanalysis_watchlist: stock_code 없는 항목 스킵")
                continue
            key = (item.get("date", date), code)
            if key in deduped:
                logger.warning(
                    "[DB] save_reanalysis_watchlist 중복 (date=%s, stock_code=%s) — "
                    "마지막 항목 유지",
                    key[0], code,
                )
            deduped[key] = item
        if len(deduped) != len(items):
            items = list(deduped.values())

        with self._connect() as conn:
            # 실패 항목만 삭제
            conn.execute(
                "DELETE FROM watchlist WHERE date = ? AND status IN ('FAILED', 'GAP_REJECTED')",
                (date,),
            )

            # 이미 체결된 종목코드 조회 (중복 진입 방지)
            filled_rows = conn.execute(
                """SELECT stock_code FROM watchlist
                   WHERE date = ? AND status IN ('FILLED', 'SOLD', 'FIRST_FILLED', 'FULLY_FILLED', 'PENDING')""",
                (date,),
            ).fetchall()
            filled_codes = {row["stock_code"] for row in filled_rows}

            for item in items:
                code = item["stock_code"]
                if code in filled_codes and item.get("action") != "SELL":
                    continue  # 이미 진입된 종목은 BUY 스킵 (SELL은 허용)
                conn.execute(
                    """INSERT INTO watchlist
                       (date, stock_code, stock_name, action, entry_price, chase_limit,
                        cancel_below, take_profit_price, stop_loss_price, position_pct,
                        split_ratio, split_trigger, pre_market, reason,
                        type, sell_target_pct, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
                    (
                        item["date"],
                        item["stock_code"],
                        item["stock_name"],
                        item["action"],
                        item["entry_price"],
                        item["chase_limit"],
                        item["cancel_below"],
                        item.get("take_profit_price"),
                        item.get("stop_loss_price"),
                        item["position_pct"],
                        item.get("split_ratio", "100"),
                        item.get("split_trigger", "IMMEDIATE"),
                        1 if item.get("pre_market") else 0,
                        item.get("reason", ""),
                        item.get("type"),
                        item.get("sell_target_pct"),
                    ),
                )

    def get_active_watchlist(self, date: str) -> list[dict]:
        """PENDING 상태의 워치리스트 조회.

        정렬: SELL 우선 → BUY (그룹 내부는 id 순).
        Why: SWAP/REDUCE+ADD 결정 시 SELL 이 먼저 체결되어야 자금 마련 후 BUY 가
             가용자금 부족(INSUFFICIENT_FUND) 없이 실행됨.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM watchlist
                   WHERE date = ? AND status = 'PENDING'
                   ORDER BY CASE action WHEN 'SELL' THEN 0 ELSE 1 END, id""",
                (date,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_premarket_watchlist(self, date: str) -> list[dict]:
        """동시호가 대상 (pre_market=1 AND PENDING) 조회.

        정렬: SELL 우선 → BUY (그룹 내부는 id 순). get_active_watchlist 와 동일.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM watchlist
                   WHERE date = ? AND pre_market = 1 AND status = 'PENDING'
                   ORDER BY CASE action WHEN 'SELL' THEN 0 ELSE 1 END, id""",
                (date,),
            ).fetchall()
            return [dict(row) for row in rows]

    _ALLOWED_WATCHLIST_COLUMNS = frozenset({
        "first_fill_qty", "first_fill_price", "first_fill_at",
        "second_fill_qty", "second_fill_price",
        "entry_price", "chase_limit", "cancel_below",
    })

    def update_watchlist_status(self, date: str, stock_code: str, status: str, **kwargs):
        """워치리스트 항목 상태 업데이트"""
        set_parts = ["status = ?"]
        params = [status]
        for key, value in kwargs.items():
            if key not in self._ALLOWED_WATCHLIST_COLUMNS:
                raise ValueError(f"허용되지 않은 컬럼명: {key}")
            set_parts.append(f"{key} = ?")
            params.append(value)
        params.extend([date, stock_code])

        with self._connect() as conn:
            conn.execute(
                f"UPDATE watchlist SET {', '.join(set_parts)} WHERE date = ? AND stock_code = ?",
                params,
            )

    def expire_watchlist(self, date: str):
        """미체결 워치리스트 만료 처리: PENDING → EXPIRED"""
        with self._connect() as conn:
            conn.execute(
                "UPDATE watchlist SET status = 'EXPIRED' WHERE date = ? AND status = 'PENDING'",
                (date,),
            )

    def set_pre_order_qty(self, date: str, stock_code: str, pre_order_qty: int):
        """동시호가 주문 직전 보유량 기록 (체결 판정 정확화 + 감사 추적).

        체결 확인 시 `current_qty - pre_order_qty >= ordered_qty` 비교로 판정해
        "이미 보유 중인 종목에 추가 매수 주문" 케이스의 오판을 방지한다.
        (예: 50주 보유 + 30주 신규 동시호가 → 잔고 50 >= 30 이라 미체결인데
        체결로 잘못 판정되어 평균단가 오염되는 버그.)
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE watchlist SET pre_order_qty = ? WHERE date = ? AND stock_code = ?",
                (pre_order_qty, date, stock_code),
            )

    def get_watchlist_item(self, date: str, stock_code: str) -> dict | None:
        """특정 워치리스트 항목 조회"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM watchlist WHERE date = ? AND stock_code = ?",
                (date, stock_code),
            ).fetchone()
            return dict(row) if row else None

    def count_active_watchlist(self, date: str) -> int:
        """활성 워치리스트 수 카운트"""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM watchlist
                   WHERE date = ? AND status = 'PENDING'""",
                (date,),
            ).fetchone()
            return row["cnt"] if row else 0

    def get_failed_watchlist(self, date: str) -> list[dict]:
        """FAILED/GAP_REJECTED 상태의 워치리스트 조회"""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM watchlist
                   WHERE date = ? AND status IN ('FAILED', 'GAP_REJECTED')
                   ORDER BY id""",
                (date,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_filled_watchlist(self, date: str) -> list[dict]:
        """오늘 체결된 워치리스트 조회"""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM watchlist
                   WHERE date = ? AND status IN ('FILLED', 'FIRST_FILLED', 'FULLY_FILLED')
                   ORDER BY id""",
                (date,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_watchlist_for_report(self, date: str) -> list[dict]:
        """보고서용 워치리스트 요약"""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT stock_code, stock_name, action, entry_price, status,
                          position_pct, pre_market, reason,
                          first_fill_qty, first_fill_price,
                          second_fill_qty, second_fill_price
                   FROM watchlist WHERE date = ? ORDER BY id""",
                (date,),
            ).fetchall()
            return [dict(row) for row in rows]
