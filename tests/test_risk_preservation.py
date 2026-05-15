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
    _resolve_same_code_conflicts,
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


class TestResolveSameCodeConflicts(unittest.TestCase):
    """SWAP 양측 같은 stock_code 충돌 해결 (옵션 B: EXIT 우선)"""

    def test_same_code_exit_and_add_keeps_exit_only(self):
        """같은 stock_code 의 EXIT+ADD → EXIT 만 살아남고 ADD 제거"""
        decisions = _normalize_swap_decisions([
            {"type": "SWAP", "stock_code": "068270", "stock_name": "셀트리온"},
            {"type": "SWAP", "stock_code": "068270", "position_pct": 0.20},
        ])
        resolved = _resolve_same_code_conflicts(decisions)
        types = [d["type"] for d in resolved]
        self.assertEqual(types, ["EXIT"])
        self.assertEqual(resolved[0]["stock_code"], "068270")

    def test_different_codes_pass_through(self):
        """서로 다른 stock_code 의 EXIT/ADD 는 그대로 통과 (정상 SWAP)"""
        decisions = [
            {"type": "EXIT", "stock_code": "068270"},
            {"type": "ADD",  "stock_code": "042700", "position_pct": 0.20},
        ]
        resolved = _resolve_same_code_conflicts(decisions)
        self.assertEqual(len(resolved), 2)
        codes = {d["stock_code"] for d in resolved}
        self.assertEqual(codes, {"068270", "042700"})

    def test_no_exit_no_conflict(self):
        """EXIT 가 없으면 ADD 는 모두 통과 (정상)"""
        decisions = [
            {"type": "ADD", "stock_code": "042700", "position_pct": 0.20},
            {"type": "ADD", "stock_code": "068270", "position_pct": 0.10},
        ]
        resolved = _resolve_same_code_conflicts(decisions)
        self.assertEqual(len(resolved), 2)

    def test_same_code_exit_and_reduce_removes_reduce(self):
        """같은 stock_code 의 EXIT+REDUCE → EXIT 만 살아남고 REDUCE 제거.

        이유: watchlist 테이블에 UNIQUE(date, stock_code) 제약이 있어
        같은 종목에 두 행 INSERT 시 IntegrityError → save_watchlist 전체 롤백.
        EXIT(전량 청산)이 REDUCE(부분 매도)보다 강한 신호이므로 EXIT 우선.
        """
        decisions = [
            {"type": "EXIT", "stock_code": "068270", "stock_name": "셀트리온"},
            {"type": "REDUCE", "stock_code": "068270",
             "stock_name": "셀트리온", "position_pct": 0.10},
        ]
        resolved = _resolve_same_code_conflicts(decisions)
        types = [d["type"] for d in resolved]
        self.assertEqual(types, ["EXIT"],
                         f"EXIT 만 남아야 함, REDUCE 제거 (got {types})")
        self.assertEqual(resolved[0]["stock_code"], "068270")

    def test_same_code_reduce_and_add_keeps_reduce_only(self):
        """같은 stock_code 의 REDUCE+ADD → REDUCE 만 살아남고 ADD 제거.

        피라미딩 도입 후 발생 가능한 모순 케이스: 매니저가 같은 종목에
        REDUCE(비중 축소)와 ADD(피라미딩, 비중 확대)를 동시 출력. 의도가 정반대이므로
        REDUCE 우선 (매도 신호 보존) + 다음 사이클에 매니저가 새 상황에서 ADD 재결정.
        """
        decisions = [
            {"type": "REDUCE", "stock_code": "068270",
             "stock_name": "셀트리온", "position_pct": 0.10},
            {"type": "ADD", "stock_code": "068270",
             "stock_name": "셀트리온", "position_pct": 0.25},
        ]
        resolved = _resolve_same_code_conflicts(decisions)
        types = [d["type"] for d in resolved]
        self.assertEqual(types, ["REDUCE"],
                         f"REDUCE 만 남아야 함 (got {types})")
        self.assertEqual(resolved[0]["stock_code"], "068270")

    def test_reduce_different_code_add_passes_through(self):
        """서로 다른 stock_code 의 REDUCE+ADD 는 그대로 통과 (정상 케이스)"""
        decisions = [
            {"type": "REDUCE", "stock_code": "068270", "position_pct": 0.10},
            {"type": "ADD", "stock_code": "042700", "position_pct": 0.20},
        ]
        resolved = _resolve_same_code_conflicts(decisions)
        self.assertEqual(len(resolved), 2)
        codes = {d["stock_code"] for d in resolved}
        self.assertEqual(codes, {"068270", "042700"})

    def test_exit_and_reduce_and_add_keeps_only_exit(self):
        """EXIT + REDUCE + ADD 같은 종목 → EXIT 만 유지 (REDUCE, ADD 모두 제거).

        새 정책: EXIT+REDUCE 동일 코드 시 REDUCE 제거(UNIQUE 위반 방지),
        그 다음 EXIT(매도) + ADD 충돌로 ADD 제거. 결과적으로 EXIT 만 남음.
        """
        decisions = [
            {"type": "EXIT", "stock_code": "068270"},
            {"type": "REDUCE", "stock_code": "068270", "position_pct": 0.05},
            {"type": "ADD", "stock_code": "068270", "position_pct": 0.20},
        ]
        resolved = _resolve_same_code_conflicts(decisions)
        types = [d["type"] for d in resolved]
        self.assertEqual(types, ["EXIT"],
                         f"EXIT 만 남아야 함, REDUCE+ADD 모두 제거 (got {types})")


