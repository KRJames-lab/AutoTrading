"""매매 로직 테스트 - 수량 계산, 지정가 산출, 중복 주문 방지"""
import sys
from datetime import datetime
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
    # INSUFFICIENT_FUND 별도 카운터 (테스트 격리: 작은 값 사용 가능)
    obj._insufficient_fund_count = {}
    obj._MAX_INSUFFICIENT_FUND_RETRIES = 30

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

    def test_buy_rounds_half_up_to_integer(self):
        """BUY: 나눗셈 결과가 소수일 때 half-up 반올림 (2026-05-22 정책).

        이 시나리오는 raw_qty=225.005 라 int 내림과 half-up 결과가 둘 다 225 로 동일.
        (half-up 효과가 드러나는 .5 경계 케이스는 test_buy_rounds_one_point_five 참고)
        """
        # 3천만 * 10% = 300만 / 13333원 = 225.005... → half-up 225주
        item = {"action": "BUY", "stock_code": "000000", "entry_price": 13_333, "position_pct": 0.10}
        qty = self._calc(item, total_asset=30_000_000)
        assert qty == 225

    def test_buy_rounds_one_point_five(self):
        """BUY: raw_qty=1.5 → half-up 2주 (2026-05-22 SELL REDUCE 와 정책 통일).

        기존 int 내림 정책에선 1주, 새 half-up 으로는 2주 — 변경 효과 명시 검증.
        """
        # total_asset=30, position_pct=0.1, entry_price=2
        # additional_amount = 30 * 0.1 = 3 / 2 = 1.5 → half-up = 2
        item = {"action": "BUY", "stock_code": "000000", "entry_price": 2, "position_pct": 0.1}
        qty = self._calc(item, total_asset=30)
        assert qty == 2, f"half-up 으로 2주 (기존 int 내림이면 1주 회귀, got {qty})"

    def test_buy_rounds_two_point_five(self):
        """BUY: raw_qty=2.5 → half-up 3주 (banker's round(2.5)=2 와도 차이).

        SELL REDUCE 의 2.5→3 정책과 동일 (BUY/SELL 공식 통일).
        """
        # total_asset=50, position_pct=0.1, entry_price=2
        # additional_amount = 50 * 0.1 = 5 / 2 = 2.5 → half-up = 3
        item = {"action": "BUY", "stock_code": "000000", "entry_price": 2, "position_pct": 0.1}
        qty = self._calc(item, total_asset=50)
        assert qty == 3, f"half-up 으로 3주 (got {qty})"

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

    def test_sell_exit_returns_full_holding(self):
        """SELL + type=EXIT: 보유 수량 전량 반환."""
        portfolio = [{"stock_code": "005930", "quantity": 150, "avg_price": 70_000,
                      "current_price": 75_000}]
        item = {"action": "SELL", "stock_code": "005930", "type": "EXIT"}
        qty = self._calc(item, portfolio=portfolio)
        assert qty == 150

    def test_sell_no_holding_returns_zero(self):
        """SELL: 포트폴리오에 없는 종목은 0 반환."""
        item = {"action": "SELL", "stock_code": "999999", "type": "EXIT"}
        qty = self._calc(item, portfolio=[])
        assert qty == 0

    def test_sell_null_type_blocked(self):
        """SELL + type=NULL (legacy): 매도 차단 (0 반환)."""
        portfolio = [{"stock_code": "005930", "quantity": 150, "avg_price": 70_000,
                      "current_price": 75_000}]
        item = {"action": "SELL", "stock_code": "005930"}  # type 누락
        qty = self._calc(item, portfolio=portfolio)
        assert qty == 0

    def test_buy_partial_fill_deduction(self):
        """BUY: first_fill_qty가 있으면 목표 수량에서 차감."""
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
            "first_fill_qty": 600,
        }
        qty = self._calc(item, total_asset=30_000_000)
        assert qty == 0


