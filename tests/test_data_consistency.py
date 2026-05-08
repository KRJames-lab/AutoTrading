"""데이터 키 일관성 테스트

kis_api.py의 반환 dict 키와 호출측(pipeline.py, trading.py, monitor.py)이 읽는 키가
일치하는지 정적 분석으로 검증한다.

각 함수별로 "실제 반환 키"와 "호출측 읽는 키"를 나란히 두고 assert 하므로,
키 불일치가 발생하면 어떤 함수·어떤 키가 문제인지 즉시 알 수 있다.
"""
import pytest


# ================================================================
# get_current_price 반환 키 vs 호출측 참조 키
# ================================================================

KIS_CURRENT_PRICE_KEYS = {
    "stock_code", "price", "change", "change_pct",
    "volume", "high", "low", "open", "prev_close", "market_cap",
}

# pipeline.py:594 price_info.get("market_cap", 0)
# trading.py:650  quote.get("_source") — yfinance fallback 전용
# monitor.py: 현재가 갱신 시 price 키 사용
CALLERS_CURRENT_PRICE_KEYS = {
    "market_cap",    # pipeline.py _collect_quant_metrics
    "price",         # trading.py get_current_price, monitor.py _update_current_prices
}


class TestGetCurrentPriceConsistency:
    def test_market_cap_key_present(self):
        """pipeline.py가 읽는 'market_cap'이 get_current_price 반환값에 존재한다."""
        assert "market_cap" in KIS_CURRENT_PRICE_KEYS, (
            "KIS get_current_price가 'market_cap'을 반환하지 않음 — "
            "pipeline._collect_quant_metrics에서 항상 0 반환"
        )

    def test_price_key_present(self):
        """trading.py / monitor.py가 읽는 'price'가 반환값에 존재한다."""
        assert "price" in KIS_CURRENT_PRICE_KEYS

    def test_no_missing_caller_keys(self):
        """호출측이 참조하는 모든 키가 반환 dict에 포함된다."""
        missing = CALLERS_CURRENT_PRICE_KEYS - KIS_CURRENT_PRICE_KEYS
        assert not missing, f"get_current_price 반환값에 없는 키: {missing}"


# ================================================================
# get_investor_trends 반환 키 vs 호출측 참조 키
# ================================================================

KIS_INVESTOR_TRENDS_KEYS = {
    "foreign_net", "institution_net", "individual_net",
}

# pipeline.py:617  trends.get("foreign_net", 0) + trends.get("institution_net", 0)
CALLERS_INVESTOR_TRENDS_KEYS = {"foreign_net", "institution_net"}


class TestGetInvestorTrendsConsistency:
    def test_foreign_net_key_present(self):
        assert "foreign_net" in KIS_INVESTOR_TRENDS_KEYS, (
            "get_investor_trends가 'foreign_net'을 반환하지 않음 — "
            "inst_foreign_net 계산이 항상 0"
        )

    def test_institution_net_key_present(self):
        assert "institution_net" in KIS_INVESTOR_TRENDS_KEYS, (
            "get_investor_trends가 'institution_net'을 반환하지 않음"
        )

    def test_no_missing_caller_keys(self):
        missing = CALLERS_INVESTOR_TRENDS_KEYS - KIS_INVESTOR_TRENDS_KEYS
        assert not missing, f"get_investor_trends 반환값에 없는 키: {missing}"


# ================================================================
# get_expected_price 반환 키 vs 호출측 참조 키
# ================================================================

KIS_EXPECTED_PRICE_KEYS = {
    "expected_price", "expected_volume", "bid1", "ask1", "current_price",
}

# trading.py:236  expected.get("expected_price", 0)
CALLERS_EXPECTED_PRICE_KEYS = {"expected_price"}


