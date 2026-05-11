"""보고서 에이전트 - 고정 HTML 템플릿 기반 일일 보고서 생성

Claude 호출 없이 Python 코드로 데이터를 채워넣어
일관된 디자인의 보고서를 생성합니다.
"""
import html
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

from agents.base import AgentResult, BaseAgent
from core.claude_client import ClaudeClient
from core.database import Database
from config.settings import REPORTS_DIR

logger = logging.getLogger(__name__)


class ReportAgent(BaseAgent):
    """일일 거래 보고서를 고정 HTML 템플릿으로 생성"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "sonnet"):
        super().__init__(claude, db, model)

    @property
    def name(self) -> str:
        return "보고서 에이전트"

    @property
    def role_prompt(self) -> str:
        return "보고서 생성 에이전트"

    def generate(self) -> AgentResult:
        """일일 보고서 생성"""
        today = datetime.now().strftime("%Y-%m-%d")

        report_data = self._gather_report_data(today)
        report_html = self._render_template(today, report_data)
        report_path = self._save_report(today, report_html)

        summary = f"보고서 생성 완료: {report_path}"

        self._db.save_agent_report(
            agent_name=self.name,
            report_type="DailyReport",
            content=summary,
            summary=summary,
        )

        return AgentResult(
            agent_name=self.name,
            success=True,
            data={"report_path": str(report_path), "date": today},
            summary=summary,
        )

    def _gather_report_data(self, date: str) -> dict:
        """보고서에 필요한 데이터 수집 (에이전트 수집 내용 제외, 매매 로그 포함)"""
        reports = self._db.get_latest_reports(date)
        watchlist = self._db.get_watchlist_for_report(date)
        executions = self._db.get_trade_executions(date)

        # 매매 사유 맵 (워치리스트 reason → 종목코드)
        trade_reasons = {}
        for w in watchlist:
            code = w.get("stock_code", "")
            if code and w.get("reason"):
                trade_reasons[code] = w["reason"]

        # 매도 종목의 평균 매수가 조회 (매도 시점 이전 BUY만, 수량 가중 평균)
        sell_avg_prices = {}
        sell_codes = [e["stock_code"] for e in executions if e.get("action") == "SELL" and e.get("status") == "EXECUTED"]
        if sell_codes:
            with self._db._connect() as conn:
                for code in set(sell_codes):
                    # 당일 첫 매도 시각 조회
                    sell_time_row = conn.execute(
                        """SELECT MIN(executed_at) as first_sell_at FROM trade_executions
                           WHERE stock_code = ? AND action = 'SELL' AND status = 'EXECUTED'
                           AND executed_at LIKE ?""",
                        (code, f"{date}%"),
                    ).fetchone()
                    first_sell_at = sell_time_row["first_sell_at"] if sell_time_row else None

                    if first_sell_at:
                        # 매도 이전 BUY만 수량 가중 평균
                        row = conn.execute(
                            """SELECT SUM(price * quantity) * 1.0 / NULLIF(SUM(quantity), 0) as avg_price
                               FROM trade_executions
                               WHERE stock_code = ? AND action = 'BUY' AND status = 'EXECUTED'
                               AND executed_at < ?""",
                            (code, first_sell_at),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            """SELECT SUM(price * quantity) * 1.0 / NULLIF(SUM(quantity), 0) as avg_price
                               FROM trade_executions
                               WHERE stock_code = ? AND action = 'BUY' AND status = 'EXECUTED'""",
                            (code,),
                        ).fetchone()

                    if row and row["avg_price"]:
                        sell_avg_prices[code] = row["avg_price"]

        return {
            "agent_reports": reports,
            "portfolio": self._db.get_portfolio(),
            "daily_summary": self._db.get_daily_summary(date),
            "watchlist": watchlist,
            "trade_executions": executions,
            "trade_reasons": trade_reasons,
            "sell_avg_prices": sell_avg_prices,
        }

    # ================================================================
    # 에이전트 보고서 → 카드 HTML
    # ================================================================

    _AGENT_ICONS = {
        "전략 에이전트": "chess-knight",
        "리스크 에이전트": "shield-halved",
        "테마 포트폴리오 매니저": "briefcase",
        "심리 에이전트": "brain",
        "글로벌 에이전트": "earth-americas",
        "뉴스 에이전트": "newspaper",
        "시장데이터 에이전트": "chart-line",
        "공시 에이전트": "file-lines",
        "정책 에이전트": "landmark",
        "정량 엔진": "calculator",
        "테마 발굴 에이전트": "magnifying-glass-chart",
        "글로벌 뉴스 에이전트": "globe",
        "미국 섹터 에이전트": "industry",
    }

    _AGENT_COLORS = {
        "전략 에이전트": "#3b82f6",
        "리스크 에이전트": "#10b981",
        "테마 포트폴리오 매니저": "#f59e0b",
        "심리 에이전트": "#ec4899",
        "글로벌 에이전트": "#06b6d4",
        "뉴스 에이전트": "#ef4444",
        "시장데이터 에이전트": "#8b5cf6",
        "공시 에이전트": "#14b8a6",
        "정책 에이전트": "#64748b",
        "정량 엔진": "#f97316",
        "테마 발굴 에이전트": "#a78bfa",
        "글로벌 뉴스 에이전트": "#06b6d4",
        "미국 섹터 에이전트": "#f97316",
    }

    # ================================================================
    # 파이프라인 타임라인
    # ================================================================

    _PIPELINE_STAGES = [
        {
            "id": "strategy", "time": "08:10", "title": "전략 수립",
            "icon": "chess-knight", "color": "#3b82f6",
            "agents": {"정량 엔진", "테마 발굴 에이전트", "테마 포트폴리오 매니저", "리스크 에이전트", "전략 에이전트", "피드백 트래커"},
        },
        {
            "id": "premarket", "time": "08:30", "title": "매매 준비",
            "icon": "gavel", "color": "#10b981",
            "agents": set(),
            "report_types": {"WatchlistSaved", "PremarketOrder"},
        },
        {
            "id": "intraday", "time": "09:00~15:30", "title": "장중 매매",
            "icon": "chart-line", "color": "#06b6d4",
            "agents": set(),
            "report_types": {"WatchlistEntry", "AutoSell", "DartCheck", "PremarketFillCheck"},
        },
        {
            "id": "close", "time": "15:30", "title": "장 마감",
            "icon": "flag-checkered", "color": "#64748b",
            "agents": set(),
            "report_types": {"WatchlistExpiry"},
        },
    ]

    def _classify_reports(self, reports: list[dict]) -> dict[str, list[dict]]:
        """보고서를 파이프라인 단계별로 분류"""
        classified = {stage["id"]: [] for stage in self._PIPELINE_STAGES}

        for r in reports:
            name = r.get("agent_name", "")
            rtype = r.get("report_type", "")
            if name == "보고서 에이전트":
                continue

            placed = False
            for stage in self._PIPELINE_STAGES:
                if name in stage.get("agents", set()):
                    classified[stage["id"]].append(r)
                    placed = True
                    break
                if rtype in stage.get("report_types", set()):
                    classified[stage["id"]].append(r)
                    placed = True
                    break

            if not placed and name == "매매 에이전트":
                classified["intraday"].append(r)

        return classified

    def _build_pipeline_timeline(self, reports: list[dict]) -> str:
        """파이프라인 타임라인 HTML 생성"""
        if not reports:
            return '<div class="empty-state">에이전트 보고서가 없습니다.</div>'

        classified = self._classify_reports(reports)
        stages_html = []

        for stage in self._PIPELINE_STAGES:
            sid = stage["id"]
            stage_reports = classified.get(sid, [])
            has_data = len(stage_reports) > 0
            dot_class = "tl-dot-active" if has_data else "tl-dot-empty"

            if sid == "strategy" and has_data:
                content = self._render_decision_flow(stage_reports)
            elif sid in ("premarket", "intraday", "close"):
                content = self._render_trading_stage(stage_reports, sid)
            elif has_data:
                content = self._render_collector_summary(stage_reports)
            else:
                content = '<div class="tl-empty">해당 없음</div>'

            agent_count = len(stage_reports)
            count_badge = f'<span class="badge badge-blue" style="margin-left:auto;font-size:11px;">{agent_count}건</span>' if agent_count else ""

            stages_html.append(f"""
            <div class="tl-stage">
              <div class="tl-marker">
                <div class="{dot_class}" style="{'background:' + stage['color'] if has_data else ''}"></div>
                <div class="tl-line"></div>
              </div>
              <div class="tl-body">
                <div class="tl-header">
                  <span class="tl-time">{stage['time']}</span>
                  <i class="fa-solid fa-{stage['icon']}" style="color:{stage['color']};"></i>
                  <span class="tl-title">{stage['title']}</span>
                  {count_badge}
                </div>
                <div class="tl-content">{content}</div>
              </div>
            </div>""")

        return "\n".join(stages_html)

    def _render_collector_summary(self, reports: list[dict]) -> str:
        """수집 에이전트 핵심 수치 카드 + 접을 수 있는 상세 내용"""
        cards = []
        for r in reports:
            name = r.get("agent_name", "")
            content = r.get("content", "")
            icon = self._AGENT_ICONS.get(name, "robot")
            color = self._AGENT_COLORS.get(name, "#64748b")

            kvs = self._extract_key_values(name, content)

            if kvs:
                kv_html = "".join(
                    f'<div class="kv-item"><span class="kv-label">{k}</span><span class="kv-value" style="color:{color};">{v}</span></div>'
                    for k, v in kvs
                )
                summary_html = f'<div class="kv-grid">{kv_html}</div>'
            else:
                summary_html = ""

            detail_html = f"""
              <details class="tl-details">
                <summary>상세 보기</summary>
                <div class="tl-detail-body md-content">{html.escape(content)}</div>
              </details>"""

            cards.append(f"""
            <div class="tl-card">
              <div class="tl-card-name"><i class="fa-solid fa-{icon}" style="color:{color};"></i> {html.escape(name)}</div>
              {summary_html}
              {detail_html}
            </div>""")

        return "\n".join(cards)

    def _extract_key_values(self, name: str, content: str) -> list[tuple[str, str]]:
        """에이전트 content에서 핵심 수치 추출"""
        kvs = []
        try:
            if name == "심리 에이전트":
                m = re.search(r"VIX[:\s]*(\d+\.?\d*)", content)
                if m:
                    kvs.append(("VIX", m.group(1)))
                m = re.search(r"Fear\s*[&]\s*Greed[:\s]*(\d+)", content)
                if m:
                    kvs.append(("F&G", f"{m.group(1)}/100"))

            elif name == "글로벌 에이전트":
                for idx_name, pattern in [
                    ("S&P500", r"S&P\s*500[^-+\d]*([-+]?\d+\.?\d*%)"),
                    ("나스닥", r"나스닥[^-+\d]*([-+]?\d+\.?\d*%)"),
                    ("다우", r"다우[^-+\d]*([-+]?\d+\.?\d*%)"),
                ]:
                    m = re.search(pattern, content)
                    if m:
                        kvs.append((idx_name, m.group(1)))

            elif name == "정량 엔진":
                parts = content.split("|")
                for p in parts:
                    p = p.strip()
                    if p.startswith("레짐"):
                        kvs.append(("레짐", p.replace("레짐:", "").replace("레짐", "").strip()))
                    elif "현금" in p:
                        m = re.search(r"(\d+%)", p)
                        if m:
                            kvs.append(("권장 현금", m.group(1)))
                    elif "포지션" in p:
                        m = re.search(r"(\d+%)", p)
                        if m:
                            kvs.append(("최대 포지션", m.group(1)))

            elif name in ("뉴스 에이전트", "공시 에이전트", "정책 에이전트", "시장데이터 에이전트"):
                lines = content.strip().split("\n")
                headline = ""
                for line in lines:
                    stripped = line.strip().lstrip("#").strip()
                    if stripped and len(stripped) > 5:
                        headline = stripped
                        break
                if headline:
                    kvs.append(("요약", headline[:80]))

        except Exception:
            pass
        return kvs

    def _render_decision_flow(self, reports: list[dict]) -> str:
        """전략 수립 의사결정 흐름 (화살표 연결)"""
        order = ["테마 발굴 에이전트", "정량 엔진", "테마 포트폴리오 매니저", "리스크 에이전트", "전략 에이전트"]
        by_name = {}
        for r in reports:
            name = r.get("agent_name", "")
            by_name[name] = r

        nodes = []
        for name in order:
            r = by_name.get(name)
            icon = self._AGENT_ICONS.get(name, "robot")
            color = self._AGENT_COLORS.get(name, "#64748b")
            short_name = name.replace(" 에이전트", "").replace("테마 ", "")

            if r:
                label = self._extract_decision_label(name, r.get("content", ""))
                node_class = "df-node-active"
            else:
                label = "-"
                node_class = "df-node-empty"

            nodes.append(f"""
            <div class="{node_class}">
              <div class="df-icon" style="color:{color};"><i class="fa-solid fa-{icon}"></i></div>
              <div class="df-name">{html.escape(short_name)}</div>
              <div class="df-label">{html.escape(label)}</div>
            </div>""")

        flow_html = '<div class="df-arrow"><i class="fa-solid fa-chevron-right"></i></div>'.join(nodes)

        extras = []
        pm = by_name.get("테마 포트폴리오 매니저")
        if pm:
            pm_content = html.escape(pm.get("content", ""))
            extras.append(f"""
            <details class="tl-details" style="margin-top:10px;">
              <summary>포트폴리오 매니저 판단 근거</summary>
              <div class="tl-detail-body md-content">{pm_content}</div>
            </details>""")

        for name in ("피드백 트래커",):
            r = by_name.get(name)
            if r:
                fb_content = r.get("content", "")
                extras.append(f'<div class="tl-extra"><i class="fa-solid fa-comment-dots"></i> {html.escape(fb_content)}</div>')

        return f'<div class="decision-flow">{flow_html}</div>{"".join(extras)}'

    def _extract_decision_label(self, name: str, content: str) -> str:
        """에이전트 content에서 핵심 결론 1줄 추출"""
        try:
            if name == "테마 발굴 에이전트":
                m = re.search(r"테마\s*(\d+)", content)
                return f"테마 {m.group(1)}개" if m else content[:20]

            elif name == "정량 엔진":
                m = re.search(r"레짐[:\s]*(\S+)", content)
                return m.group(1) if m else content[:20]

            elif name == "테마 포트폴리오 매니저":
                m = re.search(r"레짐[:\s]*(\S+)", content)
                regime = m.group(1) if m else ""
                # decisions 수 추출
                m2 = re.search(r"(\d+)건", content)
                count = m2.group(0) if m2 else ""
                if regime and count:
                    return f"{regime} / {count}"
                return regime or count or content[:20]

            elif name == "리스크 에이전트":
                m = re.search(r"승인[:\s]*(\S+).*?리스크 점수[:\s]*(\d+/\d+)", content)
                if m:
                    return f"{'O' if 'O' in m.group(1) else 'X'} ({m.group(2)})"
                return content[:20]

            elif name == "전략 에이전트":
                m = re.search(r"주문\s*(\d+)건", content)
                return f"주문 {m.group(1)}건" if m else content[:20]

        except Exception:
            pass
        return content[:20]

    def _render_trading_stage(self, reports: list[dict], stage_id: str) -> str:
        """매매 단계 요약 뱃지"""
        if not reports:
            return '<div class="tl-empty">해당 없음</div>'

        badges = []
        for r in reports:
            content = r.get("content", "")
            safe = html.escape(content)
            badges.append(f'<div class="tl-trade-badge md-content"><i class="fa-solid fa-circle-check"></i> {safe}</div>')

        return "\n".join(badges)

    def _build_trade_log(
        self, executions: list[dict],
        trade_reasons: dict | None = None,
        sell_avg_prices: dict | None = None,
    ) -> str:
        """장중 매매 상세 로그 테이블 (평단가/수익률/사유 포함)"""
        trade_reasons = trade_reasons or {}
        sell_avg_prices = sell_avg_prices or {}

        if not executions:
            return """
            <div class="empty-state">
              <div class="empty-icon"><i class="fa-solid fa-clock-rotate-left"></i></div>
              <h3>매매 내역 없음</h3>
              <p>오늘 실행된 매매가 없습니다.</p>
            </div>"""

        rows = []
        for ex in executions:
            time_str = (ex.get("executed_at") or "")[-8:]
            action = ex.get("action", "")
            code = ex.get("stock_code", "")
            action_color = "var(--accent-red)" if action == "BUY" else "var(--accent-blue)"
            action_label = "매수" if action == "BUY" else "매도"
            status = ex.get("status", "")
            status_map = {
                "EXECUTED": ("체결", "badge-green"),
                "FAILED": ("실패", "badge-red"),
                "GAP_REJECTED": ("갭초과", "badge-orange"),
                "SUBMITTED": ("제출", "badge-blue"),
                "CANCELLED": ("취소", "badge-gray"),
            }
            label, badge_cls = status_map.get(status, (status, "badge-orange"))
            total = ex.get("total_amount", 0)
            price = ex.get("price", 0)

            # 손익 (SELL 체결만)
            pnl_html = "-"
            if action == "SELL" and status == "EXECUTED" and price > 0:
                avg_buy = sell_avg_prices.get(code, 0)
                if avg_buy > 0:
                    pnl_pct = (price - avg_buy) / avg_buy * 100
                    pnl_color = "var(--accent-green)" if pnl_pct >= 0 else "var(--accent-red)"
                    pnl_html = (
                        f"<span style='color:#888;font-size:12px;'>"
                        f"평단 {avg_buy:,.0f}</span><br>"
                        f"<span style='color:{pnl_color};font-weight:700;'>"
                        f"{pnl_pct:+.1f}%</span>"
                    )

            # 사유
            reason = trade_reasons.get(code, "")
            reason_short = (
                html.escape(reason[:50]) + ("…" if len(reason) > 50 else "")
                if reason else "-"
            )

            rows.append(
                f"<tr>"
                f"<td style='font-family:monospace;font-size:13px;'>{html.escape(time_str)}</td>"
                f"<td class='text-left'>{html.escape(ex.get('stock_name', ''))}</td>"
                f"<td style='color:{action_color};font-weight:700;'>{action_label}</td>"
                f"<td>{price:,.0f}</td>"
                f"<td>{ex.get('quantity', 0):,}</td>"
                f"<td>{total:,.0f}</td>"
                f"<td>{pnl_html}</td>"
                f"<td class='text-left' style='font-size:12px;max-width:200px;'>{reason_short}</td>"
                f"<td><span class='badge {badge_cls}'>{label}</span></td>"
                f"</tr>"
            )

        buy_total = sum(ex.get("total_amount", 0) for ex in executions if ex.get("action") == "BUY" and ex.get("status") == "EXECUTED")
        sell_total = sum(ex.get("total_amount", 0) for ex in executions if ex.get("action") == "SELL" and ex.get("status") == "EXECUTED")
        executed_count = sum(1 for ex in executions if ex.get("status") == "EXECUTED")
        failed_count = sum(1 for ex in executions if ex.get("status") in ("FAILED", "GAP_REJECTED"))

        # 실현 손익 합산
        realized_pnl = 0
        for ex in executions:
            if ex.get("action") == "SELL" and ex.get("status") == "EXECUTED":
                avg_buy = sell_avg_prices.get(ex.get("stock_code", ""), 0)
                if avg_buy > 0:
                    realized_pnl += (ex.get("price", 0) - avg_buy) * ex.get("quantity", 0)
        rpnl_color = "var(--accent-green)" if realized_pnl >= 0 else "var(--accent-red)"

        summary_html = (
            f'<div class="kv-grid" style="margin-bottom:16px;">'
            f'<div class="kv-item"><span class="kv-label">체결</span><span class="kv-value" style="color:var(--accent-green);">{executed_count}건</span></div>'
            f'<div class="kv-item"><span class="kv-label">실패</span><span class="kv-value" style="color:var(--accent-red);">{failed_count}건</span></div>'
            f'<div class="kv-item"><span class="kv-label">매수 금액</span><span class="kv-value" style="color:var(--accent-red);font-size:14px;">{buy_total:,.0f}원</span></div>'
            f'<div class="kv-item"><span class="kv-label">매도 금액</span><span class="kv-value" style="color:var(--accent-blue);font-size:14px;">{sell_total:,.0f}원</span></div>'
            f'<div class="kv-item"><span class="kv-label">실현 손익</span><span class="kv-value" style="color:{rpnl_color};font-size:14px;">{realized_pnl:+,.0f}원</span></div>'
            f'</div>'
        )

        return f"""
        {summary_html}
        <table class="data-table">
          <thead>
            <tr><th>시각</th><th class='text-left'>종목</th><th>방향</th>
            <th>체결가</th><th>수량</th><th>금액</th><th>손익</th>
            <th class='text-left'>사유</th><th>상태</th></tr>
          </thead>
          <tbody>{"".join(rows)}</tbody>
        </table>"""

    # ================================================================
    # 포트폴리오 테이블
    # ================================================================

    def _build_portfolio_table(self, portfolio: list[dict]) -> str:
        if not portfolio:
            return """
            <div class="empty-state">
              <div class="empty-icon"><i class="fa-solid fa-vault"></i></div>
              <h3>보유 종목 없음</h3>
              <p>현금 100% 보유 중</p>
            </div>"""

        rows = []
        for h in portfolio:
            pnl_pct = (h.get("profit_pct") or 0) * 100
            pnl_class = "positive" if pnl_pct >= 0 else "negative"
            rows.append(
                f"<tr>"
                f"<td class='text-left'>{html.escape(h.get('stock_name', ''))}</td>"
                f"<td>{h.get('stock_code', '')}</td>"
                f"<td>{h.get('quantity', 0):,}</td>"
                f"<td>{h.get('avg_price', 0):,.0f}</td>"
                f"<td>{h.get('current_price', 0):,.0f}</td>"
                f"<td class='{pnl_class}'>{pnl_pct:+.1f}%</td>"
                f"</tr>"
            )

        return f"""
        <table class="data-table">
          <thead>
            <tr><th class='text-left'>종목</th><th>코드</th><th>수량</th>
            <th>평균가</th><th>현재가</th><th>수익률</th></tr>
          </thead>
          <tbody>{"".join(rows)}</tbody>
        </table>"""

    # ================================================================
    # HTML 렌더링 (고정 템플릿)
    # ================================================================

    def _build_watchlist_table(self, watchlist: list[dict]) -> str:
        """워치리스트 현황 테이블"""
        if not watchlist:
            return '<div class="empty-state"><h3>워치리스트 없음</h3></div>'

        status_labels = {
            "PENDING": ("대기", "badge-orange"),
            "FILLED": ("체결", "badge-green"),
            "FIRST_FILLED": ("체결", "badge-green"),
            "FULLY_FILLED": ("체결", "badge-green"),
            "EXPIRED": ("만료", "badge-red"),
            "PARTIAL_EXPIRED": ("체결", "badge-green"),
            "CANCELLED": ("취소", "badge-red"),
            "FAILED": ("실패", "badge-red"),
            "GAP_REJECTED": ("갭초과", "badge-orange"),
        }

        rows = []
        for w in watchlist:
            status = w.get("status", "PENDING")
            label, badge_cls = status_labels.get(status, ("?", "badge-orange"))
            pre = "O" if w.get("pre_market") else "-"
            fill_info = ""

            rows.append(
                f"<tr>"
                f"<td class='text-left'>{html.escape(w.get('stock_name', ''))}</td>"
                f"<td>{w.get('action', '')}</td>"
                f"<td>{w.get('entry_price', 0):,.0f}</td>"
                f"<td>{w.get('position_pct', 0):.0%}</td>"
                f"<td>{pre}</td>"
                f"<td><span class='badge {badge_cls}'>{label}</span></td>"
                f"<td class='text-left' style='font-size:12px;'>{fill_info}</td>"
                f"</tr>"
            )

        return f"""
        <table class="data-table">
          <thead>
            <tr><th class='text-left'>종목</th><th>방향</th><th>진입가</th>
            <th>비중</th><th>동시호가</th><th>상태</th><th class='text-left'>체결</th></tr>
          </thead>
          <tbody>{"".join(rows)}</tbody>
        </table>"""

    def _render_template(self, date: str, data: dict) -> str:
        """고정 HTML 템플릿에 데이터를 채워넣어 보고서 생성 (Claude 호출 없음)"""
        summary = data.get("daily_summary") or {}
        portfolio = data.get("portfolio", [])
        reports = data.get("agent_reports", [])

        total_asset = summary.get("total_asset", 30_000_000)
        cash = summary.get("cash", 30_000_000)
        daily_pnl_pct = (summary.get("daily_pnl_pct") or 0) * 100
        total_pnl_pct = (summary.get("total_pnl_pct") or 0) * 100
        trades_count = summary.get("trades_count", 0)
        stock_value = summary.get("stock_value", 0)
        cash_pct = (cash / total_asset * 100) if total_asset > 0 else 100

        pnl_color = "#10b981" if daily_pnl_pct >= 0 else "#ef4444"

        # 매매 상세 로그
        trade_executions = data.get("trade_executions", [])
        trade_log_html = self._build_trade_log(
            trade_executions,
            trade_reasons=data.get("trade_reasons", {}),
            sell_avg_prices=data.get("sell_avg_prices", {}),
        )

        # 파이프라인 타임라인
        pipeline_timeline = self._build_pipeline_timeline(reports)

        # 포트폴리오 테이블
        portfolio_html = self._build_portfolio_table(portfolio)

        # 워치리스트 테이블
        watchlist = data.get("watchlist", [])
        watchlist_html = self._build_watchlist_table(watchlist)
        watchlist_filled = sum(1 for w in watchlist if w.get("status") in ("FILLED", "FIRST_FILLED", "FULLY_FILLED"))
        watchlist_expired = sum(1 for w in watchlist if w.get("status") == "EXPIRED")

        # 날짜 요일
        weekdays = ["월", "화", "수", "목", "금", "토", "일"]
        try:
            dt = datetime.strptime(date, "%Y-%m-%d")
            weekday = weekdays[dt.weekday()]
        except ValueError:
            weekday = ""

        return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>일일 투자 보고서 | {date}</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<style>
  :root {{
    --bg-primary: #f1f5f9;
    --bg-secondary: #ffffff;
    --bg-card: #ffffff;
    --border: #cbd5e1;
    --text-primary: #0f172a;
    --text-secondary: #334155;
    --text-muted: #64748b;
    --accent-blue: #3b82f6;
    --accent-green: #10b981;
    --accent-red: #ef4444;
    --accent-orange: #f59e0b;
    --accent-purple: #8b5cf6;
    --shadow: 0 4px 24px rgba(0,0,0,0.08);
  }}
  * {{ margin:0; padding:0; box-sizing:border-box; }}
  body {{
    background: var(--bg-primary);
    color: var(--text-primary);
    font-family: 'Segoe UI', -apple-system, sans-serif;
    line-height: 1.7;
  }}
  .container {{ max-width:1200px; margin:0 auto; padding:40px 24px; }}

  /* Header */
  .header {{
    text-align:center; padding:40px 0 32px;
    border-bottom:1px solid var(--border); margin-bottom:32px;
  }}
  .header-tag {{
    display:inline-block; background:linear-gradient(135deg,#3b82f6,#06b6d4);
    -webkit-background-clip:text; -webkit-text-fill-color:transparent;
    font-size:13px; font-weight:700; letter-spacing:3px; text-transform:uppercase;
  }}
  .header h1 {{ font-size:32px; font-weight:800; margin:8px 0; }}
  .header-sub {{ color:var(--text-muted); font-size:14px; }}

  /* Summary Cards */
  .summary-grid {{
    display:grid; grid-template-columns:repeat(4,1fr);
    gap:16px; margin-bottom:32px;
  }}
  .summary-card {{
    background:var(--bg-card); border:1px solid var(--border);
    border-radius:16px; padding:24px; text-align:center;
    transition:transform 0.2s;
  }}
  .summary-card:hover {{ transform:translateY(-2px); }}
  .summary-card .icon {{ font-size:24px; margin-bottom:12px; }}
  .summary-card .label {{ color:var(--text-secondary); font-size:13px; margin-bottom:4px; }}
  .summary-card .value {{ font-size:24px; font-weight:800; }}
  .summary-card .sub {{ color:var(--text-muted); font-size:12px; margin-top:4px; }}

  /* Sections */
  .section {{
    background:var(--bg-card); border:1px solid var(--border);
    border-radius:16px; padding:28px; margin-bottom:24px;
  }}
  .section-header {{
    display:flex; align-items:center; gap:10px;
    margin-bottom:20px; padding-bottom:16px;
    border-bottom:1px solid var(--border);
  }}
  .section-header h2 {{ font-size:18px; font-weight:700; }}
  .section-header .badge {{
    margin-left:auto; font-size:12px; padding:4px 12px;
    border-radius:20px; font-weight:600;
  }}
  .badge-green {{ background:rgba(16,185,129,0.15); color:var(--accent-green); }}
  .badge-red {{ background:rgba(239,68,68,0.15); color:var(--accent-red); }}
  .badge-orange {{ background:rgba(245,158,11,0.15); color:var(--accent-orange); }}
  .badge-blue {{ background:rgba(59,130,246,0.15); color:var(--accent-blue); }}

  /* Pipeline Timeline */
  .tl-stage {{
    display:flex; gap:20px; position:relative;
  }}
  .tl-marker {{
    display:flex; flex-direction:column; align-items:center; width:20px; flex-shrink:0;
  }}
  .tl-dot-active {{
    width:14px; height:14px; border-radius:50%; flex-shrink:0;
    box-shadow:0 0 8px rgba(59,130,246,0.4);
  }}
  .tl-dot-empty {{
    width:14px; height:14px; border-radius:50%; flex-shrink:0;
    background:var(--border); opacity:0.5;
  }}
  .tl-line {{
    flex:1; width:2px; background:var(--border); margin:4px 0;
  }}
  .tl-stage:last-child .tl-line {{ display:none; }}
  .tl-body {{ flex:1; padding-bottom:24px; }}
  .tl-header {{
    display:flex; align-items:center; gap:8px; margin-bottom:12px;
  }}
  .tl-time {{
    font-size:12px; font-weight:700; color:var(--text-muted);
    min-width:80px; font-family:monospace;
  }}
  .tl-title {{ font-size:15px; font-weight:700; }}
  .tl-content {{ padding-left:4px; }}
  .tl-card {{
    background:var(--bg-secondary); border:1px solid var(--border);
    border-radius:10px; padding:14px 16px; margin-bottom:8px;
  }}
  .tl-card-name {{
    font-size:13px; font-weight:600; margin-bottom:8px;
    display:flex; align-items:center; gap:6px;
  }}
  .tl-text {{ color:var(--text-secondary); font-size:13px; }}
  .tl-empty {{ color:var(--text-muted); font-size:13px; font-style:italic; }}
  .tl-extra {{
    color:var(--text-muted); font-size:12px; margin-top:8px;
    padding:8px 12px; background:var(--bg-secondary); border-radius:8px;
  }}
  /* Details (collapsible) */
  .tl-details {{
    margin-top:8px;
  }}
  .tl-details summary {{
    cursor:pointer; font-size:12px; color:var(--text-muted);
    font-weight:600; padding:4px 0;
  }}
  .tl-details summary:hover {{ color:var(--accent-blue); }}
  .tl-detail-body {{
    color:var(--text-secondary); font-size:13px; line-height:1.8;
    padding:10px 0;
  }}
  /* Markdown 렌더링 스타일 */
  .md-content h1,.md-content h2,.md-content h3 {{
    color:var(--text-primary); margin:18px 0 10px; font-weight:700;
  }}
  .md-content h1 {{ font-size:18px; border-bottom:1px solid var(--border); padding-bottom:6px; }}
  .md-content h2 {{ font-size:16px; }}
  .md-content h3 {{ font-size:14px; }}
  .md-content h4,.md-content h5 {{ color:var(--text-primary); font-size:13px; margin:12px 0 6px; font-weight:600; }}
  .md-content p {{ margin:6px 0; }}
  .md-content strong {{ color:var(--text-primary); }}
  .md-content table {{
    width:100%; border-collapse:collapse; margin:10px 0; font-size:12px;
  }}
  .md-content th {{
    text-align:left; padding:8px 10px; background:var(--bg-primary);
    border:1px solid var(--border); color:var(--text-muted); font-weight:600;
  }}
  .md-content td {{
    padding:7px 10px; border:1px solid var(--border);
  }}
  .md-content tr:hover {{ background:rgba(59,130,246,0.05); }}
  .md-content blockquote {{
    border-left:3px solid var(--accent-blue); padding:6px 14px; margin:10px 0;
    background:rgba(59,130,246,0.05); border-radius:0 8px 8px 0;
  }}
  .md-content code {{
    background:var(--bg-primary); padding:2px 6px; border-radius:4px;
    font-size:12px; color:var(--accent-orange);
  }}
  .md-content pre {{
    background:var(--bg-primary); padding:14px; border-radius:8px;
    overflow-x:auto; margin:10px 0; border:1px solid var(--border);
  }}
  .md-content pre code {{ background:none; padding:0; color:var(--text-secondary); }}
  .md-content ul,.md-content ol {{ padding-left:20px; margin:6px 0; }}
  .md-content li {{ margin:3px 0; }}
  .md-content hr {{ border:none; border-top:1px solid var(--border); margin:16px 0; }}

  .tl-trade-badge {{
    display:inline-flex; align-items:center; gap:6px;
    background:rgba(16,185,129,0.1); color:var(--accent-green);
    padding:6px 14px; border-radius:8px; font-size:13px; margin:4px 4px 4px 0;
  }}

  /* Key-Value Grid */
  .kv-grid {{
    display:flex; flex-wrap:wrap; gap:12px;
  }}
  .kv-item {{
    display:flex; flex-direction:column; gap:2px;
    background:var(--bg-primary); border-radius:8px; padding:8px 14px;
    min-width:80px;
  }}
  .kv-label {{ font-size:11px; color:var(--text-muted); font-weight:600; }}
  .kv-value {{ font-size:16px; font-weight:800; }}

  /* Decision Flow */
  .decision-flow {{
    display:flex; align-items:center; gap:0; flex-wrap:wrap;
    padding:8px 0;
  }}
  .df-node-active, .df-node-empty {{
    display:flex; flex-direction:column; align-items:center; gap:4px;
    padding:12px 16px; border-radius:12px; min-width:80px; text-align:center;
    background:var(--bg-secondary); border:1px solid var(--border);
  }}
  .df-node-active {{ border-color:var(--border); }}
  .df-node-empty {{ opacity:0.35; }}
  .df-icon {{ font-size:18px; }}
  .df-name {{ font-size:11px; color:var(--text-muted); font-weight:600; }}
  .df-label {{ font-size:13px; font-weight:700; color:var(--text-primary); }}
  .df-arrow {{
    color:var(--text-muted); font-size:12px; padding:0 6px;
  }}

  /* Data Table */
  .data-table {{
    width:100%; border-collapse:collapse;
  }}
  .data-table th {{
    text-align:right; color:var(--text-muted); font-size:12px;
    font-weight:600; padding:10px 12px;
    border-bottom:1px solid var(--border);
  }}
  .data-table td {{
    text-align:right; padding:12px; font-size:14px;
    border-bottom:1px solid rgba(42,58,82,0.5);
  }}
  .text-left {{ text-align:left !important; }}
  .positive {{ color:var(--accent-green); font-weight:700; }}
  .negative {{ color:var(--accent-red); font-weight:700; }}

  /* Empty State */
  .empty-state {{
    text-align:center; padding:40px 20px; color:var(--text-muted);
  }}
  .empty-state .empty-icon {{ font-size:40px; margin-bottom:12px; opacity:0.5; }}
  .empty-state h3 {{ font-size:16px; color:var(--text-secondary); margin-bottom:4px; }}
  .empty-state p {{ font-size:13px; }}

  /* Footer */
  .footer {{
    text-align:center; padding:32px 0 16px;
    color:var(--text-muted); font-size:12px;
    border-top:1px solid var(--border); margin-top:16px;
  }}

  @media (max-width:768px) {{
    .summary-grid {{ grid-template-columns:repeat(2,1fr); }}
    .decision-flow {{ flex-direction:column; align-items:stretch; }}
    .df-arrow {{ transform:rotate(90deg); text-align:center; }}
    .kv-grid {{ flex-direction:column; }}
  }}
</style>
</head>
<body>
<div class="container">

  <!-- Header -->
  <header class="header">
    <div class="header-tag">Daily Investment Report</div>
    <h1><i class="fa-solid fa-chart-line"></i> 일일 투자 보고서</h1>
    <p class="header-sub">{date} ({weekday})</p>
  </header>

  <!-- 1. 일일 요약 -->
  <div class="summary-grid">
    <div class="summary-card">
      <div class="icon"><i class="fa-solid fa-coins" style="color:var(--accent-blue);"></i></div>
      <div class="label">총 자산</div>
      <div class="value">{total_asset:,.0f}<span style="font-size:14px;color:var(--text-muted);">원</span></div>
    </div>
    <div class="summary-card">
      <div class="icon"><i class="fa-solid fa-wallet" style="color:var(--accent-green);"></i></div>
      <div class="label">현금</div>
      <div class="value">{cash:,.0f}<span style="font-size:14px;color:var(--text-muted);">원</span></div>
      <div class="sub">현금 비중 {cash_pct:.0f}%</div>
    </div>
    <div class="summary-card">
      <div class="icon"><i class="fa-solid fa-arrow-trend-{'up' if daily_pnl_pct >= 0 else 'down'}" style="color:{pnl_color};"></i></div>
      <div class="label">일일 수익률</div>
      <div class="value" style="color:{pnl_color};">{daily_pnl_pct:+.2f}%</div>
      <div class="sub">누적 {total_pnl_pct:+.2f}%</div>
    </div>
    <div class="summary-card">
      <div class="icon"><i class="fa-solid fa-repeat" style="color:var(--accent-purple);"></i></div>
      <div class="label">매매 건수</div>
      <div class="value">{trades_count}<span style="font-size:14px;color:var(--text-muted);">건</span></div>
    </div>
  </div>

  <!-- 2. 포트폴리오 -->
  <div class="section">
    <div class="section-header">
      <i class="fa-solid fa-briefcase" style="color:var(--accent-blue);font-size:18px;"></i>
      <h2>현재 포트폴리오</h2>
      <span class="badge {'badge-green' if not portfolio else 'badge-blue'}">{len(portfolio)}종목</span>
    </div>
    {portfolio_html}
  </div>

  <!-- 3. 워치리스트 현황 -->
  <div class="section">
    <div class="section-header">
      <i class="fa-solid fa-binoculars" style="color:var(--accent-orange);font-size:18px;"></i>
      <h2>워치리스트</h2>
      <span class="badge badge-blue">{len(watchlist)}종목</span>
      <span class="badge badge-green">진입 {watchlist_filled}</span>
      <span class="badge badge-red">만료 {watchlist_expired}</span>
    </div>
    {watchlist_html}
  </div>

  <!-- 4. 장중 매매 상세 로그 -->
  <div class="section">
    <div class="section-header">
      <i class="fa-solid fa-clock-rotate-left" style="color:var(--accent-green);font-size:18px;"></i>
      <h2>장중 매매 로그</h2>
      <span class="badge badge-blue">{len(trade_executions)}건</span>
    </div>
    {trade_log_html}
  </div>

  <!-- 5. 파이프라인 실행 타임라인 -->
  <div class="section">
    <div class="section-header">
      <i class="fa-solid fa-timeline" style="color:var(--accent-purple);font-size:18px;"></i>
      <h2>파이프라인 실행 타임라인</h2>
      <span class="badge badge-blue">{len([r for r in reports if r.get('agent_name') != '보고서 에이전트'])}개 보고서</span>
    </div>
    <div class="pipeline-timeline">
      {pipeline_timeline}
    </div>
  </div>

  <!-- Footer -->
  <footer class="footer">
    <p><i class="fa-solid fa-robot"></i> AutoTrading System — AI 멀티에이전트 기반 자동매매 시스템</p>
    <p style="margin-top:4px;">본 보고서는 자동 생성되었으며, 투자 판단의 최종 책임은 투자자 본인에게 있습니다.</p>
    <p style="margin-top:8px;">Generated at {datetime.now().strftime('%Y-%m-%d %H:%M')}</p>
  </footer>

</div>
<script>
document.querySelectorAll('.md-content').forEach(function(el) {{
  try {{
    el.innerHTML = marked.parse(el.textContent);
  }} catch(e) {{
    el.innerHTML = el.textContent.replace(/\\n/g, '<br>');
  }}
}});
</script>
</body>
</html>"""

    def _save_report(self, date: str, report_html: str) -> Path:
        """HTML 파일 저장"""
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        path = REPORTS_DIR / f"report_{date}_night.html"
        path.write_text(report_html, encoding="utf-8")
        logger.info("보고서 저장: %s", path)
        return path

    def collect(self) -> dict:
        return {}

    def analyze(self, data: dict) -> AgentResult:
        return self.generate()
