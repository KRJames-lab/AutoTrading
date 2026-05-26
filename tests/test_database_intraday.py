"""core/database.py — PnL 대시보드 조회 메서드 테스트 (intraday 제거 후)

추가 메서드 4종 (5/26 옥션 1+서버 모델로 intraday 제거):
- get_recent_daily_summaries
- get_monthly_pnl
- get_ytd_daily_summaries
- get_position_contribution
"""
import os
import tempfile
import unittest

from core.database import Database


def _make_db():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    return Database(tmp.name), tmp.name


def _save_daily(db, date, total_asset, daily_pnl_pct=None, total_pnl_pct=None):
    db.save_daily_summary({
        "date": date,
        "total_asset": total_asset,
        "cash": total_asset * 0.2,
        "stock_value": total_asset * 0.8,
        "daily_pnl": None,
        "daily_pnl_pct": daily_pnl_pct,
        "total_pnl": None,
        "total_pnl_pct": total_pnl_pct,
        "trades_count": 0,
        "report_path": None,
    })


class TestRecentDailySummaries(unittest.TestCase):
    """get_recent_daily_summaries — N일치 최신 daily_summary"""

    def setUp(self):
        self.db, self.path = _make_db()

    def tearDown(self):
        os.unlink(self.path)

    def test_get_recent_daily_summaries_returns_limit_rows_desc(self):
        """limit 만큼 최신순 반환"""
        for day in range(1, 11):
            _save_daily(self.db, f"2026-05-{day:02d}", 30_000_000 + day * 100_000)

        rows = self.db.get_recent_daily_summaries(limit=5)
        self.assertEqual(len(rows), 5)
        # 최신 순 → 5/10 부터
        self.assertEqual(rows[0]["date"], "2026-05-10")
        self.assertEqual(rows[4]["date"], "2026-05-06")

    def test_get_recent_daily_summaries_returns_all_when_fewer(self):
        """데이터가 limit 보다 적으면 모두 반환"""
        _save_daily(self.db, "2026-05-01", 30_000_000)
        _save_daily(self.db, "2026-05-02", 30_100_000)

        rows = self.db.get_recent_daily_summaries(limit=30)
        self.assertEqual(len(rows), 2)


class TestMonthlyPnL(unittest.TestCase):
    """get_monthly_pnl — 월 단위 그룹핑 수익률"""

    def setUp(self):
        self.db, self.path = _make_db()

    def tearDown(self):
        os.unlink(self.path)

    def test_get_monthly_pnl_groups_by_month(self):
        """같은 월의 daily_summary 가 1행으로 그룹핑되어야 함"""
        # 4월 2건, 5월 3건
        _save_daily(self.db, "2026-04-15", 30_000_000, daily_pnl_pct=1.0, total_pnl_pct=0.0)
        _save_daily(self.db, "2026-04-30", 30_500_000, daily_pnl_pct=0.5, total_pnl_pct=1.67)
        _save_daily(self.db, "2026-05-02", 30_400_000, daily_pnl_pct=-0.3, total_pnl_pct=1.33)
        _save_daily(self.db, "2026-05-15", 31_000_000, daily_pnl_pct=1.0, total_pnl_pct=3.33)
        _save_daily(self.db, "2026-05-22", 31_500_000, daily_pnl_pct=0.8, total_pnl_pct=5.0)

        rows = self.db.get_monthly_pnl(months=12)
        # 월 그룹은 2개 (2026-04, 2026-05)
        months = {r["month"] for r in rows}
        self.assertIn("2026-04", months)
        self.assertIn("2026-05", months)
        self.assertEqual(len(rows), 2)

    def test_get_monthly_pnl_empty_db(self):
        """빈 DB → 빈 list"""
        rows = self.db.get_monthly_pnl(months=12)
        self.assertEqual(rows, [])


