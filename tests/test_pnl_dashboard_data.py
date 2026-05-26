"""agents/executors/pnl_dashboard.py — 데이터 집계 빌더 테스트

PnlDashboardAgent 가 daily_summary / portfolio 2개 소스로부터 4종 차트 + KPI 카드 dict
를 만들어내는지 검증 (Phase 7 에서 intraday_snapshots 소스는 제거됨).

LLM 호출 없는 정적 보고서이므로 ClaudeClient 는 None 으로 주입.
"""
import os
import tempfile
import unittest
from unittest.mock import MagicMock

from agents.executors.pnl_dashboard import PnlDashboardAgent
from core.database import Database


def _make_agent(initial_capital: float = 30_000_000):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db = Database(tmp.name)
    claude = MagicMock()  # LLM 미사용 — BaseAgent 인터페이스만 만족
    agent = PnlDashboardAgent(claude=claude, db=db, initial_capital=initial_capital)
    return agent, db, tmp.name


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


class TestKpiCard(unittest.TestCase):
    """KPI 카드 5칸 — 총자산 / 일 / 월 / 연 / 누적"""

    def setUp(self):
        self.agent, self.db, self.path = _make_agent()

    def tearDown(self):
        os.unlink(self.path)

    def test_kpi_empty_db_returns_zeros(self):
        """빈 DB → has_enough_data=False, 수익률 모두 0"""
        kpi = self.agent._build_kpi_card("2026-05-22")
        self.assertFalse(kpi["has_enough_data"])
        self.assertEqual(kpi["total_asset"], 0)
        self.assertEqual(kpi["daily_pnl_pct"], 0)
        self.assertEqual(kpi["monthly_pnl_pct"], 0)
        self.assertEqual(kpi["yearly_pnl_pct"], 0)
        self.assertEqual(kpi["total_pnl_pct"], 0)

    def test_kpi_single_day_total_asset_filled(self):
        """1건만 있어도 total_asset 은 표시됨. has_enough_data=False 유지"""
        _save_daily(self.db, "2026-05-22", 30_000_000, daily_pnl_pct=0.0, total_pnl_pct=0.0)
        kpi = self.agent._build_kpi_card("2026-05-22")
        self.assertEqual(kpi["total_asset"], 30_000_000)
        # 이력이 1건뿐이라 일/월/연 비교 불가
        self.assertFalse(kpi["has_enough_data"])

    def test_kpi_multi_day_calculates_total_pnl(self):
        """여러 거래일 → total_pnl_pct 가 daily_summary 의 값 그대로 반영"""
        _save_daily(self.db, "2026-05-20", 30_000_000, daily_pnl_pct=0.0, total_pnl_pct=0.0)
        _save_daily(self.db, "2026-05-21", 30_300_000, daily_pnl_pct=0.01, total_pnl_pct=0.01)
        _save_daily(self.db, "2026-05-22", 30_600_000, daily_pnl_pct=0.01, total_pnl_pct=0.02)

        kpi = self.agent._build_kpi_card("2026-05-22")
        self.assertTrue(kpi["has_enough_data"])
        self.assertEqual(kpi["total_asset"], 30_600_000)
        self.assertAlmostEqual(kpi["total_pnl_pct"], 0.02, places=4)
        self.assertAlmostEqual(kpi["daily_pnl_pct"], 0.01, places=4)

    def test_kpi_monthly_uses_prev_trading_day_as_base(self):
        """월 수익률: 그 달 첫 영업일의 '직전 거래일' 자산을 기준선으로"""
        # 4/30 (직전 거래일) → 5/22 까지 — 5월 수익률은 4/30 종가 기준
        _save_daily(self.db, "2026-04-29", 30_000_000, daily_pnl_pct=0.0)
        _save_daily(self.db, "2026-04-30", 30_300_000, daily_pnl_pct=0.01)
        _save_daily(self.db, "2026-05-02", 30_400_000, daily_pnl_pct=0.0033)
        _save_daily(self.db, "2026-05-22", 31_500_000, daily_pnl_pct=0.005)

        kpi = self.agent._build_kpi_card("2026-05-22")
        # 5월 시작 직전 거래일 = 4/30 (30,300,000) → 5/22 = 31,500,000
        self.assertAlmostEqual(
            kpi["monthly_pnl_pct"],
            (31_500_000 - 30_300_000) / 30_300_000,
            places=5,
        )

    def test_kpi_yearly_first_operating_year_equals_total_pnl(self):
        """첫 가동 연도 → 연 수익률 == 누적 수익률 (둘 다 initial_capital 30M 기준)"""
        _save_daily(self.db, "2026-04-09", 29_761_354, daily_pnl_pct=-0.008, total_pnl_pct=-0.008)
        _save_daily(self.db, "2026-05-22", 32_655_912, daily_pnl_pct=0.022, total_pnl_pct=0.0885)

        kpi = self.agent._build_kpi_card("2026-05-22")
        # 2026 이전 데이터 없음 → initial 30M 기준 = 누적과 같음
        self.assertAlmostEqual(
            kpi["yearly_pnl_pct"],
            (32_655_912 - 30_000_000) / 30_000_000,
            places=5,
        )
        # 누적과 연이 같아야 함 (분모 동일)
        self.assertAlmostEqual(kpi["yearly_pnl_pct"], kpi["total_pnl_pct"], places=4)

    def test_kpi_yearly_multiyear_uses_prev_year_close(self):
        """2년차 → 연 수익률은 직전 연도 마지막 종가 기준 (initial 아님)"""
        _save_daily(self.db, "2025-12-31", 33_000_000, daily_pnl_pct=0.0, total_pnl_pct=0.10)
        _save_daily(self.db, "2026-01-02", 33_300_000, daily_pnl_pct=0.009, total_pnl_pct=0.11)
        _save_daily(self.db, "2026-05-22", 34_650_000, daily_pnl_pct=0.0, total_pnl_pct=0.155)

        kpi = self.agent._build_kpi_card("2026-05-22")
        # 2026 직전 = 2025-12-31 (33M) → 2026/5/22 = 34.65M
        self.assertAlmostEqual(
            kpi["yearly_pnl_pct"],
            (34_650_000 - 33_000_000) / 33_000_000,
            places=5,
        )
        # 누적(initial 30M 대비)과 연(2025 종가 대비) 은 분리됨
        self.assertNotAlmostEqual(kpi["yearly_pnl_pct"], kpi["total_pnl_pct"], places=3)

    def test_kpi_month_year_labels_present(self):
        """KPI 카드에 month_label / year_label 이 한국어 형식으로 포함"""
        _save_daily(self.db, "2026-05-22", 30_000_000, daily_pnl_pct=0.0)
        kpi = self.agent._build_kpi_card("2026-05-22")
        self.assertEqual(kpi["month_label"], "5월")
        self.assertEqual(kpi["year_label"], "2026년")


