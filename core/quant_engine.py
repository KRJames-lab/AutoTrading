"""정량 분석 엔진 - 팩터 계산 + 레짐 분류

LLM은 정성 판단, 이 엔진은 정량 계산.
모든 계산은 pandas/수학 기반이며 LLM을 호출하지 않는다.
"""
import logging
import math
from dataclasses import dataclass
from enum import Enum

logger = logging.getLogger(__name__)


class MarketRegime(Enum):
    """시장 레짐 (상태)"""
    STRONG_BULL = "강한 상승"
    BULL = "상승"
    SIDEWAYS = "횡보"
    BEAR = "하락"
    STRONG_BEAR = "강한 하락"


@dataclass(frozen=True)
class RegimeResult:
    """레짐 분류 결과"""
    regime: MarketRegime
    volatility_level: str        # 저변동/중변동/고변동
    recommended_cash_pct: float  # 권장 현금 비중
    recommended_max_position: float  # 권장 최대 포지션
    allow_leverage: bool         # 레버리지 허용 여부
    description: str


@dataclass(frozen=True)
class FactorScores:
    """종목별 팩터 점수"""
    stock_code: str
    stock_name: str
    momentum_score: float     # 모멘텀 점수 (0~100)
    value_score: float        # 밸류 점수 (0~100)
    supply_demand_score: float  # 수급 점수 (0~100)
    volatility_score: float   # 변동성 점수 (0~100, 낮을수록 안정)
    composite_score: float    # 종합 점수

    def to_text(self) -> str:
        return (
            f"{self.stock_name}({self.stock_code}): "
            f"종합 {self.composite_score:.0f}점 "
            f"[모멘텀 {self.momentum_score:.0f} | "
            f"밸류 {self.value_score:.0f} | "
            f"수급 {self.supply_demand_score:.0f} | "
            f"변동성 {self.volatility_score:.0f}]"
        )


