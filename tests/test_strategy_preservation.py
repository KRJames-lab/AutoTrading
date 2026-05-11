"""strategy.py 의 코드 보존 정책 테스트.

매니저 → 리스크 → 전략 흐름에서 type/sell_target_pct 가 LLM 변형 없이
watchlist 까지 보존되는지 검증한다.

V1 (코드 보존): risk.py 가 final_decisions 의 type/action 을 합성한다.
V3 (정정): strategy.py 의 prompt 빌드부에서 type 키만 제거하고 dump.
V4-B: LLM 응답에 매니저 actionable 종목이 누락되면 success=False (당일 매매 취소).
"""
import unittest
from unittest.mock import MagicMock

from agents.analysts.strategy import StrategyAgent
from agents.base import AgentResult


def _make_strategy_agent(llm_response: dict):
    """LLM 응답을 mock 한 StrategyAgent 인스턴스 생성"""
    agent = object.__new__(StrategyAgent)
    agent._model = "sonnet"
    agent._kis = None  # KIS API 사용 안 함 (cached_prices 로 대체)
    agent._db = MagicMock()
    agent._db.get_daily_summary.return_value = {
        "total_asset": 30_000_000, "cash": 10_000_000,
    }
    agent._db.get_state.return_value = ""
    agent._db.save_agent_report = MagicMock()
    agent._claude = MagicMock()
    agent._claude.set_caller = MagicMock()
    agent._claude.ask_json.return_value = llm_response
    return agent


def _make_risk_result(final_decisions, market_regime="횡보"):
    return AgentResult(
        agent_name="리스크 에이전트",
        success=True,
        data={
            "approved": True,
            "risk_score": 3,
            "market_regime": market_regime,
            "final_decisions": final_decisions,
        },
        summary="테스트용",
    )


def _cached_prices_for(decisions):
    return {
        d["stock_code"]: {"price": 200_000, "change_pct": 0.0, "volume": 100_000}
        for d in decisions
    }


