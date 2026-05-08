"""DART 전자공시 API 서비스

API 문서: https://opendart.fss.or.kr/guide/main.do
"""
import logging
import os
from datetime import datetime, timedelta

import httpx
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

load_dotenv()

BASE_URL = "https://opendart.fss.or.kr/api"


class DARTApiService:
    """DART 전자공시 API"""

    def __init__(self):
        self._api_key = os.getenv("DART_API_KEY", "")
        self._client = httpx.Client(base_url=BASE_URL, timeout=30)

        if not self._api_key:
            raise ValueError("[DART] DART_API_KEY가 .env에 설정되지 않았습니다.")

    def get_recent_disclosures(self, days: int = 1, page_count: int = 100) -> list[dict]:
        """최근 공시 목록 조회

        Args:
            days: 조회 기간 (일)
            page_count: 페이지당 건수
        """
        end_date = datetime.now().strftime("%Y%m%d")
        start_date = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")

        try:
            resp = self._client.get(
                "/list.json",
                params={
                    "crtfc_key": self._api_key,
                    "bgn_de": start_date,
                    "end_de": end_date,
                    "page_count": page_count,
                    "sort": "date",
                    "sort_mth": "desc",
                },
            )
            resp.raise_for_status()
            data = resp.json()

            status = data.get("status")
            if status == "013":
                # "013" = 조건에 맞는 데이터 없음 (주말/공휴일 정상)
                logger.info("[DART] 해당 기간 공시 없음")
                return []
            if status != "000":
                logger.warning("[DART] 응답 오류 (status=%s): %s", status, data.get("message", ""))
                return []

            items = data.get("list", [])
            return [
                {
                    "corp_code": item.get("corp_code", ""),
                    "corp_name": item.get("corp_name", ""),
                    "stock_code": item.get("stock_code", ""),
                    "report_nm": item.get("report_nm", ""),
                    "rcept_no": item.get("rcept_no", ""),
                    "rcept_dt": item.get("rcept_dt", ""),
                    "flr_nm": item.get("flr_nm", ""),
                }
                for item in items
            ]
        except Exception as e:
            logger.error("[DART] 공시 목록 조회 실패: %s", e)
            return []

    def get_major_disclosures(self, days: int = 1) -> list[dict]:
        """주요 공시만 필터링 (실적, 유상증자, 자사주, 대규모 계약 등)"""
        all_disclosures = self.get_recent_disclosures(days)

        major_keywords = [
            "실적", "매출", "영업이익", "분기보고서", "사업보고서",
            "유상증자", "무상증자", "자사주", "자기주식",
            "합병", "분할", "인수", "양수", "양도",
            "대규모", "계약", "수주",
            "배당", "주주총회",
            "임원", "대표이사", "최대주주",
            "상장폐지", "관리종목", "투자주의",
        ]

        major = [
            d for d in all_disclosures
            if any(kw in d.get("report_nm", "") for kw in major_keywords)
        ]

        logger.info("[DART] 전체 %d건 중 주요 공시 %d건 필터", len(all_disclosures), len(major))
        return major

    def get_company_info(self, corp_code: str) -> dict:
        """기업 기본 정보 조회"""
        try:
            resp = self._client.get(
                "/company.json",
                params={
                    "crtfc_key": self._api_key,
                    "corp_code": corp_code,
                },
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("status") != "000":
                return {}

            return {
                "corp_name": data.get("corp_name", ""),
                "stock_code": data.get("stock_code", ""),
                "ceo_nm": data.get("ceo_nm", ""),
                "corp_cls": data.get("corp_cls", ""),
                "induty_code": data.get("induty_code", ""),
            }
        except Exception as e:
            logger.error("[DART] 기업 정보 조회 실패: %s", e)
            return {}

    def search_disclosure(self, corp_name: str, days: int = 7) -> list[dict]:
        """특정 기업의 최근 공시 검색"""
        all_disclosures = self.get_recent_disclosures(days, page_count=100)
        return [
            d for d in all_disclosures
            if corp_name in d.get("corp_name", "")
        ]

    def test_connection(self) -> bool:
        """API 연결 테스트"""
        try:
            result = self.get_recent_disclosures(days=1, page_count=1)
            logger.info("[DART] 연결 테스트 성공 (%d건)", len(result))
            return True
        except Exception as e:
            logger.error("[DART] 연결 테스트 실패: %s", e)
            return False
