"""한국투자증권 OpenAPI 서비스 (모의/실전 모드 분기)

API 문서: https://apiportal.koreainvestment.com/apiservice
- 모의투자: https://openapivts.koreainvestment.com:29443
- 실전투자: https://openapi.koreainvestment.com:9443

모드 결정: 환경변수 `KIS_MODE` (demo|live, 기본 demo).
실전 전환 시 .env 의 KIS_MODE=live 설정 + 실전 계정 KEY/SECRET 으로 교체.
"""
import logging
import os
import threading
import time
from datetime import datetime, timedelta

import httpx
from dotenv import load_dotenv

from core.retry import retry_on_network_error

logger = logging.getLogger(__name__)

load_dotenv()

# 모드별 BASE_URL
_DEMO_BASE_URL = "https://openapivts.koreainvestment.com:29443"
_LIVE_BASE_URL = "https://openapi.koreainvestment.com:9443"

# 시세성 TR-ID (FH*, CT*) 는 모의/실전 공통이라 분기 없음.
# 주문/계좌성 TR-ID 만 분기 (V → T 또는 V → C).
# 체결 내역(daily_ccld): 모의 V → 실전 C 라는 특이 케이스.
_TR_IDS = {
    "demo": {
        "buy_order":  "VTTC0802U",
        "sell_order": "VTTC0801U",
        "cancel":     "VTTC0803U",
        "balance":    "VTTC8434R",
        "unfilled":   "VTTC8036R",
        "psbl_order": "VTTC8908R",
        "daily_ccld": "VTSC9215R",
    },
    "live": {
        "buy_order":  "TTTC0802U",
        "sell_order": "TTTC0801U",
        "cancel":     "TTTC0803U",
        "balance":    "TTTC8434R",
        "unfilled":   "TTTC8036R",
        "psbl_order": "TTTC8908R",
        "daily_ccld": "CTSC9215R",  # 실전만 'C' 접두
    },
}

# 모드별 rate limit (초). 모의 초당 2건 제한 → 1.0초 여유.
# 실전 초당 20건 제한 → 0.05초.
_RATE_LIMITS = {
    "demo": 1.0,
    "live": 0.05,
}

# 후방 호환: 기존 `from services.kis_api import BASE_URL` 사용처 대비 (모의 기본값).
BASE_URL = _DEMO_BASE_URL