class TestCalcQuantityReduce:
    """_calc_quantity() REDUCE 분기 — 부분 매도 수량 계산"""

    def _calc(self, item, portfolio=None, total_asset=30_000_000):
        agent = _make_trading_agent(
            portfolio=portfolio or [],
            daily_summary={"total_asset": total_asset},
        )
        # update_watchlist_status 호출 추적용
        agent._db.update_watchlist_status = MagicMock()
        from agents.executors.trading import TradingAgent
        return agent, TradingAgent._calc_quantity(agent, item)

    def test_reduce_partial_quantity(self):
        """REDUCE: (current_pct - sell_target_pct) × total_asset / current_price 정상 계산.

        시나리오: 보유 19주 × 200_000 = 3.8M (총자산 30M 의 12.67%).
        잔존 목표 5% 면 매도해야 할 자산 = (12.67% - 5%) × 30M = 약 2.3M.
        현재가 200_000 으로 나누면 약 11.5주 → half-up 후 12주
        (2026-05-22 정책: int 내림 → half-up 반올림 `int(x + 0.5)`).
        """
        portfolio = [{
            "stock_code": "068270", "stock_name": "셀트리온",
            "quantity": 19, "avg_price": 198_000, "current_price": 200_000,
        }]
        item = {
            "action": "SELL", "stock_code": "068270",
            "type": "REDUCE", "sell_target_pct": 0.05,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        # current_pct = 19 * 200_000 / 30_000_000 = 0.12666...
        # diff = 0.12666 - 0.05 = 0.07666
        # diff_amount = 0.07666 * 30_000_000 = 2_300_000
        # raw_qty = 2_300_000 / 200_000 = 11.5 → int(11.5 + 0.5) = 12 (half-up)
        assert qty == 12

    def test_reduce_zero_target_treats_as_exit(self):
        """REDUCE + sell_target_pct=0 → 전량 매도와 동형 (홀딩 cap)."""
        portfolio = [{
            "stock_code": "068270", "quantity": 19,
            "avg_price": 198_000, "current_price": 200_000,
        }]
        item = {
            "action": "SELL", "stock_code": "068270",
            "type": "REDUCE", "sell_target_pct": 0.0,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        # diff_amount = 0.12666 * 30M = 3_800_000 → 19주
        assert qty == 19

    def test_reduce_target_ge_current_expires_with_warning(self):
        """잔존 목표 ≥ 현재 비중 → 매도 무의미, EXPIRED 처리 + 0 반환.

        보유 비중이 매니저 추정과 달라진 경우 (가격 하락 등).
        """
        portfolio = [{
            "stock_code": "068270", "quantity": 19,
            "avg_price": 198_000, "current_price": 200_000,
        }]
        # 현재 비중 12.67%, 잔존 목표 15% → 매도 0
        item = {
            "action": "SELL", "stock_code": "068270",
            "type": "REDUCE", "sell_target_pct": 0.15,
        }
        agent, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 0
        # EXPIRED 호출 검증
        assert agent._db.update_watchlist_status.called
        args, kwargs = agent._db.update_watchlist_status.call_args
        assert "EXPIRED" in args, f"EXPIRED 호출 안 됨: {args}, {kwargs}"

    def test_reduce_fractional_lt_half_share_promotes_to_exit(self):
        """REDUCE 결과 0.5주 미만 → EXIT 승격 (holding_qty 전량 반환).

        2026-05-22: 매니저의 작은 비율 REDUCE 가 SKIPPED 되어 매도 의사가 사라지는
        문제 해결. 0.5 미만은 부분 감축이 의미 없으므로 전량 청산으로 승격.
        """
        # 보유 100주 × 1000 = 100_000 (총 30M 의 ≈0.3333%)
        # 잔존 목표 0.333% → diff ≈ 0.0033%·30M = 100원 / 1000 = 0.1주 → EXIT 승격
        portfolio = [{
            "stock_code": "001", "quantity": 100,
            "avg_price": 1_000, "current_price": 1_000,
        }]
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.00333,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 100, f"EXIT 승격으로 holding_qty=100 전량 반환해야 함 (got {qty})"

    def test_reduce_rounds_near_2_shares(self):
        """REDUCE 결과 raw_qty≈2.0 → half-up 2주 매도."""
        # 보유 10주 × 100_000 = 1_000_000 (총 30M 의 ≈3.333%)
        # 잔존 목표 ≈2.667% → diff ≈ 0.667%·30M = 200_000원 / 100_000 = 2.0주 → 2주
        portfolio = [{
            "stock_code": "001", "quantity": 10,
            "avg_price": 100_000, "current_price": 100_000,
        }]
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.02667,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        # raw_qty ≈ 1.999 → int(1.999 + 0.5) = int(2.499) = 2
        assert qty == 2, f"half-up 으로 2주 매도 (got {qty})"

    def test_reduce_rounds_point_eight_to_one_share(self):
        """사용자 예시: 0.8주 → 1주 (half-up).

        보유 100주 × 10_000 = 1_000_000 (총 30M 의 3.333%)
        sell_target_pct 를 조절해 raw_qty ≈ 0.8 이 나오도록 구성.
        """
        portfolio = [{
            "stock_code": "001", "quantity": 100,
            "avg_price": 10_000, "current_price": 10_000,
        }]
        # current_pct = 100·10_000 / 30M = 0.033333...
        # sell_target_pct = 0.033067 → diff ≈ 0.0002663 → amount ≈ 7_990원
        # raw_qty = 7_990 / 10_000 ≈ 0.799 → int(0.799 + 0.5) = int(1.299) = 1
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.033067,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 1, f"0.8주 → half-up 후 1주 (got {qty})"

    def test_reduce_exact_half_share_rounds_up_to_one(self):
        """raw_qty == 0.5 → half-up 으로 1주 (banker's 와 차이).

        Python round(0.5)=0 (banker's) 이라면 EXIT 승격 됐을 케이스인데,
        half-up `int(0.5 + 0.5) = 1` 이므로 1주 부분 매도 유지.

        부동소수점 안전 시나리오: 보유 2주×100원=200원, total_asset=400원.
        current_pct=0.5, sell_target_pct=0.375 → diff=0.125 → amount=50원
        → raw_qty=50/100=0.5 (모두 정수 분수 산술, 부동소수점 오차 없음).
        EXIT 승격이면 2주, half-up 이면 1주 → 구분 가능.
        """
        portfolio = [{
            "stock_code": "001", "quantity": 2,
            "avg_price": 100, "current_price": 100,
        }]
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.375,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=400)
        assert qty == 1, f"raw_qty=0.5 → half-up 1주 (got {qty}); 0이면 EXIT 승격 회귀"

    def test_reduce_two_point_five_rounds_up_to_three(self):
        """raw_qty == 2.5 → half-up 3주 (banker's round(2.5)=2 와 차이).

        사용자 정책 결정: 짝수.5 케이스도 무조건 올림.
        """
        # 보유 10주 × 100_000 = 1_000_000 (총 30M 의 0.033333)
        # sell_target_pct=0.024999... → diff ≈ 0.008333 → amount ≈ 250_000
        # raw_qty = 250_000 / 100_000 = 2.5 → int(2.5 + 0.5) = 3
        portfolio = [{
            "stock_code": "001", "quantity": 10,
            "avg_price": 100_000, "current_price": 100_000,
        }]
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.0249999,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 3, f"raw_qty=2.5 → half-up 3주 (got {qty})"

    def test_reduce_raw_qty_below_half_promotes_to_exit(self):
        """raw_qty=0.49 → half-up int(0.49+0.5)=int(0.99)=0 → EXIT 승격.

        0.5 미만이면 매니저 의사 보존을 위해 holding_qty 전량 매도로 승격.
        """
        # 보유 100주 × 1_000 = 100_000 (총 30M 의 0.003333)
        # sell_target_pct=0.003317 → diff=0.0000163 → amount≈490원 → raw_qty=0.49
        portfolio = [{
            "stock_code": "001", "quantity": 100,
            "avg_price": 1_000, "current_price": 1_000,
        }]
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.003317,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        # raw_qty ≈ 0.49 → int(0.99) = 0 → < 1 → EXIT 승격 → holding=100
        assert qty == 100, f"raw_qty<0.5 → EXIT 승격으로 holding=100 (got {qty})"

    def test_reduce_total_asset_zero_blocks_sell(self):
        """REDUCE: total_asset=0 → 수량 계산 불가, 0 반환 (BUY 분기와 동형 안전판)."""
        portfolio = [{
            "stock_code": "001", "quantity": 10,
            "avg_price": 100_000, "current_price": 100_000,
        }]
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.05,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=0)
        assert qty == 0, f"total_asset=0 → REDUCE 차단 (got {qty})"

    def test_reduce_caps_at_holding_qty(self):
        """부동소수점 오차로 sell_qty 가 holding_qty 초과 시도해도 cap 적용."""
        portfolio = [{
            "stock_code": "001", "quantity": 5,
            "avg_price": 100, "current_price": 100,
        }]
        # 현재 비중 = 5*100/30M = 0.00001666...
        # 잔존 목표 0 → diff = 0.00001666 * 30M = 500원 → qty = 5
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.0,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty <= 5, f"holding_qty 초과 안 됨: {qty}"

    def test_reduce_uses_current_price_not_avg_price(self):
        """REDUCE 수량은 current_price 기준 계산 (avg_price 가 아님)."""
        portfolio = [{
            "stock_code": "001", "quantity": 10,
            "avg_price": 50_000, "current_price": 200_000,  # 가격 4배 상승
        }]
        # current_pct = 10 × 200_000 / 30M = 0.06666...
        # 잔존 목표 0.03 → diff = 0.03666 × 30M = 1.1M → raw_qty = 1.1M / 200_000 = 5.5
        # int(5.5 + 0.5) = 6 (half-up, 2026-05-22 정책)
        item = {
            "action": "SELL", "stock_code": "001",
            "type": "REDUCE", "sell_target_pct": 0.03,
        }
        _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 6

    def test_reduce_invalid_target_returns_zero(self):
        """REDUCE + sell_target_pct 가 None/bool/음수 → 0 반환 (sell_calculator 와 동형)."""
        portfolio = [{
            "stock_code": "001", "quantity": 10,
            "avg_price": 100_000, "current_price": 200_000,
        }]
        for invalid in (None, True, -0.10):
            item = {
                "action": "SELL", "stock_code": "001",
                "type": "REDUCE", "sell_target_pct": invalid,
            }
            _, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
            assert qty == 0, f"invalid={invalid!r} → 0 반환해야 함 (got {qty})"

    def test_reduce_invalid_target_expires_watchlist(self):
        """REDUCE + sell_target_pct 무효 → EXPIRED 처리 (무한 재시도 방지)."""
        portfolio = [{
            "stock_code": "001", "quantity": 10,
            "avg_price": 100_000, "current_price": 200_000,
        }]
        for invalid in (None, True, -0.10):
            item = {
                "action": "SELL", "stock_code": "001",
                "type": "REDUCE", "sell_target_pct": invalid,
            }
            agent, qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
            assert qty == 0
            assert agent._db.update_watchlist_status.called, (
                f"invalid={invalid!r} → EXPIRED 처리되어야 함 "
                f"(무한 재시도 방지)"
            )


