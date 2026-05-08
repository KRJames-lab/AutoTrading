"""agents/analysts/risk.py 의 target_cash_pct 클리핑 로직 테스트

테스트 대상:
  - _compute_cash_clip_bounds: 순수 함수 (앵커/레짐/설정값 → 허용 범위)
  - (후속) BUY 비례 축소 및 로깅은 통합 테스트에서 검증
"""
import unittest

from agents.analysts.risk import (
    _clip_buy_decisions,
    _compute_cash_clip_bounds,
    _compute_sell_proceeds,
)


class TestComputeCashClipBounds(unittest.TestCase):
    """_compute_cash_clip_bounds 순수 함수 테스트"""

    def test_returns_none_when_anchor_missing(self):
        """앵커 없음 → (None, None) bypass 신호"""
        lo, hi = _compute_cash_clip_bounds(
            anchor=None,
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertIsNone(lo)
        self.assertIsNone(hi)

    def test_regime_same_uses_narrow_bound(self):
        """레짐 유지 시 anchor ± max_change_pct"""
        lo, hi = _compute_cash_clip_bounds(
            anchor={"date": "2026-04-19", "target_cash_pct": 0.40, "market_regime": "횡보"},
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.30, places=5)
        self.assertAlmostEqual(hi, 0.50, places=5)

    def test_regime_shift_uses_wide_bound(self):
        """레짐 전환 시 anchor ± max_change_pct_regime_shift"""
        lo, hi = _compute_cash_clip_bounds(
            anchor={"date": "2026-04-19", "target_cash_pct": 0.40, "market_regime": "상승"},
            today_regime="하락",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.20, places=5)
        self.assertAlmostEqual(hi, 0.60, places=5)

    def test_upper_bound_clamps_to_one(self):
        """상한 1.0 초과 시 1.0 으로 클램프"""
        lo, hi = _compute_cash_clip_bounds(
            anchor={"date": "2026-04-19", "target_cash_pct": 0.95, "market_regime": "횡보"},
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.85, places=5)
        self.assertAlmostEqual(hi, 1.00, places=5)

    def test_lower_bound_clamps_to_zero(self):
        """하한 0.0 미만 시 0.0 으로 클램프"""
        lo, hi = _compute_cash_clip_bounds(
            anchor={"date": "2026-04-19", "target_cash_pct": 0.05, "market_regime": "횡보"},
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.00, places=5)
        self.assertAlmostEqual(hi, 0.15, places=5)

    def test_regime_shift_from_horizontal_to_up_uses_wide_bound(self):
        """횡보 → 상승 전환도 레짐 전환으로 판정"""
        lo, hi = _compute_cash_clip_bounds(
            anchor={"date": "2026-04-19", "target_cash_pct": 0.30, "market_regime": "횡보"},
            today_regime="상승",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.10, places=5)
        self.assertAlmostEqual(hi, 0.50, places=5)

    def test_real_case_4_16_to_4_17(self):
        """실사례: 4/16 앵커 40% 횡보 → 4/17 횡보 유지. 허용 범위 30~50%"""
        lo, hi = _compute_cash_clip_bounds(
            anchor={"date": "2026-04-16", "target_cash_pct": 0.40, "market_regime": "횡보"},
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.30)
        self.assertAlmostEqual(hi, 0.50)
        # LLM 원본값 15%는 30% 하한 밖 → 클리핑 발동 예상

    def test_real_case_4_17_to_4_20(self):
        """실사례: 4/17 앵커 30% 횡보 → 4/20 횡보 유지. 허용 범위 20~40%"""
        lo, hi = _compute_cash_clip_bounds(
            anchor={"date": "2026-04-17", "target_cash_pct": 0.30, "market_regime": "횡보"},
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.20)
        self.assertAlmostEqual(hi, 0.40)
        # LLM 원본값 42%는 40% 상한 밖 → 클리핑 발동 예상

    def test_anchor_missing_target_cash_pct_key_returns_none(self):
        """anchor 에 target_cash_pct 키가 없으면 (None, None) bypass. KeyError 방어."""
        anchor = {"date": "2026-04-19", "market_regime": "횡보"}  # target_cash_pct 누락
        lo, hi = _compute_cash_clip_bounds(
            anchor=anchor,
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertIsNone(lo)
        self.assertIsNone(hi)

    def test_anchor_target_cash_pct_is_none_returns_none(self):
        """anchor.target_cash_pct 값이 None 이면 (None, None) bypass."""
        anchor = {"date": "2026-04-19", "target_cash_pct": None, "market_regime": "횡보"}
        lo, hi = _compute_cash_clip_bounds(
            anchor=anchor,
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertIsNone(lo)
        self.assertIsNone(hi)

    def test_anchor_target_cash_pct_non_numeric_returns_none(self):
        """anchor.target_cash_pct 가 비수치 문자열이면 (None, None) bypass."""
        anchor = {"date": "2026-04-19", "target_cash_pct": "not_a_number", "market_regime": "횡보"}
        lo, hi = _compute_cash_clip_bounds(
            anchor=anchor,
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertIsNone(lo)
        self.assertIsNone(hi)


class TestClipBuyDecisions(unittest.TestCase):
    """_clip_buy_decisions: final_decisions 기반 BUY 비례 축소 순수 함수"""

    def _buy(self, code, pct, type_="ADD"):
        return {
            "type": type_,
            "stock_code": code,
            "stock_name": f"종목{code}",
            "position_pct": pct,
            "action": "BUY",
        }

    def _hold(self, code):
        return {
            "type": "HOLD",
            "stock_code": code,
            "stock_name": f"종목{code}",
            "action": "NONE",
        }

    def _reduce(self, code, pct):
        return {
            "type": "REDUCE",
            "stock_code": code,
            "stock_name": f"종목{code}",
            "position_pct": pct,
            "action": "SELL",
        }

    def test_bypass_when_bounds_none(self):
        """lo/hi 가 None 이면 bypass — decisions 원본 유지"""
        decisions = [self._buy("000660", 0.10)]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=10_000_000, total_asset=30_000_000, lo=None, hi=None,
        )
        self.assertEqual(adjusted, decisions)
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "bypass")

    def test_bypass_when_lo_greater_than_hi(self):
        """외부에서 lo > hi 로 잘못 주입 시 bypass (논리적 불가능 방어)"""
        decisions = [self._buy("000660", 0.10)]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=10_000_000, total_asset=30_000_000, lo=0.50, hi=0.30,
        )
        self.assertEqual(adjusted, decisions)
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "bypass")

    def test_pass_through_when_within_range(self):
        """projected_cash_pct 가 [lo, hi] 이내면 pass_through"""
        # total=30M, cash=15M (50%), BUY 0.10 → 3M 매수 → 12M 남음 = 40%
        decisions = [self._buy("000660", 0.10)]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=15_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertEqual(adjusted, decisions)
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "pass_through")

    def test_upper_overflow_no_auto_increase(self):
        """projected_cash_pct > hi (현금 과다) → BUY 증액 자동 금지 → pass-through"""
        # total=30M, cash=20M (67%), BUY 없음 → 20M 남음 = 67%
        decisions = [self._hold("000660")]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=20_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertEqual(adjusted, decisions)
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "upper_pass_through")

    def test_lower_overflow_proportional_shrink(self):
        """projected_cash_pct < lo (현금 부족) → BUY 비례 축소"""
        # total=30M, cash=15M (50%), BUY 0.30 → 9M 매수 → 6M 남음 = 20%
        # 허용 [30%, 50%] → 20% 하방 초과
        # 목표 buy_total = 15M - 0.30*30M = 6M → k = 6/9 ≈ 0.667
        # 조정된 position_pct = 0.30 * 0.667 = 0.20
        decisions = [self._buy("000660", 0.30)]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=15_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertTrue(info["applied"])
        self.assertEqual(info["reason"], "lower_clipped")
        self.assertAlmostEqual(adjusted[0]["position_pct"], 0.20, places=4)
        self.assertAlmostEqual(info["scale_factor"], 2 / 3, places=4)
        self.assertAlmostEqual(info["adjusted_projected_cash_pct"], 0.30, places=4)

    def test_lower_overflow_multiple_buys_shrunk_proportionally(self):
        """여러 BUY가 모두 같은 배율로 축소되어야 함"""
        # total=30M, cash=15M, BUY 0.20 + 0.20 = 0.40 → 12M 매수 → 3M 남음 = 10%
        # 허용 [30%, 50%] → 목표 buy_total = 15M - 9M = 6M → k = 6/12 = 0.5
        # 각 BUY → 0.10
        decisions = [self._buy("A", 0.20), self._buy("B", 0.20)]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=15_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertTrue(info["applied"])
        self.assertAlmostEqual(adjusted[0]["position_pct"], 0.10, places=4)
        self.assertAlmostEqual(adjusted[1]["position_pct"], 0.10, places=4)

    def test_non_buy_decisions_untouched(self):
        """HOLD·REDUCE·EXIT 는 축소 대상 아님"""
        decisions = [
            self._buy("A", 0.30),
            self._hold("B"),
            self._reduce("C", 0.05),
        ]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=15_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertTrue(info["applied"])
        # BUY만 축소, 나머지는 동일 dict (새 객체여도 같은 값)
        self.assertAlmostEqual(adjusted[0]["position_pct"], 0.20, places=4)
        self.assertEqual(adjusted[1]["type"], "HOLD")
        self.assertAlmostEqual(adjusted[2]["position_pct"], 0.05, places=4)

    def test_swap_add_side_included_in_buy_total(self):
        """SWAP 의 ADD 측 (position_pct 있음) 은 BUY 집합에 포함"""
        # SWAP with position_pct → ADD side
        swap_add = {"type": "SWAP", "stock_code": "A", "position_pct": 0.30, "action": "BUY"}
        # SWAP without position_pct → EXIT side
        swap_exit = {"type": "SWAP", "stock_code": "B", "action": "SELL"}
        decisions = [swap_add, swap_exit]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=15_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertTrue(info["applied"])
        self.assertAlmostEqual(adjusted[0]["position_pct"], 0.20, places=4)
        # EXIT side 는 그대로
        self.assertNotIn("position_pct", adjusted[1])

    def test_no_mutation_of_original_decisions(self):
        """원본 decisions 이 mutation 되지 않아야 함 (immutability)"""
        original_pct = 0.30
        decisions = [self._buy("A", original_pct)]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=15_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertEqual(decisions[0]["position_pct"], original_pct, "원본 불변 보장")

    def test_zero_total_asset_bypass(self):
        """total_asset 0 은 bypass (0 나눗셈 방어)"""
        decisions = [self._buy("A", 0.30)]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=0, total_asset=0, lo=0.30, hi=0.50,
        )
        self.assertEqual(adjusted, decisions)
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "bypass")

    def test_no_buy_in_decisions_when_lower_overflow(self):
        """하방 초과인데 매수 자체가 없으면 축소할 것이 없음 → pass_through"""
        # cash=5M, total=30M → 17% (하방 초과), BUY 0
        decisions = [self._hold("A"), self._reduce("B", 0.05)]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=5_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertEqual(adjusted, decisions)
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "lower_no_buy")

    def test_bool_position_pct_excluded_from_buy_total(self):
        """position_pct 가 bool(True/False) 로 들어오면 BUY 집계 제외 — bool은 int 서브클래스이지만 의미적으로 수치가 아님"""
        # LLM 환각으로 position_pct: True 반환되는 케이스 방어
        decisions = [
            {"type": "ADD", "stock_code": "A", "position_pct": True, "action": "BUY"},
            {"type": "ADD", "stock_code": "B", "position_pct": False, "action": "BUY"},
        ]
        # total=30M, cash=15M. bool 들어있을 때 buy_total=0이 되어야 (아니면 True=1 로 오인식)
        adjusted, info = _clip_buy_decisions(
            decisions, cash=15_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        # buy_total 0 → projected_cash_pct 50% → [30%, 50%] 경계 pass_through
        self.assertAlmostEqual(info["original_buy_total"], 0.0, places=5)
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "pass_through")

    def test_k_equals_zero_when_cash_below_lower_bound(self):
        """cash 가 이미 lo*total_asset 아래인 상태에서 BUY 요청 시 k=0 (전량 차단)"""
        # cash=6M (20%), total=30M, lo=30% → lo*total=9M > cash → target_buy = max(0, -3M) = 0
        # buy_total = 0.10*30M = 3M → k = 0 / 3M = 0
        decisions = [{"type": "ADD", "stock_code": "A", "position_pct": 0.10, "action": "BUY"}]
        adjusted, info = _clip_buy_decisions(
            decisions, cash=6_000_000, total_asset=30_000_000, lo=0.30, hi=0.50,
        )
        self.assertTrue(info["applied"])
        self.assertEqual(info["reason"], "lower_clipped")
        self.assertAlmostEqual(info["scale_factor"], 0.0, places=5)
        self.assertAlmostEqual(adjusted[0]["position_pct"], 0.0, places=5)

    # --- Phase 2: 매도 수익(REDUCE/EXIT/SWAP-EXIT) 반영 테스트 (holdings 파라미터) ---

    def test_sell_proceeds_allow_pass_through_that_was_previously_clipped(self):
        """매도 수익 덕분에 불필요하던 lower_clipped 가 pass_through 로 전환되는 시나리오"""
        # total=30M, cash=15M(50%), REDUCE A 10%→5%(매도 1.5M), ADD B 0.10(매수 3M)
        # A안(매도 미반영): projected = 15M - 3M = 12M = 40% → [30%, 50%] 이내 pass_through 이지만
        #                  매도 1.5M 을 반영하면 정확히는 13.5M = 45%
        # B안(매도 반영): effective cash = 15M + 1.5M = 16.5M → projected = 13.5M = 45% → pass_through
        holdings = [{"stock_code": "A", "current_price": 1_000_000, "quantity": 3}]  # 3M → 10%
        decisions = [
            {"type": "REDUCE", "stock_code": "A", "position_pct": 0.05, "action": "SELL"},
            {"type": "ADD", "stock_code": "B", "position_pct": 0.10, "action": "BUY"},
        ]
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=15_000_000,
            total_asset=30_000_000,
            lo=0.30, hi=0.50,
            holdings=holdings,
        )
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "pass_through")
        # 매도 반영된 projected (15M + 1.5M - 3M) / 30M = 45%
        self.assertAlmostEqual(info["original_projected_cash_pct"], 0.45, places=4)

    def test_sell_proceeds_lower_clip_uses_updated_cash_for_target_buy(self):
        """Q5 B안 검증: target_buy_total 계산에도 매도 수익이 반영되어야 함

        A안(재주입 안 함): target_buy = max(0, 5M - 9M) = 0 → k=0 전량 차단
        B안(재주입):       target_buy = max(0, 11M - 9M) = 2M → k=0.444 부분 매수
        """
        # total=30M, cash=5M(17%), REDUCE A 30%→10%(매도 6M), ADD B 0.15(매수 4.5M)
        holdings = [{"stock_code": "A", "current_price": 1_500_000, "quantity": 6}]  # 9M → 30%
        decisions = [
            {"type": "REDUCE", "stock_code": "A", "position_pct": 0.10, "action": "SELL"},
            {"type": "ADD", "stock_code": "B", "position_pct": 0.15, "action": "BUY"},
        ]
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=5_000_000,
            total_asset=30_000_000,
            lo=0.30, hi=0.50,
            holdings=holdings,
        )
        # effective_cash = 5M + 6M = 11M, buy = 4.5M, projected = 6.5M = 21.67% → 하방 초과
        self.assertTrue(info["applied"])
        self.assertEqual(info["reason"], "lower_clipped")
        # target_buy = 11M - 9M = 2M, k = 2M / 4.5M ≈ 0.444 (B안이면 > 0, A안이면 0)
        self.assertGreater(info["scale_factor"], 0.0, "B안: k > 0 이어야 함 (매도 수익 재주입)")
        self.assertAlmostEqual(info["scale_factor"], 2 / 4.5, places=3)
        # 조정 position_pct = 0.15 * 0.444 ≈ 0.0667
        buy = next(d for d in adjusted if d["stock_code"] == "B")
        self.assertAlmostEqual(buy["position_pct"], 0.15 * (2 / 4.5), places=4)
        # 조정 후 현금 비중 = lo = 30%
        self.assertAlmostEqual(info["adjusted_projected_cash_pct"], 0.30, places=4)

    def test_sell_proceeds_without_holdings_uses_zero_sell(self):
        """holdings=None 이면 매도 수익 0 → 기존 동작 (하위 호환)"""
        decisions = [
            {"type": "REDUCE", "stock_code": "A", "position_pct": 0.05, "action": "SELL"},
            {"type": "ADD", "stock_code": "B", "position_pct": 0.30, "action": "BUY"},
        ]
        # holdings=None 명시하지 않고 호출 → 기본값 None
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=15_000_000,
            total_asset=30_000_000,
            lo=0.30, hi=0.50,
        )
        # 매도 반영 안 된 기존 동작: projected = (15M - 9M)/30M = 20% → lower_clipped
        self.assertTrue(info["applied"])
        self.assertEqual(info["reason"], "lower_clipped")
        self.assertAlmostEqual(info["original_projected_cash_pct"], 0.20, places=4)

    # --- Phase 3: upper_pass_through 앵커 드리프트 방어 ---

    def test_upper_passthrough_caps_adjusted_at_hi(self):
        """upper_pass_through 시 adjusted_projected_cash_pct = min(projected, hi) 로 캡

        이 값이 다음날 앵커로 저장되므로 비정상 원본값(70%)이 아닌 hi(50%)가 기준이 됨.
        """
        # total=30M, cash=25M(83%), BUY 없음 → projected=83% > hi=50%
        decisions = [self._hold("A")]
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=25_000_000,
            total_asset=30_000_000,
            lo=0.30, hi=0.50,
        )
        self.assertEqual(info["reason"], "upper_pass_through")
        self.assertFalse(info["applied"])
        # adjusted 는 hi 로 캡
        self.assertAlmostEqual(info["adjusted_projected_cash_pct"], 0.50, places=4)

    def test_upper_passthrough_preserves_original_projected(self):
        """upper_pass_through 시 original_projected_cash_pct 는 원본 그대로 유지"""
        decisions = [self._hold("A")]
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=25_000_000,
            total_asset=30_000_000,
            lo=0.30, hi=0.50,
        )
        # original 은 LLM 의 원본 값 (캡 적용 전)
        self.assertAlmostEqual(info["original_projected_cash_pct"], 25 / 30, places=4)

    def test_pass_through_adjusted_equals_projected(self):
        """pass_through 경로에선 adjusted == projected (캡 미적용)"""
        # cash=15M(50%), BUY 0.10 → projected=40% → [30%, 50%] 경계 내
        decisions = [self._buy("A", 0.10)]
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=15_000_000,
            total_asset=30_000_000,
            lo=0.30, hi=0.50,
        )
        self.assertEqual(info["reason"], "pass_through")
        self.assertAlmostEqual(info["adjusted_projected_cash_pct"], 0.40, places=4)
        self.assertAlmostEqual(
            info["adjusted_projected_cash_pct"],
            info["original_projected_cash_pct"],
            places=4,
            msg="pass_through 에선 original == adjusted",
        )


