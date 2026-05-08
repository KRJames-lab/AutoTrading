"""agents/executors/event_monitor.py 테스트 - 이벤트 감지 및 매도 트리거"""
import unittest
from unittest.mock import MagicMock, patch
from datetime import datetime

from agents.executors.event_monitor import EventMonitorAgent, MarketEvent


def _make_agent(portfolio=None, kis=None):
    """테스트용 EventMonitorAgent 생성 헬퍼.
    KISApiService는 __init__에서 지역 import로 로드되므로
    services.kis_api 모듈을 패치하거나 _kis 속성을 직접 설정한다.
    """
    mock_claude = MagicMock()
    mock_db = MagicMock()
    mock_db.get_portfolio.return_value = portfolio or []

    with patch("services.kis_api.KISApiService") as MockKIS:
        if kis is not None:
            MockKIS.get_instance.return_value = kis
        else:
            MockKIS.get_instance.side_effect = ValueError("KIS 미설정")
        agent = EventMonitorAgent(mock_claude, mock_db, model="sonnet")

    # _kis를 원하는 값으로 설정 (패치 블록 종료 후에도 안전)
    agent._kis = kis
    return agent


class TestEventMonitorScanMarketClosed(unittest.TestCase):
    """장 시간 외 스캔 테스트"""

    def test_scan_returns_market_closed_outside_trading_hours(self):
        """장 시간이 아닐 때 MARKET_CLOSED 상태를 반환해야 함"""
        agent = _make_agent()

        fake_time = datetime.now().replace(hour=2, minute=0, second=0)
        with patch("agents.executors.event_monitor.datetime") as mock_dt:
            mock_dt.now.return_value = fake_time
            mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
            result = agent.scan()

        self.assertTrue(result.success, "스캔은 성공이어야 함")
        self.assertEqual(result.data.get("status"), "MARKET_CLOSED",
                         "장 시간 외에는 MARKET_CLOSED 반환해야 함")

    def test_scan_returns_market_closed_after_close(self):
        """장 마감 후(15:30 이후) MARKET_CLOSED를 반환해야 함"""
        agent = _make_agent()

        fake_time = datetime.now().replace(hour=16, minute=0, second=0)
        with patch("agents.executors.event_monitor.datetime") as mock_dt:
            mock_dt.now.return_value = fake_time
            mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
            result = agent.scan()

        self.assertEqual(result.data.get("status"), "MARKET_CLOSED")


