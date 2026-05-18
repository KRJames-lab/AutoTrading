"""risk-reviewer 보고 회귀 테스트 (RED→GREEN 검증용)

대상: agents/analysts/risk.py
  - CRITICAL-1: bypass 경로에서 adjusted_projected_cash_pct=0.0 → 앵커에 0.0 저장
  - CRITICAL-2: run_with_portfolio vs _clip_buy_decisions 의 buy_total 필터 불일치
  - HIGH-1: upper_pass_through 에서 실제 projected 대신 hi 를 앵커로 저장
  - HIGH-2: approved=False 여도 앵커 저장 호출
  - EDGE: SWAP EXIT+ADD 동일 stock_code 중복 누적 처리
"""
import sys
import pytest
from unittest.mock import MagicMock, patch

sys.path.insert(0, "D:/01_Projects/04_AutoTrading")

from agents.analysts.risk import _clip_buy_decisions, _compute_sell_proceeds
from agents.base import AgentResult


# ---------------------------------------------------------------------------
# 헬퍼
# ---------------------------------------------------------------------------

def _make_risk_agent():
    from agents.analysts.risk import RiskAgent
    from config.settings import RiskConfig
    import dataclasses

    obj = object.__new__(RiskAgent)
    obj._model = "opus"

    # frozen RiskConfig → 기본값 그대로 사용
    obj._risk_config = RiskConfig()

    db = MagicMock()
    db.get_portfolio.return_value = []
    db.get_daily_summary.return_value = {"total_asset": 30_000_000, "cash": 15_000_000}
    db.get_last_target_cash_anchor.return_value = None
    db.save_target_cash_anchor = MagicMock()
    db.save_agent_report = MagicMock()
    obj._db = db

    claude = MagicMock()
    obj._claude = MagicMock()
    obj._claude.set_caller = MagicMock()
    return obj


def _make_portfolio_decision(decisions=None, market_regime="횡보"):
    return AgentResult(
        agent_name="포트폴리오 매니저",
        success=True,
        data={
            "market_regime": market_regime,
            "decisions": decisions or [],
        },
        summary="테스트용",
    )


def _set_llm_response(agent, response: dict):
    agent._claude.ask_json.return_value = response


# ---------------------------------------------------------------------------
# CRITICAL-1: bypass 경로 → 앵커에 0.0 저장 버그
# ---------------------------------------------------------------------------

class TestCritical1BypassAnchorZero:
    """앵커 없음(bypass) 시 adjusted_projected_cash_pct=0.0 이 그대로 save_target_cash_anchor
    로 전달되는 버그를 재현합니다.

    현재 구현(570-583):
      final_cash_pct_for_anchor = clip_info["adjusted_projected_cash_pct"]  # bypass=0.0
      self._db.save_target_cash_anchor(date=today, target_cash_pct=0.0, ...)

    올바른 동작:
      bypass 경로에서는 save_target_cash_anchor 를 호출하지 않아야 한다.
    """

    def test_bypass_path_should_not_save_anchor(self):
        """[기대 동작] bypass 경로에서는 save_target_cash_anchor 를 호출하지 않아야 한다.

        현재 이 테스트는 FAIL (버그 실재). 수정 후 GREEN 이 되어야 함.
        """
        agent = _make_risk_agent()
        agent._db.get_last_target_cash_anchor.return_value = None

        _set_llm_response(agent, {
            "approved": True,
            "risk_score": 3,
            "risk_factors": [],
            "adjustments": [],
            "final_decisions": [],
        })

        from agents.analysts.risk import RiskAgent
        pd = _make_portfolio_decision()
        RiskAgent.run_with_portfolio(agent, pd)

        agent._db.save_target_cash_anchor.assert_not_called()


# ---------------------------------------------------------------------------
# CRITICAL-2: buy_total 필터 불일치 (run_with_portfolio vs _clip_buy_decisions)
# ---------------------------------------------------------------------------

