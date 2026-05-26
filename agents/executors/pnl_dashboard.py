"""PnL 대시보드 에이전트 — 실시간 투자수익률 추적 보고서

기존 ReportAgent 와 동일 패턴: Claude 호출 없이 Python 으로 정적 HTML 직접 렌더링.
monitor 사이클(1분) 끝에 호출되어 reports/pnl_dashboard.html 을 덮어쓰기.

데이터 소스:
- daily_summary: 일/월/년 차트 + KPI
- portfolio: 보유 종목 기여도 (미실현)
- trade_executions: (현재 미사용, 옥션 1로 단순화)

갱신 모델: 내장 HTTP 서버(scripts/pnl_dashboard_server.py) 가 브라우저 새로고침
시점에 render_html() 호출 → 시점 HTML 응답. monitor 사이클은 PnL 책임 없음.
"""
import json
import logging
from datetime import datetime
from pathlib import Path

from agents.base import AgentResult, BaseAgent
from config.settings import REPORTS_DIR
from core.claude_client import ClaudeClient
from core.database import Database

logger = logging.getLogger(__name__)

DASHBOARD_FILENAME = "pnl_dashboard.html"


class PnlDashboardAgent(BaseAgent):
    """실시간 PnL 대시보드 보고서 생성기 (LLM 미사용 정적 HTML 템플릿)"""

    def __init__(
        self,
        claude: ClaudeClient,
        db: Database,
        model: str = "sonnet",
        initial_capital: float | None = None,
    ):
        super().__init__(claude, db, model)
        # initial_capital 은 월/연 수익률의 기준선 fallback (첫 가동 기간) 으로 사용.
        # 미지정 시 AppConfig 에서 자동 로드. 테스트는 명시 주입으로 통제.
        if initial_capital is None:
            from config.settings import AppConfig
            initial_capital = AppConfig().risk.initial_capital
        self._initial_capital = initial_capital

    @property
    def name(self) -> str:
        return "PnL 대시보드"

    @property
    def role_prompt(self) -> str:
        return "PnL 대시보드 생성 에이전트 (LLM 미사용)"

    def collect(self) -> dict:
        return {}

    def analyze(self, data: dict) -> AgentResult:
        return AgentResult(
            agent_name=self.name,
            success=True,
            data={},
            summary="PnL 대시보드는 generate() 를 통해 호출",
        )

    # ================================================================
    # 데이터 집계 (Phase 2)
    # ================================================================

    def _gather_dashboard_data(self, today: str) -> dict:
        """대시보드 렌더링에 필요한 모든 데이터를 한 번에 집계."""
        year = today.split("-")[0]
        kpi = self._build_kpi_card(today)
        return {
            "today": today,
            "kpi": kpi,
            "daily": self._build_daily_series(days=30),
            "daily_all": self._build_daily_all_series(),
            "monthly": self._build_monthly_series(),
            "ytd": self._build_ytd_series(year),
            "position_contribution": self._build_position_contribution(),
            "kpi_lookup": self._build_kpi_lookup(),
            "has_enough_data": kpi["has_enough_data"],
        }

    def _build_kpi_card(self, today: str) -> dict:
        """KPI 카드 5칸 — 총자산 / 일 / 월 / 연 / 누적 수익률.

        - 총자산: 최신 daily_summary.total_asset
        - 일 수익률: 최신 daily_summary.daily_pnl_pct (어제 자산 대비)
        - 월 수익률: (최신 자산 - 이달 첫 영업일 자산) / 이달 첫 영업일 자산
        - 연 수익률: (최신 자산 - 올해 첫 영업일 자산) / 올해 첫 영업일 자산
        - 누적 수익률: 최신 daily_summary.total_pnl_pct (initial_capital 대비)

        Why 자산 변화율: daily_pnl_pct 의 prev_asset 로직이 메모리 #5 패턴
        (월요일/연휴 직후 fallback to initial) 으로 일부 날 부풀려진 경우가 있어,
        TWR 복합 누적이 실제 자산 변화와 어긋나는 사례가 발견됨 (2026-05-22 확인).
        기간 자산 비율은 그 영향에서 독립적이고 누적 수익률과 정합.
        """
        # DB 한 번만 조회 — 2건 가져와 has_enough_data 판정과 latest 추출 동시 처리
        recent = self._db.get_recent_daily_summaries(limit=2)

        if not recent:
            return {
                "has_enough_data": False,
                "total_asset": 0,
                "daily_pnl_pct": 0,
                "monthly_pnl_pct": 0,
                "yearly_pnl_pct": 0,
                "total_pnl_pct": 0,
                "month_label": "",
                "year_label": "",
            }

        latest = recent[0]
        all_count = len(recent)
        latest_date = latest["date"]
        year = latest_date.split("-")[0]
        month_prefix = latest_date[:7]  # "YYYY-MM"
        month_num = int(latest_date[5:7])
        month_label = f"{month_num}월"
        year_label = f"{year}년"

        # 기준선: 직전 기간 마지막 종가 (없으면 initial_capital) → 첫 가동 기간엔
        # 연 == 누적 (같은 30M 기준), 이후 해/달부턴 자연 분리. 사용자 직관 정합.
        ytd_rows = self._db.get_ytd_daily_summaries(year)
        month_rows = [r for r in ytd_rows if r["date"].startswith(month_prefix)]

        # 연 수익률: 그 해 시작 시점 자산 기준
        # 메모리 #16 (dict.get 함정) — total_asset 키가 있어도 None/0 일 수 있음 (KIS 장애일
        # `_snapshot_today_balance` 가 total_asset=0 저장 케이스). 명시적 검사 필요.
        if ytd_rows:
            year_first_date = ytd_rows[0]["date"]
            prev_year = self._db.get_last_daily_summary_before(year_first_date)
            prev_year_asset = prev_year.get("total_asset") if prev_year else None
            if prev_year_asset is not None and prev_year_asset > 0:
                year_base_asset = prev_year_asset
            else:
                year_base_asset = self._initial_capital
        else:
            year_base_asset = self._initial_capital
        yearly_pnl_pct = (
            (latest["total_asset"] - year_base_asset) / year_base_asset
            if year_base_asset > 0 else 0
        )

        # 월 수익률: 그 달 시작 시점 자산 기준 (메모리 #16 동형)
        if month_rows:
            month_first_date = month_rows[0]["date"]
            prev_month = self._db.get_last_daily_summary_before(month_first_date)
            prev_month_asset = prev_month.get("total_asset") if prev_month else None
            if prev_month_asset is not None and prev_month_asset > 0:
                month_base_asset = prev_month_asset
            else:
                month_base_asset = self._initial_capital
        else:
            month_base_asset = self._initial_capital
        monthly_pnl_pct = (
            (latest["total_asset"] - month_base_asset) / month_base_asset
            if month_base_asset > 0 else 0
        )

        return {
            "has_enough_data": all_count >= 2,
            "total_asset": latest["total_asset"],
            "daily_pnl_pct": latest["daily_pnl_pct"] or 0,
            "monthly_pnl_pct": monthly_pnl_pct,
            "yearly_pnl_pct": yearly_pnl_pct,
            "total_pnl_pct": latest["total_pnl_pct"] or 0,
            "month_label": month_label,
            "year_label": year_label,
        }

    def _build_daily_series(self, days: int = 30) -> dict:
        """최근 N 거래일 일별 차트 — daily_pnl_pct 막대 + total_asset 라인.

        DB 는 최신순 반환 → 차트 X축은 오름차순이 자연스러우므로 reverse.
        """
        rows = self._db.get_recent_daily_summaries(limit=days)
        rows_oldest_first = list(reversed(rows))
        return {
            "labels": [r["date"] for r in rows_oldest_first],
            "total_asset": [r["total_asset"] for r in rows_oldest_first],
            "daily_pnl_pct": [r["daily_pnl_pct"] or 0 for r in rows_oldest_first],
        }

    def _build_daily_all_series(self, max_days: int = 365) -> dict:
        """전체 daily_summary 반환 (클라이언트 드롭다운 필터링용, 시간 오름차순)."""
        rows = self._db.get_recent_daily_summaries(limit=max_days)
        rows_oldest_first = list(reversed(rows))
        return {
            "labels": [r["date"] for r in rows_oldest_first],
            "total_asset": [r["total_asset"] for r in rows_oldest_first],
            "daily_pnl_pct": [r["daily_pnl_pct"] or 0 for r in rows_oldest_first],
        }

    def _build_kpi_lookup(self) -> dict:
        """모든 연/월의 KPI 미리 계산 (드롭다운 선택 시 클라이언트 룩업).

        반환:
        - years: 데이터가 있는 연도 목록 (내림차순)
        - yearly[year]: {label, pct, base_asset, end_asset}
        - monthly[YYYY-MM]: {label, pct, base_asset, end_asset}

        기준선은 _build_kpi_card 와 동일 — 직전 기간 마지막 종가 (없으면 initial).
        """
        all_rows = self._db.get_recent_daily_summaries(limit=10_000)
        if not all_rows:
            return {"years": [], "yearly": {}, "monthly": {}}

        years = sorted({r["date"][:4] for r in all_rows}, reverse=True)
        yearly: dict[str, dict] = {}
        monthly: dict[str, dict] = {}

        for year in years:
            ytd_rows = self._db.get_ytd_daily_summaries(year)
            if not ytd_rows:
                continue

            # 연 — 시작 시점 자산 (메모리 #16 dict.get 함정)
            year_first_date = ytd_rows[0]["date"]
            prev_year = self._db.get_last_daily_summary_before(year_first_date)
            prev_year_asset = prev_year.get("total_asset") if prev_year else None
            if prev_year_asset is not None and prev_year_asset > 0:
                year_base = prev_year_asset
            else:
                year_base = self._initial_capital
            year_end_asset = ytd_rows[-1]["total_asset"]
            yearly[year] = {
                "label": f"{year}년",
                "pct": (year_end_asset - year_base) / year_base if year_base > 0 else 0,
                "base_asset": year_base,
                "end_asset": year_end_asset,
            }

            # 월 — 그 연도 안의 모든 월
            months_in_year = sorted({r["date"][:7] for r in ytd_rows})
            for month_prefix in months_in_year:
                month_rows = [r for r in ytd_rows if r["date"].startswith(month_prefix)]
                if not month_rows:
                    continue
                month_first_date = month_rows[0]["date"]
                prev_month = self._db.get_last_daily_summary_before(month_first_date)
                prev_month_asset = prev_month.get("total_asset") if prev_month else None
                if prev_month_asset is not None and prev_month_asset > 0:
                    month_base = prev_month_asset
                else:
                    month_base = self._initial_capital
                month_end_asset = month_rows[-1]["total_asset"]
                month_num = int(month_prefix[5:7])
                monthly[month_prefix] = {
                    "label": f"{month_num}월",
                    "pct": (month_end_asset - month_base) / month_base if month_base > 0 else 0,
                    "base_asset": month_base,
                    "end_asset": month_end_asset,
                }

        return {"years": years, "yearly": yearly, "monthly": monthly}

    def _build_monthly_series(self) -> dict:
        """월별 복합 수익률 — 최근 12 개월."""
        rows = self._db.get_monthly_pnl(months=12)
        return {
            "labels": [r["month"] for r in rows],
            "monthly_pnl_pct": [r["monthly_pnl_pct"] for r in rows],
            "end_total_asset": [r["end_total_asset"] for r in rows],
        }

    def _build_ytd_series(self, year: str) -> dict:
        """연간 누적 수익률 시계열 — 시작 자산 대비 누적."""
        rows = self._db.get_ytd_daily_summaries(year)
        labels = []
        cumulative = []
        cum = 1.0
        for r in rows:
            cum *= 1 + (r["daily_pnl_pct"] or 0)
            labels.append(r["date"])
            cumulative.append(cum - 1)
        return {
            "labels": labels,
            "cumulative_pnl_pct": cumulative,
        }

    def _build_position_contribution(self) -> dict:
        """종목별 누적 손익 기여도 — 절대값 차순.

        contributions_pct: initial_capital 대비 % (소수). 합산하면 누적 수익률과 정합.
        contributions:     원화 (Chart.js 툴팁에서 ₩ 표시용).
        """
        rows = self._db.get_position_contribution()
        base = self._initial_capital if self._initial_capital > 0 else 1
        return {
            "labels": [r["stock_name"] for r in rows],
            "contributions": [r["contribution"] for r in rows],
            "contributions_pct": [r["contribution"] / base for r in rows],
            "realized": [r["realized"] for r in rows],
            "unrealized": [r["unrealized"] for r in rows],
        }

    # ================================================================
    # HTML 렌더링 + 파일 저장
    # ================================================================

    def generate(self) -> AgentResult:
        """대시보드 HTML 생성 → reports/pnl_dashboard.html 덮어쓰기 (수동 호출용).

        평소엔 HTTP 서버가 render_html() 로 직접 응답. 이 메서드는 수동 트리거 또는
        파일 기반 공유가 필요한 경우에만 사용.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        html = self.render_html(today)
        path = self._save_dashboard(html)
        summary = f"PnL 대시보드 생성 완료: {path}"
        return AgentResult(
            agent_name=self.name,
            success=True,
            data={"report_path": str(path), "date": today},
            summary=summary,
        )

    def render_html(self, today: str | None = None) -> str:
        """파일 저장 없이 HTML 문자열만 반환 (HTTP 서버 응답용)."""
        if today is None:
            today = datetime.now().strftime("%Y-%m-%d")
        data = self._gather_dashboard_data(today)
        return self._render_dashboard_html(data)

    def _save_dashboard(self, html: str) -> Path:
        """단일 페이지 덮어쓰기 저장."""
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        path = REPORTS_DIR / DASHBOARD_FILENAME
        path.write_text(html, encoding="utf-8")
        return path

    def _render_dashboard_html(self, data: dict) -> str:
        """대시보드 HTML 전체 렌더링. Chart.js 데이터는 inline JSON 임베드."""
        kpi = data["kpi"]
        has_data = data["has_enough_data"]
        updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # KPI 카드 색상 결정 헬퍼
        def pct_color(v: float) -> str:
            if v > 0:
                return "var(--accent-green)"
            if v < 0:
                return "var(--accent-red)"
            return "var(--text-secondary)"

        # JSON 인라인 임베드 (NaN/Infinity 방어 — Chart.js 호환)
        def safe_json(obj) -> str:
            return json.dumps(obj, ensure_ascii=False, allow_nan=False, default=str)

        daily_json = safe_json(data["daily"])
        daily_all_json = safe_json(data["daily_all"])
        monthly_json = safe_json(data["monthly"])
        ytd_json = safe_json(data["ytd"])
        position_json = safe_json(data["position_contribution"])
        kpi_lookup_json = safe_json(data["kpi_lookup"])

        shortage_banner = ""
        if not has_data:
            shortage_banner = (
                '<div class="shortage-banner">'
                '<i class="fa-solid fa-circle-info"></i> '
                '데이터 부족 — 최소 2거래일 이상 누적되면 차트가 표시됩니다.'
                '</div>'
            )

        total_asset_fmt = f"₩{kpi['total_asset']:,.0f}"
        daily_pnl_fmt = f"{kpi['daily_pnl_pct'] * 100:+.2f}%"
        monthly_pnl_fmt = f"{kpi['monthly_pnl_pct'] * 100:+.2f}%"
        yearly_pnl_fmt = f"{kpi['yearly_pnl_pct'] * 100:+.2f}%"
        total_pnl_fmt = f"{kpi['total_pnl_pct'] * 100:+.2f}%"

        return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>실시간 PnL 대시보드</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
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
    background: var(--bg-primary); color: var(--text-primary);
    font-family: 'Segoe UI', -apple-system, sans-serif; line-height: 1.7;
  }}
  .container {{ max-width:1400px; margin:0 auto; padding:32px 24px; }}
  .header {{
    text-align:center; padding:24px 0 24px;
    border-bottom:1px solid var(--border); margin-bottom:24px;
  }}
  .header-tag {{
    display:inline-block; background:linear-gradient(135deg,#3b82f6,#06b6d4);
    -webkit-background-clip:text; -webkit-text-fill-color:transparent;
    font-size:13px; font-weight:800; letter-spacing:3px; text-transform:uppercase;
  }}
  .header h1 {{ font-size:30px; font-weight:800; margin:6px 0; }}
  .header-sub {{ color:var(--text-muted); font-size:13px; font-weight:600; }}
  .shortage-banner {{
    background:rgba(245,158,11,0.12); color:var(--accent-orange);
    border:1px solid rgba(245,158,11,0.3); padding:14px 20px;
    border-radius:12px; margin-bottom:24px; font-weight:700;
  }}
  .kpi-grid {{
    display:grid; grid-template-columns:repeat(5,1fr);
    gap:14px; margin-bottom:24px;
  }}
  .kpi-card {{
    background:var(--bg-card); border:1px solid var(--border);
    border-radius:14px; padding:20px; text-align:center;
  }}
  .kpi-card .label {{ color:var(--text-secondary); font-size:12px; font-weight:700; margin-bottom:6px; letter-spacing:1px; }}
  .kpi-card .value {{ font-size:22px; font-weight:800; }}
  .kpi-card .sub {{ color:var(--text-muted); font-size:11px; font-weight:700; margin-top:4px; }}
  .filter-bar {{
    display:flex; gap:18px; margin-bottom:20px; align-items:center;
    background:var(--bg-card); border:1px solid var(--border);
    padding:14px 22px; border-radius:14px;
  }}
  .filter-bar label {{ font-size:13px; font-weight:700; color:var(--text-secondary); display:flex; align-items:center; gap:8px; }}
  .filter-bar select {{
    font-size:13px; font-weight:700; padding:6px 14px;
    border:1px solid var(--border); border-radius:8px;
    background:var(--bg-secondary); color:var(--text-primary); cursor:pointer;
    font-family:inherit;
  }}
  .filter-bar select:hover {{ border-color:var(--accent-blue); }}
  .chart-grid {{
    display:grid; grid-template-columns:repeat(2,1fr);
    gap:20px; margin-bottom:20px;
  }}
  .chart-grid-full {{ grid-template-columns:1fr; }}
  .chart-card {{
    background:var(--bg-card); border:1px solid var(--border);
    border-radius:14px; padding:24px;
  }}
  .chart-title {{
    font-size:15px; font-weight:800; margin-bottom:14px;
    color:var(--text-primary);
    display:flex; align-items:center; gap:8px;
  }}
  .chart-title .badge {{
    margin-left:auto; background:rgba(59,130,246,0.12); color:var(--accent-blue);
    padding:3px 10px; border-radius:14px; font-size:11px; font-weight:700;
  }}
  .chart-wrap {{ position:relative; height:280px; }}
  .chart-wrap-tall {{ height:320px; }}
  .empty-chart {{
    height:100%; display:flex; align-items:center; justify-content:center;
    color:var(--text-muted); font-size:13px; font-style:italic;
  }}
  .footer {{
    text-align:center; padding:20px 0; color:var(--text-muted); font-size:11px;
  }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div class="header-tag">REAL-TIME PNL DASHBOARD</div>
    <h1>실시간 투자수익률 대시보드</h1>
    <div class="header-sub">갱신: {updated_at} · 1분 사이클 자동 갱신 · 새로고침으로 최신값 확인</div>
  </div>

  {shortage_banner}

  <div class="filter-bar">
    <label><i class="fa-solid fa-calendar" style="color:var(--accent-blue);"></i> 연도
      <select id="yearSelect"></select>
    </label>
    <label><i class="fa-solid fa-calendar-day" style="color:var(--accent-purple);"></i> 월
      <select id="monthSelect"></select>
    </label>
    <span style="color:var(--text-muted); font-size:12px; font-weight:600;">선택에 따라 일별 차트 + 월/연 KPI 가 갱신됩니다</span>
  </div>

  <div class="kpi-grid">
    <div class="kpi-card">
      <div class="label">총자산</div>
      <div class="value">{total_asset_fmt}</div>
    </div>
    <div class="kpi-card">
      <div class="label">일 수익률</div>
      <div class="value" style="color:{pct_color(kpi['daily_pnl_pct'])};">{daily_pnl_fmt}</div>
    </div>
    <div class="kpi-card">
      <div class="label">월 수익률</div>
      <div class="value" id="kpiMonthValue" style="color:{pct_color(kpi['monthly_pnl_pct'])};">{monthly_pnl_fmt}</div>
      <div class="sub" id="kpiMonthLabel">{kpi['month_label']}</div>
    </div>
    <div class="kpi-card">
      <div class="label">연 수익률</div>
      <div class="value" id="kpiYearValue" style="color:{pct_color(kpi['yearly_pnl_pct'])};">{yearly_pnl_fmt}</div>
      <div class="sub" id="kpiYearLabel">{kpi['year_label']}</div>
    </div>
    <div class="kpi-card">
      <div class="label">누적 수익률</div>
      <div class="value" style="color:{pct_color(kpi['total_pnl_pct'])};">{total_pnl_fmt}</div>
    </div>
  </div>

  <div class="chart-grid">
    <div class="chart-card">
      <div class="chart-title">
        <i class="fa-solid fa-chart-column" style="color:var(--accent-green);"></i>
        일별 수익률 (최근 30 거래일)
      </div>
      <div class="chart-wrap"><canvas id="dailyChart"></canvas></div>
    </div>
    <div class="chart-card">
      <div class="chart-title">
        <i class="fa-solid fa-calendar-week" style="color:var(--accent-purple);"></i>
        월별 누적 수익률
      </div>
      <div class="chart-wrap"><canvas id="monthlyChart"></canvas></div>
    </div>
  </div>

  <div class="chart-grid">
    <div class="chart-card">
      <div class="chart-title">
        <i class="fa-solid fa-calendar-days" style="color:var(--accent-orange);"></i>
        연간 누적 수익률 (YTD)
      </div>
      <div class="chart-wrap"><canvas id="ytdChart"></canvas></div>
    </div>
    <div class="chart-card">
      <div class="chart-title">
        <i class="fa-solid fa-ranking-star" style="color:var(--accent-red);"></i>
        보유 종목 기여도 (미실현, 절대값 차순)
      </div>
      <div class="chart-wrap"><canvas id="positionChart"></canvas></div>
    </div>
  </div>

  <div class="footer">
    PnL Dashboard · Chart.js 4.4.0 · monitor 사이클 통합 · 화이트 모드
  </div>
</div>

<script>
const DAILY = {daily_json};
const DAILY_ALL = {daily_all_json};
const MONTHLY = {monthly_json};
const YTD = {ytd_json};
const POSITION = {position_json};
const KPI_LOOKUP = {kpi_lookup_json};

const baseFont = {{ family: "'Segoe UI', -apple-system, sans-serif", weight: '700', size: 12 }};
const axisColor = '#334155';
const gridColor = 'rgba(203, 213, 225, 0.4)';

function pctTick(v) {{ return (v * 100).toFixed(1) + '%'; }}
function moneyTick(v) {{ return '₩' + Number(v).toLocaleString(); }}
function emptyMsg(canvasId, msg) {{
  const c = document.getElementById(canvasId);
  if (!c) return;
  const ctx = c.getContext('2d');
  ctx.fillStyle = '#64748b';
  ctx.font = 'italic 13px Segoe UI';
  ctx.textAlign = 'center';
  ctx.fillText(msg, c.width / 2, c.height / 2);
}}

// 일별 수익률 (콤보: 막대 + 라인) — 드롭다운 필터링 가능, 인스턴스 재사용
let dailyChartInstance = null;
function renderDailyChart(d) {{
  if (dailyChartInstance) {{ dailyChartInstance.destroy(); dailyChartInstance = null; }}
  const canvas = document.getElementById('dailyChart');
  // canvas 크기 재설정 (destroy 후에도 부모 크기 유지)
  canvas.width = canvas.parentElement.clientWidth;
  canvas.height = canvas.parentElement.clientHeight;
  if (!d.labels || d.labels.length === 0) {{
    emptyMsg('dailyChart', '데이터 부족 (선택 기간)');
    return;
  }}
  dailyChartInstance = new Chart(canvas, {{
    type: 'bar',
    data: {{
      labels: d.labels,
      datasets: [
        {{ type: 'bar', label: '일별 수익률(%)',
           data: d.daily_pnl_pct.map(v => v * 100),
           backgroundColor: d.daily_pnl_pct.map(v => v >= 0 ? 'rgba(16,185,129,0.65)' : 'rgba(239,68,68,0.65)'),
           yAxisID: 'yPct', borderRadius: 4 }},
        {{ type: 'line', label: '총자산', data: d.total_asset, borderColor: '#3b82f6',
           backgroundColor: 'rgba(59,130,246,0.1)', tension: 0.3, yAxisID: 'yAsset', borderWidth: 2 }},
      ]
    }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{ legend: {{ labels: {{ font: baseFont, color: axisColor }} }} }},
      scales: {{
        x: {{ grid: {{ color: gridColor }}, ticks: {{ font: baseFont, color: axisColor, maxRotation: 60 }} }},
        yPct: {{ position: 'left', grid: {{ color: gridColor }},
                 ticks: {{ font: baseFont, color: axisColor, callback: v => v.toFixed(2) + '%' }} }},
        yAsset: {{ position: 'right', grid: {{ drawOnChartArea: false }},
                   ticks: {{ font: baseFont, color: axisColor, callback: moneyTick }} }}
      }}
    }}
  }});
}}
// 초기 렌더 — 최근 30일 (기본 진입 상태)
renderDailyChart(DAILY);

// 3) 월별 누적 수익률
if (MONTHLY.labels.length === 0) {{
  emptyMsg('monthlyChart', '데이터 부족 (월별)');
}} else {{
  new Chart(document.getElementById('monthlyChart'), {{
    type: 'bar',
    data: {{
      labels: MONTHLY.labels,
      datasets: [{{ label: '월별 수익률(%)',
                     data: MONTHLY.monthly_pnl_pct.map(v => v * 100),
                     backgroundColor: MONTHLY.monthly_pnl_pct.map(v => v >= 0 ? 'rgba(139,92,246,0.65)' : 'rgba(239,68,68,0.65)'),
                     borderRadius: 6 }}]
    }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{ legend: {{ labels: {{ font: baseFont, color: axisColor }} }} }},
      scales: {{
        x: {{ grid: {{ color: gridColor }}, ticks: {{ font: baseFont, color: axisColor }} }},
        y: {{ grid: {{ color: gridColor }},
              ticks: {{ font: baseFont, color: axisColor, callback: v => v.toFixed(1) + '%' }} }}
      }}
    }}
  }});
}}

// 4) YTD 누적 라인
if (YTD.labels.length === 0) {{
  emptyMsg('ytdChart', '데이터 부족 (연간 누적)');
}} else {{
  new Chart(document.getElementById('ytdChart'), {{
    type: 'line',
    data: {{
      labels: YTD.labels,
      datasets: [{{ label: 'YTD 누적 수익률(%)',
                     data: YTD.cumulative_pnl_pct.map(v => v * 100),
                     borderColor: '#f59e0b', backgroundColor: 'rgba(245,158,11,0.15)',
                     tension: 0.3, fill: true, borderWidth: 2 }}]
    }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{ legend: {{ labels: {{ font: baseFont, color: axisColor }} }} }},
      scales: {{
        x: {{ grid: {{ color: gridColor }}, ticks: {{ font: baseFont, color: axisColor, maxTicksLimit: 12 }} }},
        y: {{ grid: {{ color: gridColor }},
              ticks: {{ font: baseFont, color: axisColor, callback: v => v.toFixed(2) + '%' }} }}
      }}
    }}
  }});
}}

// === 드롭다운 필터 (연도/월) — 일별 차트 + KPI 의 월/연 카드 동적 갱신 ===
function setupFilterDropdowns() {{
  const yearSel = document.getElementById('yearSelect');
  const monthSel = document.getElementById('monthSelect');
  if (!yearSel || !monthSel) return;

  // 연도 옵션 — KPI_LOOKUP.years (내림차순)
  const years = KPI_LOOKUP.years || [];
  if (years.length === 0) {{
    yearSel.disabled = true; monthSel.disabled = true;
    return;
  }}
  years.forEach(y => yearSel.add(new Option(y + '년', y)));

  // 월 옵션 — 전체 + 1~12월
  monthSel.add(new Option('전체', 'all'));
  for (let m = 1; m <= 12; m++) {{
    const mm = String(m).padStart(2, '0');
    monthSel.add(new Option(m + '월', mm));
  }}

  function applyFilter() {{
    const y = yearSel.value;
    const m = monthSel.value;
    // 일별 차트 — DAILY_ALL 에서 선택 기간 필터링
    const labels = [];
    const totals = [];
    const pcts = [];
    DAILY_ALL.labels.forEach((dateStr, i) => {{
      const matchYear = dateStr.startsWith(y);
      const matchMonth = m === 'all' || dateStr.substring(5, 7) === m;
      if (matchYear && matchMonth) {{
        labels.push(dateStr);
        totals.push(DAILY_ALL.total_asset[i]);
        pcts.push(DAILY_ALL.daily_pnl_pct[i]);
      }}
    }});
    renderDailyChart({{ labels, total_asset: totals, daily_pnl_pct: pcts }});
    updateKpiForSelection(y, m);
  }}

  yearSel.addEventListener('change', applyFilter);
  monthSel.addEventListener('change', applyFilter);
}}

function updateKpiForSelection(year, month) {{
  const monthValueEl = document.getElementById('kpiMonthValue');
  const monthLabelEl = document.getElementById('kpiMonthLabel');
  const yearValueEl = document.getElementById('kpiYearValue');
  const yearLabelEl = document.getElementById('kpiYearLabel');

  function pctColor(v) {{
    if (v > 0) return 'var(--accent-green)';
    if (v < 0) return 'var(--accent-red)';
    return 'var(--text-secondary)';
  }}

  // 월 카드 — 'all' 이면 '—' 표시
  if (month !== 'all') {{
    const key = year + '-' + month;
    const mInfo = KPI_LOOKUP.monthly[key];
    if (mInfo) {{
      monthValueEl.textContent = (mInfo.pct >= 0 ? '+' : '') + (mInfo.pct * 100).toFixed(2) + '%';
      monthValueEl.style.color = pctColor(mInfo.pct);
      monthLabelEl.textContent = mInfo.label;
    }} else {{
      monthValueEl.textContent = '—';
      monthValueEl.style.color = 'var(--text-muted)';
      monthLabelEl.textContent = parseInt(month, 10) + '월 (데이터 없음)';
    }}
  }} else {{
    monthValueEl.textContent = '—';
    monthValueEl.style.color = 'var(--text-muted)';
    monthLabelEl.textContent = '전체 (월 선택 시 표시)';
  }}

  // 연 카드
  const yInfo = KPI_LOOKUP.yearly[year];
  if (yInfo) {{
    yearValueEl.textContent = (yInfo.pct >= 0 ? '+' : '') + (yInfo.pct * 100).toFixed(2) + '%';
    yearValueEl.style.color = pctColor(yInfo.pct);
    yearLabelEl.textContent = yInfo.label;
  }} else {{
    yearValueEl.textContent = '—';
    yearLabelEl.style.color = 'var(--text-muted)';
    yearLabelEl.textContent = year + '년 (데이터 없음)';
  }}
}}

setupFilterDropdowns();

// 5) 포지션별 기여도 (가로 막대, % 표시 + 툴팁에 원화 + 0%를 X축 중앙에 고정)
if (POSITION.labels.length === 0) {{
  emptyMsg('positionChart', '데이터 부족 (포지션 기여도)');
}} else {{
  const positionPcts = POSITION.contributions_pct.map(v => v * 100);
  // 0% 가 X축 정중앙에 오도록 ±max(|값|) × 1.1 (10% padding) 로 대칭 고정
  const positionMaxAbs = Math.max(...positionPcts.map(Math.abs), 0.01) * 1.1;
  new Chart(document.getElementById('positionChart'), {{
    type: 'bar',
    data: {{
      labels: POSITION.labels,
      datasets: [{{ label: '기여도(%)',
                     data: positionPcts,
                     backgroundColor: POSITION.contributions_pct.map(v => v >= 0 ? 'rgba(16,185,129,0.65)' : 'rgba(239,68,68,0.65)'),
                     borderRadius: 4 }}]
    }},
    options: {{
      indexAxis: 'y', responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ labels: {{ font: baseFont, color: axisColor }} }},
        tooltip: {{
          callbacks: {{
            label: function(ctx) {{
              const idx = ctx.dataIndex;
              const pct = ctx.parsed.x;
              const won = POSITION.contributions[idx];
              const wonStr = '₩' + Math.round(won).toLocaleString();
              return pct.toFixed(2) + '% (' + wonStr + ')';
            }}
          }}
        }}
      }},
      scales: {{
        x: {{ min: -positionMaxAbs, max: positionMaxAbs,
              grid: {{ color: gridColor }},
              ticks: {{ font: baseFont, color: axisColor, callback: v => v.toFixed(2) + '%' }} }},
        y: {{ grid: {{ color: gridColor }}, ticks: {{ font: baseFont, color: axisColor }} }}
      }}
    }}
  }});
}}
</script>
</body>
</html>"""
