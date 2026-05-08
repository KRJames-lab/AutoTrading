"""글로벌 뉴스 수집 에이전트 - 야간 해외 비즈니스/테크 뉴스"""
import logging
import xml.etree.ElementTree as ET

import httpx

from agents.base import AgentResult, CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from core.sanitizer import sanitize_external_text
from services.article_fetcher import fetch_articles_bulk
from services.truth_social_client import TruthSocialClient
from services.x_client import XClient
from services.yahoo_finance import YahooFinanceService

logger = logging.getLogger(__name__)

GOOGLE_RSS_URLS = {
    "비즈니스": (
        "https://news.google.com/rss/topics/"
        "CAAqJggKIiBDQkFTRWdvSUwyMHZNRGx6TVdZU0FtdHZHZ0pMVWlnQVAB"
        "?hl=ko&gl=KR&ceid=KR:ko"
    ),
    "테크": (
        "https://news.google.com/rss/topics/"
        "CAAqJggKIiBDQkFTRWdvSUwyMHZNRGRqTVhZU0FtdHZHZ0pMVWlnQVAB"
        "?hl=ko&gl=KR&ceid=KR:ko"
    ),
    "세계": (
        "https://news.google.com/rss/topics/"
        "CAAqJggKIiBDQkFTRWdvSUwyMHZNRFp0Y1RjU0FtdHZHZ0pMVWlnQVAB"
        "?hl=ko&gl=KR&ceid=KR:ko"
    ),
}


