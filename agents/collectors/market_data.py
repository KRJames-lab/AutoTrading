"""시장 데이터 수집 에이전트 - 한국투자증권 API"""
import logging

from agents.base import CollectorAgent

def _safe_pct(value, fallback=0) -> float:
    """change_pct 등 % 값을 안전하게 float로 변환"""
    if value is None:
        return fallback
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback
from core.claude_client import ClaudeClient
from core.database import Database
from services.kis_api import KISApiService

logger = logging.getLogger(__name__)


class MarketDataAgent(CollectorAgent):
    """한국 시장 데이터 수집 (지수, 거래량, 외국인/기관 수급)"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        try:
            self._kis = KISApiService.get_instance()
        except ValueError as e:
            logger.error("[시장데이터] KIS API 초기화 실패: %s", e)
            self._kis = None

    @property
    def name(self) -> str:
        return "시장데이터 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 한국 주식시장 데이터 분석 전문가야. "
            "코스피/코스닥 지수, 거래량, 외국인/기관 수급 데이터를 분석해. "
            "시장의 전반적 흐름, 수급 동향, 주도 섹터를 파악하고 "
            "내일 시장에 대한 데이터 기반 전망을 제시해."
        )

    def collect(self) -> dict:
        """한투 API에서 시장 데이터 수집"""
        data = {}

        if self._kis is None:
            logger.warning("[시장데이터] KIS API 미초기화 - 수집 건너뜀")
            return data

        # 코스피/코스닥 현재가
        try:
            data["kospi"] = self._kis.get_current_price("0001")  # 코스피 지수
            data["kosdaq"] = self._kis.get_current_price("1001")  # 코스닥 지수
            logger.info("[시장] 지수 수집 완료")
        except Exception as e:
            logger.warning("[시장] 지수 수집 실패: %s", e)

        # 거래량 상위
        try:
            data["volume_leaders"] = self._kis.get_volume_leaders("J")  # 코스피
            logger.info("[시장] 거래량 상위 %d종목", len(data.get("volume_leaders", [])))
        except Exception as e:
            logger.warning("[시장] 거래량 상위 실패: %s", e)
            data["volume_leaders"] = []

        # 보유 종목 외국인/기관 수급 동향
        portfolio = self._db.get_portfolio()
        investor_trends = {}
        for h in portfolio:
            code = h.get("stock_code", "")
            if not code:
                continue
            try:
                trends = self._kis.get_investor_trends(code)
                if trends:
                    investor_trends[code] = {
                        "stock_name": h.get("stock_name", code),
                        **trends,
                    }
                    logger.info(
                        "[시장] %s 수급: 외국인 %+d, 기관 %+d",
                        h.get("stock_name"),
                        trends.get("foreign_net", 0),
                        trends.get("institution_net", 0),
                    )
            except Exception as e:
                logger.warning("[시장] %s 수급 조회 실패: %s", code, e)
        data["investor_trends"] = investor_trends

        # 등락률 순위 (상승 TOP 10 + 하락 TOP 10)
        try:
            data["fluctuation_up"] = self._kis.get_fluctuation("1")
            data["fluctuation_down"] = self._kis.get_fluctuation("0")
            logger.info(
                "[시장] 등락률 상위 %d + 하위 %d종목",
                len(data.get("fluctuation_up", [])),
                len(data.get("fluctuation_down", [])),
            )
        except Exception as e:
            logger.warning("[시장] 등락률 조회 실패: %s", e)

        # 업종별 지수 (10개 업종)
        INDEX_CODES = {
            "1028": "반도체",
            "1029": "2차전지",
            "1030": "바이오",
            "1012": "자동차",
            "1024": "금융",
            "1027": "IT",
            "1018": "화학",
            "1019": "철강",
            "1016": "건설",
            "1025": "운수장비",
        }
        sector_indices = {}
        for code, name in INDEX_CODES.items():
            try:
                idx = self._kis.get_index_price(code)
                if idx:
                    sector_indices[code] = {**idx, "sector_name": name}
            except Exception as e:
                logger.warning("[시장] %s 업종 지수 조회 실패: %s", name, e)
        data["sector_indices"] = sector_indices
        if sector_indices:
            logger.info("[시장] 업종 지수 %d개 조회", len(sector_indices))

        return data

    def _build_analysis_prompt(self, data: dict) -> str:
        kospi = data.get("kospi", {})
        kosdaq = data.get("kosdaq", {})
        leaders = data.get("volume_leaders", [])
        investor_trends = data.get("investor_trends", {})
        fluctuation_up = data.get("fluctuation_up", [])
        fluctuation_down = data.get("fluctuation_down", [])
        sector_indices = data.get("sector_indices", {})

        leaders_text = "\n".join(
            f"  {v.get('stock_name', '?')}: {v.get('price', 0):,}원 ({_safe_pct(v.get('change_pct')):+.1%})"
            for v in leaders[:10]
        )

        trends_text = "\n".join(
            f"  {t['stock_name']} ({code}): "
            f"외국인 {t.get('foreign_net', 0):+,}주, "
            f"기관 {t.get('institution_net', 0):+,}주, "
            f"개인 {t.get('individual_net', 0):+,}주"
            for code, t in investor_trends.items()
        )

        fluct_up_text = "\n".join(
            f"  {v.get('stock_name', '?')} {_safe_pct(v.get('change_pct')):+.1%}"
            for v in fluctuation_up[:10]
        )

        fluct_down_text = "\n".join(
            f"  {v.get('stock_name', '?')} {_safe_pct(v.get('change_pct')):+.1%}"
            for v in fluctuation_down[:10]
        )

        sector_text = "\n".join(
            f"  {idx.get('sector_name', code)} {_safe_pct(idx.get('change_pct')):+.1%}"
            for code, idx in sector_indices.items()
        )

        return (
            f"오늘 한국 시장 데이터:\n\n"
            f"코스피: {kospi.get('price', '?')} ({_safe_pct(kospi.get('change_pct')):+.1%})\n"
            f"코스닥: {kosdaq.get('price', '?')} ({_safe_pct(kosdaq.get('change_pct')):+.1%})\n\n"
            f"거래량 상위 10:\n{leaders_text or '데이터 없음'}\n\n"
            f"등락률 상위 10:\n{fluct_up_text or '데이터 없음'}\n\n"
            f"등락률 하위 10:\n{fluct_down_text or '데이터 없음'}\n\n"
            f"업종별 지수:\n{sector_text or '데이터 없음'}\n\n"
            f"보유 종목 투자자별 순매수:\n{trends_text or '데이터 없음'}\n\n"
            "위 데이터를 분석해서:\n"
            "1. 시장 전반적 흐름 (상승/하락/횡보)\n"
            "2. 보유 종목 수급 동향 핵심 포인트 (외국인/기관 매수세 방향)\n"
            "3. 주도 섹터 및 소외 섹터\n"
            "4. 내일 시장 데이터 기반 전망\n"
            "을 정리해줘."
        )