class TestDailySeries(unittest.TestCase):
    """일별 차트 — 최근 30 거래일, 시간 오름차순"""

    def setUp(self):
        self.agent, self.db, self.path = _make_agent()

    def tearDown(self):
        os.unlink(self.path)

    def test_daily_empty(self):
        series = self.agent._build_daily_series(days=30)
        self.assertEqual(series["labels"], [])
        self.assertEqual(series["total_asset"], [])
        self.assertEqual(series["daily_pnl_pct"], [])

    def test_daily_5_days_returns_oldest_first(self):
        """차트 X축은 오래된 날짜가 왼쪽 (오름차순)"""
        for day in range(1, 6):
            _save_daily(self.db, f"2026-05-{day:02d}", 30_000_000 + day * 10_000, daily_pnl_pct=0.005)

        series = self.agent._build_daily_series(days=30)
        self.assertEqual(len(series["labels"]), 5)
        self.assertEqual(series["labels"][0], "2026-05-01")
        self.assertEqual(series["labels"][-1], "2026-05-05")
        self.assertEqual(series["total_asset"][0], 30_010_000)

    def test_daily_limit_30_when_more_data(self):
        """31일치 데이터 → 30건만 반환"""
        for day in range(1, 32):
            _save_daily(self.db, f"2026-04-{day:02d}", 30_000_000, daily_pnl_pct=0.001)

        series = self.agent._build_daily_series(days=30)
        self.assertEqual(len(series["labels"]), 30)