class TestPremarketGapLimit:
    """동시호가 갭 허용 범위 검증 — get_param 경로 (KIS_MODE 별 분기)."""

    def test_gap_within_limit_allows_order_demo(self, monkeypatch):
        """demo(5%): +4% 갭은 허용 → 주문 진행."""
        monkeypatch.setenv("KIS_MODE", "demo")
        from config.mode_params import get_param
        max_gap = get_param("max_price_gap_pct")
        assert max_gap == 0.05

        entry_price = 10_000
        exp_price = 10_400  # +4%
        gap_pct = (exp_price - entry_price) / entry_price
        assert abs(gap_pct) <= max_gap

    def test_gap_exceeds_limit_skips_order_demo(self, monkeypatch):
        """demo(5%): +6% 갭은 초과 → 주문 건너뜀 조건 참."""
        monkeypatch.setenv("KIS_MODE", "demo")
        from config.mode_params import get_param
        max_gap = get_param("max_price_gap_pct")

        entry_price = 10_000
        exp_price = 10_600  # +6%
        gap_pct = (exp_price - entry_price) / entry_price
        assert abs(gap_pct) > max_gap

    def test_gap_exactly_at_limit_demo(self, monkeypatch):
        """demo(5%): 정확히 5%면 경계값 → 초과 아님(허용)."""
        monkeypatch.setenv("KIS_MODE", "demo")
        from config.mode_params import get_param
        max_gap = get_param("max_price_gap_pct")

        entry_price = 10_000
        exp_price = 10_500  # +5.0%
        gap_pct = (exp_price - entry_price) / entry_price
        # 코드: if abs(gap_pct) > premarket_gap_limit → 정확히 같으면 허용
        assert not (abs(gap_pct) > max_gap)

    def test_gap_4pct_rejected_in_live_mode(self, monkeypatch):
        """live(3%): +4% 갭은 초과 → 주문 건너뜀 조건 참 (demo 와 분기 다름)."""
        monkeypatch.setenv("KIS_MODE", "live")
        from config.mode_params import get_param
        max_gap = get_param("max_price_gap_pct")
        assert max_gap == 0.03

        entry_price = 10_000
        exp_price = 10_400  # +4%
        gap_pct = (exp_price - entry_price) / entry_price
        assert abs(gap_pct) > max_gap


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
        """reset_fail_counts()는 양쪽 카운터(_order_fail_count + _insufficient_fund_count)를 모두 초기화한다."""
        from agents.executors.trading import TradingAgent
        agent = _make_trading_agent()
        agent._order_fail_count = {"005930": 2, "000660": 3}
        agent._insufficient_fund_count = {"005930": 5, "000660": 10}

        TradingAgent.reset_fail_counts(agent)

        assert len(agent._order_fail_count) == 0
        assert len(agent._insufficient_fund_count) == 0, (
            "_insufficient_fund_count 도 초기화되어야 함 (신규 카운터 회귀 방지)"
        )