class KISApiService:
    """한국투자증권 모의투자 API (싱글턴)

    여러 에이전트가 동시에 사용해도 토큰을 한 번만 발급합니다.
    KISApiService() 대신 KISApiService.get_instance()를 사용하세요.
    """

    _instance: "KISApiService | None" = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "KISApiService":
        """싱글턴 인스턴스 반환 (스레드 안전).

        싱글턴이 이미 생성된 후 환경변수 KIS_MODE 가 변경되어도 인스턴스 모드는
        고정된다. 재시작 없이 모드 전환은 지원하지 않으므로, 모드 불일치 감지 시
        장중 장애를 유발하지 않도록 logger.error 로 경고만 남기고 기존 인스턴스를
        반환한다. 운영 규칙: 모드 전환 시 반드시 프로세스 재시작.
        """
        if cls._instance is not None:
            current_mode = os.getenv("KIS_MODE", "demo").strip().lower()
            if current_mode not in ("demo", "live"):
                current_mode = "demo"
            if cls._instance._mode != current_mode:
                logger.error(
                    "[KIS] 싱글턴 모드 불일치 — 캐시=%s, 현재 KIS_MODE=%s. "
                    "재시작 없이 모드 전환은 지원하지 않습니다 (기존 인스턴스 유지).",
                    cls._instance._mode, current_mode,
                )
            return cls._instance

        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self):
        # 모드 결정: 환경변수 KIS_MODE (demo|live). 누락/오타 시 demo 로 fallback.
        raw_mode = os.getenv("KIS_MODE", "demo").strip().lower()
        if raw_mode not in ("demo", "live"):
            logger.warning(
                "[KIS] KIS_MODE=%r 가 demo/live 가 아님 — demo 로 fallback",
                raw_mode,
            )
            raw_mode = "demo"
        self._mode = raw_mode
        self._tr_ids = _TR_IDS[self._mode]
        base_url = _LIVE_BASE_URL if self._mode == "live" else _DEMO_BASE_URL

        self._app_key = os.getenv("KIS_APP_KEY", "")
        self._app_secret = os.getenv("KIS_APP_SECRET", "")
        self._account_no = os.getenv("KIS_ACCOUNT_NO", "")
        self._access_token = ""
        self._token_expires_at = datetime.min
        self._token_lock = threading.Lock()  # 토큰 갱신 동시 접근 방지
        self._client = httpx.Client(base_url=base_url, timeout=30)

        # KIS API rate limit (모드별):
        #   - demo: 초당 2건 → 1.0초 (여유 확보)
        #   - live: 초당 20건 → 0.05초
        self._min_request_interval = _RATE_LIMITS[self._mode]
        self._last_request_time = 0.0
        self._rate_lock = threading.Lock()

        logger.info(
            "[KIS] 초기화 — mode=%s, base_url=%s, rate_interval=%.2fs",
            self._mode, base_url, self._min_request_interval,
        )

        # 현재가 캐시: {stock_code: (result_dict, timestamp)}
        self._price_cache: dict[str, tuple[dict, float]] = {}
        self._price_cache_ttl = 5.0  # 초
        self._price_cache_lock = threading.Lock()

        # 휴장일 캐시: {YYYYMMDD: is_open(bool) | Exception}.
        # KIS 권고에 따라 1일 1회 호출. 영구 오류(rt_cd != "0", 빈 output)도
        # 캐시에 저장해 동일 날짜 재호출 시 즉시 재발생시킨다 (KIS quota 절약).
        #
        # 락 분리 (데드락 방지):
        # - _holiday_cache_lock: 캐시 조회/갱신만. 짧게 잡고 빨리 놓음.
        # - _holiday_api_lock: API 호출 직렬화 (동일 날짜 중복 호출 방지).
        #   rate_lock/token_lock 진입은 이 락 안에서 안전하게 수행.
        # 이전 구조는 holiday_cache_lock 안에서 _wait_rate_limit() 호출로
        # holiday_lock → rate_lock 잠금이 발생, 다른 경로의 rate_lock → ...
        # → holiday_lock 과 교차할 경우 데드락 위험이 존재했다.
        self._holiday_cache: dict[str, bool | Exception] = {}
        self._holiday_cache_lock = threading.Lock()
        self._holiday_api_lock = threading.Lock()

        if not self._app_key or not self._app_secret:
            raise ValueError(
                "[KIS] APP_KEY 또는 APP_SECRET이 .env에 설정되지 않았습니다. "
                "KIS_APP_KEY, KIS_APP_SECRET 환경 변수를 확인하세요."
            )

    @property
    def mode(self) -> str:
        """현재 KIS 모드 ('demo' | 'live'). 외부 코드에서 분기 시 사용."""
        return self._mode

    def close(self):
        """HTTP 클라이언트 종료"""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # ================================================================
    # Rate Limit
    # ================================================================

    def _wait_rate_limit(self):
        """요청 간 최소 간격을 유지하여 초당 거래건수 초과 방지"""
        with self._rate_lock:
            now = time.monotonic()
            elapsed = now - self._last_request_time
            if elapsed < self._min_request_interval:
                time.sleep(self._min_request_interval - elapsed)
            self._last_request_time = time.monotonic()

    # ================================================================
    # 인증
    # ================================================================

    def _ensure_token(self):
        """액세스 토큰 확보 (만료 시 자동 갱신, 스레드 안전)"""
        # 빠른 경로: 토큰 유효하면 Lock 없이 반환
        if self._access_token and datetime.now() < self._token_expires_at:
            return

        with self._token_lock:
            # Double-check: Lock 획득 사이에 다른 스레드가 갱신했을 수 있음
            if self._access_token and datetime.now() < self._token_expires_at:
                return

            logger.info("[KIS] 액세스 토큰 발급 중...")
            self._wait_rate_limit()
            resp = self._client.post(
                "/oauth2/tokenP",
                json={
                    "grant_type": "client_credentials",
                    "appkey": self._app_key,
                    "appsecret": self._app_secret,
                },
            )
            resp.raise_for_status()
            data = resp.json()

            self._access_token = data["access_token"]
            # 토큰 유효기간: 보통 24시간, 1시간 전에 갱신
            expires_in = data.get("expires_in", 86400)
            safe_expires = max(expires_in - 3600, 60)  # 최소 60초 보장
            self._token_expires_at = datetime.now() + timedelta(seconds=safe_expires)
            logger.info("[KIS] 토큰 발급 완료 (만료: %s)", self._token_expires_at.strftime("%H:%M"))

    def _headers(self, tr_id: str) -> dict:
        """API 요청 헤더"""
        self._ensure_token()
        return {
            "authorization": f"Bearer {self._access_token}",
            "appkey": self._app_key,
            "appsecret": self._app_secret,
            "tr_id": tr_id,
            "Content-Type": "application/json; charset=utf-8",
        }

    # ================================================================
    # 시세 조회
    # ================================================================

    def get_current_price(self, stock_code: str, use_cache: bool = True) -> dict:
        """현재가 조회 (실패 시 error dict 반환)

        use_cache=True(기본): 5초 이내 동일 종목 재조회 시 캐시 반환.
        use_cache=False: 캐시 무시하고 항상 API 호출.
        실패 결과는 캐시하지 않아 다음 호출에서 즉시 재시도 가능.
        """
        if use_cache:
            with self._price_cache_lock:
                cached = self._price_cache.get(stock_code)
                if cached:
                    result, ts = cached
                    if time.monotonic() - ts < self._price_cache_ttl:
                        return result

        try:
            result = self._fetch_current_price(stock_code)
        except Exception as e:
            logger.warning("[KIS] 현재가 조회 최종 실패 (%s): %s", stock_code, e)
            return {"stock_code": stock_code, "error": f"KIS 현재가 조회 실패: {e}"}

        with self._price_cache_lock:
            self._price_cache[stock_code] = (result, time.monotonic())

        return result

    @retry_on_network_error(max_retries=3, base_delay=5.0, max_delay=5.0, wait_for_connection=False)
    def _fetch_current_price(self, stock_code: str) -> dict:
        """현재가 실제 API 호출 (캐시 없음).

        네트워크/서버 오류는 5초 간격으로 최대 3회 재시도 (총 약 15초)한 후 예외를 발생시킨다.
        실패 처리는 get_current_price()에서 error dict 반환으로 수행.
        """
        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-price",
                headers=self._headers("FHKST01010100"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                },
            )
            resp.raise_for_status()
            output = resp.json().get("output", {})

            price = int(float(output.get("stck_prpr") or 0))

            # 모의투자 서버가 200 OK인데 값이 0인 경우 (지수 등) → 재시도/실패 처리
            if price <= 0:
                raise ValueError(f"KIS 현재가 0 반환 ({stock_code})")

            # hts_avls: HTS 시가총액 (억원 단위)
            market_cap = int(float(output.get("hts_avls") or 0))

            return {
                "stock_code": stock_code,
                "price": price,
                "change": int(float(output.get("prdy_vrss") or 0)),
                "change_pct": float(output.get("prdy_ctrt") or 0) / 100,
                "volume": int(float(output.get("acml_vol") or 0)),
                "high": int(float(output.get("stck_hgpr") or 0)),
                "low": int(float(output.get("stck_lwpr") or 0)),
                "open": int(float(output.get("stck_oprc") or 0)),
                "prev_close": int(float(output.get("stck_sdpr") or 0)),
                "market_cap": market_cap,
            }
        except httpx.HTTPStatusError as e:
            # 500 등 서버 에러 → retry 데코레이터에게 위임 (5초 후 재시도)
            logger.warning("[KIS] 현재가 서버 에러 (%s): %s → 5초 후 재시도", stock_code, e)
            raise
        except Exception as e:
            logger.warning("[KIS] 현재가 조회 실패 (%s): %s → 재시도", stock_code, e)
            raise

    @retry_on_network_error(max_retries=2, base_delay=3.0)
    def get_daily_prices(self, stock_code: str, days: int = 120) -> list[dict]:
        """일봉 데이터 조회"""
        end_date = datetime.now().strftime("%Y%m%d")
        start_date = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")

        self._wait_rate_limit()
        resp = self._client.get(
            "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
            headers=self._headers("FHKST03010100"),
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": stock_code,
                "FID_INPUT_DATE_1": start_date,
                "FID_INPUT_DATE_2": end_date,
                "FID_PERIOD_DIV_CODE": "D",
                "FID_ORG_ADJ_PRC": "0",
            },
        )
        resp.raise_for_status()
        items = resp.json().get("output2", [])

        return [
            {
                "date": item.get("stck_bsop_date", ""),
                "open": int(item.get("stck_oprc", 0)),
                "high": int(item.get("stck_hgpr", 0)),
                "low": int(item.get("stck_lwpr", 0)),
                "close": int(item.get("stck_clpr", 0)),
                "volume": int(item.get("acml_vol", 0)),
            }
            for item in items
        ]

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_investor_trends(self, stock_code: str) -> dict:
        """외국인/기관 순매수 동향"""
        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-investor",
                headers=self._headers("FHKST01010900"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            if not items:
                return {}

            # KIS inquire-investor: 당일 행(items[0])은 장 종료 후에야 채워지므로
            # 장중·장 시작 전에는 외인/기관/개인 순매수가 모두 0으로 들어옴.
            # stck_bsop_date를 보고 "오늘이 아닌 가장 최근 영업일" 행을 선택한다.
            today_date = datetime.now().strftime("%Y%m%d")
            selected = None
            selected_date = ""
            for row in items:
                bsop = (row.get("stck_bsop_date") or "").strip()
                if not bsop or bsop == today_date:
                    continue
                if bsop > selected_date:
                    selected = row
                    selected_date = bsop

            if selected is None:
                logger.warning(
                    "[KIS] 투자자 동향 (%s): 완료된 영업일 행 없음 — items[0] fallback (영업일=%s)",
                    stock_code, items[0].get("stck_bsop_date", "?"),
                )
                selected = items[0]
                selected_date = items[0].get("stck_bsop_date", "?")

            foreign_net = int(float(selected.get("frgn_ntby_qty") or 0))
            institution_net = int(float(selected.get("orgn_ntby_qty") or 0))
            individual_net = int(float(selected.get("prsn_ntby_qty") or 0))

            logger.info(
                "[KIS] 투자자 동향 (%s) 영업일 %s 사용: 외인 %+d주, 기관 %+d주, 개인 %+d주",
                stock_code, selected_date, foreign_net, institution_net, individual_net,
            )

            return {
                "foreign_net": foreign_net,
                "institution_net": institution_net,
                "individual_net": individual_net,
            }
        except Exception as e:
            logger.error("[KIS] 투자자 동향 조회 실패 (%s): %s", stock_code, e)
            return {}

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_expected_price(self, stock_code: str) -> dict:
        """호가/예상체결가 조회 (동시호가 시 예상 체결가 확인용)"""
        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
                headers=self._headers("FHKST01010200"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                },
            )
            resp.raise_for_status()
            data = resp.json()

            output1 = data.get("output1", {})
            output2 = data.get("output2", {})

            return {
                "expected_price": int(float(output2.get("antc_cnpr") or 0)),
                "expected_volume": int(float(output2.get("antc_vol") or 0)),
                "bid1": int(float(output1.get("bidp1") or 0)),
                "ask1": int(float(output1.get("askp1") or 0)),
                "current_price": int(float(output2.get("stck_prpr") or 0)),
            }
        except Exception as e:
            logger.error("[KIS] 호가/예상체결 조회 실패 (%s): %s", stock_code, e)
            return {}

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_vi_status(self) -> list[dict]:
        """VI(변동성 완화장치) 발동 종목 조회"""
        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-vi-status",
                headers=self._headers("FHPST01390000"),
                params={
                    "FID_DIV_CLS_CODE": "0",           # 전체 (0:전체, 1:상승, 2:하락)
                    "FID_COND_SCR_DIV_CODE": "20139",
                    "FID_MRKT_CLS_CODE": "0",           # 전체 시장
                    "FID_INPUT_ISCD": "",                # 빈 문자열 = 전 종목
                    "FID_RANK_SORT_CLS_CODE": "0",
                    "FID_INPUT_DATE_1": datetime.now().strftime("%Y%m%d"),
                    "FID_TRGT_CLS_CODE": "0",
                    "FID_TRGT_EXLS_CLS_CODE": "0",
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            return [
                {
                    "stock_code": item.get("mksc_shrn_iscd", ""),
                    "stock_name": item.get("hts_kor_isnm", ""),
                    "vi_type": item.get("vi_kind_code", ""),
                    "vi_price": int(float(item.get("vi_prc") or 0)),
                    "vi_time": item.get("cntg_vi_hour", ""),
                    "vi_cancel_time": item.get("vi_cncl_hour", ""),
                    "vi_count": int(float(item.get("vi_count") or 0)),
                }
                for item in items
                if item.get("mksc_shrn_iscd")
            ]
        except Exception as e:
            logger.error("[KIS] VI 현황 조회 실패: %s", e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_minute_chart(self, stock_code: str, count: int = 20) -> list[dict]:
        """당일 1분봉 조회 (최신순 반환)"""
        try:
            now = datetime.now().strftime("%H%M%S")
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                headers=self._headers("FHKST03010200"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                    "FID_INPUT_HOUR_1": now,
                    "FID_PW_DATA_INCU_YN": "N",
                    "FID_ETC_CLS_CODE": "",
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output2", [])

            return [
                {
                    "time": item.get("stck_cntg_hour", ""),
                    "close": int(float(item.get("stck_prpr") or 0)),
                    "open": int(float(item.get("stck_oprc") or 0)),
                    "high": int(float(item.get("stck_hgpr") or 0)),
                    "low": int(float(item.get("stck_lwpr") or 0)),
                    "volume": int(float(item.get("cntg_vol") or 0)),
                }
                for item in items[:count]
                if item.get("stck_cntg_hour")
            ]
        except Exception as e:
            logger.error("[KIS] 분봉 조회 실패 (%s): %s", stock_code, e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_foreign_institution_total(self) -> list[dict]:
        """외국인/기관 순매수 종합 상위 종목"""
        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/foreign-institution-total",
                headers=self._headers("FHPTJ04400000"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_COND_SCR_DIV_CODE": "16449",
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            return [
                {
                    "stock_code": item.get("stck_shrn_iscd", ""),
                    "stock_name": item.get("hts_kor_isnm", ""),
                    "price": int(float(item.get("stck_prpr") or 0)),
                    "foreign_net_qty": int(float(item.get("frgn_ntby_qty") or 0)),
                    "foreign_net_amount": int(float(item.get("frgn_ntby_tr_pbmn") or 0)),
                    "institution_net_qty": int(float(item.get("orgn_ntby_qty") or 0)),
                    "institution_net_amount": int(float(item.get("orgn_ntby_tr_pbmn") or 0)),
                }
                for item in items[:20]
            ]
        except Exception as e:
            logger.error("[KIS] 외국인/기관 순매수 종합 조회 실패: %s", e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_daily_short_sale(self, stock_code: str) -> list[dict]:
        """일별 공매도 현황"""
        try:
            today = datetime.now().strftime("%Y%m%d")
            date_from = (datetime.now() - timedelta(days=7)).strftime("%Y%m%d")

            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/daily-short-sale",
                headers=self._headers("FHPST04830000"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                    "FID_INPUT_DATE_1": date_from,
                    "FID_INPUT_DATE_2": today,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output1", [])
            if not isinstance(items, list):
                logger.warning("[KIS] 공매도 현황 응답이 list가 아님 (%s): type=%s, value=%.200s", stock_code, type(items).__name__, repr(items))
                return []

            return [
                {
                    "date": item.get("bass_dt", ""),
                    "short_qty": int(float(item.get("ssts_cntg_qty") or 0)),
                    "short_pct": float(item.get("ssts_cntg_rt") or 0),
                    "close_price": int(float(item.get("stck_prpr") or 0)),
                }
                for item in items[:5]
            ]
        except Exception as e:
            logger.error("[KIS] 공매도 현황 조회 실패 (%s): %s", stock_code, e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_investor_trend_estimate(self, stock_code: str) -> dict:
        """외국인/기관 추정 순매수 (당일 실시간)"""
        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/investor-trend-estimate",
                headers=self._headers("HHPTJ04160200"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            if not items:
                return {}

            first = items[0]
            return {
                "foreign_est_amount": int(float(first.get("frgn_fake_ntby_tr_pbmn") or 0)),
                "institution_est_amount": int(float(first.get("orgn_fake_ntby_tr_pbmn") or 0)),
            }
        except Exception as e:
            logger.error("[KIS] 추정 순매수 조회 실패 (%s): %s", stock_code, e)
            return {}

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_daily_trade_volume(self, stock_code: str) -> list[dict]:
        """일별 매매 체결량 (매수/매도)"""
        try:
            today = datetime.now().strftime("%Y%m%d")
            date_from = (datetime.now() - timedelta(days=7)).strftime("%Y%m%d")

            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-daily-trade-volume",
                headers=self._headers("FHKST03010800"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                    "FID_INPUT_DATE_1": date_from,
                    "FID_INPUT_DATE_2": today,
                    "FID_PERIOD_DIV_CODE": "D",
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output1", [])
            if not isinstance(items, list):
                logger.warning("[KIS] 일별 매매량 응답이 list가 아님 (%s): type=%s, value=%.200s", stock_code, type(items).__name__, repr(items))
                return []

            results = []
            for item in items[:5]:
                buy_vol = int(float(item.get("total_shnu_qty") or 0))
                sell_vol = int(float(item.get("total_seln_qty") or 0))
                ratio = round(buy_vol / sell_vol, 4) if sell_vol > 0 else 0.0
                results.append({
                    "date": item.get("stck_bsop_date", ""),
                    "buy_volume": buy_vol,
                    "sell_volume": sell_vol,
                    "ratio": ratio,
                })
            return results
        except Exception as e:
            logger.error("[KIS] 일별 매매량 조회 실패 (%s): %s", stock_code, e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_invest_opinion(self, stock_code: str) -> dict:
        """투자 의견 (증권사 컨센서스)"""
        try:
            today = datetime.now().strftime("%Y%m%d")
            date_from = (datetime.now() - timedelta(days=30)).strftime("%Y%m%d")

            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/invest-opinion",
                headers=self._headers("FHKST663300C0"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_COND_SCR_DIV_CODE": "16633",
                    "FID_INPUT_ISCD": stock_code,
                    "FID_INPUT_DATE_1": date_from,
                    "FID_INPUT_DATE_2": today,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            if not items:
                return {"opinions_count": 0, "avg_target_price": 0, "latest_opinion": "", "recent_opinions": []}

            target_prices = [int(float(item.get("hts_goal_prc") or 0)) for item in items if int(float(item.get("hts_goal_prc") or 0)) > 0]
            avg_target = int(sum(target_prices) / len(target_prices)) if target_prices else 0

            recent = [
                {
                    "date": item.get("stck_bsop_date", ""),
                    "firm": item.get("mbcr_name", ""),
                    "opinion": item.get("invt_opnn", ""),
                    "target_price": int(float(item.get("hts_goal_prc") or 0)),
                }
                for item in items[:5]
            ]

            return {
                "opinions_count": len(items),
                "avg_target_price": avg_target,
                "latest_opinion": items[0].get("invt_opnn", "") if items else "",
                "recent_opinions": recent,
            }
        except Exception as e:
            logger.error("[KIS] 투자의견 조회 실패 (%s): %s", stock_code, e)
            return {"opinions_count": 0, "avg_target_price": 0, "latest_opinion": "", "recent_opinions": []}

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_fluctuation(self, direction: str = "0") -> list[dict]:
        """등락률 순위 (0:하락률, 1:상승률)"""
        try:
            today = datetime.now().strftime("%Y%m%d")

            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/ranking/fluctuation",
                headers=self._headers("FHPST01700000"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_COND_SCR_DIV_CODE": "20170",
                    "FID_INPUT_ISCD": "0000",
                    "FID_RANK_SORT_CLS_CODE": direction,
                    "FID_INPUT_DATE_1": today,
                    "FID_INPUT_PRICE_1": "",
                    "FID_INPUT_PRICE_2": "",
                    "FID_VOL_CNT": "",
                    "FID_TRGT_CLS_CODE": "0",
                    "FID_TRGT_EXLS_CLS_CODE": "0",
                    "FID_DIV_CLS_CODE": "0",
                    "FID_RSFL_RATE1": "",
                    "FID_RSFL_RATE2": "",
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            return [
                {
                    "stock_code": item.get("mksc_shrn_iscd", ""),
                    "stock_name": item.get("hts_kor_isnm", ""),
                    "price": int(float(item.get("stck_prpr") or 0)),
                    "change_pct": float(item.get("prdy_ctrt") or 0) / 100,
                }
                for item in items[:10]
            ]
        except Exception as e:
            logger.error("[KIS] 등락률 순위 조회 실패: %s", e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_index_price(self, index_code: str) -> dict:
        """지수 현재가 조회 (코스피: 0001, 코스닥: 1001 등)"""
        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-index-price",
                headers=self._headers("FHPUP02100000"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "U",
                    "FID_INPUT_ISCD": index_code,
                },
            )
            resp.raise_for_status()
            output = resp.json().get("output", {})

            return {
                "index_code": index_code,
                "price": float(output.get("bstp_nmix_prpr") or 0),
                "change": float(output.get("bstp_nmix_prdy_vrss") or 0),
                "change_pct": float(output.get("bstp_nmix_prdy_ctrt") or 0) / 100,
            }
        except Exception as e:
            logger.error("[KIS] 지수 조회 실패 (%s): %s", index_code, e)
            return {}

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_news_title(self, stock_code: str = "", count: int = 10) -> list[dict]:
        """종목 뉴스 제목 (빈 종목코드면 전체 시황)"""
        try:
            today = datetime.now().strftime("%Y%m%d")

            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/news-title",
                headers=self._headers("FHKST01011800"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                    "FID_INPUT_DATE_1": today,
                    "FID_INPUT_DATE_2": today,
                    "FID_NEWS_OPIN_DVSN_CODE": "",
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            return [
                {
                    "date": item.get("data_dt", ""),
                    "title": item.get("hts_pbnt_titl_cntt", ""),
                    "stock_code": item.get("stck_shrn_iscd", ""),
                }
                for item in items[:count]
            ]
        except Exception as e:
            logger.error("[KIS] 뉴스 조회 실패 (%s): %s", stock_code, e)
            return []

    # ================================================================
    # 영업일/휴장일 조회 (chk-holiday)
    # ================================================================

    def is_trading_day(self, date_str: str | None = None) -> bool:
        """해당 일자의 한국 증시 개장 여부 조회 (KIS chk-holiday).

        Args:
            date_str: YYYYMMDD 형식. None이면 오늘 KST 기준.

        Returns:
            True: 개장일(영업일), False: 휴장일.

        Raises:
            RuntimeError: (1) 네트워크 오류로 5회 재시도 모두 실패, 또는
                (2) 서버 응답이 도달했으나 rt_cd != "0" 등 영구 오류인 경우.
                두 경우 모두 호출자가 fallback 처리를 수행해야 한다.

        락 분리 (데드락 방지):
        1) _holiday_cache_lock: 캐시 조회/갱신만 짧게 점유.
        2) _holiday_api_lock: API 호출 직렬화 (동일 날짜 중복 호출 방지,
           KIS 1일 1회 권고 준수). rate_lock/token_lock 은 이 락 안에서 안전 호출.
        """
        if date_str is None:
            date_str = datetime.now().strftime("%Y%m%d")

        # 1차: 빠른 캐시 조회 (락 짧게)
        with self._holiday_cache_lock:
            cached = self._holiday_cache.get(date_str)
        if cached is not None:
            if isinstance(cached, Exception):
                raise cached
            return cached

        # 2차: API 호출 직렬화. 다른 스레드가 같은 날짜 호출 중이면 대기.
        # 진입 후 double-check 로 대기 중 캐시가 채워졌을 가능성 점검.
        with self._holiday_api_lock:
            with self._holiday_cache_lock:
                cached = self._holiday_cache.get(date_str)
            if cached is not None:
                if isinstance(cached, Exception):
                    raise cached
                return cached

            max_attempts = 5
            retry_delay = 10.0
            last_error: Exception | None = None

            for attempt in range(1, max_attempts + 1):
                try:
                    self._wait_rate_limit()
                    resp = self._client.get(
                        "/uapi/domestic-stock/v1/quotations/chk-holiday",
                        headers=self._headers("CTCA0903R"),
                        params={
                            "BASS_DT": date_str,
                            "CTX_AREA_FK": "",
                            "CTX_AREA_NK": "",
                        },
                    )
                    resp.raise_for_status()
                    body = resp.json()
                except Exception as e:
                    # 네트워크 오류는 일시적일 수 있으므로 캐시하지 않고 재시도
                    last_error = e
                    logger.warning(
                        "[KIS] 영업일 조회 네트워크 실패 (시도 %d/%d, %s): %s",
                        attempt, max_attempts, date_str, e,
                    )
                    if attempt < max_attempts:
                        time.sleep(retry_delay)
                    continue

                # 응답 도달 → 영구 오류는 캐시 후 즉시 raise (다음 호출 즉시 fallback)
                rt_cd = body.get("rt_cd", "")
                if rt_cd != "0":
                    err = RuntimeError(
                        f"[KIS] chk-holiday API 에러 rt_cd={rt_cd} "
                        f"msg={body.get('msg1', '')}"
                    )
                    with self._holiday_cache_lock:
                        self._holiday_cache[date_str] = err
                    raise err

                output = body.get("output", []) or body.get("output1", [])
                if not output:
                    err = RuntimeError(
                        f"[KIS] chk-holiday output 비어있음 ({date_str})"
                    )
                    with self._holiday_cache_lock:
                        self._holiday_cache[date_str] = err
                    raise err

                entry = output[0]
                opnd_yn = (entry.get("opnd_yn", "") or "").upper()
                is_open = opnd_yn == "Y"
                with self._holiday_cache_lock:
                    self._holiday_cache[date_str] = is_open

                logger.info(
                    "[KIS] 영업일 조회 (%s): %s",
                    date_str, "개장일" if is_open else "휴장일",
                )
                return is_open

            raise RuntimeError(
                f"[KIS] 영업일 조회 {max_attempts}회 재시도 모두 실패 "
                f"({date_str}): {last_error}"
            )

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_daily_ccld(self, order_no: str | None = None) -> list[dict]:
        """일별 체결 내역 조회 (모의/실전 공통, TR-ID 자동 분기).

        실전 모드(KIS_MODE=live)에선 잔고 비교 대신 이 API 로 주문번호별
        체결 여부를 정확히 확인할 수 있다. 모의 모드는 응답 신뢰성이
        떨어질 수 있으므로 운영 코드에서는 잔고 비교 방식을 병행한다.

        Args:
            order_no: 특정 주문번호(ODNO) 만 필터링. None 이면 전체 체결 내역.

        Returns:
            체결 내역 list. 각 항목:
                stock_code, stock_name, side(buy|sell),
                order_qty, filled_qty, avg_price, order_no
        """
        if not self._account_no:
            return []

        acnt_parts = self._account_no.split("-") if "-" in self._account_no else [self._account_no[:8], self._account_no[8:]]

        try:
            today = datetime.now().strftime("%Y%m%d")
            yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")

            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
                headers=self._headers(self._tr_ids["daily_ccld"]),
                params={
                    "CANO": acnt_parts[0],
                    "ACNT_PRDT_CD": acnt_parts[1] if len(acnt_parts) > 1 else "01",
                    "INQR_STRT_DT": yesterday,
                    "INQR_END_DT": today,
                    "SLL_BUY_DVSN_CD": "00",
                    "INQR_DVSN": "00",
                    "PDNO": "",
                    "CCLD_DVSN": "01",
                    "ORD_GNO_BRNO": "",
                    "ODNO": order_no or "",  # 특정 주문번호 필터 (빈 값이면 전체)
                    "INQR_DVSN_3": "00",
                    "INQR_DVSN_1": "",
                    "CTX_AREA_FK100": "",
                    "CTX_AREA_NK100": "",
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output1", [])
            if not isinstance(items, list):
                logger.warning("[KIS] 체결내역 응답이 list가 아님: type=%s, value=%.200s", type(items).__name__, repr(items))
                return []

            return [
                {
                    "stock_code": item.get("pdno", ""),
                    "stock_name": item.get("prdt_name", ""),
                    "side": "buy" if item.get("sll_buy_dvsn_cd") == "02" else "sell",
                    "order_qty": int(float(item.get("ord_qty") or 0)),
                    "filled_qty": int(float(item.get("tot_ccld_qty") or 0)),
                    "avg_price": int(float(item.get("avg_prvs") or 0)),
                    "order_no": item.get("odno", "") or item.get("orgn_odno", ""),
                }
                for item in items
            ]
        except Exception as e:
            logger.error("[KIS] 체결 내역 조회 실패: %s", e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_psbl_order(self, stock_code: str, price: int) -> dict:
        """매수 가능 수량/금액 조회 (모의투자)"""
        if not self._account_no:
            return {}

        acnt_parts = self._account_no.split("-") if "-" in self._account_no else [self._account_no[:8], self._account_no[8:]]

        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/trading/inquire-psbl-order",
                headers=self._headers(self._tr_ids["psbl_order"]),
                params={
                    "CANO": acnt_parts[0],
                    "ACNT_PRDT_CD": acnt_parts[1] if len(acnt_parts) > 1 else "01",
                    "PDNO": stock_code,
                    "ORD_UNPR": str(price),
                    "ORD_DVSN": "01",
                    "CMA_EVLU_AMT_ICLD_YN": "N",
                    "OVRS_ICLD_YN": "N",
                },
            )
            resp.raise_for_status()
            output = resp.json().get("output", {})

            return {
                "available_amount": int(float(output.get("nrcvb_buy_amt") or 0)),
                "max_quantity": int(float(output.get("max_buy_qty") or 0)),
            }
        except Exception as e:
            logger.error("[KIS] 매수 가능 조회 실패 (%s): %s", stock_code, e)
            return {}

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_ccnl(self, stock_code: str) -> list[dict]:
        """당일 체결 내역 (실시간 틱)"""
        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-ccnl",
                headers=self._headers("FHKST01010300"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            return [
                {
                    "time": item.get("stck_cntg_hour", ""),
                    "price": int(float(item.get("stck_prpr") or 0)),
                    "volume": int(float(item.get("cntg_vol") or 0)),
                    "sign": item.get("prdy_vrss_sign", ""),
                }
                for item in items[:10]
            ]
        except Exception as e:
            logger.error("[KIS] 체결 내역 조회 실패 (%s): %s", stock_code, e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_time_itemconclusion(self, stock_code: str) -> list[dict]:
        """시간대별 체결 강도 (매수/매도 건수)"""
        try:
            now = datetime.now().strftime("%H%M%S")

            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/inquire-time-itemconclusion",
                headers=self._headers("FHPST01060000"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": stock_code,
                    "FID_INPUT_HOUR_1": now,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output2", [])

            return [
                {
                    "time": item.get("stck_cntg_hour", ""),
                    "strength": float(item.get("tday_rltv") or 0),
                    "buy_count": int(float(item.get("shnu_cntg_csnu") or 0)),
                    "sell_count": int(float(item.get("seln_cntg_csnu") or 0)),
                }
                for item in items[:10]
            ]
        except Exception as e:
            logger.error("[KIS] 체결 강도 조회 실패 (%s): %s", stock_code, e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_volume_leaders(self, market: str = "J") -> list[dict]:
        """거래량 상위 종목"""
        try:
            today = datetime.now().strftime("%Y%m%d")
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/quotations/volume-rank",
                headers=self._headers("FHPST01710000"),
                params={
                    "FID_COND_MRKT_DIV_CODE": market,
                    "FID_COND_SCR_DIV_CODE": "20171",
                    "FID_INPUT_ISCD": "0000",
                    "FID_DIV_CLS_CODE": "0",
                    "FID_BLNG_CLS_CODE": "0",
                    "FID_TRGT_CLS_CODE": "111111111",
                    "FID_TRGT_EXLS_CLS_CODE": "000000",
                    "FID_INPUT_PRICE_1": "0",
                    "FID_INPUT_PRICE_2": "0",
                    "FID_VOL_CNT": "0",
                    "FID_INPUT_DATE_1": today,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("output", [])

            return [
                {
                    "stock_code": item.get("mksc_shrn_iscd", ""),
                    "stock_name": item.get("hts_kor_isnm", ""),
                    "price": int(float(item.get("stck_prpr") or 0)),
                    "change_pct": float(item.get("prdy_ctrt") or 0) / 100,
                    "volume": int(float(item.get("acml_vol") or 0)),
                }
                for item in items[:30]
            ]
        except Exception as e:
            logger.error("[KIS] 거래량 상위 조회 실패: %s", e)
            return []

    # ================================================================
    # 주문
    # ================================================================

    def buy_market_order(self, stock_code: str, quantity: int) -> dict:
        """시장가 매수 (모의투자)"""
        return self._place_order(stock_code, quantity, "00", "buy")

    def sell_market_order(self, stock_code: str, quantity: int) -> dict:
        """시장가 매도 (모의투자)"""
        return self._place_order(stock_code, quantity, "00", "sell")

    def buy_limit_order(self, stock_code: str, quantity: int, price: int) -> dict:
        """지정가 매수 (모의투자)"""
        return self._place_order(stock_code, quantity, "01", "buy", price)

    def sell_limit_order(self, stock_code: str, quantity: int, price: int) -> dict:
        """지정가 매도 (모의투자)"""
        return self._place_order(stock_code, quantity, "01", "sell", price)

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def _place_order(
        self,
        stock_code: str,
        quantity: int,
        order_type: str,
        side: str,
        price: int = 0,
    ) -> dict:
        """주문 실행"""
        # 모의투자 TR ID
        tr_id = self._tr_ids["buy_order"] if side == "buy" else self._tr_ids["sell_order"]

        if not self._account_no:
            logger.error("[KIS] 계좌번호가 설정되지 않았습니다.")
            return {"error": "계좌번호 미설정"}

        acnt_parts = self._account_no.split("-") if "-" in self._account_no else [self._account_no[:8], self._account_no[8:]]

        body = {
            "CANO": acnt_parts[0],
            "ACNT_PRDT_CD": acnt_parts[1] if len(acnt_parts) > 1 else "01",
            "PDNO": stock_code,
            "ORD_DVSN": order_type,
            "ORD_QTY": str(quantity),
            "ORD_UNPR": str(price),
            # 정규장(KRX) 명시 — NXT 자동 라우팅 차단.
            # 시스템의 동시호가 로직(예상체결가 보정, ±5% 갭 검증)이
            # 정규장 동시호가 메커니즘 가정으로 설계되어 있어 NXT 체결 시 안전망 무력화됨.
            # 모의투자에서 진입 가격 결과 확인 후 NXT 허용으로 전환 가능.
            "EXCG_ID_DVSN_CD": "KRX",
        }

        try:
            self._wait_rate_limit()
            resp = self._client.post(
                "/uapi/domestic-stock/v1/trading/order-cash",
                headers=self._headers(tr_id),
                json=body,
            )

            # HTTP 에러여도 응답 본문을 먼저 읽어서 KIS 오류 코드 확보
            try:
                data = resp.json()
            except Exception:
                data = {}

            if resp.status_code >= 400:
                rt_cd = data.get("rt_cd", "")
                msg = data.get("msg1", f"HTTP {resp.status_code}")
                logger.error(
                    "[KIS] 주문 HTTP %s (%s %s): rt_cd=%s, msg=%s",
                    resp.status_code, side, stock_code, rt_cd, msg,
                )
                return {
                    "success": False,
                    "error": msg,
                    "http_status": resp.status_code,
                    "rt_cd": rt_cd,
                    "stock_code": stock_code,
                    "side": side,
                }

            success = data.get("rt_cd") == "0"
            output = data.get("output", {})

            result = {
                "success": success,
                "order_no": output.get("ODNO", ""),
                "message": data.get("msg1", ""),
                "stock_code": stock_code,
                "side": side,
                "quantity": quantity,
                "price": price,
            }

            if success:
                logger.info("[KIS] 주문 성공: %s %s %s주", side, stock_code, quantity)
            else:
                logger.error("[KIS] 주문 실패: %s", data.get("msg1", ""))

            return result
        except Exception as e:
            logger.error("[KIS] 주문 실행 오류 (%s %s): %s", side, stock_code, e)
            return {"success": False, "error": str(e)}

    # ================================================================
    # 미체결 조회 / 주문 취소
    # ================================================================

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def get_unfilled_orders(self) -> list[dict]:
        """미체결 주문 조회 (모의투자)"""
        if not self._account_no:
            return []

        self._ensure_token()
        acnt_parts = self._account_no.split("-") if "-" in self._account_no else [self._account_no[:8], self._account_no[8:]]

        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl",
                headers=self._headers(self._tr_ids["unfilled"]),
                params={
                    "CANO": acnt_parts[0],
                    "ACNT_PRDT_CD": acnt_parts[1] if len(acnt_parts) > 1 else "01",
                    "CTX_AREA_FK100": "",
                    "CTX_AREA_NK100": "",
                    "INQR_DVSN_1": "0",
                    "INQR_DVSN_2": "0",
                },
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("rt_cd") != "0":
                msg = data.get("msg1", "")
                logger.warning("[KIS] 미체결 조회 실패: %s", msg)
                raise RuntimeError(f"미체결 조회 API 오류: {msg}")

            orders = []
            for item in data.get("output", []):
                remain_qty = int(item.get("psbl_qty", 0))
                if remain_qty <= 0:
                    continue
                orders.append({
                    "order_no": item.get("odno", ""),
                    "stock_code": item.get("pdno", ""),
                    "stock_name": item.get("prdt_name", ""),
                    "side": "buy" if item.get("sll_buy_dvsn_cd") == "02" else "sell",
                    "order_qty": int(item.get("ord_qty", 0)),
                    "filled_qty": int(float(item.get("tot_ccld_qty") or 0)),
                    "remain_qty": remain_qty,
                    "order_price": int(item.get("ord_unpr", 0)),
                })

            return orders
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
            # 네트워크/HTTP/JSON 파싱 오류는 호출자에 빈 리스트(보수 진행).
            # RuntimeError(rt_cd != "0" — 모의투자 미지원 등) 는 catch 하지 않고
            # 호출자(trading.py:check_premarket_fills) 의 except 가 받아 잔고 폴백
            # 경로(use_balance_fallback=True) 를 활성화하도록 의도적으로 전파.
            # (이전: except Exception 이 RuntimeError 까지 잡아 빈 리스트로 변환 →
            #  잔고 폴백이 영원히 트리거되지 않던 에러 은닉 버그)
            logger.error("[KIS] 미체결 조회 네트워크/파싱 오류: %s", e)
            return []

    @retry_on_network_error(max_retries=1, base_delay=2.0)
    def cancel_order(self, order_no: str, stock_code: str, quantity: int) -> dict:
        """주문 취소 (모의투자)"""
        if not self._account_no:
            return {"success": False, "error": "계좌번호 미설정"}

        self._ensure_token()
        acnt_parts = self._account_no.split("-") if "-" in self._account_no else [self._account_no[:8], self._account_no[8:]]

        try:
            self._wait_rate_limit()
            resp = self._client.post(
                "/uapi/domestic-stock/v1/trading/order-rvsecncl",
                headers=self._headers(self._tr_ids["cancel"]),
                json={
                    "CANO": acnt_parts[0],
                    "ACNT_PRDT_CD": acnt_parts[1] if len(acnt_parts) > 1 else "01",
                    "KRX_FWDG_ORD_ORGNO": "",
                    "ORGN_ODNO": order_no,
                    "ORD_DVSN": "00",
                    "RVSE_CNCL_DVSN_CD": "02",
                    "ORD_QTY": str(quantity),
                    "ORD_UNPR": "0",
                    "QTY_ALL_ORD_YN": "Y",
                },
            )
            resp.raise_for_status()
            data = resp.json()

            success = data.get("rt_cd") == "0"
            if success:
                logger.info("[KIS] 주문 취소 성공: %s (%s)", order_no, stock_code)
            else:
                logger.error("[KIS] 주문 취소 실패: %s - %s", order_no, data.get("msg1", ""))

            return {"success": success, "message": data.get("msg1", "")}
        except Exception as e:
            logger.error("[KIS] 주문 취소 오류 (%s): %s", order_no, e)
            return {"success": False, "error": str(e)}

    # ================================================================
    # 계좌
    # ================================================================

    @retry_on_network_error(max_retries=2, base_delay=3.0)
    def get_balance(self) -> dict:
        """계좌 잔고 조회"""
        if not self._account_no:
            return {"error": "계좌번호 미설정"}

        acnt_parts = self._account_no.split("-") if "-" in self._account_no else [self._account_no[:8], self._account_no[8:]]

        try:
            self._wait_rate_limit()
            resp = self._client.get(
                "/uapi/domestic-stock/v1/trading/inquire-balance",
                headers=self._headers(self._tr_ids["balance"]),
                params={
                    "CANO": acnt_parts[0],
                    "ACNT_PRDT_CD": acnt_parts[1] if len(acnt_parts) > 1 else "01",
                    "AFHR_FLPR_YN": "N",
                    "OFL_YN": "",
                    "INQR_DVSN": "02",
                    "UNPR_DVSN": "01",
                    "FUND_STTL_ICLD_YN": "N",
                    "FNCG_AMT_AUTO_RDPT_YN": "N",
                    "PRCS_DVSN": "00",
                    "CTX_AREA_FK100": "",
                    "CTX_AREA_NK100": "",
                },
            )
            resp.raise_for_status()
            data = resp.json()

            output1 = data.get("output1", [])
            if not isinstance(output1, list):
                logger.warning("[KIS] 잔고 조회 응답이 list가 아님: type=%s, value=%.200s", type(output1).__name__, repr(output1))
                output1 = []

            holdings = [
                {
                    "stock_code": item.get("pdno", ""),
                    "stock_name": item.get("prdt_name", ""),
                    "quantity": int(float(item.get("hldg_qty") or 0)),
                    "avg_price": float(item.get("pchs_avg_pric") or 0),
                    "current_price": int(float(item.get("prpr") or 0)),
                    "profit_pct": float(item.get("evlu_pfls_rt") or 0) / 100,
                    "profit_amount": int(float(item.get("evlu_pfls_amt") or 0)),
                }
                for item in output1
                if int(float(item.get("hldg_qty") or 0)) > 0
            ]

            summary = data.get("output2", [{}])[0] if data.get("output2") else {}
            raw_cash = int(float(summary.get("dnca_tot_amt") or 0))
            total_asset = int(float(summary.get("tot_evlu_amt") or 0))
            stock_value = int(float(summary.get("scts_evlu_amt") or 0))

            # dnca_tot_amt (예수금 총금액) 는 매도정산예정금을 포함해서 오는 경우가 있어
            # 실제 주문가능현금보다 크게 나올 수 있다. total_asset (총평가금액) 에서
            # stock_value (유가증권평가금액) 를 뺀 값을 "가용 현금" 으로 반환한다.
            reconciled_cash = max(0, total_asset - stock_value)
            if abs(raw_cash - reconciled_cash) > 1_000_000:
                logger.warning(
                    "[KIS] 잔고 cash(%s) vs 역산cash(%s) 편차 %s원 — 이중계상 또는 역산 오류 가능성",
                    f"{raw_cash:,}", f"{reconciled_cash:,}", f"{raw_cash - reconciled_cash:,}",
                )
                logger.info(
                    "[KIS] 역산값을 가용 현금으로 사용 (dnca 편차 있음): %s원 (총평가 %s − 유가증권 %s, 원본 dnca %s)",
                    f"{reconciled_cash:,}", f"{total_asset:,}", f"{stock_value:,}", f"{raw_cash:,}",
                )
            else:
                logger.info(
                    "[KIS] 가용 현금: %s원 (총평가 %s − 유가증권 %s, dnca %s)",
                    f"{reconciled_cash:,}", f"{total_asset:,}", f"{stock_value:,}", f"{raw_cash:,}",
                )

            return {
                "holdings": holdings,
                "cash": reconciled_cash,   # 정제된 가용 현금 (모든 호출처 기본값)
                "raw_cash": raw_cash,      # 원본 dnca_tot_amt (디버깅·비교용)
                "total_asset": total_asset,
                "stock_value": stock_value,
            }
        except Exception as e:
            logger.error("[KIS] 잔고 조회 실패: %s", e)
            return {"error": str(e)}
