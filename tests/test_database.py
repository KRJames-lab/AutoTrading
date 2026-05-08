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


if __name__ == "__main__":
    unittest.main()
