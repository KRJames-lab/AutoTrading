"""core/database.py 테스트 - DB 쿼리, 트랜잭션, UPSERT 로직"""
import os
import tempfile
import unittest
from datetime import datetime

from core.database import Database


class TestDatabaseInit(unittest.TestCase):
    """Database 초기화 및 테이블 생성 테스트"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_tables_created_on_init(self):
        """초기화 시 필요한 테이블이 모두 생성되어야 함"""
        import sqlite3
        conn = sqlite3.connect(self.tmp.name)
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        conn.close()
        required = {"agent_reports", "trade_decisions", "trade_executions",
                    "portfolio", "daily_summary", "pipeline_state", "watchlist"}
        self.assertTrue(required.issubset(tables), f"누락된 테이블: {required - tables}")


class TestDatabasePipelineState(unittest.TestCase):
    """pipeline_state CRUD 테스트"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_set_and_get_state(self):
        """set_state 후 get_state로 동일 값을 조회할 수 있어야 함"""
        self.db.set_state("checkpoint:2024-01-15:trading", "DONE|2024-01-15 09:00:00")
        value = self.db.get_state("checkpoint:2024-01-15:trading")
        self.assertEqual(value, "DONE|2024-01-15 09:00:00")

    def test_get_state_returns_none_for_missing_key(self):
        """존재하지 않는 키는 None을 반환해야 함"""
        value = self.db.get_state("nonexistent_key")
        self.assertIsNone(value, "존재하지 않는 키는 None이어야 함")

    def test_set_state_overwrites_existing(self):
        """같은 키를 set_state하면 최신 값으로 덮어써야 함"""
        self.db.set_state("key1", "RUNNING|09:00:00")
        self.db.set_state("key1", "DONE|09:30:00")
        value = self.db.get_state("key1")
        self.assertEqual(value, "DONE|09:30:00", "최신 값으로 갱신되어야 함")


class TestDatabaseAgentReport(unittest.TestCase):
    """agent_reports 테스트"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_save_and_get_agent_report(self):
        """에이전트 보고서 저장 후 조회 가능해야 함"""
        report_id = self.db.save_agent_report("뉴스에이전트", "뉴스분석", "오늘 뉴스 내용")
        self.assertIsNotNone(report_id, "저장 후 ID를 반환해야 함")
        reports = self.db.get_latest_reports()
        self.assertTrue(len(reports) > 0, "저장된 보고서가 조회되어야 함")

    def test_same_agent_report_overwrites(self):
        """같은 날 같은 에이전트+타입 보고서는 최신으로 갱신되어야 함"""
        self.db.save_agent_report("뉴스에이전트", "뉴스분석", "첫 번째 내용")
        self.db.save_agent_report("뉴스에이전트", "뉴스분석", "두 번째 내용")
        reports = self.db.get_latest_reports()
        news_reports = [r for r in reports if r["agent_name"] == "뉴스에이전트" and r["report_type"] == "뉴스분석"]
        self.assertEqual(len(news_reports), 1, "같은 에이전트+타입 보고서는 1개이어야 함 (갱신)")
        self.assertEqual(news_reports[0]["content"], "두 번째 내용", "최신 내용으로 갱신되어야 함")

    def test_save_report_with_summary(self):
        """summary 필드도 저장되어야 함"""
        self.db.save_agent_report("에이전트", "타입", "내용", summary="요약본")
        reports = self.db.get_latest_reports()
        self.assertEqual(reports[0]["summary"], "요약본", "summary 필드가 저장되어야 함")


class TestDatabasePortfolio(unittest.TestCase):
    """portfolio UPSERT 테스트"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def _make_holding(self, code="005930", name="삼성전자", avg=70000, qty=10, current=72000):
        return {
            "stock_code": code,
            "stock_name": name,
            "avg_price": avg,
            "quantity": qty,
            "current_price": current,
        }

    def test_upsert_portfolio_inserts_new(self):
        """새 종목 upsert 시 포트폴리오에 추가되어야 함"""
        self.db.upsert_portfolio(self._make_holding())
        portfolio = self.db.get_portfolio()
        self.assertEqual(len(portfolio), 1, "1개 종목이 추가되어야 함")
        self.assertEqual(portfolio[0]["stock_code"], "005930")

    def test_upsert_portfolio_updates_existing(self):
        """동일 종목 재upsert 시 수량이 갱신되어야 함"""
        self.db.upsert_portfolio(self._make_holding(qty=10))
        self.db.upsert_portfolio(self._make_holding(qty=20))
        portfolio = self.db.get_portfolio()
        self.assertEqual(len(portfolio), 1, "종목이 중복되어서는 안 됨")
        self.assertEqual(portfolio[0]["quantity"], 20, "수량이 갱신되어야 함")

    def test_upsert_portfolio_profit_pct_calculated(self):
        """profit_pct가 올바르게 계산되어야 함: (current/avg - 1)"""
        self.db.upsert_portfolio(self._make_holding(avg=70000, current=77000))
        portfolio = self.db.get_portfolio()
        expected_pct = 77000 / 70000 - 1
        self.assertAlmostEqual(portfolio[0]["profit_pct"], expected_pct, places=5,
                               msg="수익률이 올바르게 계산되어야 함")

    def test_remove_portfolio(self):
        """종목 제거 후 포트폴리오에서 사라져야 함"""
        self.db.upsert_portfolio(self._make_holding())
        self.db.remove_portfolio("005930")
        portfolio = self.db.get_portfolio()
        self.assertEqual(len(portfolio), 0, "제거 후 포트폴리오가 비어야 함")

    def test_update_portfolio_prices_updates_current_price(self):
        """현재가 일괄 갱신이 반영되어야 함"""
        self.db.upsert_portfolio(self._make_holding(current=70000))
        self.db.update_portfolio_prices({"005930": 80000})
        portfolio = self.db.get_portfolio()
        self.assertEqual(portfolio[0]["current_price"], 80000, "현재가가 갱신되어야 함")

    def test_update_portfolio_prices_updates_highest_price(self):
        """현재가가 최고가보다 높으면 최고가도 갱신되어야 함"""
        self.db.upsert_portfolio(self._make_holding(current=70000))
        self.db.update_portfolio_prices({"005930": 90000})
        portfolio = self.db.get_portfolio()
        self.assertGreaterEqual(portfolio[0]["highest_price"], 90000,
                                "최고가가 갱신되어야 함")

    def test_get_portfolio_returns_empty_list_when_no_holdings(self):
        """보유 종목 없을 때 빈 리스트를 반환해야 함"""
        result = self.db.get_portfolio()
        self.assertEqual(result, [], "보유 종목 없으면 빈 리스트 반환")


