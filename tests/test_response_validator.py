"""core/response_validator.py 테스트 - LLM 응답 JSON 파싱 및 검증"""
import unittest

from core.response_validator import ResponseValidator, ValidationResult


class TestResponseValidatorStrategyResponse(unittest.TestCase):
    """validate_strategy_response 테스트"""

    def setUp(self):
        self.validator = ResponseValidator()

    def _make_valid_trade(self, code="005930", action="BUY", target_price=75000, pct=0.15):
        return {
            "stock_code": code,
            "stock_name": "삼성전자",
            "action": action,
            "reason": "기술적 돌파",
            "target_price": target_price,
            "position_pct": pct,
        }

    def _make_valid_response(self, trades=None):
        return {
            "market_outlook": "상승",
            "confidence": 0.75,
            "reasoning": "경기 회복 기대",
            "trades": trades or [self._make_valid_trade()],
        }

    def test_valid_response_passes(self):
        """유효한 응답은 valid=True이어야 함"""
        result = self.validator.validate_strategy_response(self._make_valid_response())
        self.assertTrue(result.valid, f"유효한 응답이 통과해야 함. 오류: {result.errors}")

    def test_invalid_confidence_out_of_range(self):
        """confidence가 0~1 범위 밖이면 에러가 발생해야 함"""
        response = self._make_valid_response()
        response["confidence"] = 1.5
        result = self.validator.validate_strategy_response(response)
        self.assertFalse(result.valid, "confidence 범위 초과 시 유효하지 않아야 함")
        self.assertTrue(any("confidence" in e for e in result.errors))

    def test_invalid_confidence_negative(self):
        """confidence가 음수이면 에러가 발생해야 함"""
        response = self._make_valid_response()
        response["confidence"] = -0.1
        result = self.validator.validate_strategy_response(response)
        self.assertFalse(result.valid)

    def test_nonstandard_market_outlook_generates_warning(self):
        """비표준 market_outlook은 경고(warning)를 발생시켜야 함"""
        response = self._make_valid_response()
        response["market_outlook"] = "강세장"  # 비표준값
        result = self.validator.validate_strategy_response(response)
        self.assertTrue(len(result.warnings) > 0, "비표준 outlook은 경고를 발생시켜야 함")

    def test_valid_outlooks_pass_without_warning(self):
        """유효한 outlook 값은 경고 없이 통과해야 함"""
        for outlook in ("상승", "하락", "횡보"):
            response = self._make_valid_response()
            response["market_outlook"] = outlook
            result = self.validator.validate_strategy_response(response)
            outlook_warnings = [w for w in result.warnings if "market_outlook" in w]
            self.assertEqual(len(outlook_warnings), 0, f"'{outlook}'은 경고 없이 통과해야 함")

    def test_missing_stock_code_in_trade(self):
        """trades 항목에 stock_code 없으면 에러가 발생해야 함"""
        trade = self._make_valid_trade()
        del trade["stock_code"]
        response = self._make_valid_response(trades=[trade])
        result = self.validator.validate_strategy_response(response)
        self.assertFalse(result.valid, "stock_code 없으면 유효하지 않아야 함")

    def test_invalid_action_in_trade(self):
        """유효하지 않은 action은 에러가 발생해야 함"""
        trade = self._make_valid_trade(action="WATCH")
        response = self._make_valid_response(trades=[trade])
        result = self.validator.validate_strategy_response(response)
        self.assertFalse(result.valid, "비표준 action은 유효하지 않아야 함")

    def test_valid_actions_pass(self):
        """BUY, SELL, HOLD는 유효한 action이어야 함"""
        for action in ("BUY", "SELL", "HOLD"):
            trade = self._make_valid_trade(action=action)
            response = self._make_valid_response(trades=[trade])
            result = self.validator.validate_strategy_response(response)
            self.assertFalse(any("action" in e for e in result.errors),
                             f"'{action}'은 유효한 action이어야 함")

    def test_negative_target_price_error(self):
        """target_price가 0 이하이면 에러가 발생해야 함"""
        trade = self._make_valid_trade(target_price=0)
        response = self._make_valid_response(trades=[trade])
        result = self.validator.validate_strategy_response(response)
        self.assertFalse(result.valid, "target_price <= 0은 유효하지 않아야 함")

    def test_position_pct_exceeds_max_triggers_error(self):
        """position_pct가 max_position_pct 초과 시 에러가 발생해야 함"""
        validator = ResponseValidator(max_position_pct=0.30)
        trade = self._make_valid_trade(pct=0.50)  # 50% > 30%
        response = self._make_valid_response(trades=[trade])
        result = validator.validate_strategy_response(response)
        self.assertFalse(result.valid, "position_pct 초과는 유효하지 않아야 함")

    def test_target_price_deviation_warning(self):
        """전일 종가 대비 목표가가 20% 이상 괴리되면 경고를 발생시켜야 함"""
        # 전일 종가 70,000원, 목표가 100,000원 (43% 괴리)
        trade = self._make_valid_trade(code="005930", target_price=100000)
        response = self._make_valid_response(trades=[trade])
        current_prices = {"005930": 70000}
        result = self.validator.validate_strategy_response(response, current_prices=current_prices)
        self.assertTrue(any("괴리" in w or "deviation" in w.lower() or "목표가" in w
                            for w in result.warnings),
                        "목표가 괴리 경고가 발생해야 함")

    def test_known_codes_hallucination_check(self):
        """known_codes에 없는 종목코드는 환각으로 간주해야 함"""
        validator = ResponseValidator(known_stock_codes={"005930", "000660"})
        trade = self._make_valid_trade(code="999999")  # 존재하지 않는 코드
        response = self._make_valid_response(trades=[trade])
        result = validator.validate_strategy_response(response)
        self.assertFalse(result.valid, "미존재 종목코드는 환각으로 탐지되어야 함")
        self.assertTrue(any("환각" in e or "미존재" in e for e in result.errors))

    def test_empty_trades_list_is_valid(self):
        """trades가 빈 리스트이어도 valid=True이어야 함"""
        response = self._make_valid_response(trades=[])
        result = self.validator.validate_strategy_response(response)
        self.assertTrue(result.valid, "빈 trades 리스트는 유효해야 함")

    def test_trades_not_list_generates_error(self):
        """trades가 리스트가 아니면 에러가 발생해야 함"""
        response = self._make_valid_response()
        response["trades"] = "BUY 005930"
        result = self.validator.validate_strategy_response(response)
        self.assertFalse(result.valid, "trades가 리스트가 아니면 유효하지 않아야 함")

    def test_cleaned_data_contains_all_fields(self):
        """cleaned_data에 원본 응답 구조가 유지되어야 함"""
        response = self._make_valid_response()
        result = self.validator.validate_strategy_response(response)
        self.assertIn("market_outlook", result.cleaned_data, "cleaned_data에 market_outlook 포함")
        self.assertIn("trades", result.cleaned_data, "cleaned_data에 trades 포함")


