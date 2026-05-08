"""이벤트 기반 가격 모니터링 - 예정된 이벤트 전후 가격 변동 감시

이벤트 5분 전 baseline 수집 → 5분 간격 폴링 → ±3%/±1.5% 돌파 시 재분석 트리거
"""
import logging
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# 모니터링 파라미터
MONITOR_INTERVAL_SEC = 300   # 5분
MONITOR_DURATION_SEC = 1800  # 30분
STOCK_THRESHOLD = 0.03       # 종목 ±3%
KOSPI_THRESHOLD = 0.015      # KOSPI ±1.5%
BASELINE_LEAD_SEC = 300      # 이벤트 5분 전 baseline


def _parse_event_time(time_str: str) -> int:
    """'HH:MM' → 분 단위 정수. 파싱 실패 시 -1."""
    if not time_str or ":" not in time_str:
        return -1
    try:
        h, m = map(int, time_str.split(":"))
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except (ValueError, AttributeError):
        pass
    return -1


class ScheduledEventMonitor:
    """예정된 이벤트에 대한 가격 모니터링 (별도 스레드)"""

    def __init__(self, db, trading_agent, on_breach):
        """
        Args:
            db: Database 인스턴스
            trading_agent: TradingAgent (get_current_price 사용)
            on_breach: callback(event, breach_desc) — 임계값 돌파 시 호출
        """
        self._db = db
        self._trading = trading_agent
        self._on_breach = on_breach
        self._stop = threading.Event()
        self._thread = None

    def start(self, events: list):
        """모니터링 시작 (별도 데몬 스레드)"""
        if self._thread and self._thread.is_alive():
            logger.warning("[이벤트 모니터] 이미 실행 중 — 스킵")
            return

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._monitor_loop,
            args=(events,),
            daemon=True,
            name="event-price-monitor",
        )
        self._thread.start()

    def stop(self):
        """모니터링 중지 요청"""
        self._stop.set()

    def _monitor_loop(self, events: list):
        """이벤트별 순차 모니터링"""
        sorted_events = sorted(
            events, key=lambda e: _parse_event_time(e.get("time", ""))
        )

        for event in sorted_events:
            if self._stop.is_set():
                break
            try:
                self._monitor_single_event(event)
            except Exception as e:
                logger.error(
                    "[이벤트 모니터] '%s' 모니터링 중 오류: %s",
                    event.get("title", "?"), e,
                )

        logger.info("[이벤트 모니터] 모든 이벤트 모니터링 완료")

    def _monitor_single_event(self, event: dict):
        """단일 이벤트 모니터링: baseline 수집 → 5분 간격 체크 → 돌파 시 재분석"""
        event_time_str = event.get("time", "")
        event_title = event.get("title", "?")

        if not event_time_str or ":" not in event_time_str:
            return

        try:
            hour, minute = map(int, event_time_str.split(":"))
        except ValueError:
            return

        now = datetime.now()
        event_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        baseline_dt = event_dt - timedelta(seconds=BASELINE_LEAD_SEC)

        # 이미 모니터링 윈도우가 지난 이벤트는 스킵
        if event_dt + timedelta(seconds=MONITOR_DURATION_SEC) < now:
            logger.info("[이벤트 모니터] '%s' (%s) 이미 지남 — 스킵", event_title, event_time_str)
            return

        # baseline 시점까지 대기
        wait_sec = (baseline_dt - now).total_seconds()
        if wait_sec > 0:
            logger.info(
                "[이벤트 모니터] '%s' (%s) — baseline까지 %d분 대기",
                event_title, event_time_str, int(wait_sec // 60),
            )
            if self._stop.wait(timeout=wait_sec):
                return  # 중지 요청

        # baseline 수집
        baseline = self._capture_baseline()
        if not baseline:
            logger.warning("[이벤트 모니터] baseline 수집 실패 — '%s' 스킵", event_title)
            return

        if not baseline.get("stocks"):
            logger.info("[이벤트 모니터] 보유 종목 없음 — '%s' 스킵", event_title)
            return

        logger.info(
            "[이벤트 모니터] baseline: KOSPI=%.2f, 보유 %d종목 | '%s'",
            baseline.get("kospi", 0), len(baseline.get("stocks", {})), event_title,
        )

        # 이벤트 시작까지 대기
        wait_to_event = (event_dt - datetime.now()).total_seconds()
        if wait_to_event > 0:
            if self._stop.wait(timeout=wait_to_event):
                return

        logger.info("[이벤트 모니터] '%s' 시작 — 가격 모니터링 진입", event_title)

        # 30분간 5분 간격 체크 (6회)
        checks = MONITOR_DURATION_SEC // MONITOR_INTERVAL_SEC
        for i in range(checks):
            if self._stop.wait(timeout=MONITOR_INTERVAL_SEC):
                return

            breach = self._check_breach(baseline)
            if breach:
                logger.warning(
                    "[이벤트 모니터] 임계값 돌파! %s | '%s' → 재분석 트리거",
                    breach, event_title,
                )
                breach_text = f"이벤트 '{event_title}' ({event_time_str}) 후 임계값 돌파: {breach}"
                self._db.save_agent_report(
                    agent_name="이벤트 가격 모니터",
                    report_type="EventThresholdBreach",
                    content=breach_text,
                    summary=breach_text[:200],
                )
                try:
                    self._on_breach(event, breach)
                except Exception as e:
                    logger.error("[이벤트 모니터] 재분석 콜백 실패: %s", e)
                return  # 이벤트당 1회 재분석 후 종료

            logger.info(
                "[이벤트 모니터] '%s' 체크 %d/%d — 임계값 미돌파",
                event_title, i + 1, checks,
            )

        logger.info("[이벤트 모니터] '%s' — 30분 경과, 임계값 미돌파", event_title)

    def _capture_baseline(self) -> dict:
        """KOSPI + 보유 종목 현재가 baseline 수집"""
        baseline = {"stocks": {}, "kospi": 0.0}

        # KOSPI (yfinance)
        try:
            import yfinance as yf
            kospi_price = yf.Ticker("^KS11").fast_info.get("lastPrice", 0)
            if kospi_price and float(kospi_price) > 0:
                baseline["kospi"] = float(kospi_price)
        except Exception as e:
            logger.warning("[이벤트 모니터] KOSPI baseline 실패: %s", e)

        # 보유 종목 (KIS API)
        portfolio = self._db.get_portfolio()
        for h in portfolio:
            code = h.get("stock_code", "")
            if not code:
                continue
            price = self._trading.get_current_price(code)
            if price > 0:
                baseline["stocks"][code] = {
                    "price": price,
                    "name": h.get("stock_name", code),
                }

        if not baseline["kospi"] and not baseline["stocks"]:
            return {}
        return baseline

    def _check_breach(self, baseline: dict) -> str:
        """현재가 vs baseline 임계값 비교 → 돌파 항목 문자열 반환 (없으면 빈 문자열)"""
        breaches = []

        # KOSPI
        base_kospi = baseline.get("kospi", 0)
        if base_kospi > 0:
            try:
                import yfinance as yf
                current = yf.Ticker("^KS11").fast_info.get("lastPrice", 0)
                if current and float(current) > 0:
                    change = (float(current) - base_kospi) / base_kospi
                    if abs(change) >= KOSPI_THRESHOLD:
                        breaches.append(
                            f"KOSPI {change:+.2%} ({base_kospi:,.0f}→{float(current):,.0f})"
                        )
            except Exception as e:
                logger.warning("[이벤트 모니터] KOSPI 조회 실패: %s", e)

        # 보유 종목
        for code, info in baseline.get("stocks", {}).items():
            base_price = info["price"]
            current = self._trading.get_current_price(code)
            if current > 0 and base_price > 0:
                change = (current - base_price) / base_price
                if abs(change) >= STOCK_THRESHOLD:
                    breaches.append(
                        f"{info['name']} {change:+.2%} ({base_price:,.0f}→{current:,.0f})"
                    )

        return " | ".join(breaches)