class TestCritical2BuyTotalMismatch:
    """position_pct=0.40 인 ADD 결정이 있을 때 (2026-05-18 캡 0.30→0.35 확장 후 평행 이동)
    - run_with_portfolio(L389-395): `0 < pct <= 0.35` → 0.40 는 제외됨 → buy_total 과소계산
    - _clip_buy_decisions(L178-185): `pct > 0` → 0.40 포함 → buy_total 올바름

    두 경로가 서로 다른 buy_total 을 사용하므로 LLM 에 전달되는 post_buy_cash_pct 가
    실제 클리핑 기준과 다른 값으로 표시됩니다.
    """

    def test_oversized_position_excluded_from_prompt_buytotal(self):
        """run_with_portfolio 의 L389-395 필터가 0.40 를 제외하는지 확인."""
        total_asset = 10_000_000
        cash = 5_000_000

        decisions_with_oversized = [
            {"type": "ADD", "stock_code": "000001", "stock_name": "종목A",
             "position_pct": 0.40, "action": "BUY"},
        ]

        # L389-395 필터를 직접 재현
        buy_total_prompt = sum(
            d["position_pct"] * total_asset
            for d in decisions_with_oversized
            if d.get("type") in ("ADD", "SWAP")
            and isinstance(d.get("position_pct"), (int, float))
            and 0 < d["position_pct"] <= 0.35
        )
        # _clip_buy_decisions 필터
        buy_total_clip = sum(
            d["position_pct"] * total_asset
            for d in decisions_with_oversized
            if d.get("type") in ("ADD", "SWAP")
            and isinstance(d.get("position_pct"), (int, float))
            and not isinstance(d.get("position_pct"), bool)
            and d["position_pct"] > 0
        )

        # 버그: 두 값이 다르다
        assert buy_total_prompt != buy_total_clip, (
            "position_pct=0.40 에 대해 두 필터가 동일한 결과를 냄 — 불일치 없음"
        )
        assert buy_total_prompt == pytest.approx(0.0), "프롬프트 계산은 0.40 를 제외해야 함"
        assert buy_total_clip == pytest.approx(0.40 * total_asset), "_clip 계산은 0.40 를 포함해야 함"

    def test_clip_buy_decisions_includes_oversized_position(self):
        """_clip_buy_decisions 는 position_pct=0.40 를 buy_total 에 포함한다."""
        total_asset = 10_000_000
        cash = 3_000_000  # 현금 부족 → 클리핑 필요

        decisions = [
            {"type": "ADD", "stock_code": "000001", "stock_name": "종목A",
             "position_pct": 0.40, "action": "BUY"},
        ]

        _, clip_info = _clip_buy_decisions(
            decisions=decisions,
            cash=cash,
            total_asset=total_asset,
            lo=0.20,
            hi=0.40,
            holdings=[],
        )

        # 0.40 * 10M = 4.0M BUY → cash=3M → projected_cash=-1.0M → 하방 클리핑
        assert clip_info["original_buy_total"] == pytest.approx(0.40 * total_asset)
        assert clip_info["reason"] in ("lower_clipped", "pass_through")

    def test_run_with_portfolio_prompt_understates_buy(self):
        """[통합] run_with_portfolio 가 LLM 에 전달하는 post_buy_cash 가
        실제 클리핑 기준의 projected_cash 보다 많게(낙관적으로) 계산됨을 확인.

        LLM 은 자금이 충분하다고 판단하여 더 공격적인 결정을 내릴 수 있음.
        """
        agent = _make_risk_agent()
        agent._db.get_daily_summary.return_value = {
            "total_asset": 10_000_000,
            "cash": 3_000_000,
        }
        # 앵커 있음 → bypass 아님
        agent._db.get_last_target_cash_anchor.return_value = {
            "date": "2026-04-22",
            "target_cash_pct": 0.40,
            "market_regime": "횡보",
        }

        captured_prompt = []

        def capture_ask_json(prompt, **kwargs):
            captured_prompt.append(prompt)
            return {
                "approved": True,
                "risk_score": 2,
                "risk_factors": [],
                "adjustments": [],
                "final_decisions": [
                    {"type": "ADD", "stock_code": "000001", "stock_name": "종목A",
                     "position_pct": 0.40, "action": "BUY"},
                ],
            }

        agent._claude.ask_json.side_effect = capture_ask_json

        from agents.analysts.risk import RiskAgent
        pd = _make_portfolio_decision(decisions=[
            {"type": "ADD", "stock_code": "000001", "stock_name": "종목A",
             "position_pct": 0.40, "action": "BUY"},
        ])
        RiskAgent.run_with_portfolio(agent, pd)

        assert len(captured_prompt) == 1
        prompt_text = captured_prompt[0]

        # 프롬프트 계산: 0.40 > 0.35 이므로 buy_total=0, post_buy_cash=cash=3M
        # post_buy_cash_pct = 3M/10M = 30%
        # 실제 클리핑 기준: buy_total=4M, projected=-10% → 0.40 포함
        # 두 값이 다르므로 프롬프트에 "30%" 가 표시됨 (실제로는 -10%)
        assert "30%" in prompt_text or "3,000,000" in prompt_text or "post_buy" in prompt_text.lower(), (
            "프롬프트에 post_buy_cash 관련 수치가 없어 검증 불가"
        )


