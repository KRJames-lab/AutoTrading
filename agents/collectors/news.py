"""뉴스 수집 에이전트 - 네이버 금융, Yahoo Finance + 기사 본문"""
import logging

from agents.base import AgentResult, CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from core.sanitizer import sanitize_external_text
from services.article_fetcher import fetch_articles_bulk
from services.yahoo_finance import YahooFinanceService
from services.scraper import WebScraper, run_scraper_sync

logger = logging.getLogger(__name__)


class NewsAgent(CollectorAgent):
    """국내외 주요 경제/증시 뉴스 수집 및 분석"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        self._yahoo = YahooFinanceService()
        self._scraper = WebScraper()

    @property
    def name(self) -> str:
        return "뉴스 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 금융 뉴스 분석 전문가야. "
            "수집된 뉴스를 분석해서 한국 주식시장에 미칠 영향을 평가해. "
            "각 뉴스의 영향도를 '긍정/부정/중립'으로 분류하고, "
            "가장 중요한 뉴스 TOP 5를 선정해서 시장 영향을 상세히 분석해. "
            "특히 특정 섹터나 종목에 직접적 영향이 있는 뉴스는 종목명과 함께 명시해."
        )

    def collect(self) -> dict:
        """여러 소스에서 뉴스 수집"""
        news_items = []

        # 네이버 금융 뉴스 (Playwright)
        try:
            naver_news = run_scraper_sync(self._scraper.scrape_naver_finance_news)
            news_items.extend(naver_news)
            logger.info("[뉴스] 네이버 금융 %d건 수집", len(naver_news))
        except Exception as e:
            logger.warning("[뉴스] 네이버 금융 수집 실패: %s", e)

        # Yahoo Finance 뉴스 (API)
        try:
            yahoo_kr = self._yahoo.get_news("^KS11")  # 코스피 관련 뉴스
            yahoo_global = self._yahoo.get_news("^GSPC")  # S&P500 관련 뉴스
            news_items.extend(yahoo_kr)
            news_items.extend(yahoo_global)
            logger.info("[뉴스] Yahoo Finance %d건 수집", len(yahoo_kr) + len(yahoo_global))
        except Exception as e:
            logger.warning("[뉴스] Yahoo Finance 수집 실패: %s", e)

        # KIS 시황 뉴스 + 보유 종목 뉴스
        try:
            from services.kis_api import KISApiService
            kis = KISApiService.get_instance()

            # 시황 뉴스 (종목코드 빈문자열 = 전체 시황)
            kis_market_news = kis.get_news_title("", count=10)
            for n in kis_market_news:
                news_items.append({
                    "source": "KIS시황",
                    "title": n.get("title", ""),
                    "summary": "",
                    "url": "",
                })
            logger.info("[뉴스] KIS 시황 %d건 수집", len(kis_market_news))

            # 보유 종목별 뉴스
            portfolio = self._db.get_portfolio()
            for h in portfolio:
                code = h.get("stock_code", "")
                if not code:
                    continue
                stock_news = kis.get_news_title(code, count=5)
                for n in stock_news:
                    news_items.append({
                        "source": f"KIS({h.get('stock_name', code)})",
                        "title": n.get("title", ""),
                        "summary": "",
                        "url": "",
                    })
                if stock_news:
                    logger.info("[뉴스] KIS %s %d건 수집", h.get("stock_name"), len(stock_news))
        except Exception as e:
            logger.warning("[뉴스] KIS 뉴스 수집 실패: %s", e)

        # 주요 뉴스 본문 수집 (상위 20건)
        if news_items:
            try:
                news_items = fetch_articles_bulk(news_items, max_articles=20)
            except Exception as e:
                logger.warning("[뉴스] 기사 본문 수집 실패: %s", e)

        return {"news_items": news_items, "source_count": len(news_items)}

    def _build_analysis_prompt(self, data: dict) -> str:
        lines = []
        for item in data.get("news_items", []):
            source = item.get("source", "?")
            title = item.get("title", "")
            summary = item.get("summary", "")
            body = item.get("body", "")

            line = f"### [{source}] {title}"
            if summary:
                line += f"\n요약: {summary}"
            if body:
                line += f"\n본문:\n{body[:1500]}"
            lines.append(line)

        news_text = "\n\n".join(lines)

        return (
            f"오늘 수집된 주요 뉴스 {data.get('source_count', 0)}건:\n\n"
            f"{news_text}\n\n"
            "위 뉴스를 분석해서:\n"
            "1. 시장 전체 영향 (긍정/부정/중립)\n"
            "2. 주요 뉴스 TOP 5 상세 분석 (본문 내용 기반)\n"
            "3. 특정 섹터/종목 영향\n"
            "4. 내일 시장 전망\n"
            "5. 내일 예정된 주요 이벤트/연설/발표 "
            "(기사에서 언급된 정상회담, 대통령 연설, 관세 발표, "
            "중앙은행 발언, 실적 발표, 경제지표 발표 등 — 시간과 예상 영향 명시)\n"
            "을 정리해줘.\n\n"
            "중요: 5번은 아직 일어나지 않았지만 내일 예정된 이벤트를 "
            "기사 내용에서 추출하는 것이다. 장중 변동성을 유발할 수 있는 "
            "이벤트가 있다면 반드시 포함해."
        )

    def extract_events(self, news_items: list) -> list[dict]:
        """수집된 뉴스에서 내일 장중 예정 이벤트 구조화 추출

        Returns:
            [{"time": "HH:MM", "title": "...", "predicted_impact": "HIGH/MEDIUM/LOW",
              "affected_sectors": [...], "reduction_ratio": 0.0~1.0, "reasoning": "..."}]
        """
        if not news_items:
            return []

        # 외부 텍스트(뉴스 제목·본문·요약)는 LLM 프롬프트에 삽입하기 전에
        # 인젝션 방어를 반드시 거친다. analyze() 경로와 달리 extract_events 는
        # CollectorAgent 의 자동 sanitize 를 우회하므로 여기서 명시 호출.
        lines = []
        for item in news_items[:20]:
            title = sanitize_external_text(item.get("title", ""), max_length=300)
            body = sanitize_external_text(item.get("body", ""), max_length=300)
            summary = sanitize_external_text(item.get("summary", ""), max_length=200)
            line = f"- {title}"
            if body:
                line += f"\n  {body}"
            elif summary:
                line += f"\n  {summary}"
            lines.append(line)

        news_text = "\n".join(lines)

        result = self._claude.ask_json(
            prompt=(
                f"다음 뉴스에서 내일 한국 장중(09:00~15:30 KST) 예정된 "
                "주요 이벤트를 추출해.\n\n"
                f"{news_text}\n\n"
                "추출 대상: 정상회담, 대통령/총리 연설, 관세/무역 발표, "
                "중앙은행 총재 발언, 주요 기업 실적 발표, 핵심 경제지표 발표 등.\n\n"
                "JSON 형식:\n"
                '{"events": [{"time": "HH:MM", "title": "이벤트명", '
                '"predicted_impact": "HIGH/MEDIUM/LOW", '
                '"affected_sectors": ["섹터1"], '
                '"reduction_ratio": 0.0~1.0, '
                '"reasoning": "근거"}]}\n\n'
                "- time은 한국시간(KST) 기준\n"
                "- reduction_ratio: 해당 섹터 매수 비중 축소율 "
                "(0.5 = 비중을 50%로 축소)\n"
                '- 이벤트가 없으면 {"events": []}를 반환\n'
                "- 시간을 특정할 수 없으면 time을 빈 문자열로"
            ),
            model="sonnet",
            system_prompt=(
                "너는 금융 이벤트 스케줄 분석가야. "
                "뉴스에서 내일 예정된 시장 영향 이벤트만 정확히 추출해. "
                "확실하지 않은 이벤트는 포함하지 마."
            ),
            required_fields=["events"],
        )

        if "error" in result:
            logger.warning("[뉴스] 내일 이벤트 추출 실패: %s", result["error"])
            return []

        events = result.get("events", [])
        if events:
            logger.info("[뉴스] 내일 이벤트 %d건 추출", len(events))
        return events