class TestMonthlySeries(unittest.TestCase):
    """월별 차트 — substr(date, 1, 7) 그룹핑"""

    def setUp(self):
        self.agent, self.db, self.path = _make_agent()

    def tearDown(self):
        os.unlink(self.path)

    def test_monthly_empty(self):
        series = self.agent._build_monthly_series()
        self.assertEqual(series["labels"], [])
        self.assertEqual(series["monthly_pnl_pct"], [])

    def test_monthly_groups_by_month(self):
        _save_daily(self.db, "2026-04-15", 30_000_000, daily_pnl_pct=0.01)
        _save_daily(self.db, "2026-04-30", 30_300_000, daily_pnl_pct=0.0)
        _save_daily(self.db, "2026-05-02", 30_400_000, daily_pnl_pct=0.005)
        _save_daily(self.db, "2026-05-22", 31_500_000, daily_pnl_pct=0.008)

        series = self.agent._build_monthly_series()
        self.assertEqual(series["labels"], ["2026-04", "2026-05"])
        self.assertEqual(len(series["monthly_pnl_pct"]), 2)


class TestYtdSeries(unittest.TestCase):
    """연간 누적 차트 — 시작 자산 대비 누적 비율"""

    def setUp(self):
        self.agent, self.db, self.path = _make_agent()

    def tearDown(self):
        os.unlink(self.path)

    def test_ytd_empty(self):
        series = self.agent._build_ytd_series("2026")
        self.assertEqual(series["labels"], [])
        self.assertEqual(series["cumulative_pnl_pct"], [])

    def test_ytd_3_days_cumulative_increasing(self):
        """3거래일 시드 → 누적 수익률 시계열"""
        _save_daily(self.db, "2026-01-02", 30_000_000, daily_pnl_pct=0.0, total_pnl_pct=0.0)
        _save_daily(self.db, "2026-01-03", 30_300_000, daily_pnl_pct=0.01, total_pnl_pct=0.01)
        _save_daily(self.db, "2026-01-06", 30_600_000, daily_pnl_pct=0.01, total_pnl_pct=0.02)

        series = self.agent._build_ytd_series("2026")
        self.assertEqual(series["labels"], ["2026-01-02", "2026-01-03", "2026-01-06"])
        self.assertEqual(len(series["cumulative_pnl_pct"]), 3)
        # 복합수익률 (1+0)(1+0.01)(1+0.01) - 1 = 0.0201
        self.assertAlmostEqual(series["cumulative_pnl_pct"][-1], 0.0201, places=4)