class TestEventMonitorCheckVI(unittest.TestCase):
    """VI 발동 감지 테스트"""

    def _make_agent(self, portfolio, ki_vis):
        """VI 테스트용 에이전트 생성"""
        kis = MagicMock()
        kis.get_vi_status.return_value = ki_vis
        return _make_agent(portfolio=portfolio, kis=kis)

    def test_vi_event_detected_for_portfolio_stock(self):
        """보유 종목에 VI가 발동되면 HIGH 심각도 이벤트가 생성되어야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        vi_list = [{"stock_code": "005930", "vi_price": 72000, "vi_time": "10:30:00", "vi_cancel_time": ""}]
        agent = self._make_agent(portfolio, vi_list)
        events = agent._check_vi()
        self.assertEqual(len(events), 1, "VI 이벤트가 1개 감지되어야 함")
        self.assertEqual(events[0].severity, "HIGH", "VI 이벤트는 HIGH 심각도이어야 함")
        self.assertEqual(events[0].event_type, "VI")

    def test_vi_cancelled_is_ignored(self):
        """이미 해제된 VI는 이벤트로 처리되지 않아야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        vi_list = [{"stock_code": "005930", "vi_price": 72000, "vi_time": "10:30:00",
                    "vi_cancel_time": "10:32:00"}]  # 해제됨
        agent = self._make_agent(portfolio, vi_list)
        events = agent._check_vi()
        self.assertEqual(len(events), 0, "해제된 VI는 이벤트로 처리되지 않아야 함")

    def test_vi_for_non_portfolio_stock_ignored(self):
        """비보유 종목의 VI는 무시되어야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        vi_list = [{"stock_code": "000660", "vi_price": 150000, "vi_time": "10:00:00", "vi_cancel_time": ""}]
        agent = self._make_agent(portfolio, vi_list)
        events = agent._check_vi()
        self.assertEqual(len(events), 0, "비보유 종목 VI는 무시되어야 함")

    def test_vi_duplicate_alert_prevention(self):
        """같은 VI는 중복 알림이 발생하지 않아야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        vi_list = [{"stock_code": "005930", "vi_price": 72000, "vi_time": "10:30:00", "vi_cancel_time": ""}]
        agent = self._make_agent(portfolio, vi_list)

        events_first = agent._check_vi()
        events_second = agent._check_vi()  # 동일 VI 재조회

        self.assertEqual(len(events_first), 1, "첫 번째 조회에서 이벤트가 감지되어야 함")
        self.assertEqual(len(events_second), 0, "중복 VI 알림은 발생하지 않아야 함")

    def test_vi_empty_portfolio_returns_no_events(self):
        """보유 종목 없으면 VI 이벤트가 없어야 함"""
        agent = _make_agent(portfolio=[], kis=MagicMock())
        agent._kis.get_vi_status.return_value = []
        events = agent._check_vi()
        self.assertEqual(len(events), 0, "빈 포트폴리오에서 VI 이벤트 없어야 함")

    def test_vi_api_exception_returns_empty_list(self):
        """VI API 실패 시 빈 리스트를 반환해야 함 (예외 전파 없음)"""
        kis = MagicMock()
        kis.get_vi_status.side_effect = Exception("API 오류")
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        agent = _make_agent(portfolio=portfolio, kis=kis)
        events = agent._check_vi()
        self.assertEqual(events, [], "API 오류 시 빈 리스트를 반환해야 함")

    def test_vi_no_kis_returns_empty_list(self):
        """KIS 인스턴스 없으면 VI 이벤트가 없어야 함"""
        agent = _make_agent(
            portfolio=[{"stock_code": "005930", "stock_name": "삼성전자"}],
            kis=None
        )
        events = agent._check_vi()
        self.assertEqual(events, [], "KIS 없으면 빈 리스트이어야 함")


class TestEventMonitorCheckGapRisk(unittest.TestCase):
    """갭 리스크 감지 테스트"""

    def _make_gap_agent(self, portfolio):
        mock_claude = MagicMock()
        mock_db = MagicMock()
        mock_db.get_portfolio.return_value = portfolio

        with patch("services.kis_api.KISApiService") as MockKIS:
            MockKIS.get_instance.side_effect = ValueError("미설정")
            agent = EventMonitorAgent(mock_claude, mock_db)

        agent._kis = None
        return agent

    def test_gap_down_3pct_triggers_event(self):
        """3% 이상 갭다운 시 GAP_DOWN HIGH 이벤트가 생성되어야 함"""
        portfolio = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "current_price": 67900,   # 70000 * (1 - 0.03) ≈ 67900
            "prev_close": 70000,
            "avg_price": 70000,
        }]
        agent = self._make_gap_agent(portfolio)
        events = agent._check_gap_risk()
        gap_down_events = [e for e in events if e.event_type == "GAP_DOWN"]
        self.assertEqual(len(gap_down_events), 1, "3% 갭다운 이벤트가 생성되어야 함")
        self.assertEqual(gap_down_events[0].severity, "HIGH")
        self.assertEqual(gap_down_events[0].recommended_action, "REDUCE")

    def test_gap_up_5pct_triggers_event(self):
        """5% 이상 갭업 시 GAP_UP MEDIUM 이벤트가 생성되어야 함"""
        portfolio = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "current_price": 73500,   # 70000 * 1.05 = 73500
            "prev_close": 70000,
            "avg_price": 70000,
        }]
        agent = self._make_gap_agent(portfolio)
        events = agent._check_gap_risk()
        gap_up_events = [e for e in events if e.event_type == "GAP_UP"]
        self.assertEqual(len(gap_up_events), 1, "5% 갭업 이벤트가 생성되어야 함")
        self.assertEqual(gap_up_events[0].severity, "MEDIUM")

    def test_small_gap_no_event(self):
        """2% 갭다운은 이벤트가 생성되지 않아야 함"""
        portfolio = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "current_price": 68600,   # 70000 * 0.98 = 68600 (-2%)
            "prev_close": 70000,
            "avg_price": 70000,
        }]
        agent = self._make_gap_agent(portfolio)
        events = agent._check_gap_risk()
        self.assertEqual(len(events), 0, "2% 갭다운은 이벤트가 없어야 함")

    def test_zero_prices_skipped(self):
        """current_price 또는 prev_close가 0이면 건너뛰어야 함"""
        portfolio = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "current_price": 0,
            "prev_close": 70000,
            "avg_price": 70000,
        }]
        agent = self._make_gap_agent(portfolio)
        events = agent._check_gap_risk()
        self.assertEqual(len(events), 0, "current_price=0은 건너뛰어야 함")

    def test_uses_avg_price_as_fallback_for_prev_close(self):
        """prev_close 없으면 avg_price를 폴백으로 사용해야 함"""
        portfolio = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "current_price": 63000,   # avg_price 대비 -10%
            "avg_price": 70000,
            # prev_close 없음
        }]
        agent = self._make_gap_agent(portfolio)
        events = agent._check_gap_risk()
        # avg_price 폴백 사용: 63000/70000 - 1 = -10% → GAP_DOWN
        gap_down_events = [e for e in events if e.event_type == "GAP_DOWN"]
        self.assertEqual(len(gap_down_events), 1, "avg_price 폴백으로 갭다운 감지해야 함")


