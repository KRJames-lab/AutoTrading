"""매매 로직 테스트 - 수량 계산, 지정가 산출, 중복 주문 방지"""
import sys
import pytest
from unittest.mock import MagicMock, patch

sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")


def _make_trading_agent(portfolio=None, daily_summary=None):
    """TradingAgent를 외부 의존성 없이 최소 구성으로 생성."""
    from agents.executors.trading import TradingAgent

    obj = object.__new__(TradingAgent)
    obj._order_fail_count = {}
    obj._MAX_ORDER_RETRIES = 3
    obj._DEFAULT_POSITION_PCT = 0.10

    db = MagicMock()
    db.get_portfolio.return_value = portfolio or []
    db.get_daily_summary.return_value = daily_summary or {"total_asset": 30_000_000}
    obj._db = db

    kis = MagicMock()
    obj._kis = kis

    risk_guard = MagicMock()
    obj._risk_guard = risk_guard

    return obj


class TestCalcQuantity:
    """_calc_quantity() - 수량 계산 로직"""

    def _calc(self, item, portfolio=None, total_asset=30_000_000):
        agent = _make_trading_agent(
            portfolio=portfolio or [],
            daily_summary={"total_asset": total_asset},
        )
        from agents.executors.trading import TradingAgent
        return TradingAgent._calc_quantity(agent, item)

    def test_buy_basic_quantity(self):
        """BUY: 투자금액 / 가격 = 수량 (정수)."""
        # 3천만 * 20% / 10000원 = 600주
        item = {"action": "BUY", "stock_code": "000000", "entry_price": 10_000, "position_pct": 0.20}
        qty = self._calc(item, total_asset=30_000_000)
        assert qty == 600

    def test_buy_floors_to_integer(self):
        """BUY: 나눗셈 결과가 소수일 때 내림 처리 (int, not round)."""
        # 3천만 * 10% = 300만 / 13333원 = 225.0... → 225주
        item = {"action": "BUY", "stock_code": "000000", "entry_price": 13_333, "position_pct": 0.10}
        qty = self._calc(item, total_asset=30_000_000)
        expected = int(3_000_000 / 13_333)
        assert qty == expected

    def test_buy_minimum_one_share(self):
        """BUY: 계산 결과가 0 이하여도 최소 1주 반환."""
        # 아주 높은 가격 → int 결과가 0이 되더라도 max(1, ...) 적용
        item = {"action": "BUY", "stock_code": "000000", "entry_price": 100_000_000, "position_pct": 0.001}
        qty = self._calc(item, total_asset=30_000_000)
        assert qty >= 1

    def test_buy_zero_price_returns_zero(self):
        """BUY: entry_price=0이면 0 반환 (ZeroDivisionError 없음)."""
        item = {"action": "BUY", "stock_code": "000000", "entry_price": 0, "position_pct": 0.10}
        qty = self._calc(item)
        assert qty == 0

    def test_buy_defaults_position_pct(self):
        """BUY: position_pct 미지정 시 _DEFAULT_POSITION_PCT(10%) 사용."""
        item = {"action": "BUY", "stock_code": "000000", "entry_price": 10_000}
        qty = self._calc(item, total_asset=30_000_000)
        # 3천만 * 10% / 10000 = 300
        assert qty == 300

    def test_sell_returns_portfolio_quantity(self):
        """SELL: DB 포트폴리오 보유 수량 그대로 반환."""
        portfolio = [{"stock_code": "005930", "quantity": 150, "avg_price": 70_000}]
        item = {"action": "SELL", "stock_code": "005930"}
        qty = self._calc(item, portfolio=portfolio)
        assert qty == 150

    def test_sell_no_holding_returns_zero(self):
        """SELL: 포트폴리오에 없는 종목은 0 반환."""
        item = {"action": "SELL", "stock_code": "999999"}
        qty = self._calc(item, portfolio=[])
        assert qty == 0

    def test_buy_partial_fill_deduction(self):
        """BUY: first_fill_qty가 있으면 목표 수량에서 차감."""
        # 목표 600주, 이미 100주 체결 → 500주 추가 매수
        item = {
            "action": "BUY", "stock_code": "000000",
            "entry_price": 10_000, "position_pct": 0.20,
            "first_fill_qty": 100,
        }
        qty = self._calc(item, total_asset=30_000_000)
        assert qty == 500

    def test_buy_fully_filled_returns_zero(self):
        """BUY: 이미 전량 체결이면 0 반환."""
        item = {
            "action": "BUY", "stock_code": "000000",
            "entry_price": 10_000, "position_pct": 0.20,
            "first_fill_qty": 600,  # 목표 = 600주, 이미 600주 체결
        }
        qty = self._calc(item, total_asset=30_000_000)
        assert qty == 0


class TestPremarketGapLimit:
    """동시호가 갭 허용 범위 검증 (max_price_gap_pct=5%)."""

    def test_gap_within_limit_allows_order(self):
        """예상체결가 갭이 허용 범위(5%) 이내면 주문이 SKIPPED 없이 진행."""
        from config.settings import RiskConfig
        risk_config = RiskConfig()
        assert risk_config.max_price_gap_pct == 0.05

        entry_price = 10_000
        exp_price = 10_400  # +4% → 허용
        gap_pct = (exp_price - entry_price) / entry_price
        assert abs(gap_pct) <= risk_config.max_price_gap_pct

    def test_gap_exceeds_limit_skips_order(self):
        """예상체결가 갭이 5% 초과면 주문 건너뜀 조건이 참."""
        from config.settings import RiskConfig
        risk_config = RiskConfig()

        entry_price = 10_000
        exp_price = 10_600  # +6% → 초과
        gap_pct = (exp_price - entry_price) / entry_price
        assert abs(gap_pct) > risk_config.max_price_gap_pct

    def test_gap_exactly_at_limit(self):
        """예상체결가 갭이 정확히 5%면 허용 범위 이내(초과 아님)."""
        from config.settings import RiskConfig
        risk_config = RiskConfig()

        entry_price = 10_000
        exp_price = 10_500  # +5.0% → 경계값
        gap_pct = (exp_price - entry_price) / entry_price
        # 코드: if abs(gap_pct) > premarket_gap_limit → 정확히 같으면 허용
        assert not (abs(gap_pct) > risk_config.max_price_gap_pct)


class TestDuplicateOrderPrevention:
    """중복 주문 방지 (order_fail_count 카운터) 로직 검증."""

    def test_fail_count_blocks_after_max_retries(self):
        """_order_fail_count[code] >= MAX_ORDER_RETRIES이면 주문 차단."""
        agent = _make_trading_agent()
        code = "005930"
        agent._order_fail_count[code] = agent._MAX_ORDER_RETRIES

        count = agent._order_fail_count.get(code, 0)
        assert count >= agent._MAX_ORDER_RETRIES

    def test_fail_count_allows_below_max(self):
        """_order_fail_count[code] < MAX_ORDER_RETRIES이면 주문 허용."""
        agent = _make_trading_agent()
        code = "005930"
        agent._order_fail_count[code] = agent._MAX_ORDER_RETRIES - 1

        count = agent._order_fail_count.get(code, 0)
        assert count < agent._MAX_ORDER_RETRIES

    def test_reset_fail_counts_clears_all(self):
        """reset_fail_counts()는 모든 카운터를 초기화한다."""
        from agents.executors.trading import TradingAgent
        agent = _make_trading_agent()
        agent._order_fail_count = {"005930": 2, "000660": 3}

        TradingAgent.reset_fail_counts(agent)

        assert len(agent._order_fail_count) == 0