class TestPositionContributionSeries(unittest.TestCase):
    """포지션 기여도 차트 — 절대값 차순"""

    def setUp(self):
        self.agent, self.db, self.path = _make_agent()

    def tearDown(self):
        os.unlink(self.path)

    def _save_trade(self, code, name, action, price, qty, status="EXECUTED", executed_at="2026-05-01 10:00:00"):
        with self.db._connect() as conn:
            conn.execute(
                """INSERT INTO trade_executions
                   (stock_code, stock_name, action, price, quantity, total_amount, status, executed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (code, name, action, price, qty, price * qty, status, executed_at),
            )

    def test_position_contribution_empty(self):
        series = self.agent._build_position_contribution()
        self.assertEqual(series["labels"], [])
        self.assertEqual(series["contributions"], [])

    def test_position_contribution_two_holdings_sorted_abs(self):
        """보유 종목 2개만 표시, 절대값 차순"""
        self.db.upsert_portfolio({
            "stock_code": "000001", "stock_name": "AAA",
            "avg_price": 1000.0, "quantity": 10, "current_price": 1100.0,
            "highest_price": 1100.0, "profit_pct": 10.0,
        })
        self.db.upsert_portfolio({
            "stock_code": "000002", "stock_name": "BBB",
            "avg_price": 10_000.0, "quantity": 10, "current_price": 5_000.0,
            "highest_price": 11_000.0, "profit_pct": -50.0,
        })

        series = self.agent._build_position_contribution()
        self.assertEqual(series["labels"], ["BBB", "AAA"])
        self.assertEqual(series["contributions"][0], -50_000.0)
        self.assertEqual(series["contributions"][1], 1_000.0)

    def test_position_contribution_excludes_sold_only_stocks(self):
        """trade_executions 에만 있고 portfolio 에 없는 매도 완료 종목은 제외"""
        # 매도 완료 종목 (잘못된 BUY=0 / SELL 만 케이스)
        self._save_trade("999999", "OLD_HELD", "SELL", 10_000.0, 100, executed_at="2026-05-10 10:00:00")
        # 현재 보유 종목
        self.db.upsert_portfolio({
            "stock_code": "000001", "stock_name": "CURR",
            "avg_price": 1000.0, "quantity": 10, "current_price": 1100.0,
            "highest_price": 1100.0, "profit_pct": 10.0,
        })

        series = self.agent._build_position_contribution()
        # OLD_HELD 는 차트에 안 나타남 (옥션 1)
        self.assertEqual(series["labels"], ["CURR"])

    def test_position_contribution_includes_pct_relative_to_initial(self):
        """contributions_pct 는 initial_capital 대비 비율 (소수)"""
        # initial=30M, BBB 손실 -50,000원, AAA 이익 +1,000원 (둘 다 보유)
        self.db.upsert_portfolio({
            "stock_code": "000001", "stock_name": "AAA",
            "avg_price": 1000.0, "quantity": 10, "current_price": 1100.0,
            "highest_price": 1100.0, "profit_pct": 10.0,
        })
        self.db.upsert_portfolio({
            "stock_code": "000002", "stock_name": "BBB",
            "avg_price": 10_000.0, "quantity": 10, "current_price": 5_000.0,
            "highest_price": 11_000.0, "profit_pct": -50.0,
        })

        series = self.agent._build_position_contribution()
        self.assertEqual(len(series["contributions_pct"]), 2)
        self.assertAlmostEqual(series["contributions_pct"][0], -50_000.0 / 30_000_000, places=6)
        self.assertAlmostEqual(series["contributions_pct"][1], 1_000.0 / 30_000_000, places=6)


class TestKpiLookup(unittest.TestCase):
    """_build_kpi_lookup — 모든 연/월의 KPI 미리 계산 (드롭다운 필터링용)"""

    def setUp(self):
        self.agent, self.db, self.path = _make_agent()

    def tearDown(self):
        os.unlink(self.path)

    def test_lookup_empty_db(self):
        """빈 DB → years=[], yearly={}, monthly={}"""
        lookup = self.agent._build_kpi_lookup()
        self.assertEqual(lookup["years"], [])
        self.assertEqual(lookup["yearly"], {})
        self.assertEqual(lookup["monthly"], {})

    def test_lookup_single_year_two_months(self):
        """단일 연도 + 2개 월 → years=['2026'], yearly 1건, monthly 2건"""
        _save_daily(self.db, "2026-04-15", 30_000_000, daily_pnl_pct=0.0)
        _save_daily(self.db, "2026-04-30", 30_300_000, daily_pnl_pct=0.01)
        _save_daily(self.db, "2026-05-02", 30_400_000, daily_pnl_pct=0.0033)
        _save_daily(self.db, "2026-05-22", 31_500_000, daily_pnl_pct=0.005)

        lookup = self.agent._build_kpi_lookup()
        self.assertEqual(lookup["years"], ["2026"])
        self.assertIn("2026", lookup["yearly"])
        self.assertEqual(lookup["yearly"]["2026"]["label"], "2026년")
        # 첫 가동 연도 → base = initial 30M
        self.assertAlmostEqual(
            lookup["yearly"]["2026"]["pct"],
            (31_500_000 - 30_000_000) / 30_000_000,
            places=5,
        )
        # 월: 2026-04, 2026-05
        self.assertIn("2026-04", lookup["monthly"])
        self.assertIn("2026-05", lookup["monthly"])
        self.assertEqual(lookup["monthly"]["2026-05"]["label"], "5월")

    def test_lookup_multi_year_sorted_desc(self):
        """다년 운영 → years 내림차순 정렬"""
        _save_daily(self.db, "2025-12-31", 33_000_000, daily_pnl_pct=0.0, total_pnl_pct=0.10)
        _save_daily(self.db, "2026-01-02", 33_300_000, daily_pnl_pct=0.009)
        _save_daily(self.db, "2026-05-22", 34_650_000, daily_pnl_pct=0.0)

        lookup = self.agent._build_kpi_lookup()
        self.assertEqual(lookup["years"], ["2026", "2025"])  # 최신순
        # 2026 의 base = 2025 마지막 종가 33M
        self.assertAlmostEqual(
            lookup["yearly"]["2026"]["pct"],
            (34_650_000 - 33_000_000) / 33_000_000,
            places=5,
        )


class TestDailyAllSeries(unittest.TestCase):
    """_build_daily_all_series — 전체 daily_summary (클라이언트 필터링용)"""

    def setUp(self):
        self.agent, self.db, self.path = _make_agent()

    def tearDown(self):
        os.unlink(self.path)

    def test_daily_all_empty(self):
        series = self.agent._build_daily_all_series()
        self.assertEqual(series["labels"], [])
        self.assertEqual(series["total_asset"], [])

    def test_daily_all_returns_oldest_first(self):
        """전체 daily 가 시간 오름차순으로 정렬되어 반환"""
        _save_daily(self.db, "2026-05-22", 32_000_000, daily_pnl_pct=0.01)
        _save_daily(self.db, "2026-04-15", 30_000_000, daily_pnl_pct=0.0)
        _save_daily(self.db, "2026-05-01", 31_000_000, daily_pnl_pct=0.005)

        series = self.agent._build_daily_all_series()
        self.assertEqual(series["labels"], ["2026-04-15", "2026-05-01", "2026-05-22"])
        self.assertEqual(series["total_asset"][0], 30_000_000)
        self.assertEqual(series["total_asset"][-1], 32_000_000)


class TestGatherDashboardData(unittest.TestCase):
    """통합 — _gather_dashboard_data 가 모든 key 를 반환"""

    def setUp(self):
        self.agent, self.db, self.path = _make_agent()

    def tearDown(self):
        os.unlink(self.path)

    def test_gather_empty_db(self):
        data = self.agent._gather_dashboard_data("2026-05-22")
        for key in ("kpi", "daily", "daily_all", "monthly", "ytd",
                    "position_contribution", "kpi_lookup", "today", "has_enough_data"):
            self.assertIn(key, data)
        self.assertFalse(data["has_enough_data"])

    def test_gather_with_data(self):
        _save_daily(self.db, "2026-05-21", 30_000_000, daily_pnl_pct=0.0, total_pnl_pct=0.0)
        _save_daily(self.db, "2026-05-22", 30_300_000, daily_pnl_pct=0.01, total_pnl_pct=0.01)

        data = self.agent._gather_dashboard_data("2026-05-22")
        self.assertTrue(data["has_enough_data"])
        self.assertEqual(data["today"], "2026-05-22")
        self.assertEqual(data["kpi"]["total_asset"], 30_300_000)
        self.assertEqual(len(data["daily"]["labels"]), 2)


if __name__ == "__main__":
    unittest.main()