class TestEventMonitorCheckSurge(unittest.TestCase):
    """급등락 감지 테스트"""

    def _make_surge_agent(self, portfolio, candles_by_code):
        kis = MagicMock()

        def get_minute_chart(code, count=20):
            return candles_by_code.get(code, [])

        kis.get_minute_chart.side_effect = get_minute_chart
        agent = _make_agent(portfolio=portfolio, kis=kis)
        return agent

    def _make_candles_desc(self, start_close, end_close, count=20):
        """최신순(index 0 = 최신) 분봉 데이터 생성.

        candles[0] = 최신 (end_close), candles[count-1] = 오래된 (start_close)
        candles[14] = 15분 전 비교 기준
        """
        candles = []
        for i in range(count):
            # i=0이 최신, i=count-1이 가장 오래됨
            ratio = i / (count - 1) if count > 1 else 0
            price = end_close + (start_close - end_close) * ratio
            # 시간을 최신순으로: index 0 → "10:19:00", index 19 → "10:00:00"
            candles.append({"time": f"10:{19-i:02d}:00", "close": price})
        return candles

    def test_surge_up_3pct_in_15min_triggers_event(self):
        """15분간 3% 이상 급등 시 SURGE_UP MEDIUM 이벤트가 생성되어야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        # candles[0] = 최신 74180, candles[14] = 15분 전 71000
        # change = (74180 - 71000) / 71000 ≈ 4.5% > 3%
        candles = self._make_candles_desc(start_close=70000, end_close=74180, count=20)
        agent = self._make_surge_agent(portfolio, {"005930": candles})
        events = agent._check_surge()
        surge_up_events = [e for e in events if e.event_type == "SURGE_UP"]
        self.assertEqual(len(surge_up_events), 1, "3%+ 15분 급등 이벤트가 생성되어야 함")
        self.assertEqual(surge_up_events[0].severity, "MEDIUM")

    def test_surge_down_3pct_in_15min_triggers_event(self):
        """15분간 3% 이상 급락 시 SURGE_DOWN HIGH 이벤트가 생성되어야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        # candles[0] = 최신 65000, candles[14] = 15분 전 71000
        # change = (65000 - 71000) / 71000 ≈ -8.5% < -3%
        candles = self._make_candles_desc(start_close=71000, end_close=65000, count=20)
        agent = self._make_surge_agent(portfolio, {"005930": candles})
        events = agent._check_surge()
        surge_down_events = [e for e in events if e.event_type == "SURGE_DOWN"]
        self.assertEqual(len(surge_down_events), 1, "3%+ 15분 급락 이벤트가 생성되어야 함")
        self.assertEqual(surge_down_events[0].severity, "HIGH")
        self.assertEqual(surge_down_events[0].recommended_action, "REDUCE")

    def test_insufficient_candles_skipped(self):
        """분봉 데이터가 15개 미만이면 감지 생략해야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        candles = [{"time": f"10:{i:02d}:00", "close": 70000 + i * 500} for i in range(10)]
        agent = self._make_surge_agent(portfolio, {"005930": candles})
        events = agent._check_surge()
        self.assertEqual(len(events), 0, "분봉 15개 미만이면 이벤트 없어야 함")

    def test_api_exception_skips_stock(self):
        """분봉 조회 API 예외 시 해당 종목을 건너뛰어야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        kis = MagicMock()
        kis.get_minute_chart.side_effect = Exception("API 오류")
        agent = _make_agent(portfolio=portfolio, kis=kis)
        events = agent._check_surge()
        self.assertEqual(len(events), 0, "API 오류 시 이벤트 없어야 함 (예외 전파 없음)")

    def test_no_kis_returns_empty(self):
        """KIS 없으면 급등락 이벤트가 없어야 함"""
        agent = _make_agent(
            portfolio=[{"stock_code": "005930", "stock_name": "삼성전자"}],
            kis=None
        )
        events = agent._check_surge()
        self.assertEqual(events, [], "KIS 없으면 빈 리스트이어야 함")


