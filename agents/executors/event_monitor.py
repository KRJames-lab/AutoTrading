"""이벤트 드리븐 긴급 대응 에이전트

서킷브레이커, VI 발동, 돌발 뉴스, 급등락 등 긴급 이벤트 감지.
장중 모니터링 에이전트와 별도로 이벤트 기반 대응을 담당한다.
"""
import logging
from dataclasses import dataclass
from datetime import datetime

from agents.base import AgentResult, BaseAgent
from core.claude_client import ClaudeClient
from core.database import Database

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MarketEvent:
    """시장 이벤트"""
    event_type: str     # CIRCUIT_BREAKER, SIDECAR, VI, GAP_DOWN, GAP_UP, NEWS_SHOCK
    severity: str       # CRITICAL, HIGH, MEDIUM, LOW
    description: str
    affected_stocks: list
    recommended_action: str   # LIQUIDATE, REDUCE, HOLD, BUY_DIP
    timestamp: str = ""


class EventMonitorAgent(BaseAgent):
    """긴급 이벤트 감지 및 대응"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "sonnet"):
        super().__init__(claude, db, model)
        from services.kis_api import KISApiService
        try:
            self._kis = KISApiService.get_instance()
        except ValueError:
            self._kis = None
        # VI 중복 알림 방지: {종목코드_VI시각} set
        self._alerted_vi: set[str] = set()

    @property
    def name(self) -> str:
        return "이벤트 모니터링 에이전트"

    @property
    def role_prompt(self) -> str:
        return "긴급 시장 이벤트 감지 및 대응 에이전트"

    def scan(self) -> AgentResult:
        """현재 시장 이벤트 스캔"""
        now = datetime.now()
        market_open = now.replace(hour=9, minute=0, second=0)
        market_close = now.replace(hour=15, minute=30, second=0)

        if not (market_open <= now <= market_close):
            return AgentResult(
                agent_name=self.name,
                success=True,
                data={"status": "MARKET_CLOSED"},
                summary="장 시간이 아닙니다.",
            )

        events = []

        # 1. 서킷브레이커/사이드카 감지
        cb_event = self._check_circuit_breaker()
        if cb_event:
            events.append(cb_event)

        # 2. VI(변동성 완화장치) 감지
        vi_events = self._check_vi()
        events.extend(vi_events)

        # 3. 갭 리스크 감지 (장 시작 후 10분 이내)
        if now < now.replace(hour=9, minute=10, second=0):
            gap_events = self._check_gap_risk()
            events.extend(gap_events)

        # 4. 급등락 감지
        surge_events = self._check_surge()
        events.extend(surge_events)

        # 5. 대량 체결 감지
        large_trade_events = self._check_large_trade()
        events.extend(large_trade_events)

        critical_count = sum(1 for e in events if e.severity == "CRITICAL")
        high_count = sum(1 for e in events if e.severity == "HIGH")

        if events:
            event_alert_text = f"이벤트 {len(events)}건 (CRITICAL:{critical_count} HIGH:{high_count})"
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="EventAlert",
                content=event_alert_text,
                summary=event_alert_text,
            )

        data = {
            "events": [
                {
                    "type": e.event_type,
                    "severity": e.severity,
                    "description": e.description,
                    "affected": e.affected_stocks,
                    "action": e.recommended_action,
                }
                for e in events
            ],
            "critical": critical_count,
            "high": high_count,
        }

        summary = f"이벤트 스캔: {len(events)}건" if events else "이벤트 없음"

        return AgentResult(
            agent_name=self.name,
            success=True,
            data=data,
            summary=summary,
        )

    def _check_circuit_breaker(self) -> MarketEvent | None:
        """서킷브레이커 감지 — RiskGuard에 위임

        RiskGuard.check_circuit_breaker()가 monitor.py에서 매 사이클마다 실행되므로
        이벤트 모니터에서는 별도 구현하지 않는다 (단일 책임).
        """
        return None

    def _check_vi(self) -> list[MarketEvent]:
        """보유 종목 VI(변동성 완화장치) 발동 감지"""
        if self._kis is None:
            return []

        portfolio_codes = {
            h.get("stock_code", ""): h.get("stock_name", "")
            for h in self._db.get_portfolio()
        }
        if not portfolio_codes:
            return []

        try:
            vi_list = self._kis.get_vi_status()
        except Exception as e:
            logger.warning("[이벤트] VI 조회 실패: %s", e)
            return []

        events = []
        for vi in vi_list:
            code = vi.get("stock_code", "")
            if code not in portfolio_codes:
                continue

            # 이미 해제된 VI는 무시
            if vi.get("vi_cancel_time", ""):
                continue

            stock_name = portfolio_codes[code]
            vi_price = vi.get("vi_price", 0)
            vi_time = vi.get("vi_time", "")

            # 동일 VI 중복 알림 방지
            vi_key = f"{code}_{vi_time}"
            if vi_key in self._alerted_vi:
                continue
            self._alerted_vi.add(vi_key)

            logger.warning("[VI 발동] %s (%s) VI가격 %s원 시각 %s", stock_name, code, f"{vi_price:,}", vi_time)
            events.append(MarketEvent(
                event_type="VI",
                severity="HIGH",
                description=f"{stock_name} VI 발동 (가격: {vi_price:,}원, 시각: {vi_time})",
                affected_stocks=[code],
                recommended_action="REDUCE",
                timestamp=datetime.now().strftime("%H:%M:%S"),
            ))

        return events

    def _check_gap_risk(self) -> list[MarketEvent]:
        """갭 리스크 감지 (시가 vs 전일 종가)"""
        portfolio = self._db.get_portfolio()
        events = []

        for holding in portfolio:
            current = holding.get("current_price", 0)
            # KIS API get_current_price에서 prev_close(전일종가) 제공
            # 포트폴리오에 없으면 API 조회 시도, 최종 폴백은 avg_price
            prev_close = holding.get("prev_close", 0)
            if not prev_close and self._kis is not None:
                try:
                    quote = self._kis.get_current_price(holding.get("stock_code", ""))
                    prev_close = quote.get("prev_close", 0)
                except Exception:
                    pass
            if not prev_close:
                prev_close = holding.get("avg_price", 0)

            if prev_close <= 0 or current <= 0:
                continue

            gap_pct = (current / prev_close - 1)

            if gap_pct <= -0.03:
                events.append(MarketEvent(
                    event_type="GAP_DOWN",
                    severity="HIGH",
                    description=f"{holding.get('stock_name')} 갭다운 {gap_pct:.1%}",
                    affected_stocks=[holding.get("stock_code")],
                    recommended_action="REDUCE",
                    timestamp=datetime.now().strftime("%H:%M:%S"),
                ))
            elif gap_pct >= 0.05:
                events.append(MarketEvent(
                    event_type="GAP_UP",
                    severity="MEDIUM",
                    description=f"{holding.get('stock_name')} 갭업 +{gap_pct:.1%}",
                    affected_stocks=[holding.get("stock_code")],
                    recommended_action="HOLD",
                    timestamp=datetime.now().strftime("%H:%M:%S"),
                ))

        return events

    def _check_surge(self) -> list[MarketEvent]:
        """보유 종목 장중 급등락 감지 (1분봉 15개 = 15분간 ±3% 변동)"""
        if self._kis is None:
            return []

        portfolio = self._db.get_portfolio()
        events = []

        for holding in portfolio:
            code = holding.get("stock_code", "")
            stock_name = holding.get("stock_name", "")
            if not code:
                continue

            try:
                candles = self._kis.get_minute_chart(code, count=20)
            except Exception as e:
                logger.warning("[이벤트] %s 분봉 조회 실패: %s", code, e)
                continue

            if len(candles) < 15:
                continue

            # API는 최신순 반환 — time 필드로 검증
            if candles[0].get("time", "") < candles[-1].get("time", ""):
                candles = list(reversed(candles))  # 혹시 정순이면 역순으로

            # 최근봉(candles[0]) vs 15분 전 봉(candles[14]) 비교
            recent_close = candles[0].get("close", 0)
            older_close = candles[14].get("close", 0)

            if older_close <= 0 or recent_close <= 0:
                continue

            change_pct = (recent_close - older_close) / older_close

            if change_pct >= 0.03:
                logger.warning("[급등] %s 15분간 +%.1f%%", stock_name, change_pct * 100)
                events.append(MarketEvent(
                    event_type="SURGE_UP",
                    severity="MEDIUM",
                    description=f"{stock_name} 15분간 +{change_pct:.1%} 급등",
                    affected_stocks=[code],
                    recommended_action="HOLD",
                    timestamp=datetime.now().strftime("%H:%M:%S"),
                ))
            elif change_pct <= -0.03:
                logger.warning("[급락] %s 15분간 %.1f%%", stock_name, change_pct * 100)
                events.append(MarketEvent(
                    event_type="SURGE_DOWN",
                    severity="HIGH",
                    description=f"{stock_name} 15분간 {change_pct:.1%} 급락",
                    affected_stocks=[code],
                    recommended_action="REDUCE",
                    timestamp=datetime.now().strftime("%H:%M:%S"),
                ))

        return events

    def _check_large_trade(self) -> list[MarketEvent]:
        """보유 종목 대량 체결 감지 (체결량 > 20일 평균의 5배)"""
        if self._kis is None:
            return []

        portfolio = self._db.get_portfolio()
        events = []

        for holding in portfolio:
            code = holding.get("stock_code", "")
            stock_name = holding.get("stock_name", "")
            if not code:
                continue

            try:
                ccnl_list = self._kis.get_ccnl(code)
            except Exception as e:
                logger.warning("[이벤트] %s 체결 조회 실패: %s", code, e)
                continue

            if not ccnl_list:
                continue

            # 개별 대량 체결 감지: 10틱 중 최대값이 나머지 평균의 5배 이상
            volumes = [c.get("volume", 0) for c in ccnl_list]
            if len(volumes) < 2:
                continue
            max_tick = max(volumes)
            rest = [v for v in volumes if v != max_tick] or volumes[1:]
            avg_tick = sum(rest) / len(rest)
            if avg_tick <= 0:
                continue

            if max_tick >= avg_tick * 5:
                logger.warning(
                    "[대량체결] %s 단일 체결 %s주 (평균 %s주의 %.1f배)",
                    stock_name, f"{max_tick:,}", f"{avg_tick:,.0f}",
                    max_tick / avg_tick,
                )
                events.append(MarketEvent(
                    event_type="LARGE_TRADE",
                    severity="MEDIUM",
                    description=f"{stock_name} 대량 체결 감지 (단일 {max_tick:,}주, 평균의 {max_tick/avg_tick:.1f}배)",
                    affected_stocks=[code],
                    recommended_action="HOLD",
                    timestamp=datetime.now().strftime("%H:%M:%S"),
                ))

        return events

    def collect(self) -> dict:
        return {}

    def analyze(self, data: dict) -> AgentResult:
        return self.scan()
