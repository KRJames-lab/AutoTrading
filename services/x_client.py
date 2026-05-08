"""X (Twitter) API 클라이언트 - 유명인사 트윗 수집"""
import logging
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import httpx
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# 모니터링 대상 계정 (ID는 API 검증 완료)
X_ACCOUNTS = {
    "realDonaldTrump": "25073877",
    "POTUS": "1879650942410481666",
    "JDVance": "1542228578",
    "WhiteHouse": "1879644163769335808",
    "USTradeRep": "1354219017721032709",
    "NickTimiraos": "59603406",
    "federalreserve": "26538229",
    "DeItaone": "2704294333",
    "zerohedge": "18856867",
}

BASE_URL = "https://api.x.com/2"
MAX_TWEETS_PER_ACCOUNT = 5
TWEET_FIELDS = "created_at,text,author_id,referenced_tweets"
REQUEST_TIMEOUT = httpx.Timeout(connect=5.0, read=8.0, write=5.0, pool=5.0)
BATCH_TIMEOUT = 15  # 전체 병렬 배치 상한 (초)


class XClient:
    """X API v2 클라이언트 (Bearer Token 인증, 읽기 전용)"""

    def __init__(self, bearer_token: str | None = None):
        load_dotenv()
        self._token = bearer_token or os.getenv("X_BEARER_TOKEN", "")

    def fetch_recent_tweets(self, hours: int = 24) -> list[dict]:
        """전체 모니터링 계정의 최근 트윗 병렬 수집

        Args:
            hours: 수집 시간 범위 (기본 24시간)

        Returns:
            [{"username": str, "text": str, "created_at": str, "is_quote": bool}, ...]
        """
        if not self._token:
            logger.warning("[X] Bearer Token 미설정 — 트윗 수집 건너뜀")
            return []

        start_time = (
            datetime.now(timezone.utc) - timedelta(hours=hours)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        all_tweets: list[dict] = []
        with ThreadPoolExecutor(max_workers=len(X_ACCOUNTS)) as executor:
            futures = {
                executor.submit(
                    self._fetch_user_tweets, username, user_id, start_time,
                ): username
                for username, user_id in X_ACCOUNTS.items()
            }
            try:
                for future in as_completed(futures, timeout=BATCH_TIMEOUT):
                    username = futures[future]
                    try:
                        all_tweets.extend(future.result())
                    except httpx.HTTPStatusError as e:
                        if e.response.status_code == 401:
                            logger.error("[X] Bearer Token 인증 실패 — 전체 수집 중단")
                            executor.shutdown(wait=False, cancel_futures=True)
                            return all_tweets
                        logger.warning(
                            "[X] @%s HTTP %s 오류", username, e.response.status_code,
                        )
                    except Exception as e:
                        logger.warning("[X] @%s 트윗 수집 실패: %s", username, type(e).__name__)
            except TimeoutError:
                incomplete = [u for f, u in futures.items() if not f.done()]
                logger.warning("[X] 배치 타임아웃(%ss) — 미완료: %s", BATCH_TIMEOUT, incomplete)

        logger.info("[X] 총 %d건 트윗 수집 (%d개 계정)", len(all_tweets), len(X_ACCOUNTS))
        return all_tweets

    def _fetch_user_tweets(
        self, username: str, user_id: str, start_time: str
    ) -> list[dict]:
        """단일 계정의 최근 트윗 조회 (리트윗/답글 제외)"""
        url = f"{BASE_URL}/users/{user_id}/tweets"
        params = {
            "max_results": MAX_TWEETS_PER_ACCOUNT,
            "exclude": "retweets,replies",
            "start_time": start_time,
            "tweet.fields": TWEET_FIELDS,
        }
        headers = {"Authorization": f"Bearer {self._token}"}

        resp = httpx.get(url, params=params, headers=headers, timeout=REQUEST_TIMEOUT)

        if resp.status_code == 429:
            logger.warning("[X] @%s 레이트 리밋 초과 — 건너뜀", username)
            return []

        resp.raise_for_status()
        data = resp.json()

        tweets = []
        for tweet in data.get("data", []):
            is_quote = any(
                ref.get("type") == "quoted"
                for ref in (tweet.get("referenced_tweets") or [])
            )
            tweets.append({
                "username": username,
                "text": tweet.get("text", ""),
                "created_at": tweet.get("created_at", ""),
                "is_quote": is_quote,
            })

        if tweets:
            logger.info("[X] @%s %d건 수집", username, len(tweets))
        return tweets