class TestYtdDailySummaries(unittest.TestCase):
    """get_ytd_daily_summaries — 특정 연도 전체 daily_summary"""

    def setUp(self):
        self.db, self.path = _make_db()

    def tearDown(self):
        os.unlink(self.path)

    def test_get_ytd_daily_summaries_filters_by_year(self):
        """지정 연도만 반환"""
        _save_daily(self.db, "2025-12-31", 30_000_000)
        _save_daily(self.db, "2026-01-02", 30_100_000)
        _save_daily(self.db, "2026-05-22", 31_500_000)
        _save_daily(self.db, "2027-01-01", 32_000_000)

        rows = self.db.get_ytd_daily_summaries("2026")
        self.assertEqual(len(rows), 2)
        dates = [r["date"] for r in rows]
        self.assertEqual(dates, ["2026-01-02", "2026-05-22"])  # 오름차순


class TestPositionContribution(unittest.TestCase):
    """get_position_contribution — 종목별 실현+미실현 누적 손익 + 절대값 차순"""

    def setUp(self):
        self.db, self.path = _make_db()

    def tearDown(self):
        os.unlink(self.path)

    def _save_trade(self, code, name, action, price, qty, status="EXECUTED", executed_at="2026-05-01 10:00:00"):
        """trade_executions 단건 INSERT 헬퍼"""
        with self.db._connect() as conn:
            conn.execute(
                """INSERT INTO trade_executions
                   (stock_code, stock_name, action, price, quantity, total_amount, status, executed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (code, name, action, price, qty, price * qty, status, executed_at),
            )

    def test_get_position_contribution_holdings_only(self):
        """보유 종목 (portfolio) 만 표시 — 매도 완료된 종목은 제외 (옥션 1)"""
        # 매도 완료된 종목 A — trade_executions 에만 있고 portfolio 에는 없음
        self._save_trade("000001", "AAA", "BUY", 1000.0, 100)
        self._save_trade("000001", "AAA", "SELL", 1200.0, 100, executed_at="2026-05-15 10:00:00")

        # 보유 종목 B — portfolio 에만 있음
        self.db.upsert_portfolio({
            "stock_code": "000002",
            "stock_name": "BBB",
            "avg_price": 2000.0,
            "quantity": 50,
            "current_price": 2100.0,
            "highest_price": 2150.0,
            "profit_pct": 5.0,
        })

        rows = self.db.get_position_contribution()
        codes = {r["stock_code"] for r in rows}
        # 매도 완료 종목은 제외
        self.assertNotIn("000001", codes)
        # 보유 종목만 표시
        self.assertIn("000002", codes)

        by_code = {r["stock_code"]: r for r in rows}
        self.assertAlmostEqual(by_code["000002"]["contribution"], 5_000.0, places=2)
        # 보유 종목만 다루므로 realized 는 항상 0
        self.assertEqual(by_code["000002"]["realized"], 0.0)

    def test_get_position_contribution_sorted_by_absolute_value_desc(self):
        """보유 종목 중 절대값 차순 정렬"""
        self.db.upsert_portfolio({
            "stock_code": "000001", "stock_name": "AAA",
            "avg_price": 1000.0, "quantity": 10, "current_price": 1100.0,
            "highest_price": 1100.0, "profit_pct": 10.0,
        })
        # 큰 손실 -50,000
        self.db.upsert_portfolio({
            "stock_code": "000002", "stock_name": "BBB",
            "avg_price": 10_000.0, "quantity": 10, "current_price": 5_000.0,
            "highest_price": 11_000.0, "profit_pct": -50.0,
        })

        rows = self.db.get_position_contribution()
        self.assertEqual(len(rows), 2)
        # 절대값 차순 → 손실 큰 000002 가 먼저
        self.assertEqual(rows[0]["stock_code"], "000002")
        self.assertEqual(rows[1]["stock_code"], "000001")

    def test_get_position_contribution_empty(self):
        """portfolio 가 비었으면 빈 list (trade_executions 무관)"""
        # trade_executions 에 매도 기록이 있어도 portfolio 비었으면 빈 결과
        self._save_trade("000001", "AAA", "SELL", 1000.0, 10, executed_at="2026-05-15 10:00:00")
        rows = self.db.get_position_contribution()
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