class QuantEngine:
    """정량 분석 엔진"""

    # 팩터 가중치
    WEIGHTS = {
        "momentum": 0.30,
        "value": 0.20,
        "supply_demand": 0.30,
        "volatility": 0.20,
    }

    def compute_factor_scores(self, stock_data: dict) -> FactorScores:
        """종목의 팩터 점수 계산

        Args:
            stock_data: {
                "stock_code": str,
                "stock_name": str,
                "prices": list[float],        # 최근 120일 종가
                "volumes": list[float],        # 최근 120일 거래량
                "foreign_net": float,          # 외국인 5일 순매수 (금액)
                "institution_net": float,      # 기관 5일 순매수 (금액)
                "per": float,                  # PER
                "pbr": float,                  # PBR
            }
        """
        prices = stock_data.get("prices", [])
        volumes = stock_data.get("volumes", [])

        momentum = self._calc_momentum(prices)
        value = self._calc_value(stock_data.get("per"), stock_data.get("pbr"))
        supply = self._calc_supply_demand(
            stock_data.get("foreign_net", 0),
            stock_data.get("institution_net", 0),
            volumes,
        )
        volatility = self._calc_volatility(prices)

        composite = (
            momentum * self.WEIGHTS["momentum"]
            + value * self.WEIGHTS["value"]
            + supply * self.WEIGHTS["supply_demand"]
            + volatility * self.WEIGHTS["volatility"]
        )

        return FactorScores(
            stock_code=stock_data.get("stock_code", ""),
            stock_name=stock_data.get("stock_name", ""),
            momentum_score=momentum,
            value_score=value,
            supply_demand_score=supply,
            volatility_score=volatility,
            composite_score=composite,
        )

    def classify_regime(self, market_data: dict) -> RegimeResult:
        """시장 레짐 분류

        Args:
            market_data: {
                "kospi_prices": list[float],  # 코스피 최근 120일 종가
                "vix": float,                 # VIX 지수
                "fear_greed": float,          # 0~100 (0=극도의 공포, 100=극도의 탐욕)
            }
        """
        prices = market_data.get("kospi_prices", [])
        vix = market_data.get("vix")
        fear_greed = market_data.get("fear_greed", 50)

        # 추세 판단: 20일/60일 이평선 관계
        trend = self._calc_trend(prices)

        # 변동성 레벨
        vol_level = self._classify_volatility(prices, vix)

        # 레짐 결정
        regime = self._determine_regime(trend, vol_level, fear_greed)

        # 레짐별 파라미터
        params = self._regime_parameters(regime, vol_level)

        return RegimeResult(
            regime=regime,
            volatility_level=vol_level,
            **params,
        )

    def calc_dynamic_stop_loss(self, prices: list[float], base_stop: float = -0.10) -> float:
        """ATR 기반 동적 손절 비율

        변동성이 높은 종목은 넓게, 낮은 종목은 타이트하게.
        """
        if len(prices) < 20:
            return base_stop

        atr_pct = self._calc_atr_pct(prices, period=20)

        # ATR 2배를 손절폭으로 사용, 최소 3%, 최대 base_stop의 2배
        # 변동성 높은 종목은 넓게, 낮은 종목은 base_stop 유지
        atr_stop = max(atr_pct * 2, 0.03)
        dynamic_stop = -max(abs(base_stop), min(atr_stop, abs(base_stop) * 2))
        return dynamic_stop

    def calc_dynamic_take_profit(self, prices: list[float], stop_loss: float) -> float:
        """리스크:리워드 = 1:2 기반 동적 익절"""
        return abs(stop_loss) * 2.0

    # ================================================================
    # 팩터 계산 내부 메서드
    # ================================================================

    def _calc_momentum(self, prices: list[float]) -> float:
        """가격 모멘텀 점수 (0~100)

        - 5일/20일/60일 수익률 가중 합산
        - 이평선 정배열 여부
        """
        if len(prices) < 60:
            return 50.0

        ret_5d = (prices[-1] / prices[-5] - 1) if prices[-5] > 0 else 0
        ret_20d = (prices[-1] / prices[-20] - 1) if prices[-20] > 0 else 0
        ret_60d = (prices[-1] / prices[-60] - 1) if prices[-60] > 0 else 0

        # 가중 수익률
        weighted_ret = ret_5d * 0.5 + ret_20d * 0.3 + ret_60d * 0.2

        # 이평선 정배열 보너스
        ma5 = sum(prices[-5:]) / 5
        ma20 = sum(prices[-20:]) / 20
        ma60 = sum(prices[-60:]) / 60
        alignment_bonus = 10 if (ma5 > ma20 > ma60) else (-10 if ma5 < ma20 < ma60 else 0)

        # 수익률을 0~100 스케일로 변환 (-20% ~ +20% → 0 ~ 100)
        score = max(0, min(100, 50 + weighted_ret * 250 + alignment_bonus))
        return score

    def _calc_value(self, per: float | None, pbr: float | None) -> float:
        """밸류 점수 (0~100)

        PER/PBR이 낮을수록 고점수 (저평가)
        """
        score = 50.0

        if per is not None and per > 0:
            # PER 5~30 범위를 100~0으로 매핑
            per_score = max(0, min(100, 100 - (per - 5) * 4))
            score = per_score * 0.6 + score * 0.4

        if pbr is not None and pbr > 0:
            # PBR 0.5~3.0 범위를 100~0으로 매핑
            pbr_score = max(0, min(100, 100 - (pbr - 0.5) * 40))
            score = score * 0.7 + pbr_score * 0.3

        return score

    def _calc_supply_demand(
        self, foreign_net: float, institution_net: float, volumes: list[float],
    ) -> float:
        """수급 점수 (0~100)

        외국인/기관 순매수 + 거래량 증가
        """
        score = 50.0

        # 외국인/기관 순매수 방향
        if foreign_net > 0:
            score += 15
        elif foreign_net < 0:
            score -= 10

        if institution_net > 0:
            score += 10
        elif institution_net < 0:
            score -= 5

        # 거래량 변화 (최근 5일 vs 20일 평균)
        if len(volumes) >= 20:
            vol_5d = sum(volumes[-5:]) / 5
            vol_20d = sum(volumes[-20:]) / 20
            if vol_20d > 0:
                vol_ratio = vol_5d / vol_20d
                if vol_ratio > 1.5:
                    score += 10  # 거래량 급증
                elif vol_ratio < 0.5:
                    score -= 5   # 거래량 급감

        return max(0, min(100, score))

    def _calc_volatility(self, prices: list[float]) -> float:
        """변동성 점수 (0~100, 높을수록 안정적)

        20일 실현변동성 기반
        """
        if len(prices) < 21:
            return 50.0

        returns = [
            (prices[i] / prices[i - 1] - 1) for i in range(-20, 0) if prices[i - 1] > 0
        ]

        if not returns:
            return 50.0

        mean_ret = sum(returns) / len(returns)
        variance = sum((r - mean_ret) ** 2 for r in returns) / max(len(returns) - 1, 1)
        daily_vol = math.sqrt(variance)
        annual_vol = daily_vol * math.sqrt(252)

        # 연간 변동성 10%~60% → 점수 100~0
        score = max(0, min(100, 100 - (annual_vol - 0.10) * 200))
        return score

    # ================================================================
    # 레짐 분류 내부 메서드
    # ================================================================

    def _calc_trend(self, prices: list[float]) -> str:
        """추세 판단: 20일/60일 이평선 관계"""
        if len(prices) < 60:
            return "neutral"

        ma20 = sum(prices[-20:]) / 20
        ma60 = sum(prices[-60:]) / 60
        current = prices[-1]

        if current > ma20 > ma60:
            return "strong_up" if (current / ma60 - 1) > 0.05 else "up"
        if current < ma20 < ma60:
            return "strong_down" if (current / ma60 - 1) < -0.05 else "down"
        return "neutral"

    def _classify_volatility(self, prices: list[float], vix: float | None) -> str:
        """변동성 레벨 분류"""
        if vix is not None:
            if vix >= 30:
                return "고변동"
            if vix >= 20:
                return "중변동"

        # VIX가 없거나 낮으면 실현변동성으로 판단
        if len(prices) >= 21:
            returns = [(prices[i] / prices[i - 1] - 1) for i in range(-20, 0) if prices[i - 1] > 0]
            if returns:
                daily_vol = math.sqrt(sum(r**2 for r in returns) / len(returns))
                annual_vol = daily_vol * math.sqrt(252)
                if annual_vol > 0.30:
                    return "고변동"
                if annual_vol > 0.15:
                    return "중변동"

        return "저변동"

    # 레짐 순서 (하향/상향 조정용)
    _REGIME_ORDER = [
        MarketRegime.STRONG_BEAR,
        MarketRegime.BEAR,
        MarketRegime.SIDEWAYS,
        MarketRegime.BULL,
        MarketRegime.STRONG_BULL,
    ]

    def _determine_regime(self, trend: str, vol_level: str, fear_greed: float) -> MarketRegime:
        """추세 + 변동성 + 심리로 레짐 결정

        1단계: 추세와 변동성으로 기본 레짐 결정
        2단계: 심리지표가 극단적이면 한 단계 감쇄 (추세 ↔ 심리 충돌 시)
        """
        # 1단계: 추세 기반 레짐
        # 주의: "강한 상승 + 고변동" 분기를 명시적으로 처리한다.
        # 이전 구현은 "strong_up and vol != 고변동" 만 잡아서, 강한 상승 + 고변동
        # 케이스가 아래 어느 elif 에도 매칭되지 않아 SIDEWAYS 로 잘못 분류됐음.
        if trend == "strong_up":
            base = MarketRegime.BULL if vol_level == "고변동" else MarketRegime.STRONG_BULL
        elif trend == "up":
            base = MarketRegime.BULL
        elif trend == "strong_down":
            base = MarketRegime.STRONG_BEAR
        elif trend == "down":
            base = MarketRegime.BEAR
        elif fear_greed < 20:
            base = MarketRegime.BEAR
        elif fear_greed > 80:
            base = MarketRegime.BULL
        else:
            base = MarketRegime.SIDEWAYS

        # 2단계: 심리 감쇄 — 추세와 심리가 충돌하면 한 단계 조정
        adjusted = base
        idx = self._REGIME_ORDER.index(base)

        if fear_greed < 20 and idx > 1:
            # 극도의 공포인데 레짐이 SIDEWAYS 이상 → 한 단계 하향
            adjusted = self._REGIME_ORDER[idx - 1]
            logger.info("[레짐] 심리 감쇄: %s → %s (F&G %.0f < 20)", base.value, adjusted.value, fear_greed)
        elif fear_greed > 80 and idx < 3:
            # 극도의 탐욕인데 레짐이 SIDEWAYS 이하 → 한 단계 상향
            adjusted = self._REGIME_ORDER[idx + 1]
            logger.info("[레짐] 심리 감쇄: %s → %s (F&G %.0f > 80)", base.value, adjusted.value, fear_greed)

        return adjusted

    def _regime_parameters(self, regime: MarketRegime, vol_level: str) -> dict:
        """레짐별 권장 파라미터"""
        params = {
            MarketRegime.STRONG_BULL: {
                "recommended_cash_pct": 0.10,
                "recommended_max_position": 0.30,
                "allow_leverage": True,
                "description": "강한 상승장: 적극 매수, 레버리지 활용 가능",
            },
            MarketRegime.BULL: {
                "recommended_cash_pct": 0.15,
                "recommended_max_position": 0.25,
                "allow_leverage": True,
                "description": "상승장: 매수 우위, 추세 추종",
            },
            MarketRegime.SIDEWAYS: {
                "recommended_cash_pct": 0.30,
                "recommended_max_position": 0.20,
                "allow_leverage": False,
                "description": "횡보장: 레버리지 금지, 선별적 매매",
            },
            MarketRegime.BEAR: {
                "recommended_cash_pct": 0.50,
                "recommended_max_position": 0.15,
                "allow_leverage": False,
                "description": "하락장: 현금 비중 확대, 방어적",
            },
            MarketRegime.STRONG_BEAR: {
                "recommended_cash_pct": 0.70,
                "recommended_max_position": 0.10,
                "allow_leverage": False,
                "description": "강한 하락장: 현금 최대, 인버스 ETF 고려",
            },
        }

        result = params[regime]

        # 고변동 시 추가 보수화
        if vol_level == "고변동":
            result = {
                **result,
                "recommended_cash_pct": min(0.70, result["recommended_cash_pct"] + 0.15),
                "recommended_max_position": max(0.10, result["recommended_max_position"] - 0.05),
                "allow_leverage": False,
                "description": result["description"] + " (고변동: 추가 보수화)",
            }

        return result

    def _calc_atr_pct(self, prices: list[float], period: int = 20) -> float:
        """ATR을 종가 대비 비율로 계산"""
        if len(prices) < period + 1:
            return 0.02  # 기본 2%

        true_ranges = []
        for i in range(-period, 0):
            high_low = abs(prices[i] - prices[i - 1])  # 간이 계산 (종가 기반)
            true_ranges.append(high_low)

        atr = sum(true_ranges) / len(true_ranges)
        current_price = prices[-1]

        return atr / current_price if current_price > 0 else 0.02
