"""네이버 검색 API 기반 종목 뉴스 수집"""
import logging
import os

import httpx
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

load_dotenv()

SEARCH_URL = "https://openapi.naver.com/v1/search/news.json"


class NaverNewsService:
    """네이버 뉴스 검색 API (비로그인 오픈 API)"""

    def __init__(self):
        self._client_id = os.getenv("NAVER_CLIENT_ID", "")
        self._client_secret = os.getenv("NAVER_CLIENT_SECRET", "")
        if not self._client_id:
            logger.warning("[네이버 뉴스] NAVER_CLIENT_ID 미설정")

    def search_news(self, query: str, display: int = 10) -> list[dict]:
        """종목명/키워드로 뉴스 검색

        Args:
            query: 검색어 (예: "SK하이닉스", "삼성전자 실적")
            display: 결과 수 (최대 100)

        Returns:
            [{"title", "description", "link", "pubDate"}]
        """
        if not self._client_id:
            return []

        try:
            resp = httpx.get(
                SEARCH_URL,
                params={"query": query, "display": min(display, 100), "sort": "date"},
                headers={
                    "X-Naver-Client-Id": self._client_id,
                    "X-Naver-Client-Secret": self._client_secret,
                },
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()

            items = data.get("items", [])
            return [
                {
                    "title": _strip_html(item.get("title", "")),
                    "description": _strip_html(item.get("description", "")),
                    "link": item.get("originallink") or item.get("link", ""),
                    "pubDate": item.get("pubDate", ""),
                }
                for item in items
            ]
        except Exception as e:
            logger.warning("[네이버 뉴스] '%s' 검색 실패: %s", query, e)
            return []


def _strip_html(text: str) -> str:
    """네이버 API 응답의 <b>, &quot; 등 HTML 태그/엔티티 제거"""
    import re
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return text.strip()
