"""매크로 경제 캘린더 에이전트 - Investing.com 경제 이벤트 수집"""
import logging

from agents.base import CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.scraper import run_scraper_sync, WebScraper

logger = logging.getLogger(__name__)


class MacroCalendarAgent(CollectorAgent):
    """매크로 경제 캘린더 수집 및 분석"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "sonnet"):
        super().__init__(claude, db, model)
        self._scraper = WebScraper()

    @property
    def name(self) -> str:
        return "매크로 캘린더 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 매크로 경제 캘린더 분석 전문가야. "
            "글로벌 주요 경제 이벤트(FOMC, 고용지표, PMI, CPI 등)를 분석하고 "
            "한국 시장에 미치는 영향을 평가해. "
            "특히 미국 연준 정책, 중국 경제지표, 한국은행 금리 결정 등 "
            "한국 증시에 직접적 영향을 주는 이벤트에 집중해."
        )

    def collect(self) -> dict:
        """경제 캘린더 이벤트 수집"""
        try:
            events = run_scraper_sync(self._scraper.scrape_economic_calendar)
            logger.info("[매크로 캘린더] 이벤트 %d건 수집", len(events))
        except Exception as e:
            logger.warning("[매크로 캘린더] 수집 실패: %s", e)
            events = []

        return {"events": events}

    def _build_analysis_prompt(self, data: dict) -> str:
        events = data.get("events", [])

        if not events:
            return (
                "오늘 경제 캘린더에서 수집된 주요 이벤트가 없습니다.\n"
                "일반적인 매크로 리스크 요인과 한국 시장 전망을 간략히 정리해줘."
            )

        lines = []
        for ev in events:
            stars = "*" * ev.get("importance", 0)
            line = (
                f"- [{stars}] {ev.get('time', '?')} | "
                f"{ev.get('country', '?')} | {ev.get('event', '?')} | "
                f"실제: {ev.get('actual', '-')} | "
                f"예측: {ev.get('forecast', '-')} | "
                f"이전: {ev.get('previous', '-')}"
            )
            lines.append(line)

        events_text = "\n".join(lines)

        return (
            f"오늘의 주요 경제 이벤트 ({len(events)}건, 중요도 2성 이상):\n\n"
            f"{events_text}\n\n"
            "위 이벤트를 분석해서:\n"
            "1. 오늘 핵심 이벤트와 예상 시장 영향\n"
            "2. 한국 시장에 중요한 이벤트 (FOMC, 중국 PMI, 미국 고용 등)\n"
            "3. 실제값 vs 예측값 서프라이즈 분석 (발표된 항목)\n"
            "4. 오늘 트레이딩 리스크 평가 (고위험/중위험/저위험)\n"
            "을 정리해줘."
        )
