"""risk.py 의 코드 보존 정책 테스트.

매니저(LLM)가 출력한 decisions 의 type/position_pct 정보가 LLM
환각으로 변형되지 않도록 코드가 직접 final_decisions 를 합성하는
정책을 검증한다.

테스트 대상:
  - _normalize_swap_decisions: SWAP → EXIT/ADD 정규화
  - _build_final_decisions: 매니저 decisions + LLM adjustments → final_decisions
"""
import unittest

from agents.analysts.risk import (
    _build_final_decisions,
    _normalize_swap_decisions,
)


class TestNormalizeSwapDecisions(unittest.TestCase):
    """SWAP 을 EXIT/ADD 로 정규화하는 순수 함수"""

    def test_swap_sell_side_becomes_exit(self):
        """SWAP 의 매도측 (position_pct 없음/0) → EXIT"""
        decisions = [
            {"type": "SWAP", "stock_code": "068270", "stock_name": "셀트리온"},
            {"type": "SWAP", "stock_code": "207940", "stock_name": "삼성바이오", "position_pct": 0},
        ]
        normalized = _normalize_swap_decisions(decisions)
        self.assertEqual(normalized[0]["type"], "EXIT")
        self.assertEqual(normalized[1]["type"], "EXIT")
        self.assertEqual(normalized[0]["stock_code"], "068270")
        self.assertEqual(normalized[1]["stock_code"], "207940")

    def test_swap_buy_side_becomes_add(self):
        """SWAP 의 매수측 (position_pct > 0) → ADD"""
        decisions = [
            {"type": "SWAP", "stock_code": "042700", "stock_name": "한미반도체",
             "position_pct": 0.20},
        ]
        normalized = _normalize_swap_decisions(decisions)
        self.assertEqual(normalized[0]["type"], "ADD")
        self.assertEqual(normalized[0]["position_pct"], 0.20)

    def test_non_swap_types_passed_through(self):
        """SWAP 이 아니면 그대로 통과"""
        decisions = [
            {"type": "REDUCE", "stock_code": "001", "position_pct": 0.15},
            {"type": "EXIT", "stock_code": "002"},
            {"type": "ADD", "stock_code": "003", "position_pct": 0.10},
            {"type": "HOLD", "stock_code": "004"},
            {"type": "SKIP", "stock_code": "005"},
        ]
        normalized = _normalize_swap_decisions(decisions)
        types = [d["type"] for d in normalized]
        self.assertEqual(types, ["REDUCE", "EXIT", "ADD", "HOLD", "SKIP"])

    def test_swap_does_not_mutate_input(self):
        """원본 decisions 리스트/딕트는 변형되지 않아야 함"""
        decisions = [
            {"type": "SWAP", "stock_code": "068270"},
        ]
        original_type = decisions[0]["type"]
        _normalize_swap_decisions(decisions)
        self.assertEqual(decisions[0]["type"], original_type)


class TestBuildFinalDecisions(unittest.TestCase):
    """매니저 decisions + LLM adjustments → final_decisions 합성"""

    def test_manager_type_preserved_against_llm_hallucination(self):
        """LLM adjustments 가 type 을 변형하려 해도 매니저 type 우선"""
        manager_decisions = [
            {"type": "REDUCE", "stock_code": "068270", "stock_name": "셀트리온",
             "position_pct": 0.15},
        ]
        # LLM 환각: type 을 EXIT 으로 변경 시도, position_pct 도 0 으로 시도
        llm_adjustments = [
            {"stock_code": "068270", "type": "EXIT", "adjusted_pct": 0.0,
             "reason": "환각 변형"},
        ]
        final = _build_final_decisions(manager_decisions, llm_adjustments)

        # 매니저 type 우선
        self.assertEqual(final[0]["type"], "REDUCE")
        # adjusted_pct 가 LLM 의 0.0 이지만, 매니저 type 이 REDUCE 라 의도된 조정만 적용
        # (position_pct 는 잔존 목표 비중이므로 LLM adjustments 가 합리적이면 적용됨)
        self.assertEqual(final[0]["stock_code"], "068270")

    def test_action_derived_from_type(self):
        """action 은 type 으로부터 코드가 결정 (LLM 위임 X)"""
        manager_decisions = [
            {"type": "REDUCE", "stock_code": "001", "position_pct": 0.15},
            {"type": "EXIT",   "stock_code": "002"},
            {"type": "ADD",    "stock_code": "003", "position_pct": 0.10},
            {"type": "HOLD",   "stock_code": "004"},
            {"type": "SKIP",   "stock_code": "005"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments=[])
        actions = {d["stock_code"]: d.get("action") for d in final}
        self.assertEqual(actions["001"], "SELL")
        self.assertEqual(actions["002"], "SELL")
        self.assertEqual(actions["003"], "BUY")
        self.assertEqual(actions["004"], "NONE")
        self.assertEqual(actions["005"], "NONE")

    def test_adjustments_apply_to_position_pct(self):
        """LLM 이 합리적 adjustments 출력 → 매니저 position_pct 가 조정됨"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "042700", "position_pct": 0.20},
        ]
        adjustments = [
            {"stock_code": "042700", "adjusted_pct": 0.10, "reason": "리스크 조정"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        self.assertEqual(final[0]["position_pct"], 0.10)
        self.assertEqual(final[0]["type"], "ADD")  # type 은 그대로

    def test_adjustments_unknown_stock_code_ignored(self):
        """LLM adjustments 가 매니저 결정에 없는 stock_code 출력 → 무시"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "042700", "position_pct": 0.20},
        ]
        adjustments = [
            {"stock_code": "999999", "adjusted_pct": 0.10},  # 매니저에 없음
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        # 매니저 결정만 그대로
        self.assertEqual(len(final), 1)
        self.assertEqual(final[0]["stock_code"], "042700")
        self.assertEqual(final[0]["position_pct"], 0.20)

    def test_swap_normalized_inside_build(self):
        """SWAP 은 _build_final_decisions 진입 전 정규화되어야 함"""
        # SWAP 입력은 _normalize_swap_decisions 거친 후 _build_final_decisions 로
        # 들어가야 한다. 즉, 정규화 안 된 SWAP 이 들어오면 type 그대로 (정규화 책임은
        # 호출자가 _normalize_swap_decisions 를 먼저 호출).
        manager_decisions = _normalize_swap_decisions([
            {"type": "SWAP", "stock_code": "001", "stock_name": "A"},
            {"type": "SWAP", "stock_code": "002", "position_pct": 0.20},
        ])
        final = _build_final_decisions(manager_decisions, adjustments=[])
        types = {d["stock_code"]: d["type"] for d in final}
        actions = {d["stock_code"]: d.get("action") for d in final}
        self.assertEqual(types["001"], "EXIT")
        self.assertEqual(types["002"], "ADD")
        self.assertEqual(actions["001"], "SELL")
        self.assertEqual(actions["002"], "BUY")


if __name__ == "__main__":
    unittest.main()
