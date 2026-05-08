"""기술적 분석 에이전트 - 이평선, RSI, MACD, 볼린저밴드"""
import logging
import math

from agents.base import AgentResult, CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.kis_api import KISApiService

logger = logging.getLogger(__name__)


class TechnicalAgent(CollectorAgent):
    """주요 종목의 기술적 지표를 계산하고 LLM으로 해석"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        try:
            self._kis = KISApiService.get_instance()
        except ValueError as e:
            logger.error("[기술분석] KIS API 초기화 실패: %s", e)
            self._kis = None

    @property
    def name(self) -> str:
        return "기술분석 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 기술적 분석(Technical Analysis) 전문가야. "
            "각 종목의 기술적 지표를 분석해서 진입/청산 타이밍을 판단해.\n\n"
            "분석 원칙:\n"
            "- 이평선 배열(정배열/역배열)로 추세 확인\n"
            "- RSI 과매수(>70)/과매도(<30) 구간 식별\n"
            "- MACD 시그널 교차로 모멘텀 전환 감지\n"
            "- 볼린저밴드 이탈/복귀로 변동성 돌파 판단\n"
            "- 거래량과 가격의 괴리(다이버전스) 주의\n"
            "- 일목균형표 구름대 지지/저항"
        )

    def collect(self) -> dict:
        """관심 종목의 기술적 지표 계산"""
        # TODO: 한투 API에서 일봉 데이터 조회
        # 현재는 포트폴리오 보유 종목 + 전일 거래량 상위 종목 대상
        target_stocks = self._get_target_stocks()
        indicators = {}

        for stock in target_stocks:
            code = stock.get("stock_code", "")
            prices = stock.get("prices", [])
            volumes = stock.get("volumes", [])

            if len(prices) < 26:
                continue

            indicators[code] = {
                "stock_name": stock.get("stock_name", code),
                "current_price": prices[-1] if prices else 0,
                "ma": self._calc_moving_averages(prices),
                "rsi": self._calc_rsi(prices),
                "macd": self._calc_macd(prices),
                "bollinger": self._calc_bollinger(prices),
                "volume_trend": self._calc_volume_trend(volumes),
            }

        return {"indicators": indicators, "count": len(indicators)}

    def _get_target_stocks(self) -> list[dict]:
        """분석 대상 종목 (보유 종목의 일봉 데이터를 한투 API에서 조회)"""
        if self._kis is None:
            logger.warning("[기술분석] KIS API 미초기화 - 일봉 조회 건너뜀")
            return []

        portfolio = self._db.get_portfolio()
        result = []

        for h in portfolio:
            code = h.get("stock_code", "")
            if not code:
                continue

            try:
                daily = self._kis.get_daily_prices(code, days=120)

                # 날짜 기준 오래된 순서로 정렬 (API가 최신순 반환)
                daily_sorted = sorted(daily, key=lambda d: d.get("date", ""))
                prices = [d["close"] for d in daily_sorted if d.get("close", 0) > 0]
                volumes = [d["volume"] for d in daily_sorted if d.get("volume", 0) >= 0]

                result.append({
                    "stock_code": code,
                    "stock_name": h.get("stock_name", code),
                    "prices": prices,
                    "volumes": volumes,
                })
                logger.info("[기술분석] %s 일봉 %d일 조회", h.get("stock_name"), len(prices))
            except Exception as e:
                logger.warning("[기술분석] %s 일봉 조회 실패: %s", code, e)

        return result

    def _calc_moving_averages(self, prices: list[float]) -> dict:
        """이동평균선 (5/20/60/120일)"""
        result = {}
        for period in [5, 20, 60, 120]:
            if len(prices) >= period:
                ma = sum(prices[-period:]) / period
                result[f"ma{period}"] = round(ma, 2)
            else:
                result[f"ma{period}"] = None

        # 배열 판단
        ma5 = result.get("ma5")
        ma20 = result.get("ma20")
        ma60 = result.get("ma60")

        if all(v is not None for v in [ma5, ma20, ma60]):
            if ma5 > ma20 > ma60:
                result["alignment"] = "정배열 (상승 추세)"
            elif ma5 < ma20 < ma60:
                result["alignment"] = "역배열 (하락 추세)"
            else:
                result["alignment"] = "혼조"
        else:
            result["alignment"] = "데이터 부족"

        return result

    def _calc_rsi(self, prices: list[float], period: int = 14) -> dict:
        """RSI (Relative Strength Index)"""
        if len(prices) < period + 1:
            return {"value": None, "signal": "데이터 부족"}

        changes = [prices[i] - prices[i - 1] for i in range(-period, 0)]
        gains = [c for c in changes if c > 0]
        losses = [-c for c in changes if c < 0]

        avg_gain = sum(gains) / period if gains else 0
        avg_loss = sum(losses) / period if losses else 0

        if avg_loss == 0:
            rsi = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            rsi = 100 - (100 / (1 + rs))

        signal = "중립"
        if rsi >= 70:
            signal = "과매수 (매도 고려)"
        elif rsi <= 30:
            signal = "과매도 (매수 고려)"

        return {"value": round(rsi, 1), "signal": signal}

    def _calc_macd(
        self, prices: list[float], fast: int = 12, slow: int = 26, signal: int = 9,
    ) -> dict:
        """MACD (Moving Average Convergence Divergence)"""
        if len(prices) < slow + signal:
            return {"macd": None, "signal": None, "histogram": None, "interpretation": "데이터 부족"}

        ema_fast = self._ema(prices, fast)
        ema_slow = self._ema(prices, slow)

        macd_line = ema_fast - ema_slow

        # 시그널 라인 (MACD의 9일 EMA) - 간이 계산
        macd_values = []
        for i in range(slow + signal, len(prices) + 1):
            ef = self._ema(prices[:i], fast)
            es = self._ema(prices[:i], slow)
            macd_values.append(ef - es)

        signal_line = self._ema_from_values(macd_values, signal) if len(macd_values) >= signal else macd_line
        histogram = macd_line - signal_line

        interpretation = "중립"
        if macd_line > signal_line and histogram > 0:
            interpretation = "상승 모멘텀 (골든크로스)"
        elif macd_line < signal_line and histogram < 0:
            interpretation = "하락 모멘텀 (데드크로스)"

        return {
            "macd": round(macd_line, 2),
            "signal": round(signal_line, 2),
            "histogram": round(histogram, 2),
            "interpretation": interpretation,
        }

    def _calc_bollinger(self, prices: list[float], period: int = 20, num_std: float = 2.0) -> dict:
        """볼린저밴드"""
        if len(prices) < period:
            return {"upper": None, "middle": None, "lower": None, "position": "데이터 부족"}

        recent = prices[-period:]
        middle = sum(recent) / period
        variance = sum((p - middle) ** 2 for p in recent) / period
        std = math.sqrt(variance)

        upper = middle + num_std * std
        lower = middle - num_std * std
        current = prices[-1]

        if current > upper:
            position = "상단 돌파 (과매수/추세 강세)"
        elif current < lower:
            position = "하단 이탈 (과매도/추세 약세)"
        else:
            band_width = upper - lower
            pct_b = (current - lower) / band_width if band_width > 0 else 0.5
            position = f"밴드 내 ({pct_b:.0%} 위치)"

        return {
            "upper": round(upper, 2),
            "middle": round(middle, 2),
            "lower": round(lower, 2),
            "position": position,
        }

    def _calc_volume_trend(self, volumes: list[float]) -> dict:
        """거래량 추세"""
        if len(volumes) < 20:
            return {"trend": "데이터 부족", "ratio": None}

        vol_5d = sum(volumes[-5:]) / 5
        vol_20d = sum(volumes[-20:]) / 20
        ratio = vol_5d / vol_20d if vol_20d > 0 else 1.0

        trend = "보통"
        if ratio > 2.0:
            trend = "거래량 폭증 (주의)"
        elif ratio > 1.5:
            trend = "거래량 증가"
        elif ratio < 0.5:
            trend = "거래량 급감"

        return {"trend": trend, "ratio": round(ratio, 2)}

    def _ema(self, prices: list[float], period: int) -> float:
        """지수이동평균 (EMA)"""
        if len(prices) < period:
            return prices[-1] if prices else 0

        multiplier = 2 / (period + 1)
        ema = sum(prices[:period]) / period

        for price in prices[period:]:
            ema = (price - ema) * multiplier + ema

        return ema

    def _ema_from_values(self, values: list[float], period: int) -> float:
        """값 리스트에서 EMA 계산"""
        if len(values) < period:
            return values[-1] if values else 0

        multiplier = 2 / (period + 1)
        ema = sum(values[:period]) / period

        for v in values[period:]:
            ema = (v - ema) * multiplier + ema

        return ema

    def _build_analysis_prompt(self, data: dict) -> str:
        indicators = data.get("indicators", {})
        if not indicators:
            return "분석할 기술적 지표 데이터가 없습니다."

        lines = []
        for code, ind in indicators.items():
            lines.append(
                f"\n### {ind.get('stock_name', code)} ({code}) "
                f"현재가: {ind.get('current_price', 0):,.0f}원\n"
                f"- 이평선: {ind.get('ma', {})}\n"
                f"- RSI: {ind.get('rsi', {})}\n"
                f"- MACD: {ind.get('macd', {})}\n"
                f"- 볼린저밴드: {ind.get('bollinger', {})}\n"
                f"- 거래량: {ind.get('volume_trend', {})}"
            )

        return (
            f"기술적 분석 대상: {data.get('count', 0)}종목\n"
            f"{''.join(lines)}\n\n"
            "위 기술적 지표를 종합해서:\n"
            "1. 종목별 기술적 매매 신호 (매수/매도/관망)\n"
            "2. 주요 지지선/저항선\n"
            "3. 단기 추세 전망\n"
            "4. 주의해야 할 기술적 패턴\n"
            "을 정리해줘.\n\n"
            "중요: 각 종목 분석 시 반드시 '종목명 (종목코드)' 형식으로 "
            "종목을 명시해. 1종목이라도 생략하지 마."
        )
