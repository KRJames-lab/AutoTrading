"""글로벌 시장 에이전트 - Yahoo Finance 기반"""
import logging

from agents.base import CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.yahoo_finance import YahooFinanceService

logger = logging.getLogger(__name__)


class GlobalMarketAgent(CollectorAgent):
    """글로벌 시장 데이터 수집 (아침 07:30 실행)"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        self._yahoo = YahooFinanceService()

    @property
    def name(self) -> str:
        return "글로벌 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 글로벌 금융시장 분석 전문가야. "
            "미국 3대 지수, 유럽 주요 지수, 아시아 시장, 환율, 원자재 가격을 분석해. "
            "글로벌 시장 동향이 한국 시장에 미칠 영향을 중심으로 분석하고 "
            "특히 미국 시장의 섹터별 흐름이 한국 관련주에 미칠 영향을 짚어줘."
        )

    def collect(self) -> dict:
        """글로벌 시장 데이터 수집"""
        data = {}

        try:
            data["us_indices"] = self._yahoo.get_us_market()
            logger.info("[글로벌] 미국 지수 수집 완료")
        except Exception as e:
            logger.warning("[글로벌] 미국 지수 실패: %s", e)
            data["us_indices"] = {}

        try:
            data["europe_indices"] = self._yahoo.get_europe_market()
            logger.info("[글로벌] 유럽 지수 수집 완료")
        except Exception as e:
            logger.warning("[글로벌] 유럽 지수 실패: %s", e)
            data["europe_indices"] = {}

        try:
            data["asia_indices"] = self._yahoo.get_asia_market()
            logger.info("[글로벌] 아시아 지수 수집 완료")
        except Exception as e:
            logger.warning("[글로벌] 아시아 지수 실패: %s", e)
            data["asia_indices"] = {}

        try:
            data["forex"] = self._yahoo.get_forex()
            logger.info("[글로벌] 환율 수집 완료")
        except Exception as e:
            logger.warning("[글로벌] 환율 실패: %s", e)
            data["forex"] = {}

        try:
            data["commodities"] = self._yahoo.get_commodities()
            logger.info("[글로벌] 원자재 수집 완료")
        except Exception as e:
            logger.warning("[글로벌] 원자재 실패: %s", e)
            data["commodities"] = {}

        try:
            data["us_futures"] = self._yahoo.get_us_futures()
            logger.info("[글로벌] 미국 선물 수집 완료")
        except Exception as e:
            logger.warning("[글로벌] 미국 선물 실패: %s", e)
            data["us_futures"] = {}

        return data

    def _build_analysis_prompt(self, data: dict) -> str:
        import json
        sections = []
        for label, key in [
            ("미국", "us_indices"), ("유럽", "europe_indices"),
            ("아시아", "asia_indices"), ("환율", "forex"),
            ("원자재", "commodities"), ("미국 선물", "us_futures"),
        ]:
            section_data = data.get(key, {})
            if section_data:
                sections.append(f"{label}:\n{json.dumps(section_data, ensure_ascii=False, indent=1)}")
            else:
                sections.append(f"{label}: 데이터 없음")

        return (
            f"글로벌 시장 데이터 (아침 기준):\n\n"
            f"{chr(10).join(sections)}\n\n"
            "위 데이터를 분석해서:\n"
            "1. 전야 글로벌 시장 핵심 이슈\n"
            "2. 한국 시장 영향 (갭 상승/하락 예상)\n"
            "3. 환율 방향 및 외국인 수급 전망\n"
            "4. 한국 연관 섹터 영향 (반도체, 2차전지 등)\n"
            "을 정리해줘."
        )