class TestStrategyCodePreservation(unittest.TestCase):

    def test_preserves_reduce_type_and_sell_target_pct(self):
        """REDUCE 결정이 watchlist 에 type=REDUCE, sell_target_pct=0.15 로 보존"""
        manager_decisions = [
            {"type": "REDUCE", "stock_code": "068270", "stock_name": "셀트리온",
             "position_pct": 0.15, "action": "SELL"},
        ]
        # LLM 환각: position_pct 를 0.08 로 잘못 채움 (오늘 셀트리온 사고 재현)
        llm_response = {
            "orders": [{
                "stock_code": "068270", "stock_name": "셀트리온",
                "action": "SELL", "position_pct": 0.08,
                "entry_price": 199_600, "chase_limit": 192_000,
                "cancel_below": 190_000, "stop_loss_price": 169_660,
                "pre_market": False, "reason": "REDUCE 결정에 따라 비중 8% 매도",
            }],
        }
        agent = _make_strategy_agent(llm_response)
        result = agent.create_orders(
            _make_risk_result(manager_decisions),
            cached_prices=_cached_prices_for(manager_decisions),
        )
        self.assertTrue(result.success)
        wl = result.data["watchlist"]
        self.assertEqual(len(wl), 1)
        self.assertEqual(wl[0]["type"], "REDUCE", "매니저 type 보존")
        self.assertEqual(wl[0]["sell_target_pct"], 0.15, "매니저 잔존 목표 보존")
        self.assertEqual(wl[0]["action"], "SELL")

    def test_preserves_exit_type_with_null_sell_target(self):
        """EXIT 결정 → type=EXIT, sell_target_pct=None"""
        manager_decisions = [
            {"type": "EXIT", "stock_code": "207940", "stock_name": "삼성바이오",
             "action": "SELL"},
        ]
        llm_response = {
            "orders": [{
                "stock_code": "207940", "stock_name": "삼성바이오",
                "action": "SELL", "entry_price": 1_510_000,
                "chase_limit": 1_540_000, "cancel_below": 1_450_000,
                "stop_loss_price": 1_283_500, "pre_market": False,
                "reason": "EXIT 청산",
            }],
        }
        agent = _make_strategy_agent(llm_response)
        result = agent.create_orders(
            _make_risk_result(manager_decisions),
            cached_prices=_cached_prices_for(manager_decisions),
        )
        self.assertTrue(result.success)
        wl = result.data["watchlist"]
        self.assertEqual(wl[0]["type"], "EXIT")
        self.assertIsNone(wl[0]["sell_target_pct"])

    def test_preserves_add_type_with_manager_position_pct(self):
        """ADD 결정 → type=ADD, position_pct=매니저 값, sell_target_pct=None"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "042700", "stock_name": "한미반도체",
             "position_pct": 0.20, "action": "BUY"},
        ]
        # LLM 이 position_pct 를 다른 값으로 출력해도 매니저 값 우선
        llm_response = {
            "orders": [{
                "stock_code": "042700", "stock_name": "한미반도체",
                "action": "BUY", "position_pct": 0.05,  # LLM 환각
                "entry_price": 341_000, "chase_limit": 350_000,
                "cancel_below": 325_000, "stop_loss_price": 289_850,
                "pre_market": False, "reason": "ADD 매수",
            }],
        }
        agent = _make_strategy_agent(llm_response)
        result = agent.create_orders(
            _make_risk_result(manager_decisions),
            cached_prices=_cached_prices_for(manager_decisions),
        )
        self.assertTrue(result.success)
        wl = result.data["watchlist"]
        self.assertEqual(wl[0]["type"], "ADD")
        self.assertEqual(wl[0]["position_pct"], 0.20, "매니저 비중 보존")
        self.assertIsNone(wl[0]["sell_target_pct"])

    def test_position_pct_zero_for_sell_actions(self):
        """SELL 워치리스트의 position_pct 는 0 (매수 비중 합산에 영향 없도록)"""
        manager_decisions = [
            {"type": "REDUCE", "stock_code": "068270", "stock_name": "셀트리온",
             "position_pct": 0.15, "action": "SELL"},
        ]
        llm_response = {
            "orders": [{
                "stock_code": "068270", "stock_name": "셀트리온",
                "action": "SELL", "position_pct": 0.30,  # LLM 환각
                "entry_price": 199_600, "chase_limit": 192_000,
                "cancel_below": 190_000, "stop_loss_price": 169_660,
                "pre_market": False, "reason": "test",
            }],
        }
        agent = _make_strategy_agent(llm_response)
        result = agent.create_orders(
            _make_risk_result(manager_decisions),
            cached_prices=_cached_prices_for(manager_decisions),
        )
        self.assertTrue(result.success)
        wl = result.data["watchlist"]
        self.assertEqual(wl[0]["position_pct"], 0,
                         "SELL 의 position_pct 는 0 으로 강제")

    def test_llm_action_override_blocked(self):
        """LLM 이 BUY 를 SELL 로 변형해도 매니저 action 우선"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "042700", "stock_name": "한미반도체",
             "position_pct": 0.20, "action": "BUY"},
        ]
        llm_response = {
            "orders": [{
                "stock_code": "042700", "stock_name": "한미반도체",
                "action": "SELL",  # 환각 변형
                "entry_price": 341_000, "chase_limit": 350_000,
                "cancel_below": 325_000, "stop_loss_price": 289_850,
                "pre_market": False, "reason": "환각",
            }],
        }
        agent = _make_strategy_agent(llm_response)
        result = agent.create_orders(
            _make_risk_result(manager_decisions),
            cached_prices=_cached_prices_for(manager_decisions),
        )
        self.assertTrue(result.success)
        wl = result.data["watchlist"]
        self.assertEqual(wl[0]["action"], "BUY", "매니저 action 보존")

    def test_llm_unknown_stock_code_filtered(self):
        """LLM 이 매니저에 없는 종목 (환각) 출력 → watchlist 에서 제외"""
        manager_decisions = [
            {"type": "ADD", "stock_code": "042700", "stock_name": "한미반도체",
             "position_pct": 0.20, "action": "BUY"},
        ]
        llm_response = {
            "orders": [
                {  # 매니저 결정 종목 (정상)
                    "stock_code": "042700", "stock_name": "한미반도체",
                    "action": "BUY", "entry_price": 341_000,
                    "chase_limit": 350_000, "cancel_below": 325_000,
                    "stop_loss_price": 289_850, "pre_market": False,
                    "reason": "정상",
                },
                {  # 환각 종목
                    "stock_code": "999999", "stock_name": "유령종목",
                    "action": "BUY", "entry_price": 100_000,
                    "chase_limit": 105_000, "cancel_below": 95_000,
                    "stop_loss_price": 85_000, "pre_market": False,
                    "reason": "환각",
                },
            ],
        }
        agent = _make_strategy_agent(llm_response)
        result = agent.create_orders(
            _make_risk_result(manager_decisions),
            cached_prices=_cached_prices_for(manager_decisions),
        )
        self.assertTrue(result.success)
        wl = result.data["watchlist"]
        codes = [w["stock_code"] for w in wl]
        self.assertEqual(codes, ["042700"], "환각 종목 제외")

    def test_llm_duplicate_stock_code_deduplicated(self):
        """LLM 이 같은 stock_code 를 두 번 출력하면 watchlist 에 1개만 진입 (첫 항목 채택)"""
        manager_decisions = [
            {"type": "REDUCE", "stock_code": "068270", "stock_name": "셀트리온",
             "position_pct": 0.15, "action": "SELL"},
        ]
        llm_response = {
            "orders": [
                {
                    "stock_code": "068270", "stock_name": "셀트리온",
                    "action": "SELL", "entry_price": 199_600,
                    "chase_limit": 192_000, "cancel_below": 190_000,
                    "stop_loss_price": 169_660, "pre_market": False,
                    "reason": "1차",
                },
                {
                    "stock_code": "068270", "stock_name": "셀트리온",
                    "action": "SELL", "entry_price": 198_000,  # 다른 가격
                    "chase_limit": 192_000, "cancel_below": 190_000,
                    "stop_loss_price": 168_300, "pre_market": False,
                    "reason": "2차 (중복)",
                },
            ],
        }
        agent = _make_strategy_agent(llm_response)
        result = agent.create_orders(
            _make_risk_result(manager_decisions),
            cached_prices=_cached_prices_for(manager_decisions),
        )
        self.assertTrue(result.success)
        wl = result.data["watchlist"]
        self.assertEqual(len(wl), 1, "중복 stock_code 는 1건만 watchlist 진입")
        self.assertEqual(wl[0]["entry_price"], 199_600, "첫 항목 채택")

    def test_llm_missing_manager_stock_code_returns_failure(self):
        """V4-B: 매니저 결정에 있는데 LLM 응답에서 누락 → success=False (매매 취소)"""
        manager_decisions = [
            {"type": "REDUCE", "stock_code": "068270", "stock_name": "셀트리온",
             "position_pct": 0.15, "action": "SELL"},
            {"type": "ADD", "stock_code": "042700", "stock_name": "한미반도체",
             "position_pct": 0.20, "action": "BUY"},
        ]
        # LLM 이 한미반도체만 응답 (셀트리온 누락)
        llm_response = {
            "orders": [{
                "stock_code": "042700", "stock_name": "한미반도체",
                "action": "BUY", "entry_price": 341_000,
                "chase_limit": 350_000, "cancel_below": 325_000,
                "stop_loss_price": 289_850, "pre_market": False,
                "reason": "정상",
            }],
        }
        agent = _make_strategy_agent(llm_response)
        result = agent.create_orders(
            _make_risk_result(manager_decisions),
            cached_prices=_cached_prices_for(manager_decisions),
        )
        self.assertFalse(result.success, "매니저 종목 누락 시 success=False")
        self.assertIn("068270", result.summary, "누락 종목코드를 summary 에 기재")


if __name__ == "__main__":
    unittest.main()