class TestResponseValidatorRiskResponse(unittest.TestCase):
    """validate_risk_response 테스트"""

    def setUp(self):
        self.validator = ResponseValidator()

    def _make_valid_risk_response(self):
        return {
            "approved": True,
            "risk_score": 5,
            "reasoning": "리스크 수준 적절",
            "final_decisions": [
                {
                    "stock_code": "005930",
                    "action": "BUY",
                    "position_pct": 0.15,
                }
            ],
        }

    def test_valid_risk_response_passes(self):
        """유효한 리스크 응답은 valid=True이어야 함"""
        result = self.validator.validate_risk_response(self._make_valid_risk_response())
        self.assertTrue(result.valid, f"유효한 응답이 통과해야 함. 오류: {result.errors}")

    def test_approved_not_bool_generates_error(self):
        """approved가 bool이 아니면 에러가 발생해야 함"""
        response = self._make_valid_risk_response()
        response["approved"] = "yes"
        result = self.validator.validate_risk_response(response)
        self.assertFalse(result.valid, "approved가 bool 아니면 유효하지 않아야 함")

    def test_risk_score_out_of_range_error(self):
        """risk_score가 1~10 범위 밖이면 에러가 발생해야 함"""
        for score in (0, 11, -1):
            response = self._make_valid_risk_response()
            response["risk_score"] = score
            result = self.validator.validate_risk_response(response)
            self.assertFalse(result.valid, f"risk_score={score}은 유효하지 않아야 함")

    def test_position_pct_warning_when_exceeds_max(self):
        """position_pct 범위 초과 시 경고가 발생해야 함"""
        response = self._make_valid_risk_response()
        response["final_decisions"][0]["position_pct"] = 0.50  # 50% > 35% 허용 한도
        result = self.validator.validate_risk_response(response)
        self.assertTrue(len(result.warnings) > 0, "position_pct 범위 의심 경고 발생해야 함")

    def test_nonstandard_action_in_final_decisions_warning(self):
        """final_decisions의 비표준 action은 경고를 발생시켜야 함"""
        response = self._make_valid_risk_response()
        response["final_decisions"][0]["action"] = "WATCH"
        result = self.validator.validate_risk_response(response)
        self.assertTrue(any("비표준" in w or "action" in w for w in result.warnings))

    def test_valid_actions_in_final_decisions_no_warning(self):
        """BUY, SELL, NONE은 유효한 action이어야 함"""
        for action in ("BUY", "SELL", "NONE"):
            response = self._make_valid_risk_response()
            response["final_decisions"][0]["action"] = action
            result = self.validator.validate_risk_response(response)
            action_warnings = [w for w in result.warnings if "action" in w]
            self.assertEqual(len(action_warnings), 0, f"'{action}'은 유효한 action이어야 함")

    def test_fallback_to_final_watchlist_when_no_final_decisions(self):
        """final_decisions 없으면 final_watchlist로 대체 검증해야 함"""
        response = {
            "approved": True,
            "risk_score": 5,
            "final_watchlist": [{"stock_code": "005930", "position_pct": 0.15}],
        }
        result = self.validator.validate_risk_response(response)
        self.assertTrue(result.valid, "final_watchlist 폴백이 작동해야 함")


