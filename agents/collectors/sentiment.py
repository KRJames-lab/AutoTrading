"""시장 심리 에이전트 - VIX, Fear & Greed (Yahoo Finance + Playwright)"""
import logging

from agents.base import CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.yahoo_finance import YahooFinanceService
from services.scraper import WebScraper, run_scraper_sync

logger = logging.getLogger(__name__)


class SentimentAgent(CollectorAgent):
    """시장 심리 지표 수집 및 분석"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        self._yahoo = YahooFinanceService()
        self._scraper = WebScraper()

    @property
    def name(self) -> str:
        return "심리 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 시장 심리 분석 전문가야. "
            "VIX 지수, CNN Fear & Greed Index, 국내 투자자 심리 지표 등을 분석해. "
            "시장이 과열인지 침체인지 판단하고, "
            "역발상 투자 관점에서의 시사점도 함께 제시해."
        )

    def collect(self) -> dict:
        """심리 지표 수집"""
        data = {}

        # VIX (Yahoo Finance)
        try:
            data["vix"] = self._yahoo.get_vix()
            logger.info("[심리] VIX 수집 완료: %s", data["vix"].get("price", "?"))
        except Exception as e:
            logger.warning("[심리] VIX 수집 실패: %s", e)
            data["vix"] = {}

        # Fear & Greed (Playwright)
        try:
            data["fear_greed"] = run_scraper_sync(self._scraper.scrape_fear_greed_index)
            logger.info("[심리] Fear & Greed 수집 완료: %s", data["fear_greed"].get("score", "?"))
        except Exception as e:
            logger.warning("[심리] Fear & Greed 수집 실패: %s", e)
            data["fear_greed"] = {"score": None, "label": "수집 실패", "unavailable": True}

        return data

    def _build_analysis_prompt(self, data: dict) -> str:
        vix = data.get("vix", {})
        fg = data.get("fear_greed", {})
        vix_change = vix.get("change_pct")
        vix_change_str = f"{float(vix_change):.1%}" if vix_change is not None else "N/A"
        return (
            f"시장 심리 지표:\n\n"
            f"VIX: {vix.get('price', '?')} (변동 {vix_change_str})\n"
            f"Fear & Greed: {fg.get('score', '?')}/100 ({fg.get('label', '?')})\n\n"
            "위 지표를 종합해서:\n"
            "1. 현재 시장 심리 상태 (극도의 공포 ~ 극도의 탐욕)\n"
            "2. 과열/침체 판단\n"
            "3. 역발상 투자 관점 시사점\n"
            "4. 포지션 크기 조절 제안\n"
            "을 정리해줘."
        )