class GlobalNewsAgent(CollectorAgent):
    """야간 글로벌 비즈니스/테크 뉴스 수집 및 한국 시장 영향 분석"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        self._yahoo = YahooFinanceService()
        self._x = XClient()
        self._truth = TruthSocialClient()

    @property
    def name(self) -> str:
        return "글로벌 뉴스 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 글로벌 금융/테크 뉴스 분석 전문가야. "
            "해외 야간 뉴스를 분석해서 한국 주식시장에 미칠 영향을 평가해. "
            "특히 미국/유럽 시장 움직임, 빅테크 실적, 통화정책, 지정학 리스크가 "
            "한국 특정 섹터와 종목에 미치는 파급 효과를 구체적으로 분석해."
        )

    def collect(self) -> dict:
        """Google News RSS + Yahoo Finance 뉴스 수집"""
        news_items = []

        for category, url in GOOGLE_RSS_URLS.items():
            try:
                items = self._fetch_rss(url, category)
                news_items.extend(items)
                logger.info("[글로벌 뉴스] Google RSS '%s' %d건 수집", category, len(items))
            except Exception as e:
                logger.warning("[글로벌 뉴스] Google RSS '%s' 수집 실패: %s", category, e)

        for symbol, label in [("^GSPC", "S&P500"), ("^IXIC", "Nasdaq")]:
            try:
                yahoo_news = self._yahoo.get_news(symbol)
                news_items.extend(yahoo_news)
                logger.info("[글로벌 뉴스] Yahoo %s %d건 수집", label, len(yahoo_news))
            except Exception as e:
                logger.warning("[글로벌 뉴스] Yahoo %s 수집 실패: %s", label, e)

        if news_items:
            try:
                news_items = fetch_articles_bulk(news_items, max_articles=10)
            except Exception as e:
                logger.warning("[글로벌 뉴스] 기사 본문 수집 실패: %s", e)

        # X (Twitter) 유명인사 트윗 수집
        x_tweets = []
        try:
            x_tweets = self._x.fetch_recent_tweets(hours=24)
        except Exception as e:
            logger.warning("[글로벌 뉴스] X 트윗 수집 실패: %s", e)

        # Truth Social 포스트 수집 (6시간 — 트럼프 독점 계약 활용)
        truth_posts = []
        try:
            truth_posts = self._truth.fetch_recent_posts(hours=6)
        except Exception as e:
            logger.warning("[글로벌 뉴스] Truth Social 수집 실패: %s", e)

        return {
            "news_items": news_items,
            "x_tweets": x_tweets,
            "truth_social_posts": truth_posts,
            "source_count": len(news_items) + len(x_tweets) + len(truth_posts),
        }

    def analyze(self, data: dict) -> AgentResult:
        """분석 결과에 데이터 소스 카운트를 executive_summary에 추가"""
        result = super().analyze(data)
        if not result.success:
            return result

        news_count = len(result.data.get("news_items", []))
        tweet_count = len(result.data.get("x_tweets", []))
        truth_count = len(result.data.get("truth_social_posts", []))
        source_line = (
            f"[데이터 소스: 뉴스 {news_count}건 + X 트윗 {tweet_count}건"
            f" + Truth Social {truth_count}건]"
        )
        updated_summary = (
            f"{source_line}\n{result.executive_summary}"
            if result.executive_summary
            else source_line
        )
        return AgentResult(
            agent_name=result.agent_name,
            success=result.success,
            data=result.data,
            summary=result.summary,
            executive_summary=updated_summary,
            timestamp=result.timestamp,
        )

    def _fetch_rss(self, url: str, category: str) -> list[dict]:
        """Google News RSS 피드 파싱"""
        resp = httpx.get(
            url,
            timeout=15,
            headers={"User-Agent": "Mozilla/5.0 AutoTrading/1.0"},
        )
        resp.raise_for_status()

        root = ET.fromstring(resp.text)
        items = []
        for item in root.findall(".//item")[:10]:
            items.append({
                "title": item.findtext("title", ""),
                "link": item.findtext("link", ""),
                "published": item.findtext("pubDate", ""),
                "source": f"Google News ({category})",
            })
        return items

    def _build_analysis_prompt(self, data: dict) -> str:
        lines = []
        for item in data.get("news_items", []):
            source = item.get("source", "?")
            title = item.get("title", "")
            body = item.get("body", "")
            line = f"### [{source}] {title}"
            if body:
                line += f"\n본문:\n{body[:1500]}"
            lines.append(line)

        news_text = "\n\n".join(lines)

        # X 트윗 섹션 추가
        tweet_text = self._format_tweets(data.get("x_tweets", []))

        # Truth Social 포스트 섹션 추가
        truth_text = self._format_truth_posts(
            data.get("truth_social_posts", []),
        )

        return self._analysis_prompt(
            news_text, tweet_text, truth_text, data.get("source_count", 0),
        )

    @staticmethod
    def _format_tweets(tweets: list[dict]) -> str:
        """X 트윗을 분석 프롬프트용 텍스트로 포맷"""
        if not tweets:
            return ""
        lines = []
        for t in tweets:
            username = t.get("username", "?")
            text = sanitize_external_text(t.get("text", ""), max_length=500)
            created = t.get("created_at", "")[:16] or "시간 미상"
            quote_tag = " [인용]" if t.get("is_quote") else ""
            lines.append(f"- @{username} ({created}{quote_tag}): {text}")
        return "\n".join(lines)

    @staticmethod
    def _format_truth_posts(posts: list[dict]) -> str:
        """Truth Social 포스트를 분석 프롬프트용 텍스트로 포맷"""
        if not posts:
            return ""
        lines = []
        for p in posts:
            username = p.get("username", "?")
            text = sanitize_external_text(p.get("text", ""), max_length=500)
            created = p.get("created_at", "")[:16] or "시간 미상"
            repost_tag = " [리포스트]" if p.get("is_repost") else ""
            lines.append(f"- @{username} ({created}{repost_tag}): {text}")
        return "\n".join(lines)

    def _analysis_prompt(
        self, news_text: str, tweet_text: str, truth_text: str,
        source_count: int,
    ) -> str:
        tweet_section = ""
        if tweet_text:
            tweet_section = (
                "\n\n---\n"
                "## X (Twitter) 주요 인사 발언\n"
                "아래는 미국 정치인, 연준 관계자, 금융 속보 계정의 "
                "최근 24시간 트윗이다. 정책 발표, 관세/무역 관련 발언, "
                "시장 영향이 있는 내용 위주로 분석에 반영해.\n"
                "단, 일상적 인사/홍보성 트윗은 무시해.\n\n"
                f"{tweet_text}\n"
            )

        truth_section = ""
        if truth_text:
            truth_section = (
                "\n\n---\n"
                "## Truth Social 최근 포스트 (6시간 이내)\n"
                "트럼프는 Truth Social에 먼저 게시할 계약 의무가 있어 "
                "X보다 최대 6시간 빠르다. 아래 포스트는 X에 아직 "
                "올라오지 않았을 수 있으므로 **선행 정보**로 취급해.\n"
                "관세, 무역, 경제정책 관련 발언은 즉시 반영.\n\n"
                f"{truth_text}\n"
            )

        return (
            f"야간 글로벌 뉴스 및 주요 인사 발언 {source_count}건:\n\n"
            f"{news_text}"
            f"{tweet_section}"
            f"{truth_section}\n"
            "위 정보를 분석해서:\n"
            "1. 한국 시장에 영향을 줄 야간 글로벌 이벤트 요약\n"
            "2. 영향받는 한국 종목/섹터 구체적 명시\n"
            "3. 긴급도 분류 (즉시 반영 vs 점진적 반영)\n"
            "4. 주요 뉴스/발언 TOP 5 상세 분석 (한국 시장 연관성 중심)\n"
            "5. 오늘 장 시작 전 주의사항\n"
            "6. 오늘 장중 예정된 주요 이벤트/연설/발표 "
            "(기사 및 트윗에서 언급된 정상회담, 대통령 연설, 관세 발표, "
            "중앙은행 발언, 실적 발표 등 — 시간과 예상 영향 명시)\n"
            "을 정리해줘.\n\n"
            "중요: 6번은 아직 일어나지 않았지만 오늘 예정된 이벤트를 "
            "기사/트윗 내용에서 추출하는 것이다. 장중 변동성을 유발할 수 있는 "
            "이벤트가 있다면 반드시 포함해."
        )

    def extract_events(
        self, news_items: list, x_tweets: list | None = None,
        truth_posts: list | None = None,
    ) -> list[dict]:
        """수집된 뉴스 + X 트윗 + Truth Social에서 오늘 장중 예정 이벤트 구조화 추출

        Returns:
            [{"time": "HH:MM", "title": "...", "predicted_impact": "HIGH/MEDIUM/LOW",
              "affected_sectors": [...], "reduction_ratio": 0.0~1.0, "reasoning": "..."}]
        """
        if not news_items and not x_tweets and not truth_posts:
            return []

        lines = []
        for item in (news_items or [])[:20]:
            title = item.get("title", "")
            body = item.get("body", "")
            line = f"- [뉴스] {title}"
            if body:
                line += f"\n  {body[:300]}"
            lines.append(line)

        for t in (x_tweets or [])[:20]:
            username = t.get("username", "?")
            text = sanitize_external_text(t.get("text", ""), max_length=300)
            lines.append(f"- [X @{username}] {text}")

        for p in (truth_posts or [])[:20]:
            username = p.get("username", "?")
            text = sanitize_external_text(p.get("text", ""), max_length=300)
            lines.append(f"- [TruthSocial @{username}] {text}")

        source_text = "\n".join(lines)

        result = self._claude.ask_json(
            prompt=(
                f"다음 뉴스, X(Twitter) 트윗, Truth Social 포스트에서 오늘 한국 장중"
                "(09:00~15:30 KST) 예정된 주요 이벤트를 추출해.\n\n"
                f"{source_text}\n\n"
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
                "뉴스, X 트윗, Truth Social 포스트에서 오늘 예정된 시장 영향 "
                "이벤트만 정확히 추출해. Truth Social은 X보다 최대 6시간 빠른 "
                "선행 정보일 수 있다. 확실하지 않은 이벤트는 포함하지 마."
            ),
            required_fields=["events"],
        )

        if "error" in result:
            logger.warning("[글로벌 뉴스] 이벤트 추출 실패: %s", result["error"])
            return []

        events = result.get("events", [])
        if events:
            logger.info("[글로벌 뉴스] 장중 이벤트 %d건 추출", len(events))
        return events