class TestComputeSellProceeds(unittest.TestCase):
    """_compute_sell_proceeds: REDUCE/EXIT/SWAP-EXIT 매도 수익 합산 순수 함수"""

    def _holding(self, code, current_price=1_000_000, avg_price=900_000, quantity=3):
        return {
            "stock_code": code,
            "stock_name": f"종목{code}",
            "current_price": current_price,
            "avg_price": avg_price,
            "quantity": quantity,
        }

    def test_reduce_sells_difference_between_current_and_target(self):
        """REDUCE: 현재 20%, 목표 10% → 3M 매도 (total 30M)"""
        # current_pct = 1_200_000 * 5 / 30M = 0.20
        holdings = [self._holding("000660", current_price=1_200_000, quantity=5)]
        decisions = [
            {"type": "REDUCE", "stock_code": "000660", "position_pct": 0.10, "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        # 매도량 = (0.20 - 0.10) * 30M = 3M
        self.assertAlmostEqual(result, 3_000_000, places=0)

    def test_reduce_with_target_ge_current_returns_zero(self):
        """REDUCE: 목표 ≥ 현재 → 0 (Q1 — 증액은 매도 집합에서 제외)"""
        # current_pct = 900_000 * 3 / 30M = 0.09
        holdings = [self._holding("A", current_price=900_000, quantity=3)]
        decisions = [
            {"type": "REDUCE", "stock_code": "A", "position_pct": 0.20, "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        self.assertAlmostEqual(result, 0.0, places=0)

    def test_exit_sells_full_position(self):
        """EXIT: 전량 매도 = current_pct * total_asset"""
        # current_pct = 1_500_000 * 4 / 30M = 0.20
        holdings = [self._holding("B", current_price=1_500_000, quantity=4)]
        decisions = [
            {"type": "EXIT", "stock_code": "B", "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        self.assertAlmostEqual(result, 6_000_000, places=0)

    def test_swap_exit_side_without_position_pct_sells_full(self):
        """SWAP의 EXIT측(position_pct 없음) → 전량 매도"""
        holdings = [self._holding("C", current_price=2_000_000, quantity=2)]
        # SWAP EXIT측: position_pct 없음
        decisions = [
            {"type": "SWAP", "stock_code": "C", "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        # current_pct = 4M / 30M = 0.1333, 매도 = 4M
        self.assertAlmostEqual(result, 4_000_000, places=0)

    def test_unknown_stock_code_returns_zero(self):
        """holdings에 없는 종목 EXIT/REDUCE → 매도량 0 (Q2)"""
        holdings = [self._holding("REAL", quantity=3)]
        decisions = [
            {"type": "EXIT", "stock_code": "GHOST", "action": "SELL"},
            {"type": "REDUCE", "stock_code": "GHOST", "position_pct": 0.05, "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        self.assertAlmostEqual(result, 0.0, places=0)

    def test_hold_and_add_and_skip_not_counted(self):
        """HOLD/ADD/SKIP → 매도 집계 제외"""
        holdings = [
            self._holding("H", current_price=1_000_000, quantity=3),
            self._holding("A", current_price=500_000, quantity=2),
        ]
        decisions = [
            {"type": "HOLD", "stock_code": "H", "action": "NONE"},
            {"type": "ADD", "stock_code": "A", "position_pct": 0.05, "action": "BUY"},
            {"type": "SKIP", "stock_code": "X", "reason": "편입 보류"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        self.assertAlmostEqual(result, 0.0, places=0)

    def test_bool_position_pct_in_reduce_excluded(self):
        """REDUCE의 position_pct 가 bool (True/False) → 매도 집계 제외 (타입 방어)"""
        holdings = [self._holding("A", current_price=1_000_000, quantity=3)]
        decisions = [
            {"type": "REDUCE", "stock_code": "A", "position_pct": True, "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        # REDUCE + bool → 매도 로직 진입하면 안 됨 → 0
        self.assertAlmostEqual(result, 0.0, places=0)

    def test_none_holdings_returns_zero(self):
        """holdings=None → 0 (Q3 하위 호환 경로)"""
        decisions = [
            {"type": "EXIT", "stock_code": "A", "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, None, total_asset=30_000_000)
        self.assertAlmostEqual(result, 0.0, places=0)

    def test_duplicate_sell_decisions_capped_at_current_value(self):
        """같은 stock_code 에 REDUCE+EXIT 중복 시 보유 금액으로 cap (이중 계상 방지)"""
        # current_pct = 1_200_000 * 5 / 30M = 0.20 → 실보유 6M
        holdings = [self._holding("A", current_price=1_200_000, quantity=5)]
        decisions = [
            {"type": "REDUCE", "stock_code": "A", "position_pct": 0.10, "action": "SELL"},  # 3M 기여
            {"type": "EXIT", "stock_code": "A", "action": "SELL"},  # 6M 기여 → 합 9M
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        # cap = 실보유 6M (합 9M 이 아니라)
        self.assertAlmostEqual(result, 6_000_000, places=0)

    def test_reduce_with_negative_target_skipped(self):
        """REDUCE target_pct 가 음수이면 skip (환각 방어). 매도 수익 0."""
        holdings = [self._holding("A", current_price=1_000_000, quantity=6)]  # 6M = 20%
        decisions = [
            {"type": "REDUCE", "stock_code": "A", "position_pct": -0.05, "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        # 음수 target 방어 → 0 (정상 계산이면 (0.20 - (-0.05)) * 30M = 7.5M 과대 계상)
        self.assertAlmostEqual(result, 0.0, places=0)

    def test_swap_position_pct_zero_treated_as_exit_side(self):
        """SWAP position_pct=0 (정수 0) → EXIT 측으로 분류 → 전량 매도"""
        holdings = [self._holding("A", current_price=1_000_000, quantity=5)]  # 5M ≈ 16.67%
        decisions = [
            {"type": "SWAP", "stock_code": "A", "position_pct": 0, "action": "SELL"},
        ]
        result = _compute_sell_proceeds(decisions, holdings, total_asset=30_000_000)
        # position_pct=0 은 is_valid_buy_side=False → 전량 매도
        self.assertAlmostEqual(result, 5_000_000, places=0)


class TestGoldenRealCase(unittest.TestCase):
    """실사례 재현 골든 테스트: 2026-04-16 → 4/17 → 4/20 시나리오

    목적: 실제 기록된 연속 급변(40%→15%→42%) 이 클리핑으로 어떻게 억제되는지 검증
    """

    def test_golden_4_16_to_4_17_clipped(self):
        """4/16 앵커 40% 횡보 → 4/17 LLM 15% 요청 (BUY 과다) → 30%로 클리핑"""
        # Step 1: 허용 범위 계산 (레짐 유지)
        anchor = {"date": "2026-04-16", "target_cash_pct": 0.40, "market_regime": "횡보"}
        lo, hi = _compute_cash_clip_bounds(
            anchor=anchor,
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.30)
        self.assertAlmostEqual(hi, 0.50)

        # Step 2: LLM 이 공격적 매수 결정 (현금 15% 타겟 암시)
        # total=30M, cash=15M(50%), LLM ADD 0.35 → 10.5M 매수 → 4.5M 현금=15%
        decisions = [{
            "type": "ADD",
            "stock_code": "196170",
            "stock_name": "알테오젠",
            "position_pct": 0.35,
            "action": "BUY",
        }]
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=15_000_000,
            total_asset=30_000_000,
            lo=lo, hi=hi,
        )

        # Step 3: 클리핑 발동 확인 - BUY 축소되어 현금 30%로 보정
        self.assertTrue(info["applied"])
        self.assertEqual(info["reason"], "lower_clipped")
        self.assertAlmostEqual(info["adjusted_projected_cash_pct"], 0.30, places=4)
        # 목표 매수 = 15M - 0.30*30M = 6M → k = 6/10.5 ≈ 0.571
        # 조정 position_pct = 0.35 * 0.571 ≈ 0.20
        self.assertAlmostEqual(adjusted[0]["position_pct"], 0.20, places=3)

    def test_golden_4_17_to_4_20_upper_passthrough(self):
        """4/17 앵커 30% (클리핑 후) → 4/20 LLM 42% 요청 (현금 과다) → pass-through

        하방 초과가 아니므로 자동 BUY 증액은 하지 않음.
        Q3 결정에 따른 비대칭 동작 (현금 과다는 허용, 현금 부족만 축소).
        """
        anchor = {"date": "2026-04-17", "target_cash_pct": 0.30, "market_regime": "횡보"}
        lo, hi = _compute_cash_clip_bounds(
            anchor=anchor,
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertAlmostEqual(lo, 0.20)
        self.assertAlmostEqual(hi, 0.40)

        # 현재 현금 12.6M (42%), 매도 중심 결정 → BUY 적음
        decisions = [
            {"type": "REDUCE", "stock_code": "000660", "position_pct": 0.09, "action": "SELL"},
            {"type": "REDUCE", "stock_code": "105560", "position_pct": 0.08, "action": "SELL"},
            {"type": "ADD", "stock_code": "207940", "position_pct": 0.13, "action": "BUY"},
        ]
        # total=30M, cash=12.6M, BUY 0.13*30M=3.9M → projected 8.7M=29%
        # 29% 는 [20%, 40%] 이내 → pass-through
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=12_600_000,
            total_asset=30_000_000,
            lo=lo, hi=hi,
        )
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "pass_through")

    def test_golden_regime_shift_widens_bound(self):
        """상승 레짐 → 하락 레짐 전환 시 ±20%p 완화 적용"""
        anchor = {"date": "2026-04-19", "target_cash_pct": 0.15, "market_regime": "상승"}
        lo, hi = _compute_cash_clip_bounds(
            anchor=anchor,
            today_regime="하락",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        # 상승 시 15% → 하락 전환 → 최대 35%까지 허용 (방어적 포지션 증대 가능)
        self.assertAlmostEqual(lo, 0.00)  # 하한 클램프
        self.assertAlmostEqual(hi, 0.35)

    def test_golden_bootstrap_first_run(self):
        """최초 실행 (앵커 없음) → bypass. 클리핑 제약 없이 LLM 결정 그대로 통과"""
        lo, hi = _compute_cash_clip_bounds(
            anchor=None,
            today_regime="횡보",
            max_change_pct=0.10,
            max_change_pct_regime_shift=0.20,
        )
        self.assertIsNone(lo)
        self.assertIsNone(hi)

        decisions = [{"type": "ADD", "position_pct": 0.30, "action": "BUY"}]
        adjusted, info = _clip_buy_decisions(
            decisions=decisions,
            cash=15_000_000, total_asset=30_000_000,
            lo=lo, hi=hi,
        )
        self.assertEqual(adjusted, decisions)
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "bypass")


if __name__ == "__main__":
    unittest.main()