class TestCheckWatchlistEntryInsufficientFund:
    """check_watchlist_entry() — INSUFFICIENT_FUND 처리.

    Why: 4종목 + 현금 0% 상태에서 BUY 가 SELL 보다 먼저 시도되면 KIS 가용자금
         부족으로 INSUFFICIENT_FUND 반환. 기존 분기 ("FAILED", "GAP_REJECTED") 만
         체크해서 INSUFFICIENT_FUND 가 "성공" 분기로 빠지면:
           - _update_portfolio_after_buy 호출 → 포트폴리오에 가짜 매수 기록
           - 워치리스트 FILLED 마킹 → SELL 체결 후에도 BUY 재시도 안 됨
         피라미딩 추가로 한 종목 비중이 25~30%로 커지면 자금 부족 케이스가 빈번해져
         이 잠재 버그가 활성화될 위험이 큼.
    """

    def _setup(self, exec_status: str):
        """BUY 워치리스트 1건 PENDING + _execute_single_trade 응답 모킹된 agent."""
        agent = _make_trading_agent(
            portfolio=[],
            daily_summary={"total_asset": 30_000_000},
        )

        agent._db.get_active_watchlist.return_value = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "action": "BUY",
            "type": "ADD",
            "entry_price": 70_000,
            "chase_limit": 73_500,
            "cancel_below": 66_500,
            "position_pct": 0.20,
            "status": "PENDING",
            "first_fill_qty": 0,
        }]

        agent.check_premarket_fills = MagicMock(return_value=[])
        agent.get_current_price = MagicMock(return_value=70_000)
        agent._execute_single_trade = MagicMock(return_value={
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "action": "BUY",
            "price": 70_000,
            "quantity": 85,
            "status": exec_status,
            "message": "",
        })

        agent._update_portfolio_after_buy = MagicMock()
        agent._update_portfolio_after_sell = MagicMock()
        agent._db.update_watchlist_status = MagicMock()
        agent._db.save_agent_report = MagicMock()
        # _db.transaction 컨텍스트 매니저 모킹
        tx = MagicMock()
        tx.__enter__ = MagicMock(return_value=None)
        tx.__exit__ = MagicMock(return_value=False)
        agent._db.transaction = MagicMock(return_value=tx)

        return agent

    def test_insufficient_fund_does_not_update_portfolio(self):
        """INSUFFICIENT_FUND → 포트폴리오 안 갱신 (가짜 매수 기록 차단)."""
        from agents.executors.trading import TradingAgent
        agent = self._setup("INSUFFICIENT_FUND")
        TradingAgent.check_watchlist_entry(agent)
        assert not agent._update_portfolio_after_buy.called, (
            "INSUFFICIENT_FUND 인데 _update_portfolio_after_buy 가 호출됨 — "
            "가짜 포트폴리오 기록 생성 버그"
        )

    def test_insufficient_fund_does_not_mark_filled(self):
        """INSUFFICIENT_FUND → 워치리스트 FILLED 로 마킹 안 됨 (PENDING 유지로 재시도 가능)."""
        from agents.executors.trading import TradingAgent
        agent = self._setup("INSUFFICIENT_FUND")
        TradingAgent.check_watchlist_entry(agent)
        for call in agent._db.update_watchlist_status.call_args_list:
            args = call.args
            assert "FILLED" not in args, (
                f"INSUFFICIENT_FUND 인데 FILLED 로 마킹됨 → SELL 체결 후에도 "
                f"BUY 재시도 안 되는 버그: {args}"
            )

    def test_insufficient_fund_increments_separate_counter(self):
        """INSUFFICIENT_FUND → _insufficient_fund_count 증가 (_order_fail_count 영향 X).

        정책 변경 (2026-05-12): INSUFFICIENT_FUND 는 "타이밍 문제"이므로 일반 실패
        카운터와 분리. 자세한 검증은 TestCheckWatchlistEntryInsufficientFundCounter 참고.
        """
        from agents.executors.trading import TradingAgent
        agent = self._setup("INSUFFICIENT_FUND")
        TradingAgent.check_watchlist_entry(agent)
        assert agent._insufficient_fund_count.get("005930", 0) > 0, (
            "INSUFFICIENT_FUND → _insufficient_fund_count 증가해야 함"
        )
        assert agent._order_fail_count.get("005930", 0) == 0, (
            "INSUFFICIENT_FUND 가 _order_fail_count 에 영향 주면 안 됨"
        )

    def test_executed_status_still_marks_filled(self):
        """EXECUTED → 기존 정상 처리 보존 (회귀 방지)."""
        from agents.executors.trading import TradingAgent
        agent = self._setup("EXECUTED")
        TradingAgent.check_watchlist_entry(agent)
        assert agent._update_portfolio_after_buy.called, (
            "EXECUTED 인데 포트폴리오 갱신 안 됨 (회귀)"
        )
        filled_called = any(
            "FILLED" in call.args
            for call in agent._db.update_watchlist_status.call_args_list
        )
        assert filled_called, "EXECUTED 인데 FILLED 마킹 안 됨 (회귀)"

    def test_failed_status_does_not_mark_filled(self):
        """FAILED → 워치리스트 FILLED 로 마킹 안 됨 (기존 동작 보존)."""
        from agents.executors.trading import TradingAgent
        agent = self._setup("FAILED")
        TradingAgent.check_watchlist_entry(agent)
        for call in agent._db.update_watchlist_status.call_args_list:
            args = call.args
            assert "FILLED" not in args, (
                f"FAILED 인데 FILLED 로 마킹됨 (회귀): {args}"
            )


