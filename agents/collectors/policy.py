"""정책 수집 에이전트 - 한국은행 (Playwright)"""
import logging

from agents.base import CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.scraper import WebScraper, run_scraper_sync

logger = logging.getLogger(__name__)


class PolicyAgent(CollectorAgent):
    """정부 정책, 경제 지표, 금리/환율 정책 수집"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        self._scraper = WebScraper()

    @property
    def name(self) -> str:
        return "정책 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 경제 정책 분석 전문가야. "
            "한국은행 금리 결정, 정부 경제 정책, 금융위 규제 변화 등을 분석해. "
            "정책이 주식시장 전체 및 특정 섹터에 미칠 영향을 평가하고 "
            "투자 전략에 대한 시사점을 제시해."
        )

    def collect(self) -> dict:
        """정책 관련 정보 수집"""
        data = {}

        # 한국은행 보도자료 (RSS - 사이트 리뉴얼 중)
        try:
            data["bok_announcements"] = run_scraper_sync(
                self._scraper.scrape_bok_rss
            )
            logger.info("[정책] 한국은행 보도자료 %d건 수집", len(data["bok_announcements"]))
        except Exception as e:
            logger.warning("[정책] 한국은행 수집 실패: %s", e)
            data["bok_announcements"] = []

        return data

    def _build_analysis_prompt(self, data: dict) -> str:
        bok = data.get("bok_announcements", [])
        bok_text = "\n".join(
            f"- [{item.get('date', '')}] {item.get('title', '')}"
            for item in bok
        )
        return (
            f"최근 정책/경제 동향:\n\n"
            f"한국은행 보도자료:\n{bok_text or '수집 실패'}\n\n"
            "위 정보를 분석해서:\n"
            "1. 주요 정책 변화 및 시장 영향\n"
            "2. 금리/환율 방향성\n"
            "3. 수혜/피해 섹터\n"
            "4. 투자 전략 시사점\n"
            "을 정리해줘."
        )
