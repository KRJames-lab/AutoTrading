"""오전 분석 보고서 에이전트 - 장 시작 전 에이전트 분석 결과를 HTML로 생성

DB의 에이전트 보고서를 수집하고, LLM(Sonnet)으로 사실 기반 종합 보고서를 생성하여
마크다운 렌더링이 가능한 프리마켓 분석 보고서를 생성합니다.
"""
import html
import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

from agents.base import AgentResult, BaseAgent
from core.claude_client import ClaudeClient
from core.database import Database
from config.settings import REPORTS_DIR

logger = logging.getLogger(__name__)

# ================================================================
# 파이프라인 단계별 그룹 정의
# ================================================================

_PIPELINE_GROUPS = [
    {
        "id": "evening", "time": "23:00", "title": "저녁 정보 수집",
        "icon": "moon", "color": "#8b5cf6",
        "agents": [
            "뉴스 에이전트", "공시 에이전트", "정책 에이전트",
            "시장데이터 에이전트",
        ],
    },
    {
        "id": "morning", "time": "07:30", "title": "아침 글로벌 수집",
        "icon": "sun", "color": "#f59e0b",
        "agents": [
            "글로벌 에이전트", "심리 에이전트",
            "글로벌 뉴스 에이전트", "미국 섹터 에이전트",
        ],
    },
    {
        "id": "strategy", "time": "08:10", "title": "전략 수립",
        "icon": "chess-knight", "color": "#3b82f6",
        "agents": [
            "테마 발굴 에이전트", "종목조사 에이전트", "정량 엔진",
            "테마 포트폴리오 매니저", "리스크 에이전트", "전략 에이전트",
        ],
    },
]

_AGENT_ICONS = {
    "전략 에이전트": "chess-knight", "리스크 에이전트": "shield-halved",
    "심리 에이전트": "brain",
    "글로벌 에이전트": "earth-americas", "뉴스 에이전트": "newspaper",
    "시장데이터 에이전트": "chart-line", "공시 에이전트": "file-lines",
    "정책 에이전트": "landmark", "정량 엔진": "calculator",
    "테마 발굴 에이전트": "magnifying-glass-chart",
    "종목조사 에이전트": "building-columns",
    "테마 포트폴리오 매니저": "briefcase",
    "글로벌 뉴스 에이전트": "globe", "미국 섹터 에이전트": "industry",
}

_AGENT_COLORS = {
    "전략 에이전트": "#3b82f6", "리스크 에이전트": "#10b981",
    "심리 에이전트": "#ec4899",
    "글로벌 에이전트": "#06b6d4", "뉴스 에이전트": "#ef4444",
    "시장데이터 에이전트": "#8b5cf6", "공시 에이전트": "#14b8a6",
    "정책 에이전트": "#64748b", "정량 엔진": "#f97316",
    "테마 발굴 에이전트": "#a78bfa",
    "종목조사 에이전트": "#d946ef",
    "테마 포트폴리오 매니저": "#0891b2",
    "글로벌 뉴스 에이전트": "#06b6d4", "미국 섹터 에이전트": "#f97316",
}

_EVENING_AGENTS = {
    "뉴스 에이전트", "공시 에이전트", "정책 에이전트",
    "시장데이터 에이전트",
}

_SKIP_AGENTS = {"오전 보고서 에이전트", "보고서 에이전트"}