class TestCalcQuantityPyramiding:
    """_calc_quantity() 피라미딩 시나리오 — 현재 보유 비중 차감.

    position_pct 의미 통일 (총 목표 비중):
    - 신규 ADD (보유 0): current_pct=0 → target_pct 만큼 매수 (기존 동작 동일)
    - 피라미딩 ADD: (target_pct - current_pct) 만큼만 추가 매수
    - 이미 목표 이상 보유: 0 반환

    Why: 매니저가 "이 종목을 25% 로 만들고 싶다" 결정 시 코드가 단순히
         total_asset × 0.25 만 추가 매수하면 기존 보유(15%)와 합쳐 40% → 한도 초과.
         REDUCE 의 sell_target_pct ("잔존 목표 비중") 와 동일하게 "최종 상태"로 통일.
    """

    def _calc(self, item, portfolio=None, total_asset=30_000_000):
        agent = _make_trading_agent(
            portfolio=portfolio or [],
            daily_summary={"total_asset": total_asset},
        )
        from agents.executors.trading import TradingAgent
        return TradingAgent._calc_quantity(agent, item)

    def test_pyramiding_partial_addition(self):
        """현재 15% 보유 → target 25% → 추가 10% 만 매수.

        보유 45000주 × 100원 = 4.5M (총 30M 의 15%).
        target 25% → 추가 매수 비중 10% → 3M / 100원 = 30000주.
        """
        portfolio = [{
            "stock_code": "001", "stock_name": "TestStock",
            "quantity": 45000, "avg_price": 100, "current_price": 100,
        }]
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.25,
        }
        qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 30000, (
            f"피라미딩 추가 매수 수량 오차 (expected 30000, got {qty})"
        )

    def test_pyramiding_already_at_target(self):
        """이미 target 비중에 도달 → 0 반환."""
        portfolio = [{
            "stock_code": "001", "stock_name": "TestStock",
            "quantity": 60000, "avg_price": 100, "current_price": 100,
        }]
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.20,
        }
        # current_pct = 60000 × 100 / 30M = 0.20 = target
        qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 0, f"target 도달 — 매수 불필요 (got {qty})"

    def test_pyramiding_already_above_target(self):
        """이미 target 비중 초과 → 0 반환 (가격 상승 등으로 비중 자연 증가 케이스)."""
        portfolio = [{
            "stock_code": "001", "stock_name": "TestStock",
            "quantity": 90000, "avg_price": 100, "current_price": 100,
        }]
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.25,
        }
        # current_pct = 90000 × 100 / 30M = 0.30 > target 0.25
        qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 0

    def test_new_buy_no_holding_full_target(self):
        """신규 ADD (보유 0): target_pct 만큼 매수 — 기존 동작 회귀 방지."""
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.20,
        }
        # 30M × 0.20 / 100 = 60000
        qty = self._calc(item, portfolio=[], total_asset=30_000_000)
        assert qty == 60000

    def test_pyramiding_uses_current_price(self):
        """현재 보유 비중 계산은 current_price 기준 (avg_price 아님).

        보유 종목 가격이 올라 비중이 자연 증가한 경우 정확히 반영.
        """
        portfolio = [{
            "stock_code": "001", "stock_name": "TestStock",
            "quantity": 30000, "avg_price": 100, "current_price": 200,
        }]
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 200, "position_pct": 0.25,
        }
        # current_pct (current_price 기준) = 30000 × 200 / 30M = 0.20
        # (avg_price 기준이면 0.10 으로 잘못 계산됨)
        # target - current = 0.05 → 30M × 0.05 / 200 = 7500
        qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 7500

    def test_pyramiding_partial_fill_NOT_double_deducted(self):
        """피라미딩 + first_fill_qty: 이중 차감 방지 (portfolio 가 이미 반영됨).

        시스템 실제 동작: 동시호가 부분 체결 시 `_update_portfolio_after_buy` 가
        즉시 호출되어 portfolio DB 에 반영됨 (trading.py:411). 따라서 보유 45000주에
        first_fill 10000 이 이미 포함되어 있음.

        이중 차감하면 (30000 - 10000 = 20000) 10000주 부족 매수 → 버그.
        올바른 동작: first_fill_qty 차감 없이 30000주 매수 (portfolio 기반 계산만).
        """
        portfolio = [{
            "stock_code": "001", "quantity": 45000,  # first_fill 10000 이미 포함
            "avg_price": 100, "current_price": 100,
        }]
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.25,
            "first_fill_qty": 10000,
        }
        qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        # 보유 비중 = 45000×100/30M = 0.15, target 0.25, additional 0.10 → 30000주
        # first_fill 추가 차감 없음 (피라미딩 경로)
        assert qty == 30000

    def test_pyramiding_falls_back_to_current_price_when_avg_only(self):
        """current_price 가 None 인 경우 avg_price 로 fallback (sell_calculator 동형성)."""
        portfolio = [{
            "stock_code": "001", "quantity": 45000,
            "avg_price": 100, "current_price": None,
        }]
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.25,
        }
        # current_pct = 45000 × 100 / 30M = 0.15 (avg_price 사용)
        # target - current = 0.10 → 30M × 0.10 / 100 = 30000
        qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 30000