class TestEventMonitorCheckLargeTrade(unittest.TestCase):
    """대량 체결 감지 테스트"""

    def _make_large_trade_agent(self, portfolio, ccnl_by_code):
        kis = MagicMock()

        def get_ccnl(code):
            return ccnl_by_code.get(code, [])

        kis.get_ccnl.side_effect = get_ccnl
        return _make_agent(portfolio=portfolio, kis=kis)

    def test_large_trade_5x_average_triggers_event(self):
        """최대 체결량이 평균의 5배 이상이면 LARGE_TRADE 이벤트가 생성되어야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        # [100]*9+[1000]: avg=190, max=1000, 1000 >= 190*5=950 (5.26배) → 조건 충족
        volumes = [100] * 9 + [1000]
        ccnl = [{"volume": v} for v in volumes]
        agent = self._make_large_trade_agent(portfolio, {"005930": ccnl})
        events = agent._check_large_trade()
        large_trade_events = [e for e in events if e.event_type == "LARGE_TRADE"]
        self.assertEqual(len(large_trade_events), 1, "5x 대량 체결 이벤트가 생성되어야 함")
        self.assertEqual(large_trade_events[0].severity, "MEDIUM")

    def test_normal_trade_no_event(self):
        """평균의 4배 체결량은 이벤트가 생성되지 않아야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        volumes = [1000] * 9 + [4000]  # 4배
        ccnl = [{"volume": v} for v in volumes]
        agent = self._make_large_trade_agent(portfolio, {"005930": ccnl})
        events = agent._check_large_trade()
        self.assertEqual(len(events), 0, "4배 이하 체결량은 이벤트 없어야 함")

    def test_empty_ccnl_returns_no_event(self):
        """체결 데이터 없으면 이벤트가 없어야 함"""
        portfolio = [{"stock_code": "005930", "stock_name": "삼성전자"}]
        agent = self._make_large_trade_agent(portfolio, {"005930": []})
        events = agent._check_large_trade()
        self.assertEqual(len(events), 0, "빈 체결 데이터는 이벤트 없어야 함")


class TestMarketEventDataclass(unittest.TestCase):
    """MarketEvent 데이터클래스 테스트"""

    def test_market_event_creation(self):
        """MarketEvent 객체가 올바르게 생성되어야 함"""
        event = MarketEvent(
            event_type="VI",
            severity="HIGH",
            description="삼성전자 VI 발동",
            affected_stocks=["005930"],
            recommended_action="REDUCE",
            timestamp="10:30:00",
        )
        self.assertEqual(event.event_type, "VI")
        self.assertEqual(event.severity, "HIGH")
        self.assertEqual(event.affected_stocks, ["005930"])

    def test_market_event_is_frozen(self):
        """MarketEvent는 불변(frozen) 데이터클래스이어야 함"""
        event = MarketEvent(
            event_type="VI",
            severity="HIGH",
            description="테스트",
            affected_stocks=[],
            recommended_action="HOLD",
        )
        with self.assertRaises((AttributeError, TypeError), msg="frozen dataclass는 수정 불가이어야 함"):
            event.severity = "LOW"  # type: ignore


if __name__ == "__main__":
    unittest.main()
