"""CRITICAL 버그 재현 회귀 테스트 (RED→GREEN)

4건의 버그를 재현하여 수정 후 GREEN 전환을 목표로 합니다.

[1] risk.py:570-583  bypass 경로에서 앵커 0.0 저장
[2] risk.py:389-395  run_with_portfolio vs _clip_buy_decisions buy_total 필터 불일치
[3] quant_engine.py  strong_up + 고변동(vix>=30) → SIDEWAYS 오인식
[4] risk_guard.py    validate_watchlist 총 position_pct 초과해도 차단 없음
"""
import sys
import pytest
from unittest.mock import MagicMock

sys.path.insert(0, "D:/01_Projects/04_AutoTrading")

from agents.analysts.risk import _clip_buy_decisions
from agents.base import AgentResult


# ---------------------------------------------------------------------------
# 공통 헬퍼
# ---------------------------------------------------------------------------

def _make_risk_agent():
    from agents.analysts.risk import RiskAgent
    from config.settings import RiskConfig

    obj = object.__new__(RiskAgent)
    obj._model = "opus"
    obj._risk_config = RiskConfig()

    db = MagicMock()
    db.get_portfolio.return_value = []
    db.get_daily_summary.return_value = {"total_asset": 30_000_000, "cash": 15_000_000}
    db.get_last_target_cash_anchor.return_value = None
    db.save_target_cash_anchor = MagicMock()
    db.save_agent_report = MagicMock()
    obj._db = db

    obj._claude = MagicMock()
    obj._claude.set_caller = MagicMock()
    return obj


def _make_portfolio_decision(decisions=None, market_regime="횡보"):
    return AgentResult(
        agent_name="포트폴리오 매니저",
        success=True,
        data={"market_regime": market_regime, "decisions": decisions or []},
        summary="테스트용",
    )


def _make_risk_guard(total_asset=30_000_000, cash=15_000_000, portfolio=None):
    from core.risk_guard import RiskGuard
    from config.settings import RiskConfig

    obj = object.__new__(RiskGuard)
    obj._config = RiskConfig()

    db = MagicMock()
    db.get_portfolio.return_value = portfolio or []
    db.get_daily_summary.return_value = {"total_asset": total_asset, "cash": cash}
    db.get_weekly_pnl_pct.return_value = 0.0  # 서킷 브레이커 없음
    obj._db = db

    return obj


def _make_strong_up_prices(n=120, base=2500.0, gain_pct=0.15):
    """strong_up 조건 충족 가격 시뮬: gain_pct=0.15 이면 current/ma60-1 ≈ 0.069 > 0.05."""
    prices = []
    for i in range(60):
        prices.append(base * (1 + 0.001 * i))
    mid = prices[-1]
    for i in range(60):
        prices.append(mid * (1 + gain_pct / 60 * (i + 1)))
    return prices[-n:]


# ---------------------------------------------------------------------------
# [1] CRITICAL: bypass 경로에서 앵커 0.0 저장
# ---------------------------------------------------------------------------

class TestCritical1BypassSavesZeroAnchor:
    """앵커 없음 → (None, None) bypass → adjusted_projected_cash_pct=0.0 →
    save_target_cash_anchor(target_cash_pct=0.0) 호출.

    *BUG 재현 테스트*: test_bypass_anchor_zero_is_saved_bug  (현재 PASS = 버그 실재)
    *기대 동작 테스트*: test_bypass_anchor_must_not_be_saved (현재 FAIL → 수정 후 GREEN)
    """

    def _run(self, agent):
        from agents.analysts.risk import RiskAgent
        agent._claude.ask_json.return_value = {
            "approved": True,
            "risk_score": 4,
            "risk_factors": [],
            "adjustments": [],
            "final_decisions": [],
        }
        RiskAgent.run_with_portfolio(agent, _make_portfolio_decision())

    def test_bypass_anchor_must_not_be_saved(self):
        """[기대 동작 / RED] bypass 경로에서는 앵커를 저장하지 않아야 한다.

        수정 위치: risk.py:570-583
        수정 방법: clip_info["reason"] == "bypass" 이면 save_target_cash_anchor 호출 생략.

            if clip_info["reason"] != "bypass" and total_asset > 0:
                self._db.save_target_cash_anchor(
                    date=today,
                    target_cash_pct=clip_info["adjusted_projected_cash_pct"],
                    market_regime=market_regime,
                )
        """
        agent = _make_risk_agent()
        agent._db.get_last_target_cash_anchor.return_value = None
        self._run(agent)

        agent._db.save_target_cash_anchor.assert_not_called()


# ---------------------------------------------------------------------------
# [2] CRITICAL: run_with_portfolio vs _clip_buy_decisions buy_total 필터 불일치
# ---------------------------------------------------------------------------