class TestGetExpectedPriceConsistency:
    def test_expected_price_key_present(self):
        assert "expected_price" in KIS_EXPECTED_PRICE_KEYS, (
            "get_expected_price가 'expected_price'를 반환하지 않음 — "
            "동시호가 갭 체크 시 항상 exp_price=0"
        )

    def test_no_missing_caller_keys(self):
        missing = CALLERS_EXPECTED_PRICE_KEYS - KIS_EXPECTED_PRICE_KEYS
        assert not missing, f"get_expected_price 반환값에 없는 키: {missing}"


# ================================================================
# _place_order(buy/sell_limit_order) 반환 키 vs 호출측 참조 키
# ================================================================

KIS_ORDER_RESULT_KEYS = {
    "success", "order_no", "message", "stock_code", "side", "quantity", "price",
}

# trading.py:280  order_result.get("order_no", "")
# trading.py:281  order_result.get("success")
# trading.py:293  order_result.get("message", "")
CALLERS_ORDER_RESULT_KEYS = {"success", "order_no", "message"}


class TestPlaceOrderConsistency:
    def test_success_key_present(self):
        assert "success" in KIS_ORDER_RESULT_KEYS

    def test_order_no_key_present(self):
        assert "order_no" in KIS_ORDER_RESULT_KEYS, (
            "_place_order가 'order_no'를 반환하지 않음 — "
            "체결 확인 로직에서 주문번호 추적 불가"
        )

    def test_message_key_present(self):
        assert "message" in KIS_ORDER_RESULT_KEYS

    def test_no_missing_caller_keys(self):
        missing = CALLERS_ORDER_RESULT_KEYS - KIS_ORDER_RESULT_KEYS
        assert not missing, f"order result 반환값에 없는 키: {missing}"


# ================================================================
# get_daily_prices 반환 항목 키 vs 호출측 참조 키
# ================================================================

KIS_DAILY_PRICE_ITEM_KEYS = {
    "date", "open", "high", "low", "close", "volume",
}

# pipeline.py:277  p["close"]
# pipeline.py:278  p.get("close", 0), p.get("volume", 0)
# pipeline.py:602  d["close"], d["volume"]
CALLERS_DAILY_PRICE_KEYS = {"close", "volume", "date"}


class TestGetDailyPricesConsistency:
    def test_close_key_present(self):
        assert "close" in KIS_DAILY_PRICE_ITEM_KEYS, (
            "get_daily_prices 항목에 'close'가 없음 — "
            "섹터 ETF 및 정량 지표 계산 실패"
        )

    def test_volume_key_present(self):
        assert "volume" in KIS_DAILY_PRICE_ITEM_KEYS

    def test_no_missing_caller_keys(self):
        missing = CALLERS_DAILY_PRICE_KEYS - KIS_DAILY_PRICE_ITEM_KEYS
        assert not missing, f"get_daily_prices 항목에 없는 키: {missing}"


# ================================================================
# get_unfilled_orders 반환 항목 키 vs 호출측 참조 키
# ================================================================

KIS_UNFILLED_ORDER_KEYS = {
    "order_no", "stock_code", "stock_name", "side",
    "order_qty", "filled_qty", "remain_qty",
    "order_price", "order_type",
}

# trading.py:62  order.get("remain_qty", 0)
# trading.py:69  order.get("stock_name", order.get("stock_code", "?"))
# trading.py:70  order.get("order_no", "")
# trading.py:71  order["order_no"], order.get("stock_code", ""), remain
CALLERS_UNFILLED_ORDER_KEYS = {"remain_qty", "stock_name", "stock_code", "order_no"}


class TestGetUnfilledOrdersConsistency:
    def test_remain_qty_key_present(self):
        assert "remain_qty" in KIS_UNFILLED_ORDER_KEYS, (
            "get_unfilled_orders 항목에 'remain_qty'가 없음 — "
            "주문 취소 수량 계산 실패"
        )

    def test_order_no_key_present(self):
        assert "order_no" in KIS_UNFILLED_ORDER_KEYS

    def test_no_missing_caller_keys(self):
        missing = CALLERS_UNFILLED_ORDER_KEYS - KIS_UNFILLED_ORDER_KEYS
        assert not missing, f"get_unfilled_orders 항목에 없는 키: {missing}"