class TestResponseValidatorWatchlistResponse(unittest.TestCase):
    """validate_watchlist_response 테스트"""

    def setUp(self):
        self.validator = ResponseValidator()

    def _make_valid_item(self, code="005930", action="BUY", entry=70000, pct=0.15):
        # action 에 맞는 valid type 자동 채움 (validator 가 type 필수로 격상됨)
        type_value = "ADD" if action == "BUY" else "EXIT"
        return {
            "stock_code": code,
            "stock_name": "삼성전자",
            "action": action,
            "entry_price": entry,
            "chase_limit": entry + 500,
            "cancel_below": entry - 1000,
            "take_profit_price": entry * 1.10,
            "stop_loss_price": entry * 0.92,
            "position_pct": pct,
            "pre_market": False,
            "reason": "기술적 돌파",
            "type": type_value,
        }

    def _make_valid_watchlist(self, items=None):
        return {"watchlist": items or [self._make_valid_item()]}

    def test_valid_watchlist_passes(self):
        """유효한 워치리스트는 valid=True이어야 함"""
        result = self.validator.validate_watchlist_response(self._make_valid_watchlist())
        self.assertTrue(result.valid, f"유효한 워치리스트가 통과해야 함. 오류: {result.errors}")

    def test_more_than_8_items_error(self):
        """워치리스트 항목이 8개 초과이면 에러가 발생해야 함"""
        items = [self._make_valid_item(code=f"00593{i}") for i in range(9)]
        result = self.validator.validate_watchlist_response({"watchlist": items})
        self.assertFalse(result.valid, "8개 초과는 에러이어야 함")

    def test_missing_stock_code_error(self):
        """stock_code 없으면 에러가 발생해야 함"""
        item = self._make_valid_item()
        del item["stock_code"]
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "stock_code 없으면 에러이어야 함")

    def test_invalid_action_error(self):
        """BUY/SELL 외 action은 에러가 발생해야 함"""
        item = self._make_valid_item()
        item["action"] = "HOLD"
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "HOLD는 워치리스트 action으로 허용 안 됨")

    def test_entry_price_zero_error(self):
        """entry_price가 0이면 에러가 발생해야 함"""
        item = self._make_valid_item(entry=0)
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "entry_price=0은 에러이어야 함")

    def test_cancel_below_gte_entry_price_error(self):
        """cancel_below >= entry_price이면 에러가 발생해야 함"""
        item = self._make_valid_item(entry=70000)
        item["cancel_below"] = 71000  # >= entry_price
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "cancel_below >= entry_price이면 에러이어야 함")

    def test_stop_loss_above_entry_error(self):
        """stop_loss_price >= entry_price이면 에러가 발생해야 함"""
        item = self._make_valid_item(entry=70000)
        item["stop_loss_price"] = 71000  # >= entry_price
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "stop_loss >= entry이면 에러이어야 함")

    def test_take_profit_below_entry_clears_and_warns(self):
        """take_profit_price <= entry_price이면 경고하고 0으로 설정해야 함"""
        item = self._make_valid_item(entry=70000)
        item["take_profit_price"] = 68000  # <= entry_price
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertTrue(any("take_profit" in w for w in result.warnings),
                        "take_profit 경고가 발생해야 함")

    def test_position_pct_below_minimum_error(self):
        """BUY 항목의 position_pct < 0.05이면 에러가 발생해야 함"""
        item = self._make_valid_item(pct=0.03)
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "position_pct < 0.05는 에러이어야 함")

    def test_sell_position_pct_zero_is_valid(self):
        """SELL 항목의 position_pct=0.00은 허용되어야 함"""
        item = self._make_valid_item(action="SELL", pct=0.0)
        item["cancel_below"] = 0  # SELL에서 cancel_below 조건 다름
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        # SELL은 position_pct=0 허용
        position_errors = [e for e in result.errors if "position_pct" in e and "SELL" in e]
        self.assertEqual(len(position_errors), 0, "SELL position_pct=0은 에러가 아니어야 함")

    def test_total_position_pct_warning_when_over_80pct(self):
        """총 비중이 80% 초과 시 경고가 발생해야 함"""
        items = [self._make_valid_item(code=f"0059{i:02d}", pct=0.25) for i in range(4)]
        # 0.25 * 4 = 1.0 > 0.80
        result = self.validator.validate_watchlist_response({"watchlist": items})
        self.assertTrue(any("총 비중" in w or "현금" in w for w in result.warnings),
                        "총 비중 80% 초과 경고가 발생해야 함")

    def test_hallucination_check_with_known_codes(self):
        """known_codes에 없는 종목코드는 환각으로 탐지해야 함"""
        validator = ResponseValidator(known_stock_codes={"005930"})
        item = self._make_valid_item(code="999999")
        result = validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "미존재 종목코드는 환각으로 탐지되어야 함")

    def test_watchlist_not_list_returns_invalid(self):
        """watchlist가 리스트가 아니면 즉시 유효하지 않아야 함"""
        result = self.validator.validate_watchlist_response({"watchlist": "invalid"})
        self.assertFalse(result.valid, "watchlist가 리스트 아니면 유효하지 않아야 함")

    def test_cleaned_data_excludes_invalid_items(self):
        """에러가 있는 항목은 cleaned_data에서 제외되어야 함"""
        valid_item = self._make_valid_item("005930")
        invalid_item = self._make_valid_item("000660")
        invalid_item["entry_price"] = -1  # 유효하지 않음
        result = self.validator.validate_watchlist_response({"watchlist": [valid_item, invalid_item]})
        cleaned_codes = {item["stock_code"] for item in result.cleaned_data["watchlist"]}
        self.assertIn("005930", cleaned_codes, "유효한 항목은 cleaned_data에 포함되어야 함")
        self.assertNotIn("000660", cleaned_codes, "유효하지 않은 항목은 cleaned_data에서 제외되어야 함")

    def test_update_known_codes(self):
        """update_known_codes 호출 후 새 코드가 환각 체크에 반영되어야 함"""
        validator = ResponseValidator(known_stock_codes={"005930"})
        validator.update_known_codes({"005930", "000660"})
        item = self._make_valid_item(code="000660")  # 이제 유효한 코드
        result = validator.validate_watchlist_response({"watchlist": [item]})
        code_errors = [e for e in result.errors if "000660" in e and "미존재" in e]
        self.assertEqual(len(code_errors), 0, "update_known_codes 후 000660은 유효한 코드이어야 함")


