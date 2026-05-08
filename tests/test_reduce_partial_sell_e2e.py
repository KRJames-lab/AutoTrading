"""REDUCE 부분 매도 풀 사이클 통합 테스트.

매니저 → risk → strategy → DB save_watchlist → trading._calc_quantity
의 end-to-end 흐름에서 type/sell_target_pct 가 끝까지 보존되는지 검증한다.

오늘(2026-05-08) 셀트리온 사고의 재현 및 수정 검증:
  - 매니저: REDUCE, 잔존 목표 (현재 12.67% → 5%)
  - 셀트리온 19주, current_price 200,000, total_asset 30M
  - 기대: 11주 매도 (전량 19주 X)
"""
import os
import tempfile
import unittest
from unittest.mock import MagicMock

from agents.analysts.risk import RiskAgent
from agents.analysts.strategy import StrategyAgent
from agents.executors.trading import TradingAgent
from agents.base import AgentResult
from config.settings import RiskConfig
from core.database import Database


class TestReducePartialSellE2E(unittest.TestCase):
    """매니저 → risk → strategy → DB → trading 풀 사이클"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = Database(self.tmp.name)

        # daily_summary 선반영
        self.db.save_daily_summary({
            "date": "2026-05-08",
            "total_asset": 30_000_000,
            "cash": 10_000_000,
            "stock_value": 20_000_000,
        })
        # 셀트리온 보유 19주 (current_price 200_000)
        self.db.upsert_portfolio({
            "stock_code": "068270",
            "stock_name": "셀트리온",
            "avg_price": 198_000,
            "quantity": 19,
            "current_price": 200_000,
        })

    def tearDown(self):
        os.unlink(self.tmp.name)

    def _make_risk_agent(self, llm_response):
        agent = object.__new__(RiskAgent)
        agent._model = "opus"
        agent._risk_config = RiskConfig()
        agent._db = self.db
        agent._claude = MagicMock()
        agent._claude.set_caller = MagicMock()
        agent._claude.ask_json.return_value = llm_response
        agent._logger = MagicMock()
        return agent

    def _make_strategy_agent(self, llm_response):
        agent = object.__new__(StrategyAgent)
        agent._model = "sonnet"
        agent._kis = None
        agent._db = self.db
        agent._claude = MagicMock()
        agent._claude.set_caller = MagicMock()
        agent._claude.ask_json.return_value = llm_response
        return agent

    def _make_trading_agent(self):
        obj = object.__new__(TradingAgent)
        obj._order_fail_count = {}
        obj._MAX_ORDER_RETRIES = 3
        obj._DEFAULT_POSITION_PCT = 0.10
        obj._db = self.db
        obj._kis = MagicMock()
        obj._risk_guard = MagicMock()
        return obj

    def test_celltrion_reduce_to_5pct_sells_partial_quantity(self):
        """매니저 REDUCE 잔존 5% 결정 → 통합 흐름 끝에서 11주 매도 (전량 19주 X)"""
        # ---- 매니저 결정 (포트폴리오 매니저 출력 시뮬) ----
        manager_decision = AgentResult(
            agent_name="포트폴리오 매니저",
            success=True,
            data={
                "market_regime": "횡보",
                "decisions": [
                    {"type": "REDUCE", "stock_code": "068270",
                     "stock_name": "셀트리온", "position_pct": 0.05,
                     "reason": "비중 축소"},
                ],
            },
            summary="셀트리온 REDUCE",
        )

        # ---- 1단계: risk 에이전트 (LLM mock: approved + adjustments 없음) ----
        risk_agent = self._make_risk_agent({
            "approved": True,
            "risk_score": 3,
            "risk_factors": [],
            "adjustments": [],
        })
        risk_result = risk_agent.run_with_portfolio(manager_decision)
        self.assertTrue(risk_result.success)
        # 코드 보존: type=REDUCE, position_pct=0.05 유지
        final = risk_result.data["final_decisions"]
        self.assertEqual(final[0]["type"], "REDUCE")
        self.assertEqual(final[0]["stock_code"], "068270")
        self.assertAlmostEqual(final[0]["position_pct"], 0.05)
        self.assertEqual(final[0]["action"], "SELL")

        # ---- 2단계: strategy 에이전트 ----
        # LLM mock: position_pct 를 0.08 로 잘못 채움 (셀트리온 사고 재현)
        strategy_agent = self._make_strategy_agent({
            "orders": [{
                "stock_code": "068270", "stock_name": "셀트리온",
                "action": "SELL", "position_pct": 0.08,  # 환각 변형 시도
                "entry_price": 199_600, "chase_limit": 192_000,
                "cancel_below": 190_000, "stop_loss_price": 169_660,
                "pre_market": False,
                "reason": "REDUCE 결정에 따라 비중 8% 매도",
            }],
        })
        cached_prices = {"068270": {"price": 199_600, "change_pct": -0.014, "volume": 380_000}}
        strategy_result = strategy_agent.create_orders(
            risk_result, cached_prices=cached_prices,
        )
        self.assertTrue(strategy_result.success)

        # 코드 보존: watchlist 의 type=REDUCE, sell_target_pct=0.05 유지
        wl = strategy_result.data["watchlist"]
        self.assertEqual(len(wl), 1)
        self.assertEqual(wl[0]["type"], "REDUCE")
        self.assertAlmostEqual(wl[0]["sell_target_pct"], 0.05)
        self.assertEqual(wl[0]["action"], "SELL")
        self.assertEqual(wl[0]["position_pct"], 0,
                         "SELL 워치리스트의 position_pct 는 0")

        # ---- 3단계: DB 저장 ----
        wl_items = [{**w, "date": "2026-05-08"} for w in wl]
        self.db.save_watchlist(wl_items)

        # DB 에서 조회
        saved = self.db.get_active_watchlist("2026-05-08")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["type"], "REDUCE")
        self.assertAlmostEqual(saved[0]["sell_target_pct"], 0.05)

        # ---- 4단계: trading._calc_quantity 호출 ----
        trading_agent = self._make_trading_agent()
        qty = TradingAgent._calc_quantity(trading_agent, saved[0])

        # current_pct = 19 × 200_000 / 30M = 0.12666...
        # diff = 0.12666 - 0.05 = 0.07666
        # diff_amount = 0.07666 × 30M = 2_300_000
        # qty = int(2_300_000 / 200_000) = 11
        self.assertEqual(qty, 11,
                         f"기대: 11주 매도 (전량 19주 X). 실제: {qty}주")
        # 셀트리온 잔존 = 19 - 11 = 8 → 비중 ≈ 8 × 200_000 / 30M = 5.33% ≈ 매니저 목표 5%

    def test_e2e_swap_normalized_and_split(self):
        """SWAP 결정이 risk 단계에서 EXIT/ADD 로 정규화되어 watchlist 까지 분리 보존"""
        # 한미반도체(추가매수) ← 셀트리온(전량청산) SWAP
        manager_decision = AgentResult(
            agent_name="포트폴리오 매니저",
            success=True,
            data={
                "market_regime": "상승",
                "decisions": [
                    {"type": "SWAP", "stock_code": "068270",
                     "stock_name": "셀트리온", "reason": "교체 매도"},
                    {"type": "SWAP", "stock_code": "042700",
                     "stock_name": "한미반도체", "position_pct": 0.20,
                     "reason": "교체 매수"},
                ],
            },
            summary="SWAP",
        )
        risk_agent = self._make_risk_agent({
            "approved": True, "risk_score": 3,
            "risk_factors": [], "adjustments": [],
        })
        risk_result = risk_agent.run_with_portfolio(manager_decision)
        self.assertTrue(risk_result.success)
        final = {d["stock_code"]: d for d in risk_result.data["final_decisions"]}
        # SWAP 정규화 검증
        self.assertEqual(final["068270"]["type"], "EXIT")
        self.assertEqual(final["068270"]["action"], "SELL")
        self.assertEqual(final["042700"]["type"], "ADD")
        self.assertEqual(final["042700"]["action"], "BUY")

    def test_e2e_llm_omits_manager_code_aborts(self):
        """V4-B: LLM 응답에 매니저 stock_code 누락 → strategy 실패 (매매 취소)"""
        manager_decision = AgentResult(
            agent_name="포트폴리오 매니저",
            success=True,
            data={
                "market_regime": "횡보",
                "decisions": [
                    {"type": "REDUCE", "stock_code": "068270",
                     "stock_name": "셀트리온", "position_pct": 0.05},
                    {"type": "ADD", "stock_code": "042700",
                     "stock_name": "한미반도체", "position_pct": 0.10},
                ],
            },
            summary="2건 결정",
        )
        risk_agent = self._make_risk_agent({
            "approved": True, "risk_score": 3,
            "risk_factors": [], "adjustments": [],
        })
        risk_result = risk_agent.run_with_portfolio(manager_decision)
        self.assertTrue(risk_result.success)

        # LLM 이 한미반도체만 응답 (셀트리온 누락)
        strategy_agent = self._make_strategy_agent({
            "orders": [{
                "stock_code": "042700", "stock_name": "한미반도체",
                "action": "BUY", "position_pct": 0.10,
                "entry_price": 341_000, "chase_limit": 350_000,
                "cancel_below": 325_000, "stop_loss_price": 289_850,
                "pre_market": False, "reason": "정상",
            }],
        })
        cached_prices = {
            "068270": {"price": 200_000, "change_pct": 0, "volume": 100_000},
            "042700": {"price": 341_000, "change_pct": 0, "volume": 100_000},
        }
        strategy_result = strategy_agent.create_orders(
            risk_result, cached_prices=cached_prices,
        )
        self.assertFalse(strategy_result.success, "매니저 종목 누락 → 매매 취소")
        self.assertIn("068270", strategy_result.summary)


if __name__ == "__main__":
    unittest.main()