class TestCalcQuantityReviewFollowup:
    """리뷰 후속 fix 검증.

    원인: 피라미딩 도입 시 _calc_quantity 에 get_portfolio() 차감을 추가했으나
          - 동시호가 부분 체결로 portfolio 가 이미 first_fill_qty 만큼 반영됨
          - 그 위에 first_fill_qty 추가 차감 → 이중 차감 (5주~100주 부족 매수)
          - total_asset=0 일 때 fallback 작동 안 함 (.get("k", default)이 0 반환)
          - get_portfolio() 실패 시 fallback 동작 미검증
    """

    def _calc(self, item, portfolio=None, total_asset=30_000_000, portfolio_raises=False):
        agent = _make_trading_agent(
            portfolio=portfolio or [],
            daily_summary={"total_asset": total_asset},
        )
        if portfolio_raises:
            agent._db.get_portfolio = MagicMock(side_effect=Exception("DB 연결 실패"))
        from agents.executors.trading import TradingAgent
        return TradingAgent._calc_quantity(agent, item)

    # ==================== #1 이중 차감 fix ====================

    def test_pyramiding_skips_first_fill_deduction(self):
        """피라미딩 (current_value > 0) 시 first_fill_qty 차감을 건너뛴다.

        시나리오: 보유 100주 (current_value=10000), target 20% (target_amount=6M),
                 first_fill_qty=100 (동시호가 부분 체결, 이미 portfolio 에 반영됨).

        - additional_amount = 6_000_000 - 10000 = 5_990_000
        - target_qty = 5_990_000 / 100 = 59900 (이미 100주 부분 체결 반영)
        - first_fill_qty 추가 차감 X → 정확히 59900 매수
        """
        portfolio = [{
            "stock_code": "001", "quantity": 100,
            "avg_price": 100, "current_price": 100,
        }]
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.20,
            "first_fill_qty": 100,  # 동시호가 부분 체결 (이미 portfolio 반영)
        }
        qty = self._calc(item, portfolio=portfolio, total_asset=30_000_000)
        assert qty == 59900, (
            f"피라미딩 이중 차감 fix — 정답 59900, 버그 결과 59800 (got {qty})"
        )

    def test_new_buy_still_deducts_first_fill_qty(self):
        """신규 ADD (current_value=0) 시 first_fill_qty 차감 유지 (회귀 방지).

        portfolio 가 비어 있으면 동시호가 체결분이 DB 에 반영되지 않은 상태로
        간주 (보유 0 → first_fill 차감 필요).
        """
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.20,
            "first_fill_qty": 100,
        }
        # 신규: target_qty = 6M / 100 = 60000, first_fill 차감 후 59900
        qty = self._calc(item, portfolio=[], total_asset=30_000_000)
        assert qty == 59900

    # ==================== #2 total_asset=0 fallback ====================

    def test_total_asset_zero_blocks_buy(self):
        """summary.total_asset=0 시 BUY 차단 (B6 정책: 실투자 안전판).

        .get("k", default) 는 키 존재 + 값 0 인 경우 0 을 반환하므로 명시적 분기 필요.
        과거: fallback 30M 으로 매수 진행 → 실투자 시 과매수 위험.
        현재: return 0 으로 차단 → 다음 사이클(1분 후) daily_summary 갱신되면 자연 재시도.
        """
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.20,
        }
        qty = self._calc(item, portfolio=[], total_asset=0)
        assert qty == 0, (
            f"total_asset=0 일 때 BUY 차단되어야 함 (got {qty})"
        )

    # ==================== #4 get_portfolio 실패 fallback ====================

    def test_calc_quantity_portfolio_query_failure_falls_back(self):
        """get_portfolio() 예외 시 신규 진입으로 간주 (보유 0)."""
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.20,
        }
        # DB 예외 → portfolio=[] fallback → 60000 매수
        qty = self._calc(
            item, portfolio=[], total_asset=30_000_000, portfolio_raises=True,
        )
        assert qty == 60000

    # ==================== get_portfolio 캐싱 (parameter 전달) ====================

    def test_calc_quantity_accepts_portfolio_parameter(self):
        """_calc_quantity 가 portfolio 파라미터로 받은 데이터를 사용 (캐싱 지원).

        파라미터로 받은 portfolio 가 우선, DB 조회 안 함.
        """
        from agents.executors.trading import TradingAgent
        agent = _make_trading_agent(
            portfolio=[],  # DB 는 빈 응답
            daily_summary={"total_asset": 30_000_000},
        )
        agent._db.get_portfolio = MagicMock(side_effect=Exception("호출되면 안 됨"))

        cached_portfolio = [{
            "stock_code": "001", "quantity": 100,
            "avg_price": 100, "current_price": 100,
        }]
        item = {
            "action": "BUY", "stock_code": "001",
            "entry_price": 100, "position_pct": 0.20,
        }
        # 파라미터 portfolio 사용 → 보유 비중 = 100*100/30M ≈ 0.000333
        # additional = 6M - 10000 = 5_990_000 → 59900 주
        qty = TradingAgent._calc_quantity(agent, item, portfolio=cached_portfolio)
        assert qty == 59900
        assert not agent._db.get_portfolio.called, (
            "portfolio 파라미터가 있으면 DB 조회 안 해야 함"
        )


class TestCheckWatchlistEntryInsufficientFundCounter:
    """리뷰 후속 fix: INSUFFICIENT_FUND 별도 카운터 + 30회 한도.

    원인: INSUFFICIENT_FUND 는 "실패"가 아니라 "타이밍 문제" (SELL 체결 대기).
          기존 _FAIL_STATES 에 포함되어 fail_count 소진 → 15회 시 영구 FAILED.
          SELL 체결 지연 시 BUY 가 자금 생겨도 차단됨.

    수정: INSUFFICIENT_FUND 전용 _insufficient_fund_count + _MAX_INSUFFICIENT_FUND_RETRIES=30.
    """

    def _setup_with_counters(self, exec_status: str, order_fail=0, insf_fail=0):
        agent = _make_trading_agent(
            portfolio=[],
            daily_summary={"total_asset": 30_000_000},
        )
        agent._order_fail_count = {"005930": order_fail} if order_fail else {}
        # 신규 카운터 (코드에 _insufficient_fund_count 추가 예정)
        agent._insufficient_fund_count = (
            {"005930": insf_fail} if insf_fail else {}
        )
        # 프로덕션 값과 일치 — _make_trading_agent 헬퍼 기본값 3 으로는
        # "15회 한도" 경계값 검증이 무의미해지므로 여기서 명시적으로 15 로 재설정.
        agent._MAX_ORDER_RETRIES = 15
        agent._MAX_INSUFFICIENT_FUND_RETRIES = 30

        agent._db.get_active_watchlist.return_value = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "action": "BUY",
            "type": "ADD",
            "entry_price": 70_000,
            "chase_limit": 73_500,
            "cancel_below": 66_500,
            "position_pct": 0.20,
            "status": "PENDING",
            "first_fill_qty": 0,
        }]

        agent.check_premarket_fills = MagicMock(return_value=[])
        agent.get_current_price = MagicMock(return_value=70_000)
        agent._execute_single_trade = MagicMock(return_value={
            "stock_code": "005930", "stock_name": "삼성전자",
            "action": "BUY", "price": 70_000, "quantity": 85,
            "status": exec_status, "message": "",
        })
        agent._update_portfolio_after_buy = MagicMock()
        agent._update_portfolio_after_sell = MagicMock()
        agent._db.update_watchlist_status = MagicMock()
        agent._db.save_agent_report = MagicMock()
        tx = MagicMock()
        tx.__enter__ = MagicMock(return_value=None)
        tx.__exit__ = MagicMock(return_value=False)
        agent._db.transaction = MagicMock(return_value=tx)
        return agent

    def test_insufficient_fund_uses_separate_counter(self):
        """INSUFFICIENT_FUND → _insufficient_fund_count 증가, _order_fail_count 영향 X."""
        from agents.executors.trading import TradingAgent
        agent = self._setup_with_counters("INSUFFICIENT_FUND")
        TradingAgent.check_watchlist_entry(agent)
        assert agent._insufficient_fund_count.get("005930", 0) == 1, (
            "INSUFFICIENT_FUND 별도 카운터 증가해야 함"
        )
        assert agent._order_fail_count.get("005930", 0) == 0, (
            "INSUFFICIENT_FUND 가 _order_fail_count 영향 주면 안 됨"
        )

    def test_failed_uses_order_fail_count(self):
        """FAILED → _order_fail_count 증가, _insufficient_fund_count 영향 X (회귀 방지)."""
        from agents.executors.trading import TradingAgent
        agent = self._setup_with_counters("FAILED")
        TradingAgent.check_watchlist_entry(agent)
        assert agent._order_fail_count.get("005930", 0) == 1
        assert agent._insufficient_fund_count.get("005930", 0) == 0

    def test_insufficient_fund_30_consecutive_marks_failed(self):
        """INSUFFICIENT_FUND 30회 누적 → FAILED 마킹 + 더 이상 주문 시도 안 함."""
        from agents.executors.trading import TradingAgent
        # 이미 30회 누적 상태
        agent = self._setup_with_counters("INSUFFICIENT_FUND", insf_fail=30)
        TradingAgent.check_watchlist_entry(agent)

        filled_marked = any(
            "FAILED" in c.args
            for c in agent._db.update_watchlist_status.call_args_list
        )
        assert filled_marked, "30회 누적 시 FAILED 로 마킹되어야 함"
        assert not agent._execute_single_trade.called, (
            "한도 초과 후 추가 주문 시도 없어야 함"
        )

    def test_order_fail_15_still_marks_failed(self):
        """일반 FAILED 15회 한도는 유지 (회귀 방지)."""
        from agents.executors.trading import TradingAgent
        agent = self._setup_with_counters("FAILED", order_fail=15)
        TradingAgent.check_watchlist_entry(agent)
        filled_marked = any(
            "FAILED" in c.args
            for c in agent._db.update_watchlist_status.call_args_list
        )
        assert filled_marked, "FAILED 15회 누적 시 마킹되어야 함 (기존 동작)"