class TestDatabaseWatchlist(unittest.TestCase):
    """watchlist CRUD 테스트"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)
        self.today = datetime.now().strftime("%Y-%m-%d")

    def tearDown(self):
        os.unlink(self.tmp.name)

    def _make_watchlist_item(self, code="005930", name="삼성전자", action="BUY"):
        return {
            "date": self.today,
            "stock_code": code,
            "stock_name": name,
            "action": action,
            "entry_price": 70000.0,
            "chase_limit": 71000.0,
            "cancel_below": 69000.0,
            "take_profit_price": 77000.0,
            "stop_loss_price": 63000.0,
            "position_pct": 0.15,
            "pre_market": False,
            "reason": "테스트 매수",
        }

    def test_save_watchlist_and_get_active(self):
        """워치리스트 저장 후 활성 목록 조회가 가능해야 함"""
        self.db.save_watchlist([self._make_watchlist_item()])
        active = self.db.get_active_watchlist(self.today)
        self.assertEqual(len(active), 1, "1개의 활성 워치리스트가 있어야 함")
        self.assertEqual(active[0]["stock_code"], "005930")
        self.assertEqual(active[0]["status"], "PENDING")

    def test_save_watchlist_replaces_existing_date(self):
        """같은 날짜로 재저장하면 기존 항목이 교체되어야 함"""
        self.db.save_watchlist([self._make_watchlist_item("005930")])
        self.db.save_watchlist([self._make_watchlist_item("000660", "하이닉스")])
        active = self.db.get_active_watchlist(self.today)
        codes = {item["stock_code"] for item in active}
        self.assertNotIn("005930", codes, "기존 항목이 삭제되어야 함")
        self.assertIn("000660", codes, "새 항목이 추가되어야 함")

    def test_save_watchlist_dedup_same_code_keeps_last(self):
        """B2 dedup 회귀 — 같은 (date, stock_code) 두 번 들어와도 UNIQUE 침묵 롤백 없이 마지막 항목 유지.

        과거 사고 패턴(메모리 #17): UNIQUE(date, stock_code) 위반 시 트랜잭션 전체
        롤백 → save_watchlist 의 모든 종목 저장이 통째로 사라지던 침묵 실패.
        진입점 dedup 안전망이 동작하면 같은 코드 두 건이 들어와도 마지막 한 건만
        성공적으로 저장되어야 한다.
        """
        item_a = self._make_watchlist_item("005930")
        item_a_modified = self._make_watchlist_item("005930")
        item_a_modified["position_pct"] = 0.25
        item_b = self._make_watchlist_item("000660", "하이닉스")
        self.db.save_watchlist([item_a, item_a_modified, item_b])
        active = self.db.get_active_watchlist(self.today)
        codes = {item["stock_code"] for item in active}
        self.assertIn("005930", codes, "dedup 후 005930 은 유지되어야 함")
        self.assertIn("000660", codes, "다른 종목도 함께 저장되어야 함 (롤백 발생 시 사라짐)")
        same_code = [item for item in active if item["stock_code"] == "005930"]
        self.assertEqual(len(same_code), 1, "중복 코드는 단일 행으로 정리되어야 함")
        self.assertAlmostEqual(
            same_code[0]["position_pct"], 0.25, places=4,
            msg="dedup 정책: 마지막 항목의 값(0.25)이 유지되어야 함",
        )

    def test_update_watchlist_status(self):
        """워치리스트 상태 업데이트가 올바르게 반영되어야 함"""
        self.db.save_watchlist([self._make_watchlist_item()])
        self.db.update_watchlist_status(self.today, "005930", "FILLED")
        item = self.db.get_watchlist_item(self.today, "005930")
        self.assertEqual(item["status"], "FILLED", "상태가 FILLED로 변경되어야 함")

    def test_update_watchlist_status_with_fill_data(self):
        """체결 수량과 가격도 함께 저장 가능해야 함"""
        self.db.save_watchlist([self._make_watchlist_item()])
        self.db.update_watchlist_status(
            self.today, "005930", "FILLED",
            first_fill_qty=10, first_fill_price=70500.0
        )
        item = self.db.get_watchlist_item(self.today, "005930")
        self.assertEqual(item["first_fill_qty"], 10, "체결 수량이 저장되어야 함")
        self.assertEqual(item["first_fill_price"], 70500.0, "체결 가격이 저장되어야 함")

    def test_update_watchlist_status_rejects_invalid_column(self):
        """허용되지 않은 컬럼명은 ValueError를 발생시켜야 함"""
        self.db.save_watchlist([self._make_watchlist_item()])
        with self.assertRaises(ValueError, msg="SQL Injection 방지: 허용되지 않은 컬럼은 거부되어야 함"):
            self.db.update_watchlist_status(self.today, "005930", "FILLED",
                                            malicious_column="hack")

    def test_expire_watchlist_changes_pending_to_expired(self):
        """expire_watchlist 호출 시 PENDING이 EXPIRED로 변경되어야 함"""
        self.db.save_watchlist([self._make_watchlist_item()])
        self.db.expire_watchlist(self.today)
        active = self.db.get_active_watchlist(self.today)
        self.assertEqual(len(active), 0, "PENDING 항목이 없어야 함 (모두 EXPIRED)")

    def test_get_failed_watchlist(self):
        """FAILED/GAP_REJECTED 항목만 조회해야 함"""
        self.db.save_watchlist([
            self._make_watchlist_item("005930"),
            self._make_watchlist_item("000660", "하이닉스"),
        ])
        self.db.update_watchlist_status(self.today, "005930", "FAILED")
        self.db.update_watchlist_status(self.today, "000660", "GAP_REJECTED")
        failed = self.db.get_failed_watchlist(self.today)
        codes = {item["stock_code"] for item in failed}
        self.assertEqual(codes, {"005930", "000660"}, "FAILED, GAP_REJECTED 항목 모두 조회되어야 함")

    def test_count_active_watchlist(self):
        """활성 워치리스트 수가 올바르게 카운트되어야 함"""
        self.db.save_watchlist([
            self._make_watchlist_item("005930"),
            self._make_watchlist_item("000660", "하이닉스"),
        ])
        count = self.db.count_active_watchlist(self.today)
        self.assertEqual(count, 2, "활성 항목이 2개이어야 함")

    def test_save_empty_watchlist_does_nothing(self):
        """빈 리스트 저장은 오류 없이 처리되어야 함"""
        self.db.save_watchlist([])  # 예외가 발생하지 않아야 함
        active = self.db.get_active_watchlist(self.today)
        self.assertEqual(len(active), 0)


class TestDatabaseWeeklyPnl(unittest.TestCase):
    """get_weekly_pnl_pct 복합수익률 계산 테스트"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def _save_summary(self, date: str, pnl_pct: float):
        self.db.save_daily_summary({
            "date": date,
            "total_asset": 10000000,
            "cash": 5000000,
            "stock_value": 5000000,
            "daily_pnl_pct": pnl_pct,
        })

    def test_weekly_pnl_empty_when_no_data(self):
        """데이터 없을 때 0.0 반환해야 함"""
        result = self.db.get_weekly_pnl_pct()
        self.assertEqual(result, 0.0, "데이터 없으면 0.0이어야 함")

    def test_weekly_pnl_compound_calculation(self):
        """복합수익률 계산 검증: (1+r1)*(1+r2)-1"""
        self._save_summary("2024-01-15", -0.03)  # 월요일
        self._save_summary("2024-01-16", -0.03)  # 화요일
        result = self.db.get_weekly_pnl_pct()
        expected = (1 + (-0.03)) * (1 + (-0.03)) - 1
        self.assertAlmostEqual(result, expected, places=5,
                               msg="복합수익률이 올바르게 계산되어야 함")

    def test_weekly_pnl_excludes_weekends(self):
        """주말 데이터는 제외하고 계산해야 함"""
        # 주말(토일)에 데이터가 있어도 strftime('%w')로 필터링
        self._save_summary("2024-01-13", -0.05)  # 토요일
        self._save_summary("2024-01-14", -0.05)  # 일요일
        self._save_summary("2024-01-15", -0.01)  # 월요일
        result = self.db.get_weekly_pnl_pct()
        # 주말을 제외하면 월요일 1개만: -0.01
        self.assertAlmostEqual(result, -0.01, places=5,
                               msg="주말 데이터는 제외되어야 함")


class TestGetLastDailySummaryBefore(unittest.TestCase):
    """get_last_daily_summary_before — 월요일/연휴 직후 prev_asset fallback 회귀 방지.

    버그: pipeline._update_daily_summary 가 (datetime.now() - 1day) 를 prev 키로
    조회 → 주말·휴장일은 daily_summary 가 없어 None → prev_asset=initial 로 fallback
    → daily_pnl_pct == total_pnl_pct 가 되어 저녁 보고서에 일일=누적 으로 동일 표시.
    """

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def _save(self, date: str, total_asset: float):
        self.db.save_daily_summary({
            "date": date,
            "total_asset": total_asset,
            "cash": 0,
            "stock_value": total_asset,
        })

    def test_returns_none_when_no_records(self):
        """빈 DB → None"""
        self.assertIsNone(self.db.get_last_daily_summary_before("2026-05-18"))

    def test_returns_single_record_when_only_one(self):
        """단일 레코드 → 그 레코드 반환"""
        self._save("2026-05-15", 31_000_000)
        result = self.db.get_last_daily_summary_before("2026-05-18")
        self.assertIsNotNone(result)
        self.assertEqual(result["date"], "2026-05-15")
        self.assertAlmostEqual(result["total_asset"], 31_000_000)

    def test_returns_most_recent_when_multiple(self):
        """여러 레코드 → 가장 최근 1건 (DESC LIMIT 1)"""
        self._save("2026-05-13", 30_500_000)
        self._save("2026-05-14", 30_800_000)
        self._save("2026-05-15", 31_000_000)
        result = self.db.get_last_daily_summary_before("2026-05-18")
        self.assertEqual(result["date"], "2026-05-15")

    def test_excludes_target_date_itself(self):
        """target date 와 같은 날짜는 제외 (< 비교)"""
        self._save("2026-05-18", 32_000_000)  # 오늘
        self._save("2026-05-15", 31_000_000)  # 직전 평일
        result = self.db.get_last_daily_summary_before("2026-05-18")
        self.assertEqual(result["date"], "2026-05-15",
                         "target date 자체는 제외하고 직전 거래일 반환해야 함")

    def test_monday_returns_friday_skipping_weekend(self):
        """[버그 재현] 월요일 조회 시 직전 금요일 반환 (토/일 없어도)"""
        self._save("2026-05-15", 31_000_000)  # 금요일
        # 토(5/16), 일(5/17) 레코드 없음
        result = self.db.get_last_daily_summary_before("2026-05-18")  # 월요일
        self.assertIsNotNone(result, "월요일에 prev=None 반환되면 버그 재발")
        self.assertEqual(result["date"], "2026-05-15")
        self.assertAlmostEqual(result["total_asset"], 31_000_000)

    def test_post_holiday_returns_last_trading_day(self):
        """연휴 직후 첫 거래일 — 며칠 갭이 있어도 가장 최근 레코드 반환"""
        self._save("2026-01-26", 30_000_000)  # 설 연휴 직전 마지막 거래일
        # 1/27 ~ 1/30 연휴 (가정)
        result = self.db.get_last_daily_summary_before("2026-01-31")
        self.assertEqual(result["date"], "2026-01-26")


class TestDatabaseTransaction(unittest.TestCase):
    """transaction() 컨텍스트 매니저 테스트"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)
        self.today = datetime.now().strftime("%Y-%m-%d")

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_transaction_rollback_on_error(self):
        """트랜잭션 내 예외 발생 시 롤백되어야 함"""
        self.db.save_watchlist([{
            "date": self.today,
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "action": "BUY",
            "entry_price": 70000.0,
            "chase_limit": 71000.0,
            "cancel_below": 69000.0,
            "position_pct": 0.15,
        }])

        try:
            with self.db.transaction():
                self.db.update_watchlist_status(self.today, "005930", "FILLED")
                raise ValueError("강제 예외 발생")
        except ValueError:
            pass

        # 롤백 확인: 상태가 여전히 PENDING이어야 함
        item = self.db.get_watchlist_item(self.today, "005930")
        self.assertEqual(item["status"], "PENDING", "롤백 후 상태가 PENDING이어야 함")

    def test_nested_transaction_uses_shared_connection(self):
        """중첩된 transaction()은 기존 커넥션을 재사용해야 함 (에러 없이 실행)"""
        try:
            with self.db.transaction():
                with self.db.transaction():
                    # 중첩 허용 - 예외 발생하지 않아야 함
                    self.db.set_state("test_key", "test_value")
        except Exception as e:
            self.fail(f"중첩 트랜잭션에서 예외 발생: {e}")

        value = self.db.get_state("test_key")
        self.assertEqual(value, "test_value", "중첩 트랜잭션 후 값이 저장되어야 함")


class TestDatabaseTradeExecutionStatusUpdate(unittest.TestCase):
    """trade_executions status 전이 테스트 (SUBMITTED → EXECUTED / CANCELLED)"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)
        self.today = "2026-04-20"
        # SUBMITTED 1건, EXECUTED 1건, 다른 날짜 SUBMITTED 1건을 사전 INSERT
        self.db.save_trade_execution({
            "stock_code": "000660",
            "stock_name": "SK하이닉스",
            "action": "SELL",
            "price": 1130000.0,
            "quantity": 3,
            "total_amount": 3390000.0,
            "status": "SUBMITTED",
            "executed_at": f"{self.today} 08:30:00",
        })
        self.db.save_trade_execution({
            "stock_code": "105560",
            "stock_name": "KB금융",
            "action": "SELL",
            "price": 164900.0,
            "quantity": 25,
            "total_amount": 4122500.0,
            "status": "EXECUTED",
            "executed_at": f"{self.today} 09:00:36",
        })
        self.db.save_trade_execution({
            "stock_code": "000660",
            "stock_name": "SK하이닉스",
            "action": "BUY",
            "price": 1000000.0,
            "quantity": 3,
            "total_amount": 3000000.0,
            "status": "SUBMITTED",
            "executed_at": "2026-04-17 08:30:00",
        })

    def tearDown(self):
        os.unlink(self.tmp.name)

    def _get_status(self, stock_code: str, date: str) -> str:
        rows = self.db.get_trade_executions(date)
        match = [r for r in rows if r["stock_code"] == stock_code]
        return match[0]["status"] if match else ""

    def test_update_submitted_to_executed(self):
        """SUBMITTED 행을 EXECUTED로 전이 (동시호가 체결확인 경로)"""
        updated = self.db.update_trade_execution_status(
            "000660", self.today, "EXECUTED"
        )
        self.assertEqual(updated, 1, "1행이 갱신되어야 함")
        self.assertEqual(self._get_status("000660", self.today), "EXECUTED")

    def test_update_submitted_to_cancelled(self):
        """SUBMITTED 행을 CANCELLED로 전이 (미체결 취소 경로)"""
        updated = self.db.update_trade_execution_status(
            "000660", self.today, "CANCELLED"
        )
        self.assertEqual(updated, 1)
        self.assertEqual(self._get_status("000660", self.today), "CANCELLED")

    def test_update_does_not_touch_executed_rows(self):
        """이미 EXECUTED인 행은 from_status 필터로 갱신되지 않아야 함"""
        updated = self.db.update_trade_execution_status(
            "105560", self.today, "CANCELLED"
        )
        self.assertEqual(updated, 0, "EXECUTED 행은 기본 from_status=SUBMITTED와 안 맞아 0건")
        self.assertEqual(self._get_status("105560", self.today), "EXECUTED")

    def test_update_only_matches_date(self):
        """다른 날짜의 같은 종목 SUBMITTED 행은 건드리지 않음"""
        updated = self.db.update_trade_execution_status(
            "000660", self.today, "EXECUTED"
        )
        self.assertEqual(updated, 1)
        # 2026-04-17 SK하이닉스는 여전히 SUBMITTED
        self.assertEqual(self._get_status("000660", "2026-04-17"), "SUBMITTED")

    def test_update_returns_zero_when_no_match(self):
        """매칭되는 행이 없으면 0을 반환"""
        updated = self.db.update_trade_execution_status(
            "999999", self.today, "EXECUTED"
        )
        self.assertEqual(updated, 0)


class TestDatabaseTargetCashAnchor(unittest.TestCase):
    """target_cash_anchor 저장/조회 테스트 (클리핑 앵커용)"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_save_and_get_anchor(self):
        """save 후 get으로 동일 값 조회 가능해야 함"""
        self.db.save_target_cash_anchor("2026-04-20", 0.40, "횡보")
        anchor = self.db.get_last_target_cash_anchor("2026-04-20", max_age_days=7)
        self.assertIsNotNone(anchor, "저장된 앵커가 조회되어야 함")
        self.assertEqual(anchor["date"], "2026-04-20")
        self.assertAlmostEqual(anchor["target_cash_pct"], 0.40, places=5)
        self.assertEqual(anchor["market_regime"], "횡보")

    def test_get_anchor_returns_none_when_missing(self):
        """저장 전 조회 시 None 반환"""
        anchor = self.db.get_last_target_cash_anchor("2026-04-20", max_age_days=7)
        self.assertIsNone(anchor, "미저장 상태에서는 None")

    def test_save_overwrites_previous(self):
        """동일 또는 후속 날짜에 save 하면 최신 앵커로 덮어씀"""
        self.db.save_target_cash_anchor("2026-04-16", 0.40, "횡보")
        self.db.save_target_cash_anchor("2026-04-17", 0.30, "횡보")
        anchor = self.db.get_last_target_cash_anchor("2026-04-20", max_age_days=7)
        self.assertEqual(anchor["date"], "2026-04-17", "최신 앵커만 남아야 함")
        self.assertAlmostEqual(anchor["target_cash_pct"], 0.30, places=5)

    def test_get_anchor_bypasses_when_too_old(self):
        """앵커가 max_age_days 초과로 오래되면 None 반환 (bypass)"""
        self.db.save_target_cash_anchor("2026-04-01", 0.40, "횡보")
        anchor = self.db.get_last_target_cash_anchor("2026-04-20", max_age_days=7)
        self.assertIsNone(anchor, "19일 경과 앵커는 bypass 되어 None")

    def test_get_anchor_at_boundary_day(self):
        """경계일 앵커는 포함되어야 함 (today - date == max_age_days)"""
        self.db.save_target_cash_anchor("2026-04-13", 0.35, "횡보")
        anchor = self.db.get_last_target_cash_anchor("2026-04-20", max_age_days=7)
        self.assertIsNotNone(anchor, "정확히 7일 경계는 포함")
        self.assertEqual(anchor["date"], "2026-04-13")

    def test_get_anchor_just_over_boundary(self):
        """경계일 + 1 초과 앵커는 bypass"""
        self.db.save_target_cash_anchor("2026-04-12", 0.35, "횡보")
        anchor = self.db.get_last_target_cash_anchor("2026-04-20", max_age_days=7)
        self.assertIsNone(anchor, "8일 경과는 bypass")

    def test_get_anchor_handles_corrupted_json(self):
        """손상된 JSON 저장 상태에서 방어적으로 None 반환"""
        self.db.set_state("target_cash_anchor", "not_valid_json{{")
        anchor = self.db.get_last_target_cash_anchor("2026-04-20", max_age_days=7)
        self.assertIsNone(anchor, "손상된 앵커는 None")

    def test_anchor_preserves_market_regime_field(self):
        """market_regime 필드가 상승/횡보/하락 모두 정상 왕복"""
        for regime in ("상승", "횡보", "하락"):
            self.db.save_target_cash_anchor("2026-04-20", 0.25, regime)
            anchor = self.db.get_last_target_cash_anchor("2026-04-20", max_age_days=7)
            self.assertEqual(anchor["market_regime"], regime)


class TestDatabaseTypeColumnMigration(unittest.TestCase):
    """watchlist 테이블에 type/sell_target_pct 컬럼 추가 마이그레이션 검증.

    - ALTER TABLE 멱등 (재실행 안전)
    - PENDING EXPIRED 가드 키로 1회만 실행
    - 가드 키 설정 후 신규 PENDING 은 보호 (장중 재시작 안전)
    """

    GUARD_KEY = "migration:type_column:expired_pending_v1"

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def _table_columns(self) -> set[str]:
        import sqlite3
        conn = sqlite3.connect(self.tmp.name)
        try:
            rows = conn.execute("PRAGMA table_info(watchlist)").fetchall()
            return {row[1] for row in rows}
        finally:
            conn.close()

    def test_migration_adds_type_column(self):
        """신규 DB 부팅 후 watchlist 에 type 컬럼 존재"""
        self.assertIn("type", self._table_columns())

    def test_migration_adds_sell_target_pct_column(self):
        """신규 DB 부팅 후 watchlist 에 sell_target_pct 컬럼 존재"""
        self.assertIn("sell_target_pct", self._table_columns())

    def test_migration_idempotent(self):
        """Database() 두 번 호출해도 예외 없이 통과 — ALTER TABLE 중복 보호"""
        # 추가 호출이 OperationalError 던지지 않아야 함
        Database(self.tmp.name)
        Database(self.tmp.name)
        self.assertIn("type", self._table_columns())

    def test_migration_expires_pending_watchlist_once(self):
        """기존 PENDING 워치리스트는 1회 마이그레이션 시점에 EXPIRED 처리"""
        import sqlite3
        # 가드 키 제거 후 PENDING 행 직접 삽입 (마이그레이션 미실행 상태 시뮬)
        conn = sqlite3.connect(self.tmp.name)
        conn.execute(
            "DELETE FROM pipeline_state WHERE key = ?", (self.GUARD_KEY,),
        )
        conn.execute(
            """INSERT INTO watchlist
               (date, stock_code, stock_name, action, entry_price, chase_limit,
                cancel_below, position_pct, status)
               VALUES ('2026-04-15', '005930', '삼성전자', 'BUY', 70000, 73000,
                       66500, 0.10, 'PENDING')""",
        )
        conn.commit()
        conn.close()

        # 마이그레이션 재실행
        Database(self.tmp.name)

        conn = sqlite3.connect(self.tmp.name)
        try:
            row = conn.execute(
                "SELECT status FROM watchlist WHERE stock_code = '005930'",
            ).fetchone()
            guard = conn.execute(
                "SELECT value FROM pipeline_state WHERE key = ?",
                (self.GUARD_KEY,),
            ).fetchone()
        finally:
            conn.close()

        self.assertEqual(row[0], "EXPIRED", "PENDING → EXPIRED 처리되어야 함")
        self.assertEqual(guard[0], "1", "가드 키가 1로 설정되어야 함")

    def test_migration_alter_error_handler_filters_by_message(self):
        """ALTER 예외 처리가 'duplicate column' 메시지만 무시하고 나머지는 raise 하는지
        소스 코드 패턴으로 검증 (sqlite3.Connection.execute 는 monkey-patch 불가).
        """
        import inspect
        from core import database as db_module
        src = inspect.getsource(db_module.Database._init_tables)
        # ALTER TABLE 예외 처리 부분에 메시지 화이트리스트 패턴 존재 확인
        self.assertIn('"duplicate column" not in str(e).lower()', src)
        self.assertIn("raise", src.split('"duplicate column"')[1][:200],
                      "duplicate column 외 OperationalError 는 raise 해야 함")

    def test_migration_swallows_duplicate_column_error(self):
        """duplicate column name OperationalError 는 정상적으로 무시"""
        # Database 를 두 번 생성 (첫 번째 호출에서 type 컬럼 추가됨)
        # 두 번째에서 동일한 ALTER 가 duplicate column 으로 실패하는데 무시되어야 함
        Database(self.tmp.name)
        # 두 번째 호출에서 예외 없이 통과해야 함
        try:
            Database(self.tmp.name)
        except Exception as e:
            self.fail(f"duplicate column error 가 raise 됨: {e}")

    def test_migration_expire_guard_skipped_on_second_run(self):
        """가드 키 설정 후 새 PENDING 은 EXPIRED 처리되지 않음 (장중 재시작 보호)"""
        import sqlite3
        # 첫 마이그레이션 (setUp 시 이미 실행됨)으로 가드 키 1 상태
        conn = sqlite3.connect(self.tmp.name)
        guard = conn.execute(
            "SELECT value FROM pipeline_state WHERE key = ?",
            (self.GUARD_KEY,),
        ).fetchone()
        self.assertEqual(guard[0], "1", "마이그레이션 첫 실행으로 가드 설정됨")

        # 정상 운영: 신규 PENDING 워치리스트 생성
        conn.execute(
            """INSERT INTO watchlist
               (date, stock_code, stock_name, action, entry_price, chase_limit,
                cancel_below, position_pct, status)
               VALUES ('2026-05-08', '068270', '셀트리온', 'SELL', 199600, 192000,
                       190000, 0.0, 'PENDING')""",
        )
        conn.commit()
        conn.close()

        # 재부팅 시뮬레이션 — 가드 키 있으므로 PENDING EXPIRED 안 함
        Database(self.tmp.name)

        conn = sqlite3.connect(self.tmp.name)
        try:
            row = conn.execute(
                "SELECT status FROM watchlist WHERE stock_code = '068270'",
            ).fetchone()
        finally:
            conn.close()

        self.assertEqual(row[0], "PENDING", "가드 키 설정 후 PENDING 보호되어야 함")


class TestDatabaseSaveWatchlistTypeColumn(unittest.TestCase):
    """save_watchlist 가 type/sell_target_pct 를 INSERT 하는지 검증"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_save_watchlist_persists_type_and_target(self):
        """REDUCE/EXIT/ADD 모두 type, sell_target_pct가 DB에 저장되어야 함"""
        items = [
            {
                "date": "2026-05-08",
                "stock_code": "068270",
                "stock_name": "셀트리온",
                "action": "SELL",
                "entry_price": 199600.0,
                "chase_limit": 192000.0,
                "cancel_below": 190000.0,
                "position_pct": 0.0,
                "type": "REDUCE",
                "sell_target_pct": 0.15,
            },
            {
                "date": "2026-05-08",
                "stock_code": "207940",
                "stock_name": "삼성바이오로직스",
                "action": "SELL",
                "entry_price": 1510000.0,
                "chase_limit": 1540000.0,
                "cancel_below": 1450000.0,
                "position_pct": 0.0,
                "type": "EXIT",
                "sell_target_pct": None,
            },
            {
                "date": "2026-05-08",
                "stock_code": "042700",
                "stock_name": "한미반도체",
                "action": "BUY",
                "entry_price": 341000.0,
                "chase_limit": 350000.0,
                "cancel_below": 325000.0,
                "position_pct": 0.10,
                "type": "ADD",
                "sell_target_pct": None,
            },
        ]
        self.db.save_watchlist(items)

        import sqlite3
        conn = sqlite3.connect(self.tmp.name)
        try:
            rows = conn.execute(
                """SELECT stock_code, type, sell_target_pct FROM watchlist
                   WHERE date='2026-05-08' ORDER BY stock_code""",
            ).fetchall()
        finally:
            conn.close()

        # stock_code 정렬: 042700, 068270, 207940
        self.assertEqual(rows[0], ("042700", "ADD", None))
        self.assertEqual(rows[1], ("068270", "REDUCE", 0.15))
        self.assertEqual(rows[2], ("207940", "EXIT", None))


class TestDatabaseWatchlistSellPriorityOrder(unittest.TestCase):
    """워치리스트 조회 시 SELL 이 BUY 보다 먼저 반환되어야 함.

    Why: 4종목 + 현금 0% 상태에서 SWAP/REDUCE+ADD 결정 시 BUY 가 SELL 보다 먼저
         처리되면 가용자금 부족(INSUFFICIENT_FUND) → 매수 실패. SELL 을 먼저
         체결시켜 자금을 마련한 후 BUY 가 실행되어야 한다. 워치리스트 조회 시점에
         SELL 을 앞으로 끌어와 동시호가 / 장중 진입 양쪽 모두 안전하게 처리.
    """

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)
        self.today = datetime.now().strftime("%Y-%m-%d")

    def tearDown(self):
        os.unlink(self.tmp.name)

    def _item(self, code, name, action, pre_market=False):
        base = {
            "date": self.today,
            "stock_code": code,
            "stock_name": name,
            "action": action,
            "entry_price": 10000.0,
            "chase_limit": 10500.0,
            "cancel_below": 9500.0,
            "take_profit_price": 11000.0,
            "stop_loss_price": 8500.0,
            "position_pct": 0.15 if action == "BUY" else 0,
            "pre_market": pre_market,
            "reason": "테스트",
        }
        if action == "SELL":
            base["type"] = "EXIT"
        else:
            base["type"] = "ADD"
        return base

    def test_get_active_watchlist_returns_sell_first(self):
        """get_active_watchlist: SELL 이 BUY 보다 먼저 나와야 함 (삽입 순서 무시)."""
        # BUY 를 먼저 삽입 (id=1), SELL 을 나중에 삽입 (id=2)
        self.db.save_watchlist([
            self._item("111111", "BuyStock", "BUY"),
            self._item("222222", "SellStock", "SELL"),
        ])
        rows = self.db.get_active_watchlist(self.today)
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0]["action"], "SELL",
            f"첫 번째는 SELL 이어야 함 (got action={rows[0]['action']})",
        )
        self.assertEqual(rows[1]["action"], "BUY")

    def test_get_premarket_watchlist_returns_sell_first(self):
        """get_premarket_watchlist: SELL 이 BUY 보다 먼저 나와야 함."""
        self.db.save_watchlist([
            self._item("111111", "BuyStock", "BUY", pre_market=True),
            self._item("222222", "SellStock", "SELL", pre_market=True),
        ])
        rows = self.db.get_premarket_watchlist(self.today)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["action"], "SELL")
        self.assertEqual(rows[1]["action"], "BUY")

    def test_get_active_watchlist_multiple_sells_keep_id_order(self):
        """SELL 끼리는 id 순서 유지 (안정 정렬)."""
        self.db.save_watchlist([
            self._item("111111", "BuyA", "BUY"),
            self._item("222222", "SellA", "SELL"),
            self._item("333333", "SellB", "SELL"),
            self._item("444444", "BuyB", "BUY"),
        ])
        rows = self.db.get_active_watchlist(self.today)
        self.assertEqual([r["stock_code"] for r in rows],
                         ["222222", "333333", "111111", "444444"],
                         "SELL 우선 + 그룹 내부는 id 순")


if __name__ == "__main__":
    unittest.main()