class TestResponseValidatorWatchlistTypeColumn(unittest.TestCase):
    """validate_watchlist_response 의 type/sell_target_pct 검증 (Phase 4)"""

    def setUp(self):
        self.validator = ResponseValidator()

    def _make_item(self, code="005930", action="BUY", entry=70000, pct=0.15,
                   type_value=None, sell_target_pct=None):
        item = {
            "stock_code": code,
            "stock_name": "삼성전자",
            "action": action,
            "entry_price": entry,
            "chase_limit": entry + 500,
            "cancel_below": entry - 1000,
            "take_profit_price": entry * 1.10,
            "stop_loss_price": entry * 0.92,
            "position_pct": pct,
            "pre_market": False,
            "reason": "테스트",
        }
        if type_value is not None:
            item["type"] = type_value
        if sell_target_pct is not None:
            item["sell_target_pct"] = sell_target_pct
        return item

    def test_valid_types_pass(self):
        """type ∈ {ADD, REDUCE, EXIT} 는 valid"""
        cases = [
            ("ADD", "BUY", 0.15, None),
            ("REDUCE", "SELL", 0.0, 0.10),
            ("EXIT", "SELL", 0.0, None),
        ]
        for type_v, action, pct, sell_target in cases:
            with self.subTest(type=type_v):
                item = self._make_item(
                    action=action, pct=pct, type_value=type_v,
                    sell_target_pct=sell_target,
                )
                result = self.validator.validate_watchlist_response(
                    {"watchlist": [item]},
                )
                self.assertTrue(
                    result.valid,
                    f"type={type_v} 통과해야 함. errors={result.errors}",
                )

    def test_invalid_type_value_errors(self):
        """type 이 허용 집합 밖이면 errors"""
        for invalid in ("HOLD", "SWAP", "SKIP", "REDUCED", ""):
            with self.subTest(type=invalid):
                item = self._make_item(action="SELL", pct=0.0, type_value=invalid)
                result = self.validator.validate_watchlist_response(
                    {"watchlist": [item]},
                )
                self.assertFalse(
                    result.valid,
                    f"type={invalid!r} 는 errors. cleaned: {result}",
                )

    def test_reduce_requires_sell_target_pct_in_range(self):
        """REDUCE 는 sell_target_pct ∈ [0.0, 0.30] 필수"""
        # 누락 → errors
        item = self._make_item(action="SELL", pct=0.0, type_value="REDUCE")
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "sell_target_pct 누락 시 errors")

        # 범위 초과 → errors
        item = self._make_item(
            action="SELL", pct=0.0, type_value="REDUCE", sell_target_pct=0.40,
        )
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "sell_target_pct=0.40 errors")

        # 음수 → errors
        item = self._make_item(
            action="SELL", pct=0.0, type_value="REDUCE", sell_target_pct=-0.05,
        )
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "sell_target_pct=-0.05 errors")

        # 정상값 → valid
        item = self._make_item(
            action="SELL", pct=0.0, type_value="REDUCE", sell_target_pct=0.15,
        )
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertTrue(
            result.valid,
            f"REDUCE + sell_target_pct=0.15 valid. errors={result.errors}",
        )

    def test_exit_and_add_ignore_sell_target_pct(self):
        """EXIT/ADD 는 sell_target_pct 무시 (None 으로 정제)"""
        for type_v, action, pct in (("EXIT", "SELL", 0.0), ("ADD", "BUY", 0.20)):
            with self.subTest(type=type_v):
                item = self._make_item(
                    action=action, pct=pct, type_value=type_v,
                    sell_target_pct=0.50,  # 의미 없는 값
                )
                result = self.validator.validate_watchlist_response(
                    {"watchlist": [item]},
                )
                # errors 는 발생하지 않음 (warning 만)
                self.assertTrue(
                    result.valid,
                    f"type={type_v} sell_target_pct 무시. errors={result.errors}",
                )

    def test_type_missing_is_error(self):
        """type 키 자체가 누락된 항목은 errors (legacy 호환 종료, 매도 차단 사고 재발 방지)"""
        # _make_item 의 type_value=None 은 type 키를 아예 추가하지 않음
        item = self._make_item(action="SELL", pct=0.0)
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "type 누락 SELL 은 errors 여야 함")
        self.assertTrue(
            any("type 미설정" in e for e in result.errors),
            f"errors 에 'type 미설정' 메시지 포함 기대. errors={result.errors}",
        )
        # cleaned_items 에서도 제외
        self.assertEqual(
            len(result.cleaned_data["watchlist"]), 0,
            "type 누락 항목은 cleaned_items 에서 제외되어야 함",
        )

    def test_type_none_value_is_error(self):
        """type 키는 있으나 값이 None 인 항목도 errors"""
        item = self._make_item(action="SELL", pct=0.0)
        item["type"] = None  # 명시적 None
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid)
        self.assertTrue(any("type 미설정" in e for e in result.errors))

    def test_action_consistency_with_type(self):
        """REDUCE/EXIT 는 SELL, ADD 는 BUY 여야 함"""
        # REDUCE + BUY → errors
        item = self._make_item(
            action="BUY", pct=0.20, type_value="REDUCE", sell_target_pct=0.10,
        )
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "REDUCE + BUY 는 일관성 위반")

        # EXIT + BUY → errors
        item = self._make_item(
            action="BUY", pct=0.20, type_value="EXIT",
        )
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "EXIT + BUY 는 일관성 위반")

        # ADD + SELL → errors
        item = self._make_item(
            action="SELL", pct=0.0, type_value="ADD",
        )
        result = self.validator.validate_watchlist_response({"watchlist": [item]})
        self.assertFalse(result.valid, "ADD + SELL 은 일관성 위반")


if __name__ == "__main__":
    unittest.main()