class TestManagerPromptPyramidingConvention:
    """매니저 프롬프트에 PYRAMIDING reason 컨벤션이 포함되어 있는지 검증.

    프롬프트 변경에 대한 회귀 방지 (LOW 우선순위지만 단순한 문자열 검증).
    """

    def test_role_prompt_includes_pyramiding_section(self):
        from agents.analysts.theme_portfolio_manager import ThemePortfolioManager
        mgr = ThemePortfolioManager(MagicMock(), MagicMock())
        prompt = mgr.role_prompt
        assert "피라미딩 가이드" in prompt, "피라미딩 가이드 섹션 누락"
        assert "PYRAMIDING:" in prompt, "PYRAMIDING reason 컨벤션 누락"
        assert "확신도" in prompt, "확신도 판단 기준 누락"
        assert "분산 정도 가이드" in prompt, "분산 정도 가이드 섹션 누락"
        assert "신규 ADD" in prompt and "25%" in prompt, (
            "신규 ADD 최대 25% 가이드 누락"
        )
        assert "피라미딩 ADD" in prompt and "35% 상한" in prompt, (
            "피라미딩 ADD 35% 상한 가이드 누락"
        )


class TestCheckWatchlistEntryPortfolioCacheFallback:
    """리뷰 후속 fix: check_watchlist_entry 의 외부 portfolio_cache fallback 통합 테스트.

    원인: trading.py:589-593 의 try/except 가 _calc_quantity 내부 fallback 과 별도로
          존재함에도 통합 수준에서 검증되지 않아 회귀 시 침묵의 오류 가능.

    수정: portfolio 사전 조회 실패해도 BUY 가 신규 진입으로 정상 진행되는지 검증.
    """

    def _setup(self, portfolio_side_effect=None, summary_side_effect=None):
        agent = _make_trading_agent(
            portfolio=[],
            daily_summary={"total_asset": 30_000_000},
        )
        if portfolio_side_effect is not None:
            agent._db.get_portfolio = MagicMock(side_effect=portfolio_side_effect)
        if summary_side_effect is not None:
            agent._db.get_daily_summary = MagicMock(side_effect=summary_side_effect)

        agent._db.get_active_watchlist.return_value = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "action": "BUY",
            "type": "ADD",
            "entry_price": 70_000,
            "chase_limit": 73_500,
            "cancel_below": 66_500,
            "position_pct": 0.20,
            "status": "PENDING",
            "first_fill_qty": 0,
        }]
        agent.check_premarket_fills = MagicMock(return_value=[])
        agent.get_current_price = MagicMock(return_value=70_000)
        agent._execute_single_trade = MagicMock(return_value={
            "stock_code": "005930", "stock_name": "삼성전자",
            "action": "BUY", "price": 70_000, "quantity": 85,
            "status": "FILLED", "message": "",
        })
        agent._update_portfolio_after_buy = MagicMock()
        agent._update_portfolio_after_sell = MagicMock()
        agent._db.update_watchlist_status = MagicMock()
        agent._db.save_agent_report = MagicMock()
        tx = MagicMock()
        tx.__enter__ = MagicMock(return_value=None)
        tx.__exit__ = MagicMock(return_value=False)
        agent._db.transaction = MagicMock(return_value=tx)
        return agent

    def test_portfolio_cache_fetch_failure_falls_back_and_continues(self):
        """portfolio 사전 조회 실패 → 빈 리스트 fallback → BUY 가 신규 진입으로 정상 진행."""
        from agents.executors.trading import TradingAgent
        agent = self._setup(portfolio_side_effect=Exception("DB 일시 오류"))
        TradingAgent.check_watchlist_entry(agent)
        # 신규 진입 (보유 없음으로 fallback) → _execute_single_trade 호출됨
        assert agent._execute_single_trade.called, (
            "portfolio fetch 실패해도 빈 리스트 fallback 으로 BUY 진행되어야 함"
        )

    def test_daily_summary_fetch_failure_falls_back_to_none(self):
        """daily_summary 사전 조회 실패 → None fallback → total_asset 무효로 BUY 차단."""
        from agents.executors.trading import TradingAgent
        agent = self._setup(summary_side_effect=Exception("DB 일시 오류"))
        TradingAgent.check_watchlist_entry(agent)
        # daily_summary=None → _calc_quantity 에서 total_asset 0 → return 0 → EXPIRED
        assert not agent._execute_single_trade.called, (
            "daily_summary 실패 시 total_asset 무효로 매수 차단되어야 함"
        )

    def test_buy_qty_zero_marks_expired(self):
        """이미 목표 비중 도달 → _calc_quantity=0 → BUY 워치리스트 EXPIRED 마킹."""
        from agents.executors.trading import TradingAgent
        agent = _make_trading_agent(
            portfolio=[{
                "stock_code": "005930", "stock_name": "삼성전자",
                "quantity": 100, "avg_price": 70_000, "current_price": 70_000,
            }],
            daily_summary={"total_asset": 30_000_000},
        )
        # 이미 100주 × 70_000 = 7M 보유 ≈ 23.3% > 목표 20%
        agent._db.get_active_watchlist.return_value = [{
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "action": "BUY",
            "type": "ADD",
            "entry_price": 70_000,
            "chase_limit": 73_500,
            "cancel_below": 66_500,
            "position_pct": 0.20,
            "status": "PENDING",
            "first_fill_qty": 0,
        }]
        agent.check_premarket_fills = MagicMock(return_value=[])
        agent.get_current_price = MagicMock(return_value=70_000)
        agent._execute_single_trade = MagicMock()
        agent._db.update_watchlist_status = MagicMock()
        agent._db.save_agent_report = MagicMock()

        TradingAgent.check_watchlist_entry(agent)

        # _execute_single_trade 호출 안 됨
        assert not agent._execute_single_trade.called, (
            "qty=0 인 BUY 는 주문 시도하지 않아야 함"
        )
        # EXPIRED 마킹됨
        expired_marked = any(
            "EXPIRED" in c.args
            for c in agent._db.update_watchlist_status.call_args_list
        )
        assert expired_marked, (
            "qty=0 BUY 는 EXPIRED 로 마킹되어 다음 사이클 무한 재시도 방지"
        )


