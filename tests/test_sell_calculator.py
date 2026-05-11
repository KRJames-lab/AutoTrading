"""sell_calculator.compute_sell_amount 단위 테스트.

risk.py:_compute_sell_proceeds와 trading.py:_calc_quantity가 동일한
공식을 공유하도록 추출된 순수 함수의 동작을 검증한다.
"""
import unittest

from core.sell_calculator import compute_sell_amount


class TestComputeSellAmount(unittest.TestCase):

    def test_exit_returns_full_position_value(self):
        """EXIT: current_pct × total_asset (전량 매도 금액)"""
        amount = compute_sell_amount(
            decision_type="EXIT",
            sell_target_pct=None,
            position_pct=None,
            current_pct=0.20,
            total_asset=30_000_000,
        )
        self.assertAlmostEqual(amount, 6_000_000.0)

    def test_reduce_returns_diff_amount(self):
        """REDUCE: max(0, current - target) × total_asset"""
        amount = compute_sell_amount(
            decision_type="REDUCE",
            sell_target_pct=0.15,
            position_pct=None,
            current_pct=0.25,
            total_asset=30_000_000,
        )
        self.assertAlmostEqual(amount, 3_000_000.0)

    def test_reduce_zero_target_equals_full_exit(self):
        """REDUCE에서 sell_target_pct=0이면 전량과 동형"""
        amount = compute_sell_amount(
            decision_type="REDUCE",
            sell_target_pct=0.0,
            position_pct=None,
            current_pct=0.20,
            total_asset=30_000_000,
        )
        self.assertAlmostEqual(amount, 6_000_000.0)

    def test_reduce_target_ge_current_returns_zero(self):
        """잔존 목표 ≥ 현재 비중이면 매도할 양 없음"""
        amount_eq = compute_sell_amount(
            decision_type="REDUCE",
            sell_target_pct=0.20,
            position_pct=None,
            current_pct=0.20,
            total_asset=30_000_000,
        )
        amount_gt = compute_sell_amount(
            decision_type="REDUCE",
            sell_target_pct=0.30,
            position_pct=None,
            current_pct=0.20,
            total_asset=30_000_000,
        )
        self.assertEqual(amount_eq, 0.0)
        self.assertEqual(amount_gt, 0.0)

    def test_reduce_invalid_target_returns_zero(self):
        """REDUCE의 sell_target_pct가 None/bool/음수/문자열이면 0"""
        cases = [None, True, False, -0.05, "0.15"]
        for invalid in cases:
            with self.subTest(invalid=invalid):
                amount = compute_sell_amount(
                    decision_type="REDUCE",
                    sell_target_pct=invalid,
                    position_pct=None,
                    current_pct=0.25,
                    total_asset=30_000_000,
                )
                self.assertEqual(amount, 0.0)

    def test_swap_buy_side_returns_zero(self):
        """SWAP의 매수측(position_pct > 0)은 매도 아님 → 0"""
        amount = compute_sell_amount(
            decision_type="SWAP",
            sell_target_pct=None,
            position_pct=0.20,
            current_pct=0.10,
            total_asset=30_000_000,
        )
        self.assertEqual(amount, 0.0)

    def test_swap_sell_side_returns_full(self):
        """SWAP의 매도측(position_pct None/0)은 전량 매도"""
        for pos_pct in (None, 0, 0.0):
            with self.subTest(position_pct=pos_pct):
                amount = compute_sell_amount(
                    decision_type="SWAP",
                    sell_target_pct=None,
                    position_pct=pos_pct,
                    current_pct=0.20,
                    total_asset=30_000_000,
                )
                self.assertAlmostEqual(amount, 6_000_000.0)

    def test_invalid_inputs_return_zero(self):
        """total_asset ≤ 0, current_pct ≤ 0, 알 수 없는 type → 0"""
        # total_asset <= 0
        self.assertEqual(
            compute_sell_amount("EXIT", None, None, 0.20, 0),
            0.0,
        )
        self.assertEqual(
            compute_sell_amount("EXIT", None, None, 0.20, -1),
            0.0,
        )
        # current_pct <= 0
        self.assertEqual(
            compute_sell_amount("EXIT", None, None, 0.0, 30_000_000),
            0.0,
        )
        self.assertEqual(
            compute_sell_amount("EXIT", None, None, -0.1, 30_000_000),
            0.0,
        )
        # 알 수 없는 type
        for unknown in ("HOLD", "ADD", "", None):
            with self.subTest(decision_type=unknown):
                amount = compute_sell_amount(
                    decision_type=unknown,
                    sell_target_pct=None,
                    position_pct=None,
                    current_pct=0.20,
                    total_asset=30_000_000,
                )
                self.assertEqual(amount, 0.0)


if __name__ == "__main__":
    unittest.main()
