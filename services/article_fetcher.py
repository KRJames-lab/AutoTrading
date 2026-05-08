"""뉴스 기사 본문 수집 — Jina Reader API 활용

뉴스 링크에서 기사 본문을 마크다운으로 추출합니다.
Jina Reader(https://r.jina.ai/)는 무료이며 토큰 효율적인 클린 텍스트를 반환합니다.

Google News URL은 redirect wrapper이므로 실제 기사 URL로 변환 후 Jina 호출.
"""
import ipaddress
import logging
import time
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

JINA_PREFIX = "https://r.jina.ai/"
MAX_BODY_LENGTH = 2000  # 기사당 최대 글자 수
FETCH_TIMEOUT = 15      # 초
REQUEST_DELAY = 0.5     # 요청 간 대기 (초, 레이트 리밋 방지)

# Google News URL → 실제 기사 URL 캐시 (세션 내 재사용, 최대 200건)
_google_url_cache: dict[str, str] = {}
_MAX_CACHE_SIZE = 200

# SSRF 방어: 사설 네트워크 범위 (RFC 1918 + IPv6 ULA + 루프백 + 링크로컬)
_PRIVATE_NETWORKS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
]


def resolve_google_news_urls(urls: list[str]) -> dict[str, str]:
    """Google News URL을 Playwright로 실제 기사 URL로 일괄 변환

    JS redirect를 따라가야 하므로 Playwright(브라우저) 사용.
    변환 결과는 세션 내 캐시 (최대 200건).

    Returns:
        {google_news_url: resolved_url} 맵
    """
    # 캐시에 없는 URL만 변환
    uncached = [u for u in urls if u not in _google_url_cache and "news.google.com" in u]
    if not uncached:
        return {u: _google_url_cache[u] for u in urls if u in _google_url_cache}

    try:
        from services.scraper import WebScraper, run_scraper_sync
        resolved = run_scraper_sync(WebScraper.resolve_google_news_urls, uncached)

        # 캐시 크기 제한
        for k, v in resolved.items():
            if len(_google_url_cache) >= _MAX_CACHE_SIZE:
                oldest = next(iter(_google_url_cache))
                del _google_url_cache[oldest]
            _google_url_cache[k] = v

        logger.info("[기사 수집] Google News URL %d/%d건 변환", len(resolved), len(uncached))
    except Exception as e:
        logger.warning("[기사 수집] Playwright URL 변환 실패 (폴백: 본문 없이 진행): %s", e)

    return {u: _google_url_cache[u] for u in urls if u in _google_url_cache}


def _validate_url(url: str) -> bool:
    """URL 유효성 및 SSRF 방어 검증 (RFC 1918 전체 + IPv6)"""
    if not url or not url.startswith("http"):
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    host = parsed.hostname or ""

    # IP 주소 직접 입력 시 사설 네트워크 차단
    try:
        ip = ipaddress.ip_address(host)
        if any(ip in net for net in _PRIVATE_NETWORKS):
            logger.warning("[기사 수집] 내부 IP 차단: %s", url[:80])
            return False
    except ValueError:
        pass  # 도메인 이름 — OK

    return True


def _fetch_via_jina(url: str) -> str:
    """Jina Reader API로 기사 본문 추출"""
    resp = httpx.get(
        f"{JINA_PREFIX}{url}",
        timeout=FETCH_TIMEOUT,
        headers={"Accept": "text/plain"},
    )
    if resp.status_code == 200:
        return resp.text.strip()[:MAX_BODY_LENGTH]
    if resp.status_code == 451:
        logger.debug("[기사 수집] Jina 451 차단: %s", url[:80])
    return ""


def fetch_article_body(url: str) -> str:
    """단일 기사 본문 추출

    Google News URL인 경우 일괄 변환(resolve_google_news_urls)을 통해
    실제 URL로 변환된 상태로 호출되어야 합니다.

    Args:
        url: 뉴스 기사 URL (Google News URL이면 빈 문자열 반환)

    Returns:
        기사 본문 텍스트 (마크다운). 실패 시 빈 문자열.
    """
    if not _validate_url(url):
        return ""

    # Google News URL은 fetch_articles_bulk에서 일괄 변환됨
    # 개별 호출 시에는 Jina가 451 반환하므로 스킵
    if "news.google.com" in url:
        return ""

    try:
        return _fetch_via_jina(url)
    except Exception as e:
        logger.debug("[기사 수집] 본문 추출 실패 (%s): %s", url[:50], e)
        return ""


def fetch_articles_bulk(
    news_items: list[dict],
    max_articles: int = 10,
    link_key: str = "link",
) -> list[dict]:
    """여러 뉴스 아이템의 본문을 일괄 수집

    Google News URL은 Playwright로 실제 URL 변환 후 Jina 호출.
    원본 dict를 변경하지 않고 새 dict를 반환합니다 (immutability).

    Args:
        news_items: 뉴스 아이템 리스트 (각 아이템에 link 키 필요)
        max_articles: 본문을 가져올 최대 기사 수
        link_key: 링크 URL이 담긴 키 이름

    Returns:
        body 필드가 추가된 새 뉴스 아이템 리스트
    """
    # Google News URL 일괄 변환 (Playwright)
    google_urls = [
        item.get(link_key, "")
        for item in news_items[:max_articles]
        if "news.google.com" in item.get(link_key, "")
    ]
    resolved_map = {}
    if google_urls:
        resolved_map = resolve_google_news_urls(google_urls)

    result = []
    fetched = 0

    for item in news_items:
        url = item.get(link_key, "")

        if fetched < max_articles and url:
            # Google News URL은 변환된 URL 사용
            actual_url = resolved_map.get(url, url)
            body = fetch_article_body(actual_url)
            result.append({**item, "body": body})
            if body:
                fetched += 1
            time.sleep(REQUEST_DELAY)  # 성공 여부와 무관하게 항상 delay
        else:
            result.append({**item, "body": ""})

    logger.info("[기사 수집] %d/%d건 본문 수집 완료", fetched, len(news_items))
    return result