class TestCritical2BuyTotalFilterMismatch:
    """position_pct=0.40 인 ADD 결정이 있을 때 (2026-05-18 캡 0.30→0.35 확장 후 평행 이동)

    run_with_portfolio L389-395:  `0 < pct <= 0.35` → 0.40 제외 → buy_total=0
    _clip_buy_decisions L178-185: `pct > 0`         → 0.40 포함 → buy_total=4,000,000

    결과: LLM 에 전달되는 post_buy_cash_pct 가 실제 클리핑 기준보다 크게(낙관적으로) 표시됨.
    """

    TOTAL = 10_000_000
    CASH  = 3_000_000  # 현금 30%

    def _prompt_filter(self, decisions):
        """run_with_portfolio L389-395 필터 재현."""
        return sum(
            d["position_pct"] * self.TOTAL
            for d in decisions
            if d.get("type") in ("ADD", "SWAP")
            and isinstance(d.get("position_pct"), (int, float))
            and 0 < d["position_pct"] <= 0.35
        )

    def _clip_filter(self, decisions):
        """_clip_buy_decisions L178-185 필터 재현."""
        return sum(
            d["position_pct"] * self.TOTAL
            for d in decisions
            if d.get("type") in ("ADD", "SWAP")
            and isinstance(d.get("position_pct"), (int, float))
            and not isinstance(d.get("position_pct"), bool)
            and d["position_pct"] > 0
        )

    def test_oversized_position_excluded_from_prompt_filter(self):
        """[BUG 재현] position_pct=0.40 가 프롬프트 계산에서 제외됨."""
        decisions = [{"type": "ADD", "stock_code": "000001", "position_pct": 0.40}]

        prompt_total = self._prompt_filter(decisions)
        clip_total   = self._clip_filter(decisions)

        assert prompt_total == pytest.approx(0.0), f"프롬프트 필터가 0.40 를 제외하지 않음: {prompt_total}"
        assert clip_total == pytest.approx(0.40 * self.TOTAL), f"클리핑 필터가 0.40 를 포함하지 않음: {clip_total}"
        assert prompt_total != clip_total, "필터 불일치 미확인"

    def test_post_buy_cash_pct_overstated_in_prompt(self):
        """[BUG 재현] 프롬프트용 post_buy_cash_pct = 30%, 실제 projected = -10%.

        LLM 은 현금이 30% 남았다고 판단하지만 실제 클리핑은 -10% 로 하방 클리핑 발동.
        """
        decisions = [{"type": "ADD", "stock_code": "000001", "position_pct": 0.40}]

        prompt_buy = self._prompt_filter(decisions)
        prompt_post_cash_pct = (self.CASH - prompt_buy) / self.TOTAL  # 3M/10M = 30%

        _, clip_info = _clip_buy_decisions(
            decisions=decisions,
            cash=self.CASH,
            total_asset=self.TOTAL,
            lo=0.20,
            hi=0.40,
            holdings=[],
        )

        assert prompt_post_cash_pct > clip_info["original_projected_cash_pct"], (
            "프롬프트 값이 실제 클리핑 기준보다 낙관적이지 않음"
        )
        assert prompt_post_cash_pct == pytest.approx(0.30, abs=1e-9)
        assert clip_info["original_projected_cash_pct"] == pytest.approx(-0.10, abs=1e-4)

    def test_clip_applies_lower_clipping_for_oversized_position(self):
        """_clip_buy_decisions 는 0.40 포함 → lower_clipped 발동."""
        decisions = [{"type": "ADD", "stock_code": "000001", "position_pct": 0.40}]

        _, clip_info = _clip_buy_decisions(
            decisions=decisions,
            cash=self.CASH,
            total_asset=self.TOTAL,
            lo=0.20,
            hi=0.40,
            holdings=[],
        )

        assert clip_info["reason"] == "lower_clipped"
        assert clip_info["original_buy_total"] == pytest.approx(0.40 * self.TOTAL)

    def test_filter_unification_makes_values_equal(self):
        """[수정 검증] 필터를 통일하면 prompt_buy_total == clip buy_total 이어야 함."""
        decisions = [{"type": "ADD", "stock_code": "000001", "position_pct": 0.40}]

        unified_total = self._clip_filter(decisions)  # 수정 후 기대 동작과 동일한 필터

        _, clip_info = _clip_buy_decisions(
            decisions=decisions,
            cash=self.CASH,
            total_asset=self.TOTAL,
            lo=0.20,
            hi=0.40,
            holdings=[],
        )

        assert unified_total == pytest.approx(clip_info["original_buy_total"])


# ---------------------------------------------------------------------------
# [3] CRITICAL: strong_up + 고변동(vix>=30) → SIDEWAYS 오인식
# ---------------------------------------------------------------------------