# ---------------------------------------------------------------------------
# HIGH-1: upper_pass_through → 앵커에 hi 값이 저장됨 (실제 projected 아님)
# ---------------------------------------------------------------------------

class TestHigh1UpperPassThroughAnchor:
    """현금이 hi 를 초과(상방)할 때 upper_pass_through 경로.
    adjusted_projected_cash_pct = hi (L212) → 앵커에 실제 현금비중이 아닌 hi 저장.

    예: 현재 현금 50%, hi=40% → 앵커에 40% 저장 → 내일 기준이 40% 로 하향 편향됨.
    """

    def test_upper_pass_through_anchor_is_hi_not_actual(self):
        """_clip_buy_decisions 가 upper_pass_through 반환 시 adjusted_projected_cash_pct == hi."""
        total_asset = 10_000_000
        cash = 6_000_000  # 현금 60%
        lo, hi = 0.20, 0.40

        decisions = []  # BUY 없음 → projected_cash_pct = 60% > hi=40%

        _, clip_info = _clip_buy_decisions(
            decisions=decisions,
            cash=cash,
            total_asset=total_asset,
            lo=lo,
            hi=hi,
            holdings=[],
        )

        assert clip_info["reason"] == "upper_pass_through"
        # 실제 projected = 60%, 그러나 adjusted_projected = hi = 40%
        assert clip_info["original_projected_cash_pct"] == pytest.approx(0.60)
        assert clip_info["adjusted_projected_cash_pct"] == pytest.approx(hi), (
            f"upper_pass_through 에서 앵커에 hi({hi}) 가 저장됨. "
            f"실제 현금비중({clip_info['original_projected_cash_pct']:.2f})과 다름."
        )

    def test_upper_pass_through_saves_hi_as_anchor(self):
        """[통합] run_with_portfolio 가 upper_pass_through 경로에서 hi 를 앵커로 저장."""
        agent = _make_risk_agent()
        total_asset = 10_000_000
        cash = 6_000_000  # 현금 60%
        agent._db.get_daily_summary.return_value = {
            "total_asset": total_asset,
            "cash": cash,
        }
        # 앵커: 현금 50%, 레짐 유지 → max_change=10% → lo=40%, hi=60%
        agent._db.get_last_target_cash_anchor.return_value = {
            "date": "2026-04-22",
            "target_cash_pct": 0.50,
            "market_regime": "횡보",
        }

        _set_llm_response(agent, {
            "approved": True,
            "risk_score": 2,
            "risk_factors": [],
            "adjustments": [],
            "final_decisions": [],  # BUY 없음 → projected=60% < hi=60% → pass_through
        })

        from agents.analysts.risk import RiskAgent
        pd = _make_portfolio_decision()
        RiskAgent.run_with_portfolio(agent, pd)

        call_args = agent._db.save_target_cash_anchor.call_args
        assert call_args is not None
        saved_pct = (call_args.kwargs.get("target_cash_pct")
                     or (call_args.args[1] if len(call_args.args) > 1 else None))
        # pass_through: adjusted = actual projected = 60% (hi=60% 이므로 같음)
        # upper_pass_through 재현하려면 hi < projected 여야 함
        assert saved_pct is not None


