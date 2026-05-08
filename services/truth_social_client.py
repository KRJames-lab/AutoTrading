"""Truth Social 클라이언트 - Mastodon API 기반 포스트 수집

주 소스: Mastodon 호환 API (truthsocial.com/api/v1)
폴백(트럼프): CNN 아카이브 JSON (ix.cnn.io)
HTTP: curl_cffi (Cloudflare TLS 핑거프린팅 우회)

모니터링 대상:
  - @realDonaldTrump (6시간 독점 계약 → X보다 빠름)
  - @WhiteHouse (공식 백악관)
  - @JDVance1 (부통령)
"""
import html
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx
from curl_cffi import requests as cffi_requests

logger = logging.getLogger(__name__)

TRUTH_ACCOUNTS = {
    "realDonaldTrump": "107780257626128497",
    "WhiteHouse": "113686491998750334",
    "JDVance1": "107810222429772394",
}

MASTODON_API_BASE = "https://truthsocial.com/api/v1"
CNN_ARCHIVE_URL = "https://ix.cnn.io/data/truth-social/truth_archive.json"

IMPERSONATE = "chrome110"
REQUEST_TIMEOUT = 15
CNN_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0)

DEFAULT_HOURS = 6
MAX_STATUSES_PER_REQUEST = 40
MAX_CNN_BYTES = 30 * 1024 * 1024  # CNN 폴백 응답 상한 (30MB)

HTML_TAG_RE = re.compile(r"<[^>]+>")


class TruthSocialClient:
    """Truth Social Mastodon API 클라이언트 (읽기 전용, 인증 불필요)"""

    def fetch_recent_posts(self, hours: int = DEFAULT_HOURS) -> list[dict]:
        """전체 모니터링 계정의 최근 포스트 수집

        Args:
            hours: 수집 시간 범위 (기본 6시간)

        Returns:
            [{"username": str, "text": str, "created_at": str,
              "is_repost": bool, "source": "truth_social"}, ...]
        """
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        all_posts: list[dict] = []

        for username, account_id in TRUTH_ACCOUNTS.items():
            posts = self._fetch_with_fallback(username, account_id, cutoff)
            all_posts.extend(posts)

        if all_posts:
            logger.info(
                "[TruthSocial] 총 %d건 수집 (%d개 계정, %d시간)",
                len(all_posts), len(TRUTH_ACCOUNTS), hours,
            )
        else:
            logger.info("[TruthSocial] 최근 %d시간 내 포스트 없음", hours)

        return all_posts

    def _fetch_with_fallback(
        self, username: str, account_id: str, cutoff: datetime,
    ) -> list[dict]:
        """Mastodon API로 수집, 트럼프는 실패 시 CNN 폴백"""
        try:
            return self._fetch_account_posts(username, account_id, cutoff)
        except Exception as e:
            logger.warning("[TruthSocial] @%s Mastodon API 실패: %s", username, e)

        if username != "realDonaldTrump":
            return []

        logger.info("[TruthSocial] @realDonaldTrump CNN 아카이브 폴백 시도")
        try:
            return self._fetch_cnn_archive(cutoff)
        except Exception as e:
            logger.warning("[TruthSocial] CNN 아카이브 폴백도 실패: %s", e)
            return []

    def _fetch_account_posts(
        self, username: str, account_id: str, cutoff: datetime,
    ) -> list[dict]:
        """Mastodon API로 단일 계정 포스트 조회 (리포스트 제외)

        curl_cffi로 Chrome TLS 핑거프린트 사용 (Cloudflare 우회)
        """
        url = f"{MASTODON_API_BASE}/accounts/{account_id}/statuses"
        params = {
            "exclude_reblogs": "true",
            "exclude_replies": "true",
            "limit": MAX_STATUSES_PER_REQUEST,
        }

        resp = cffi_requests.get(
            url, params=params, impersonate=IMPERSONATE, timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        statuses = resp.json()

        if not isinstance(statuses, list):
            logger.warning(
                "[TruthSocial] @%s 응답이 list가 아님: type=%s",
                username, type(statuses).__name__,
            )
            return []

        posts = []
        for status in statuses:
            # 답글/리포스트 클라이언트측 필터 (API 파라미터 미지원 대비)
            if status.get("in_reply_to_id") is not None:
                continue
            if status.get("reblog") is not None:
                continue

            created_at_str = status.get("created_at", "")
            try:
                created_at = datetime.fromisoformat(
                    created_at_str.replace("Z", "+00:00"),
                )
            except (ValueError, AttributeError):
                continue

            if created_at < cutoff:
                continue  # cutoff 이전 — pinned post 등으로 순서 불규칙 대비

            content = status.get("content", "")
            text = _strip_html(content)
            if not text:
                continue

            posts.append({
                "username": username,
                "text": text,
                "created_at": created_at_str,
                "is_repost": False,
                "source": "truth_social",
            })

        if posts:
            logger.info("[TruthSocial] @%s %d건 수집", username, len(posts))
        return posts

    def _fetch_cnn_archive(self, cutoff: datetime) -> list[dict]:
        """CNN 아카이브에서 트럼프 최근 포스트 수집 (폴백 전용)

        주의: 전체 아카이브(~17MB)를 다운로드하므로 폴백에서만 사용.
        CNN 아카이브는 Cloudflare 없음 → httpx 사용.
        """
        resp = httpx.get(CNN_ARCHIVE_URL, timeout=CNN_TIMEOUT)
        resp.raise_for_status()

        content_length = int(resp.headers.get("content-length", 0))
        if content_length > MAX_CNN_BYTES:
            logger.warning(
                "[TruthSocial] CNN 아카이브 크기 초과 (Content-Length): %d bytes",
                content_length,
            )
            return []

        if len(resp.content) > MAX_CNN_BYTES:
            logger.warning(
                "[TruthSocial] CNN 아카이브 크기 초과: %d bytes", len(resp.content),
            )
            return []

        archive = resp.json()

        if not isinstance(archive, list):
            logger.warning(
                "[TruthSocial] CNN 아카이브 형식 오류: type=%s",
                type(archive).__name__,
            )
            return []

        posts = []
        for item in archive:
            created_at_str = item.get("created_at", "")
            try:
                created_at = datetime.fromisoformat(
                    created_at_str.replace("Z", "+00:00"),
                )
            except (ValueError, AttributeError):
                continue

            if created_at < cutoff:
                continue  # 정렬 순서 미보장 — 전체 필터링

            text = _strip_html(item.get("content", ""))
            if not text:
                continue

            posts.append({
                "username": "realDonaldTrump",
                "text": text,
                "created_at": created_at_str,
                "is_repost": False,
                "source": "truth_social_cnn",
            })

        if posts:
            logger.info(
                "[TruthSocial] CNN 폴백 @realDonaldTrump %d건 수집", len(posts),
            )
        return posts


def _strip_html(html_text: str) -> str:
    """HTML 태그 제거 및 엔티티 디코딩"""
    text = html_text.replace("</p>", "\n")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    return text.strip()