class TestBuildFinalDecisionsTypeRestriction(unittest.TestCase):
    """adjustments 는 ADD type 에만 적용 (REDUCE/EXIT/HOLD/SKIP 는 매니저 결정 보존)"""

    def test_reduce_ignores_adjustments(self):
        """REDUCE 의 잔존 목표 비중은 LLM adjusted_pct 로 덮어쓰지 않음"""
        manager_decisions = [
            {"type": "REDUCE", "stock_code": "068270", "position_pct": 0.05},
        ]
        adjustments = [
            {"stock_code": "068270", "adjusted_pct": 0.10, "reason": "LLM 변형 시도"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        # 매니저 원본 잔존 목표 0.05 유지 (LLM 0.10 무시)
        self.assertAlmostEqual(final[0]["position_pct"], 0.05)

    def test_exit_ignores_adjustments(self):
        """EXIT 는 adjustments 대상 아님 — position_pct 가 매니저에 없으면 item 에도 없음"""
        manager_decisions = [
            {"type": "EXIT", "stock_code": "068270"},
        ]
        adjustments = [
            {"stock_code": "068270", "adjusted_pct": 0.10},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        self.assertNotIn("position_pct", final[0])

    def test_add_applies_adjustments(self):
        """ADD 는 adjustments 적용 — LLM adjusted_pct 가 매니저 비중을 덮어씀"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "042700", "position_pct": 0.20},
        ]
        adjustments = [
            {"stock_code": "042700", "adjusted_pct": 0.10, "reason": "리스크 조정"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        self.assertAlmostEqual(final[0]["position_pct"], 0.10)


class TestBuildFinalDecisionsZeroAdjustmentGuard(unittest.TestCase):
    """LLM 이 adjusted_pct ≤ 0 으로 'ADD 보류' 권고한 케이스 처리.

    Why: 5/15 셀트리온 사고 — LLM 이 일일 한도 위반 방지 의도로 adjusted_pct=0 권고.
         시스템이 BUY action + position_pct=0 을 final_decisions 에 그대로 통과시키면
         strategy 가 watchlist 에 0 비중으로 주입 → response_validator 가 0.05~0.30
         범위 위반으로 워치리스트 통째 reject → 정상 항목까지 매수 시도 실패.
         메모리 #18 (qty=0 영구 상태 → EXPIRED) 의 동형: '의도적 0' 은 명시적 제외.
    """

    def test_add_with_zero_adjusted_pct_excluded(self):
        """adjusted_pct=0 ADD → final_decisions 에서 제외"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "068270", "stock_name": "셀트리온",
             "position_pct": 0.15},
        ]
        adjustments = [
            {"stock_code": "068270", "adjusted_pct": 0.0,
             "reason": "일일 현금 변화 한도 위반 방지 — 추가 매수 여력 0%"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        codes = [d.get("stock_code") for d in final]
        self.assertNotIn("068270", codes,
            "adjusted_pct=0 ADD 가 final_decisions 에 남으면 strategy → "
            "response_validator 가 0.05~0.30 범위 위반으로 워치리스트 통째 reject")

    def test_add_with_negative_adjusted_pct_excluded(self):
        """adjusted_pct<0 (LLM 환각/오타) ADD → 방어적 제외"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "068270", "position_pct": 0.15},
        ]
        adjustments = [
            {"stock_code": "068270", "adjusted_pct": -0.05,
             "reason": "음수 환각"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        codes = [d.get("stock_code") for d in final]
        self.assertNotIn("068270", codes)

    def test_add_with_positive_adjusted_pct_kept(self):
        """adjusted_pct > 0 ADD 는 정상 통과 (회귀 방지)"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "068270", "position_pct": 0.15},
        ]
        adjustments = [
            {"stock_code": "068270", "adjusted_pct": 0.10, "reason": "축소"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        codes = [d.get("stock_code") for d in final]
        self.assertIn("068270", codes,
            "정상 adjusted_pct=0.10 까지 제외되면 과도 차단")
        item = next(d for d in final if d.get("stock_code") == "068270")
        self.assertAlmostEqual(item["position_pct"], 0.10)

    def test_zero_guard_does_not_affect_reduce_adjustments(self):
        """REDUCE 는 adjustments 무시 정책이라 adjusted_pct=0 가드 영향 받지 않음"""
        manager_decisions = [
            {"type": "REDUCE", "stock_code": "068270", "position_pct": 0.05},
        ]
        adjustments = [
            {"stock_code": "068270", "adjusted_pct": 0.0, "reason": "환각"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        # REDUCE 는 매니저 원본 0.05 유지 (제외되면 안 됨)
        self.assertEqual(len(final), 1)
        self.assertEqual(final[0]["type"], "REDUCE")
        self.assertAlmostEqual(final[0]["position_pct"], 0.05)

    def test_other_normal_adds_preserved_when_one_zero_excluded(self):
        """ADD 중 한 종목만 adjusted_pct=0 → 그 종목만 제외, 나머지는 정상 통과.

        5/15 잠재 폭탄 시나리오 (validator 통째 reject 회피).
        """
        manager_decisions = [
            {"type": "ADD", "stock_code": "068270", "position_pct": 0.15},
            {"type": "ADD", "stock_code": "207940", "position_pct": 0.20},
        ]
        adjustments = [
            {"stock_code": "068270", "adjusted_pct": 0.0, "reason": "보류"},
            {"stock_code": "207940", "adjusted_pct": 0.15, "reason": "축소"},
        ]
        final = _build_final_decisions(manager_decisions, adjustments)
        codes = [d.get("stock_code") for d in final]
        self.assertNotIn("068270", codes)
        self.assertIn("207940", codes)
        item = next(d for d in final if d.get("stock_code") == "207940")
        self.assertAlmostEqual(item["position_pct"], 0.15)


if __name__ == "__main__":
    unittest.main()