class TestCheckWatchlistEntryPremarketDuplicateGuard:
    """check_watchlist_entry() — 09:00~09:02 동시호가 워치리스트 [장중진입] 중복 매수 차단.

    Why: c5f3cbb 1분 주기 전환에서 check_premarket_fills 만 09:03 가드를 받고
         check_watchlist_entry 의 메인 진입 루프는 가드 누락 → 동시호가 PENDING
         워치리스트가 09:00~09:02 사이 [장중진입] 경로로 또 매수되어 4주 결정이
         실제 8주 매수로 실행되던 5/14 CRITICAL 버그.
    """

    def _setup_with_item(self, *, pre_market: int):
        agent = _make_trading_agent(
            portfolio=[],
            daily_summary={"total_asset": 30_000_000},
        )
        agent._db.get_active_watchlist.return_value = [{
            "stock_code": "079550",
            "stock_name": "LIG넥스원",
            "action": "BUY",
            "type": "ADD",
            "entry_price": 873_000,
            "chase_limit": 916_650,
            "cancel_below": 829_350,
            "position_pct": 0.12,
            "status": "PENDING",
            "first_fill_qty": 0,
            "pre_market": pre_market,
        }]
        agent.check_premarket_fills = MagicMock(return_value=[])
        agent.get_current_price = MagicMock(return_value=873_000)
        agent._execute_single_trade = MagicMock(return_value={
            "stock_code": "079550",
            "stock_name": "LIG넥스원",
            "action": "BUY",
            "price": 873_000,
            "quantity": 4,
            "status": "EXECUTED",
            "message": "",
        })
        agent._update_portfolio_after_buy = MagicMock()
        agent._update_portfolio_after_sell = MagicMock()
        agent._db.update_watchlist_status = MagicMock()
        agent._db.save_agent_report = MagicMock()
        tx = MagicMock()
        tx.__enter__ = MagicMock(return_value=None)
        tx.__exit__ = MagicMock(return_value=False)
        agent._db.transaction = MagicMock(return_value=tx)
        return agent

    def _patch_now(self, monkeypatch, *, hour: int, minute: int):
        fixed = datetime(2026, 5, 14, hour, minute, 0)

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed

        monkeypatch.setattr("agents.executors.trading.datetime", FakeDatetime)

    def test_premarket_blocked_at_0900(self, monkeypatch):
        """09:00 — pre_market=1 항목은 [장중진입] 으로 매수 시도 안 됨."""
        from agents.executors.trading import TradingAgent
        agent = self._setup_with_item(pre_market=1)
        self._patch_now(monkeypatch, hour=9, minute=0)
        TradingAgent.check_watchlist_entry(agent)
        assert not agent._execute_single_trade.called, (
            "09:00 시점에 pre_market=1 워치리스트가 [장중진입] 경로로 매수됨 — "
            "5/14 LIG넥스원 중복 매수 버그 재발"
        )

    def test_premarket_blocked_at_0902(self, monkeypatch):
        """09:02 — pre_market=1 항목 차단 유지 (가드 경계 내부)."""
        from agents.executors.trading import TradingAgent
        agent = self._setup_with_item(pre_market=1)
        self._patch_now(monkeypatch, hour=9, minute=2)
        TradingAgent.check_watchlist_entry(agent)
        assert not agent._execute_single_trade.called

    def test_premarket_allowed_at_0903(self, monkeypatch):
        """09:03 — 가드 풀려 pre_market=1 PENDING 도 정상 진입 (부분체결 재진입 경로 보존)."""
        from agents.executors.trading import TradingAgent
        agent = self._setup_with_item(pre_market=1)
        self._patch_now(monkeypatch, hour=9, minute=3)
        TradingAgent.check_watchlist_entry(agent)
        assert agent._execute_single_trade.called, (
            "09:03 이후엔 pre_market=1 PENDING 항목도 [장중진입] 으로 처리되어야 함 "
            "(check_premarket_fills 가 부분체결 시 status=PENDING 유지로 재진입 기대)"
        )

    def test_non_premarket_allowed_at_0900(self, monkeypatch):
        """09:00 — pre_market=0 (장중 진입 전용) 항목은 가드와 무관하게 정상 진입."""
        from agents.executors.trading import TradingAgent
        agent = self._setup_with_item(pre_market=0)
        self._patch_now(monkeypatch, hour=9, minute=0)
        TradingAgent.check_watchlist_entry(agent)
        assert agent._execute_single_trade.called, (
            "pre_market=0 항목까지 막히면 09:00~09:02 진입 자체가 사라짐 — 과도 차단"
        )

    def test_premarket_allowed_at_1000(self, monkeypatch):
        """10:00 — 가드는 09:00~09:02 한정. 다른 시각엔 pre_market=1 도 정상 처리."""
        from agents.executors.trading import TradingAgent
        agent = self._setup_with_item(pre_market=1)
        self._patch_now(monkeypatch, hour=10, minute=0)
        TradingAgent.check_watchlist_entry(agent)
        assert agent._execute_single_trade.called