class TestCritical3StrongUpHighVolSidewaysBug:
    """추세 strong_up 이지만 vix=32(고변동) 이면 L325 조건 실패 → neutral 분기 → SIDEWAYS.

    _determine_regime L325:
      if trend == "strong_up" and vol_level != "고변동":  ← 고변동이면 진입 못함
          base = STRONG_BULL
      elif trend == "up":  ← trend 는 "strong_up" 이므로 진입 못함
          base = BULL
      ... (neutral → fear_greed=50 → SIDEWAYS)

    기대 동작: strong_up + 고변동 → 최소 BULL (추세 신호는 유지해야 함).

    가격 시뮬: gain_pct=0.15 → current/ma60-1 ≈ 0.069 > 0.05 → strong_up 확정.
    """

    def _prices(self):
        return _make_strong_up_prices(gain_pct=0.15)

    def test_trend_is_strong_up(self):
        """테스트 전제 조건: 가격 시뮬이 strong_up 을 생성함을 확인."""
        from core.quant_engine import QuantEngine
        engine = QuantEngine()
        assert engine._calc_trend(self._prices()) == "strong_up"

    def test_strong_up_high_vol_should_be_at_least_bull(self):
        """[기대 동작 / RED] strong_up + 고변동 → 최소 BULL 이어야 한다.

        수정 위치: core/quant_engine.py:318-338 _determine_regime()
        수정 방법:
            if trend == "strong_up":
                base = MarketRegime.BULL if vol_level == "고변동" else MarketRegime.STRONG_BULL
            elif trend == "up":
                ...
        """
        from core.quant_engine import QuantEngine, MarketRegime

        result = QuantEngine().classify_regime({
            "kospi_prices": self._prices(),
            "vix": 32,
            "fear_greed": 50,
        })

        assert result.regime in (MarketRegime.BULL, MarketRegime.STRONG_BULL), (
            f"strong_up + 고변동 → {result.regime.value} (기대: 상승 또는 강한 상승)"
        )

    def test_strong_up_low_vol_is_strong_bull(self):
        """[정상 경로] strong_up + 저변동(vix=15) + 중립 심리 → STRONG_BULL."""
        from core.quant_engine import QuantEngine, MarketRegime

        result = QuantEngine().classify_regime({
            "kospi_prices": self._prices(),
            "vix": 15,
            "fear_greed": 50,
        })

        assert result.regime == MarketRegime.STRONG_BULL, (
            f"strong_up + 저변동 → {result.regime.value} (기대: STRONG_BULL)"
        )


# ---------------------------------------------------------------------------
# [4] CRITICAL: validate_watchlist 총 position_pct 초과 → 경고만, 차단 없음
# ---------------------------------------------------------------------------

class TestCritical4ValidateWatchlistNoBlock:
    """현금 부족임에도 validate_watchlist 가 경고만 발생시키고 차단하지 않는 버그.

    risk_guard.py L219-223:
      if total_buy_pct > remaining_cash_pct - min_cash_pct:
          warnings.append(...)   ← 경고만, blocked 에 추가 없음

    시나리오:
      total_asset=30M, cash=5M(≈17%), 3종목×15%=45%
      remaining_cash_pct(17%) - min_cash_pct(20%) = -3% < 45% → 초과 조건
      → 경고 발생 + 3건 모두 approved_trades 통과 (버그)
    """

    def _watchlist(self, count=3, pct=0.15):
        return [
            {"stock_code": f"00000{i}", "stock_name": f"종목{i}",
             "action": "BUY", "position_pct": pct, "entry_price": 10_000}
            for i in range(1, count + 1)
        ]

    def test_cash_overflow_warning_is_generated(self):
        """[전제 조건] 현금 초과 시 경고가 발생함을 확인."""
        guard = _make_risk_guard(total_asset=30_000_000, cash=5_000_000)
        result = guard.validate_watchlist(self._watchlist())
        assert any("초과" in w for w in result.warnings), "현금 초과 경고 미발생"

    def test_oversized_buys_all_approved_bug(self):
        """[BUG 재현] 현금 부족임에도 3건 모두 approved_trades 에 포함됨."""
        guard = _make_risk_guard(total_asset=30_000_000, cash=5_000_000)
        result = guard.validate_watchlist(self._watchlist())

        assert len(result.approved_trades) == 3, (
            f"[BUG 미확인] approved={len(result.approved_trades)}건 — 버그 소실?"
        )
        assert len(result.blocked_trades) == 0, (
            f"[BUG 미확인] blocked={len(result.blocked_trades)}건 — 일부 차단됨"
        )

    def test_sufficient_cash_all_approved(self):
        """[정상 경로] 현금이 충분하면 차단 없이 모두 통과."""
        # cash=20M/30M=67%, 2종목×15%=30% → 47% 여유 → 통과
        guard = _make_risk_guard(total_asset=30_000_000, cash=20_000_000)
        result = guard.validate_watchlist(self._watchlist(count=2))

        cash_warnings = [w for w in result.warnings if "초과" in w]
        assert cash_warnings == [], f"충분한 현금인데 초과 경고 발생: {cash_warnings}"
        assert len(result.approved_trades) == 2
        assert len(result.blocked_trades) == 0