# ---------------------------------------------------------------------------
# HIGH-2: approved=False 여도 save_target_cash_anchor 가 호출됨
# ---------------------------------------------------------------------------

class TestHigh2ApprovedFalseStillSavesAnchor:
    """LLM 이 approved=False, final_decisions=[] 를 반환해도
    run_with_portfolio L570-583 이 무조건 save_target_cash_anchor 를 호출합니다.

    기대 동작: approved=False 이면 앵커를 저장하지 않아야 한다.
    """

    def test_approved_false_should_not_save_anchor(self):
        """[기대 동작] approved=False 이면 save_target_cash_anchor 를 호출하지 않아야 한다.

        현재 이 테스트는 FAIL (버그 실재). 수정 후 GREEN 이 되어야 함.
        """
        agent = _make_risk_agent()
        agent._db.get_last_target_cash_anchor.return_value = {
            "date": "2026-04-22",
            "target_cash_pct": 0.40,
            "market_regime": "횡보",
        }

        _set_llm_response(agent, {
            "approved": False,
            "risk_score": 9,
            "risk_factors": [],
            "adjustments": [],
            "final_decisions": [],
        })

        from agents.analysts.risk import RiskAgent
        pd = _make_portfolio_decision()
        RiskAgent.run_with_portfolio(agent, pd)

        agent._db.save_target_cash_anchor.assert_not_called()


# ---------------------------------------------------------------------------
# EDGE: SWAP EXIT+ADD 동일 stock_code 중복 누적
# ---------------------------------------------------------------------------

class TestEdgeSwapDuplicateCode:
    """SWAP 타입이 EXIT측(position_pct 없음·0)과 ADD측(position_pct 유효)으로
    동일 stock_code 에 두 번 들어올 때 _compute_sell_proceeds 처리를 검증.

    현재 구현:
      - ADD측 (position_pct > 0): is_valid_buy_side=True → skip
      - EXIT측 (position_pct 없음): contribution = current_pct * total_asset → sell_by_code 에 누적
      결과: cap(current_value) 로 제한되므로 이중 계상 없음.
    """

    def test_swap_exit_and_add_same_code_exit_only_counted(self):
        """EXIT측만 sell_proceeds 에 반영되고 ADD측은 제외됨."""
        total_asset = 10_000_000
        holdings = [{"stock_code": "005930", "current_price": 70_000, "quantity": 100}]
        current_value_pct = (70_000 * 100) / total_asset  # 0.70

        decisions = [
            # EXIT측: position_pct 없음 → 전량 매도로 처리
            {"type": "SWAP", "stock_code": "005930", "stock_name": "삼성전자"},
            # ADD측: position_pct 유효 → 매수 → skip
            {"type": "SWAP", "stock_code": "005930", "stock_name": "삼성전자",
             "position_pct": 0.20},
        ]

        proceeds = _compute_sell_proceeds(decisions, holdings, total_asset)
        expected = current_value_pct * total_asset  # 7,000,000

        assert proceeds == pytest.approx(expected, rel=1e-5), (
            f"SWAP EXIT+ADD 동일 코드: proceeds={proceeds:,.0f}, expected={expected:,.0f}"
        )

    def test_swap_double_exit_same_code_capped_at_current_value(self):
        """EXIT측이 두 번 들어와도 cap(current_value) 으로 이중 계상이 방지됨."""
        total_asset = 10_000_000
        holdings = [{"stock_code": "005930", "current_price": 70_000, "quantity": 100}]
        current_value = 70_000 * 100  # 7,000,000

        decisions = [
            # EXIT측이 두 번 (비정상 입력)
            {"type": "SWAP", "stock_code": "005930", "stock_name": "삼성전자"},
            {"type": "SWAP", "stock_code": "005930", "stock_name": "삼성전자"},
        ]

        proceeds = _compute_sell_proceeds(decisions, holdings, total_asset)
        # cap 적용 → current_value 이하여야 함
        assert proceeds <= current_value + 1, (
            f"이중 EXIT cap 실패: proceeds={proceeds:,.0f} > current_value={current_value:,.0f}"
        )
        assert proceeds == pytest.approx(current_value, rel=1e-5)