class MorningReportAgent(BaseAgent):
    """장 시작 전 오전 분석 보고서를 고정 HTML 템플릿으로 생성"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "sonnet"):
        super().__init__(claude, db, model)

    @property
    def name(self) -> str:
        return "오전 보고서 에이전트"

    @property
    def role_prompt(self) -> str:
        return "오전 분석 보고서 생성"

    def collect(self) -> dict:
        return {}

    def analyze(self, data: dict) -> AgentResult:
        return self.generate_morning()

    def generate_morning(self) -> AgentResult:
        """오전 분석 보고서 생성"""
        today = datetime.now().strftime("%Y-%m-%d")
        report_data = self._gather_report_data(today)
        report_html = self._render_html(today, report_data)
        report_path = self._save_report(today, report_html)
        summary = f"오전 보고서 생성 완료: {report_path}"
        self._db.save_agent_report(
            agent_name=self.name, report_type="MorningReport", content=summary, summary=summary,
        )
        return AgentResult(
            agent_name=self.name, success=True,
            data={"report_path": str(report_path), "date": today},
            summary=summary,
        )

    def _gather_report_data(self, date: str) -> dict:
        """오전 보고서에 필요한 데이터 수집 (전날 저녁 수집 포함, 주말 고려)"""
        reports = self._db.get_latest_reports(date)
        try:
            dt = datetime.strptime(date, "%Y-%m-%d")
            for days_back in range(1, 8):
                check_date = (dt - timedelta(days=days_back)).strftime("%Y-%m-%d")
                evening_reports = self._db.get_latest_reports(check_date)
                evening_found = [r for r in evening_reports if r.get("agent_name") in _EVENING_AGENTS]
                if evening_found:
                    reports.extend(evening_found)
                    break
        except Exception as e:
            logger.warning("[오전 보고서] 저녁 수집 보고서 조회 실패: %s", e)

        daily_summary = self._db.get_daily_summary(date)
        market_context = self._db.get_state("market_context") or ""
        events_raw = self._db.get_state("today_events") or "[]"
        try:
            today_events = json.loads(events_raw)
        except (json.JSONDecodeError, TypeError):
            today_events = []

        return {
            "agent_reports": reports,
            "portfolio": self._db.get_portfolio(),
            "watchlist": self._db.get_watchlist_for_report(date),
            "daily_summary": daily_summary,
            "market_context": market_context,
            "today_events": today_events,
        }

    # ================================================================
    # 종합 보고서 (LLM, 사실 기반)
    # ================================================================

    def _build_executive_briefing(self, data: dict) -> str:
        """LLM으로 에이전트 분석 결과를 종합한 사실 기반 보고서 생성"""
        reports = data.get("agent_reports", [])
        portfolio = data.get("portfolio", [])
        watchlist = data.get("watchlist", [])
        daily_summary = data.get("daily_summary") or {}
        market_context = data.get("market_context", "")
        today_events = data.get("today_events", [])

        # 에이전트 요약 수집 (content 대신 summary로 토큰 절약)
        # summary 가 NULL 인 보고서는 content[:500] 으로 fallback — 멀티라인 풍부 본문일 때
        # save_agent_report 호출부에서 의도적으로 summary 를 비워둘 수 있다 (database.py 가이드 참고).
        agent_lines = []
        for r in reports:
            name = r.get("agent_name", "")
            if name in _SKIP_AGENTS:
                continue
            summary = r.get("summary") or r.get("content", "")[:500]
            if summary:
                agent_lines.append(f"[{name}] {summary}")
        agent_text = "\n".join(agent_lines) if agent_lines else "에이전트 보고서 없음"

        # 포트폴리오 요약
        pf_lines = []
        for p in portfolio:
            pf_lines.append(
                f"  {p.get('stock_name','?')}({p.get('stock_code','')}): "
                f"{p.get('quantity',0)}주, 평균 {p.get('avg_price',0):,.0f}원, "
                f"현재 {p.get('current_price',0):,.0f}원, "
                f"손익 {p.get('profit_pct',0)*100:+.1f}%"
            )
        pf_text = "\n".join(pf_lines) if pf_lines else "보유 종목 없음"

        total_asset = daily_summary.get("total_asset", 0)
        cash = daily_summary.get("cash", 0)
        daily_pnl_pct = daily_summary.get("daily_pnl_pct", 0)

        # 워치리스트 요약
        wl_lines = []
        for w in watchlist:
            wl_lines.append(
                f"  {w.get('stock_name','?')} {w.get('action','')} "
                f"@ {w.get('entry_price',0):,.0f}원 "
                f"(비중 {w.get('position_pct',0):.0%}, "
                f"상태: {w.get('status','?')})"
            )
        wl_text = "\n".join(wl_lines) if wl_lines else "오늘 매매 없음"

        # 장중 이벤트 요약
        event_lines = []
        for ev in today_events[:8]:
            event_lines.append(
                f"  {ev.get('time', '??:??')} "
                f"{ev.get('title', '?')} "
                f"[{ev.get('predicted_impact', '?')}]"
            )
        event_text = "\n".join(event_lines) if event_lines else "예정 이벤트 없음"

        prompt = (
            f"아래는 오늘 오전 자동매매 시스템의 각 에이전트 분석 결과이다.\n"
            f"이를 사실만 정리한 프리마켓 종합 보고서로 작성해.\n"
            f"너는 '기록자'다. 주어진 데이터만 서술하고, 없는 정보는 만들지 마라.\n\n"
            f"=== 시장 현황 ===\n{market_context}\n\n"
            f"=== 에이전트 분석 요약 ===\n{agent_text}\n\n"
            f"=== 포트폴리오 현황 ===\n"
            f"총자산: {total_asset:,.0f}원 | 현금: {cash:,.0f}원 | "
            f"일손익: {daily_pnl_pct*100:+.2f}%\n{pf_text}\n\n"
            f"=== 오늘 매매 계획 ===\n{wl_text}\n\n"
            f"=== 장중 예정 이벤트 ===\n{event_text}\n\n"
            "다음 4개 섹션을 마크다운으로 작성해:\n\n"
            "## 1. 매매 판단 흐름\n"
            "테마 발굴 → 정량 검증 → 포트폴리오 매니저 → 리스크 → 전략의 "
            "의사결정 흐름을 단계별로 정리. 각 단계에서 어떤 판단이 내려졌고 "
            "무엇이 필터링/통과되었는지 에이전트 보고서에 기록된 내용만 서술.\n\n"
            "## 2. 오늘의 핵심 리스크 & 기회\n"
            "여러 에이전트가 공통으로 지목한 핵심 이슈를 종합. "
            "리스크와 기회를 분리하여 각각 2~3개씩. "
            "에이전트가 명시하지 않은 리스크·기회를 지어내지 말 것.\n\n"
            "## 3. 포트폴리오 현황\n"
            "보유 종목별 상태, 오늘 매매 예정 사항, 현금 비율을 "
            "간결한 표 형태로 정리.\n\n"
            "## 4. 장중 주의사항\n"
            "장중 이벤트 스케줄, 변동성 예상 구간, 모니터링 포인트 정리.\n\n"
            "작성 규칙 (엄격):\n"
            "- 마크다운 형식 (##, -, **, 표 등 자유롭게 사용)\n"
            "- 전체 분량 800자 내외 (핵심만 간결하게)\n"
            "- 한국어로 작성\n"
            "- **사실 기반 원칙**: 위 데이터 섹션에 있는 수치·판단·사유만 사용. "
            "에이전트 보고서에 없는 수치·근거·조건·이유를 추측·보완·각색하지 말 것.\n"
            "- **매매 실행 조건 임의 생성 금지**: 시스템은 'pre_market=true' 종목에 대해 "
            "08:30 동시호가에서 지정가 주문을 무조건 접수한다. 장중 진입도 가격 밴드만 "
            "체크하며, 모멘텀·섹터 추세·거래량 재확인 로직은 존재하지 않는다. "
            "따라서 '모멘텀 유지 시 진입', '확인 후 진입', '추세 전환 시 재검토', "
            "'신중히 접근' 같은 **조건부·유보·추측성 서술을 절대 쓰지 말 것**.\n"
            "- **수사적 장식 금지**: '한도 준수', '리스크 관리 차원', '안정적 수익 추구' 같이 "
            "에이전트가 말하지 않은 평가·의도·서사를 덧붙이지 말 것.\n"
            "- 매매 계획은 watchlist의 action·entry_price·position_pct·status를 **그대로** 서술."
        )

        try:
            self._claude.set_caller("오전보고서")
            resp = self._claude.ask(
                prompt=prompt,
                model="sonnet",
                system_prompt=(
                    "너는 자동매매 시스템의 프리마켓 종합 보고서 작성자다. "
                    "역할은 '기록자': 여러 AI 에이전트가 산출한 사실과 판단을 "
                    "**있는 그대로** 정리한다. "
                    "에이전트 보고서에 없는 수치·조건·이유·맥락을 추측하거나 "
                    "지어내지 마라. "
                    "'모멘텀 확인 후 진입', '신중히 접근', '한도 준수 차원' 같은 "
                    "**조건부·수사적·평가적 장식은 금지**하고, "
                    "에이전트의 실제 판단과 수치만 명료하게 기록한다. "
                    "시스템 실행 로직(동시호가 일괄 주문, 가격 밴드 체크 등)에 "
                    "없는 조건을 임의로 서술하지 마라."
                ),
            )
            if resp.success and resp.content:
                logger.info(
                    "[오전 보고서] 종합 보고서 생성 완료 (%d자, %dms)",
                    len(resp.content), resp.duration_ms,
                )
                return resp.content
            logger.warning("[오전 보고서] 종합 보고서 생성 실패: %s", resp.error)
        except Exception as e:
            logger.warning("[오전 보고서] 종합 보고서 LLM 호출 실패: %s", e)

        return ""

    # ================================================================
    # HTML 렌더링
    # ================================================================

    def _build_agent_card(self, name: str, report: dict) -> str:
        """개별 에이전트 카드 HTML"""
        icon = _AGENT_ICONS.get(name, "robot")
        color = _AGENT_COLORS.get(name, "#64748b")
        summary_text = report.get("summary") or ""
        content = report.get("content", "")

        summary_html = ""
        if summary_text:
            summary_html = (
                f'<div class="agent-summary" style="border-left-color:{color};">'
                f'{html.escape(summary_text)}</div>'
            )

        return (
            f'<div class="agent-card">'
            f'<div class="agent-header">'
            f'<i class="fa-solid fa-{icon}" style="color:{color};"></i>'
            f'<span class="agent-name">{html.escape(name)}</span></div>'
            f'{summary_html}'
            f'<details class="agent-details"><summary>전체 분석 보기</summary>'
            f'<div class="md-content">{html.escape(content)}</div></details>'
            f'</div>'
        )

    def _build_pipeline_sections(self, reports: list[dict]) -> str:
        """파이프라인 단계별 섹션 HTML 생성"""
        by_name: dict[str, dict] = {}
        for r in reports:
            name = r.get("agent_name", "")
            if name not in _SKIP_AGENTS and name not in by_name:
                by_name[name] = r

        sections = []
        for group in _PIPELINE_GROUPS:
            group_agents = [a for a in group["agents"] if a in by_name]
            if not group_agents:
                continue

            cards = "\n".join(self._build_agent_card(a, by_name[a]) for a in group_agents)
            count = len(group_agents)

            sections.append(f"""
    <div class="section">
      <div class="section-header">
        <div class="stage-dot" style="background:{group['color']};"></div>
        <i class="fa-solid fa-{group['icon']}" style="color:{group['color']};font-size:18px;"></i>
        <h2>{group['title']}</h2>
        <span class="stage-time">{group['time']}</span>
        <span class="badge badge-blue" style="margin-left:auto;">{count}개</span>
      </div>
      {cards}
    </div>""")

        if not sections:
            return '<div class="empty-state"><h3>에이전트 보고서 없음</h3></div>'

        return "\n".join(sections)

    def _build_strategy_summary(self, reports: list[dict]) -> str:
        """전략 에이전트 보고서에서 시장 전망/확신도/테마 추출"""
        strategy = next(
            (r for r in reports if r.get("agent_name") == "전략 에이전트"), None,
        )
        if not strategy:
            return '<div class="empty-state"><h3>전략 분석 미완료</h3></div>'

        content = strategy.get("content", "")
        outlook_m = re.search(r"시장\s*전망[:\s]*(\S+)", content)
        conf_m = re.search(r"확신도[:\s]*(\d+)", content)
        theme_m = re.findall(r"테마[:\s]*([^\n]+)", content)
        outlook = outlook_m.group(1) if outlook_m else "-"
        confidence = conf_m.group(1) if conf_m else "-"
        themes = ", ".join(t.strip() for t in theme_m[:4]) if theme_m else "-"

        return (
            f'<div class="strategy-grid">'
            f'<div class="strategy-item"><span class="strategy-label">시장 전망</span>'
            f'<span class="strategy-value">{html.escape(outlook)}</span></div>'
            f'<div class="strategy-item"><span class="strategy-label">확신도</span>'
            f'<span class="strategy-value">{html.escape(confidence)}%</span></div>'
            f'<div class="strategy-item"><span class="strategy-label">주요 테마</span>'
            f'<span class="strategy-value" style="font-size:14px;">'
            f'{html.escape(themes)}</span></div>'
            f'</div>'
        )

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
            label, badge_cls = status_labels.get(w.get("status", "PENDING"), ("?", "badge-orange"))
            pre = "O" if w.get("pre_market") else "-"
            fill = ""
            rows.append(
                f"<tr><td class='text-left'>{html.escape(w.get('stock_name', ''))}</td>"
                f"<td>{w.get('action', '')}</td><td>{w.get('entry_price', 0):,.0f}</td>"
                f"<td>{w.get('position_pct', 0):.0%}</td><td>{pre}</td>"
                f"<td><span class='badge {badge_cls}'>{label}</span></td>"
                f"<td class='text-left' style='font-size:12px;'>{fill}</td></tr>"
            )
        return (
            f'<table class="data-table"><thead>'
            f"<tr><th class='text-left'>종목</th><th>방향</th><th>진입가</th>"
            f"<th>비중</th><th>동시호가</th><th>상태</th><th class='text-left'>체결</th></tr>"
            f'</thead><tbody>{"".join(rows)}</tbody></table>'
        )

    def _render_html(self, date: str, data: dict) -> str:
        """고정 HTML 템플릿에 데이터를 채워 오전 보고서 생성"""
        reports = data.get("agent_reports", [])
        watchlist = data.get("watchlist", [])
        weekdays = ["월", "화", "수", "목", "금", "토", "일"]
        try:
            weekday = weekdays[datetime.strptime(date, "%Y-%m-%d").weekday()]
        except ValueError:
            weekday = ""

        # LLM 종합 보고서 생성 (사실 기반)
        briefing_md = self._build_executive_briefing(data)
        briefing_section = ""
        if briefing_md:
            briefing_section = (
                '\n  <div class="section briefing-section">\n'
                '    <div class="section-header">\n'
                '      <i class="fa-solid fa-clipboard-list" '
                'style="color:var(--accent-purple);font-size:18px;"></i>\n'
                '      <h2>종합 보고서</h2>\n'
                '      <span class="badge badge-purple" '
                'style="margin-left:auto;">AI 종합</span>\n'
                '    </div>\n'
                f'    <div class="md-content briefing-content">'
                f'{html.escape(briefing_md)}</div>\n'
                '  </div>\n'
            )

        pipeline_sections = self._build_pipeline_sections(reports)
        strategy_summary = self._build_strategy_summary(reports)
        watchlist_html = self._build_watchlist_table(watchlist)

        return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>오전 분석 보고서 | {date}</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<style>
:root {{
  --bg-primary:#f1f5f9;--bg-secondary:#ffffff;--bg-card:#ffffff;--border:#cbd5e1;
  --text-primary:#0f172a;--text-secondary:#334155;--text-muted:#64748b;
  --accent-blue:#3b82f6;--accent-green:#10b981;--accent-red:#ef4444;
  --accent-orange:#f59e0b;--accent-purple:#8b5cf6;--shadow:0 4px 24px rgba(0,0,0,0.08);
}}
*{{margin:0;padding:0;box-sizing:border-box;}}
body{{background:var(--bg-primary);color:var(--text-primary);font-family:'Segoe UI',-apple-system,sans-serif;line-height:1.7;}}
.container{{max-width:1200px;margin:0 auto;padding:40px 24px;}}

/* Header */
.header{{text-align:center;padding:40px 0 32px;border-bottom:1px solid var(--border);margin-bottom:32px;}}
.header-tag{{display:inline-block;background:linear-gradient(135deg,#f59e0b,#ef4444);-webkit-background-clip:text;-webkit-text-fill-color:transparent;font-size:13px;font-weight:700;letter-spacing:3px;text-transform:uppercase;}}
.header h1{{font-size:32px;font-weight:800;margin:8px 0;}}
.header-sub{{color:var(--text-muted);font-size:14px;}}

/* Sections */
.section{{background:var(--bg-card);border:1px solid var(--border);border-radius:16px;padding:28px;margin-bottom:24px;box-shadow:var(--shadow);}}
.section-header{{display:flex;align-items:center;gap:10px;margin-bottom:20px;padding-bottom:16px;border-bottom:1px solid var(--border);}}
.section-header h2{{font-size:18px;font-weight:700;}}
.stage-dot{{width:10px;height:10px;border-radius:50%;flex-shrink:0;box-shadow:0 0 8px rgba(255,255,255,0.2);}}
.stage-time{{font-size:12px;font-weight:700;color:var(--text-muted);font-family:monospace;padding:2px 8px;background:var(--bg-primary);border-radius:6px;}}
.badge{{font-size:12px;padding:4px 12px;border-radius:20px;font-weight:600;}}
.badge-green{{background:rgba(16,185,129,0.15);color:var(--accent-green);}}
.badge-red{{background:rgba(239,68,68,0.15);color:var(--accent-red);}}
.badge-orange{{background:rgba(245,158,11,0.15);color:var(--accent-orange);}}
.badge-blue{{background:rgba(59,130,246,0.15);color:var(--accent-blue);}}

/* Agent Cards */
.agent-card{{background:var(--bg-secondary);border:1px solid var(--border);border-radius:12px;padding:18px 20px;margin-bottom:12px;}}
.agent-header{{display:flex;align-items:center;gap:8px;margin-bottom:10px;font-size:15px;font-weight:700;}}
.agent-name{{color:var(--text-primary);}}
.agent-summary{{background:rgba(0,0,0,0.02);border-left:3px solid var(--accent-blue);border-radius:0 10px 10px 0;padding:12px 16px;margin-bottom:10px;color:var(--text-secondary);font-size:13px;line-height:1.8;white-space:pre-line;}}
.agent-details{{margin-top:4px;}}
.agent-details summary{{cursor:pointer;font-size:12px;color:var(--text-muted);font-weight:600;padding:4px 0;}}
.agent-details summary:hover{{color:var(--accent-blue);}}

/* Briefing */
.briefing-section{{border-left:4px solid var(--accent-purple);}}
.briefing-content{{font-size:14px;line-height:1.9;}}
.briefing-content h2{{font-size:15px;margin-top:20px;padding-bottom:6px;border-bottom:1px dashed var(--border);color:var(--accent-purple);}}
.briefing-content h2:first-child{{margin-top:0;}}
.badge-purple{{background:rgba(139,92,246,0.15);color:var(--accent-purple);}}

/* Strategy Grid */
.strategy-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-bottom:16px;}}
.strategy-item{{background:var(--bg-secondary);border:1px solid var(--border);border-radius:12px;padding:18px;text-align:center;}}
.strategy-label{{display:block;font-size:12px;color:var(--text-muted);font-weight:600;margin-bottom:6px;}}
.strategy-value{{display:block;font-size:22px;font-weight:800;color:var(--text-primary);}}

/* Data Table */
.data-table{{width:100%;border-collapse:collapse;}}
.data-table th{{text-align:right;color:var(--text-muted);font-size:12px;font-weight:600;padding:10px 12px;border-bottom:1px solid var(--border);}}
.data-table td{{text-align:right;padding:12px;font-size:14px;border-bottom:1px solid rgba(42,58,82,0.5);}}
.text-left{{text-align:left!important;}}

/* Markdown */
.md-content h1,.md-content h2,.md-content h3{{color:var(--text-primary);margin:18px 0 10px;font-weight:700;}}
.md-content h1{{font-size:18px;border-bottom:1px solid var(--border);padding-bottom:6px;}}
.md-content h2{{font-size:16px;}}.md-content h3{{font-size:14px;}}
.md-content h4,.md-content h5{{color:var(--text-primary);font-size:13px;margin:12px 0 6px;font-weight:600;}}
.md-content p{{margin:6px 0;}}.md-content strong{{color:var(--text-primary);}}
.md-content table{{width:100%;border-collapse:collapse;margin:10px 0;font-size:12px;}}
.md-content th{{text-align:left;padding:8px 10px;background:var(--bg-primary);border:1px solid var(--border);color:var(--text-muted);font-weight:600;}}
.md-content td{{padding:7px 10px;border:1px solid var(--border);}}
.md-content tr:hover{{background:rgba(59,130,246,0.05);}}
.md-content blockquote{{border-left:3px solid var(--accent-blue);padding:6px 14px;margin:10px 0;background:rgba(59,130,246,0.05);border-radius:0 8px 8px 0;}}
.md-content code{{background:var(--bg-primary);padding:2px 6px;border-radius:4px;font-size:12px;color:var(--accent-orange);}}
.md-content pre{{background:var(--bg-primary);padding:14px;border-radius:8px;overflow-x:auto;margin:10px 0;border:1px solid var(--border);}}
.md-content pre code{{background:none;padding:0;color:var(--text-secondary);}}
.md-content ul,.md-content ol{{padding-left:20px;margin:6px 0;}}.md-content li{{margin:3px 0;}}
.md-content hr{{border:none;border-top:1px solid var(--border);margin:16px 0;}}

.empty-state{{text-align:center;padding:40px 20px;color:var(--text-muted);}}
.empty-state h3{{font-size:16px;color:var(--text-secondary);margin-bottom:4px;}}
.footer{{text-align:center;padding:32px 0 16px;color:var(--text-muted);font-size:12px;border-top:1px solid var(--border);margin-top:16px;}}
@media(max-width:768px){{.strategy-grid{{grid-template-columns:1fr;}}}}
</style>
</head>
<body>
<div class="container">

  <header class="header">
    <div class="header-tag">Pre-Market Analysis Report</div>
    <h1><i class="fa-solid fa-sun"></i> 오전 분석 보고서</h1>
    <p class="header-sub">{date} ({weekday})</p>
  </header>

  <!-- 종합 보고서 -->
  {briefing_section}

  <!-- 전략 요약 -->
  <div class="section">
    <div class="section-header">
      <i class="fa-solid fa-bullseye" style="color:var(--accent-orange);font-size:18px;"></i>
      <h2>전략 요약</h2>
    </div>
    {strategy_summary}
  </div>

  <!-- 워치리스트 -->
  <div class="section">
    <div class="section-header">
      <i class="fa-solid fa-binoculars" style="color:var(--accent-green);font-size:18px;"></i>
      <h2>워치리스트</h2>
      <span class="badge badge-blue" style="margin-left:auto;">{len(watchlist)}종목</span>
    </div>
    {watchlist_html}
  </div>

  <!-- 파이프라인 단계별 에이전트 분석 -->
  {pipeline_sections}

  <footer class="footer">
    <p><i class="fa-solid fa-robot"></i> AutoTrading System</p>
    <p style="margin-top:4px;">Generated at {datetime.now().strftime('%Y-%m-%d %H:%M')}</p>
  </footer>

</div>
<script>
document.querySelectorAll('.md-content').forEach(function(el) {{
  try {{ el.innerHTML = marked.parse(el.textContent); }}
  catch(e) {{ el.innerHTML = el.textContent.replace(/\\n/g, '<br>'); }}
}});
</script>
</body>
</html>"""

    def _save_report(self, date: str, report_html: str) -> Path:
        """HTML 파일 저장"""
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        path = REPORTS_DIR / f"report_{date}_morning.html"
        path.write_text(report_html, encoding="utf-8")
        logger.info("오전 보고서 저장: %s", path)
        return path
