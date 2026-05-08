"""Playwright 스크래퍼 - 네이버 금융 등 웹 크롤링"""
import logging
from datetime import datetime

import httpx

logger = logging.getLogger(__name__)


class WebScraper:
    """Playwright 기반 웹 스크래퍼"""

    def __init__(self):
        self._browser = None
        self._context = None

    async def _ensure_browser(self):
        """브라우저 인스턴스 확보 (lazy init)"""
        if self._browser is None:
            from playwright.async_api import async_playwright
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=True)
            self._context = await self._browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            )

    async def close(self):
        """브라우저 종료"""
        if self._browser:
            await self._browser.close()
            await self._playwright.stop()
            self._browser = None

    async def scrape_naver_finance_news(self) -> list[dict]:
        """네이버 금융 주요뉴스 크롤링 (셀렉터: ul.newsList > li)"""
        await self._ensure_browser()
        page = await self._context.new_page()

        try:
            await page.goto("https://finance.naver.com/news/mainnews.naver", timeout=15000)
            await page.wait_for_selector("ul.newsList", timeout=8000)

            items = await page.query_selector_all("ul.newsList > li")
            news = []

            for item in items[:20]:
                title_el = await item.query_selector("dd a")
                summary_els = await item.query_selector_all("dd")

                title = await title_el.inner_text() if title_el else ""
                href = await title_el.get_attribute("href") if title_el else ""

                summary = ""
                if len(summary_els) >= 2:
                    summary = await summary_els[-1].inner_text()

                if title.strip():
                    # 상대 URL → 절대 URL 변환
                    full_link = href or ""
                    if full_link and not full_link.startswith("http"):
                        full_link = f"https://finance.naver.com{full_link}"

                    news.append({
                        "title": title.strip(),
                        "summary": summary.strip()[:200],
                        "link": full_link,
                        "source": "네이버 금융",
                    })

            logger.info("[스크래퍼] 네이버 금융 뉴스 %d건 수집", len(news))
            return news

        except Exception as e:
            logger.warning("[스크래퍼] 네이버 금융 뉴스 실패: %s", e)
            return []
        finally:
            await page.close()

    async def scrape_naver_market_summary(self) -> dict:
        """네이버 금융 시장 요약 (코스피/코스닥)"""
        await self._ensure_browser()
        page = await self._context.new_page()

        try:
            await page.goto("https://finance.naver.com/sise/", timeout=15000)
            await page.wait_for_selector("#KOSPI_now", timeout=5000)

            kospi = await page.inner_text("#KOSPI_now")
            kosdaq_el = await page.query_selector("#KOSDAQ_now")
            kosdaq = await kosdaq_el.inner_text() if kosdaq_el else ""

            return {
                "kospi": kospi.strip(),
                "kosdaq": kosdaq.strip(),
                "source": "네이버 금융",
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
        except Exception as e:
            logger.warning("[스크래퍼] 시장 요약 실패: %s", e)
            return {}
        finally:
            await page.close()

    async def scrape_bok_rss(self) -> list[dict]:
        """한국은행 보도자료 (RSS 피드 - 사이트 리뉴얼 중이라 RSS 사용)"""
        await self._ensure_browser()
        page = await self._context.new_page()

        try:
            # 한국은행 통화정책 보도자료 RSS
            await page.goto(
                "https://www.bok.or.kr/portal/bbs/P0000559/news.rss?menuNo=200690",
                timeout=15000,
            )

            # RSS XML 파싱
            content = await page.content()
            items = await page.evaluate("""() => {
                const items = document.querySelectorAll('item');
                return Array.from(items).slice(0, 15).map(item => ({
                    title: item.querySelector('title')?.textContent || '',
                    link: item.querySelector('link')?.textContent || '',
                    pubDate: item.querySelector('pubDate')?.textContent || '',
                    description: (item.querySelector('description')?.textContent || '').substring(0, 200),
                }));
            }""")

            announcements = [
                {
                    "title": item.get("title", "").strip(),
                    "date": item.get("pubDate", "").strip(),
                    "link": item.get("link", "").strip(),
                    "summary": item.get("description", "").strip(),
                    "source": "한국은행",
                }
                for item in items
                if item.get("title", "").strip()
            ]

            logger.info("[스크래퍼] 한국은행 보도자료 %d건 수집 (RSS)", len(announcements))
            return announcements

        except Exception as e:
            logger.warning("[스크래퍼] 한국은행 RSS 실패: %s", e)
            return []
        finally:
            await page.close()

    async def scrape_fear_greed_index(self) -> dict:
        """CNN Fear & Greed Index (API 직접 호출)"""
        url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://edition.cnn.com/markets/fear-and-greed",
            "Origin": "https://edition.cnn.com",
        }

        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()

            data = resp.json()
            fg = data.get("fear_and_greed", {})
            score = fg.get("score", 50)
            rating = fg.get("rating", "Unknown")

            return {
                "score": round(score) if isinstance(score, (int, float)) else 50,
                "label": rating.title(),
                "source": "CNN Fear & Greed API",
            }
        except Exception as e:
            logger.warning("[스크래퍼] Fear & Greed 실패: %s", e)
            return {"score": 50, "label": "Unknown", "error": str(e)}


    async def resolve_google_news_urls(self, urls: list[str]) -> dict[str, str]:
        """Google News redirect URL → 실제 기사 URL 일괄 변환

        Google News RSS 링크(news.google.com/rss/articles/...)는 JS redirect로
        실제 기사 페이지로 이동한다. Playwright로 redirect를 따라가서 최종 URL 추출.
        resolved URL은 SSRF 방어 검증을 거친다.

        Args:
            urls: Google News URL 리스트

        Returns:
            {원본_google_url: 실제_기사_url} 맵. 변환 실패 건은 제외.
        """
        await self._ensure_browser()
        result = {}

        from services.article_fetcher import _validate_url

        for url in urls:
            if "news.google.com" not in url:
                continue
            page = await self._context.new_page()
            try:
                await page.goto(url, timeout=10000, wait_until="domcontentloaded")
                # JS redirect 완료 대기 (최대 5초, 0.5초 간격 체크)
                for _ in range(10):
                    await page.wait_for_timeout(500)
                    current = page.url
                    if "news.google.com" not in current:
                        # SSRF 방어: resolved URL 검증
                        if _validate_url(current):
                            result[url] = current
                        else:
                            logger.warning("[스크래퍼] SSRF 차단: %s → %s", url[:50], current[:80])
                        break
            except Exception as e:
                logger.debug("[스크래퍼] Google News URL 변환 실패: %s", e)
            finally:
                await page.close()

        if result:
            logger.info("[스크래퍼] Google News URL %d/%d건 변환 완료", len(result), len(urls))
        return result


def run_scraper_sync(scraper_method, *args):
    """동기 환경에서 async 스크래퍼 메서드 실행

    코루틴 객체가 아닌 메서드 참조를 받아서 새 이벤트 루프에서 실행합니다.
    이렇게 하면 Playwright 객체가 동일 이벤트 루프에서 생성/사용됩니다.

    사용법: run_scraper_sync(scraper.scrape_naver_finance_news)
    """
    import asyncio

    async def _run():
        scraper = WebScraper()
        try:
            method = getattr(scraper, scraper_method.__name__)
            return await method(*args)
        finally:
            await scraper.close()

    # 항상 새 이벤트 루프에서 실행 (Playwright 객체 안전)
    return asyncio.run(_run())
