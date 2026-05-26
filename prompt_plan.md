# 실시간 PnL 대시보드 구현 계획

작성일: 2026-05-22
상태: Phase 1 진행 예정

## 작업 목표

실시간 투자수익률 추적 보고서 신설 — 5종 차트 + 당일 분단위 + 1분 주기 자동 갱신.
기존 일일 보고서(`agents/executors/report.py`)와 별개의 단일 페이지(`reports/pnl_dashboard.html`)로 덮어쓰기 갱신.

## 사용자 확정 결정사항

| 항목 | 결정 |
|---|---|
| 갱신 주기 | 1분 (monitor 사이클 끝에 호출) |
| 보고서 경로 | `reports/pnl_dashboard.html` (단일 덮어쓰기) |
| 차트 단위 | 일별 30일 / 월별 누적 / 연간 누적 / 포지션별 기여도 / 당일 분단위 |
| KPI 카드 | 5칸 — 총자산 / 일 / 월 / 연 / 누적 수익률 |
| 포지션 정렬 | 절대값 차순 (영향력 큰 종목부터) |
| 첫 가동일 표시 | "데이터 부족" 텍스트 + 빈 차트 |
| 분단위 시계열 | `intraday_snapshots` 테이블 신설 |
| 차트 라이브러리 | Chart.js 4.4.0 CDN |
| 디자인 | 화이트 모드 + 진한 글씨 (메모리 feedback_report_style.md) |

## 데이터 소스

- `daily_summary` (기존) — 일/월/년 차트 + KPI
- `trade_executions` (기존) — 종목별 실현 손익
- `portfolio` (기존) — 종목별 미실현 손익
- **`intraday_snapshots` (신규)** — `(id, timestamp, total_asset, cash, stock_value)`. monitor 사이클당 1건 INSERT. 1일 약 390건 / 1년 약 9.7만건.

## 5 Phase 구현 계획

### Phase 1 — DB 마이그레이션 (0.5h, LOW)

**파일**: `core/database.py`, `tests/test_database_intraday.py`(신규)

- `_init_tables()` 에 `CREATE TABLE IF NOT EXISTS intraday_snapshots` + 인덱스
- 신규 메서드:
  - `save_intraday_snapshot(total_asset, cash, stock_value) -> int`
  - `get_intraday_snapshots(date: str) -> list[dict]`
  - `get_recent_daily_summaries(limit: int = 30) -> list[dict]`
  - `get_monthly_pnl(months: int = 12) -> list[dict]`
  - `get_ytd_daily_summaries(year: str) -> list[dict]`
  - `get_position_contribution() -> list[dict]`
- **테스트 5건**: insert / 조회 / 30일 limit / YTD 필터 / 포지션 기여도

### Phase 2 — 데이터 집계 (1h, LOW)

**파일**: `agents/executors/pnl_dashboard.py`(신규), `tests/test_pnl_dashboard_data.py`(신규)

- `PnlDashboardAgent(BaseAgent)` 클래스
- 핵심 함수:
  - `_gather_dashboard_data(today) -> dict`
  - `_build_intraday_series(today) -> dict`
  - `_build_daily_series(days=30) -> dict`
  - `_build_monthly_series() -> dict`
  - `_build_ytd_series(year) -> dict`
  - `_build_position_contribution() -> list[dict]` (절대값 차순)
  - `_build_kpi_card(today) -> dict` (5칸)
- **테스트**: 빈 DB / 1건만 / 31일치 / 휴장일 누락 / 음수 손익

### Phase 3 — HTML 템플릿 (1.5h, LOW)

**파일**: `agents/executors/pnl_dashboard.py` 에 렌더 메서드 추가

- `generate() -> AgentResult`
- `_render_dashboard_html(data) -> str`
- `_save_dashboard(html) -> Path`
- 디자인: `report.py` 의 `:root` CSS 변수 그대로 재사용 (화이트 모드 #f1f5f9/#ffffff/#0f172a, 진한 글씨 800)
- Chart.js: `<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js">` + inline JSON 임베드
- 첫 가동일: `data["has_enough_data"] == False` 시 차트 영역에 "데이터 부족" 안내

### Phase 4 — monitor 사이클 통합 (0.5h, MEDIUM)

**파일**: `pipeline.py`, `agents/executors/monitor.py`

- `pipeline.py` 생성자에 `self._pnl_dashboard = PnlDashboardAgent(claude, db)` 추가
- `run_monitor()` 끝에:
  - portfolio 합산 + KIS 잔고 cash 로 total_asset/stock_value 산출
  - `db.save_intraday_snapshot(...)` (실패 시 logger.warning, 보고서 생성 계속)
  - `try: self._pnl_dashboard.generate(); except: logger.warning(...)` 격리
  - `time.perf_counter()` 측정 + 2초 초과 시 WARNING
- portfolio 평가 0 또는 미산정 → snapshot 스킵, 보고서는 기존 데이터로 계속

### Phase 5 — 테스트 + 검증 (1h, MEDIUM)

**파일**: `tests/test_pnl_dashboard_e2e.py`(신규), 기존 `tests/test_monitor.py` 회귀

- TDD 사이클: 빈 DB / 1일치 / 30일치 / 휴장일 / Chart.js JSON 유효성 / 파일 덮어쓰기 멱등 / monitor 통합
- 회귀: `pytest -q` 624 → 약 636~639 PASS 확인
- 성능 가드: `tests/test_pnl_dashboard_perf.py` 30일 시드 후 generate() < 2초 단언

## 리스크 평가

| 항목 | 수준 | 대응 |
|---|---|---|
| monitor 1분 사이클 시간 초과 | MEDIUM | try/except 격리 + perf_counter + 2초 초과 시 WARNING |
| intraday 9.7만건 누적 시 차트 지연 | LOW | 일/월/년 차트는 daily_summary 사용. intraday 는 당일분 390건만 조회 |
| Chart.js CDN 의존 | LOW | 차트만 비고 KPI/표 정상. 오프라인 fallback 은 후속 작업 |
| ReportAgent 패턴 일관성 | LOW | BaseAgent 상속 + 동일 인터페이스 유지 |
| coalesce 미스파이어 다중 호출 | LOW | APScheduler `coalesce=True` + `max_instances=1` 차단 |

## 총 추정 시간

3.5 ~ 4.5 시간

## 진행 상태

- [x] Phase 1 — DB 마이그레이션 (intraday_snapshots + 6 메서드 + 12 테스트 PASS)
- [x] Phase 2 — 데이터 집계 (PnlDashboardAgent + 6 빌더 + 16 테스트 PASS)
- [x] Phase 3 — HTML 템플릿 + Chart.js 4.4.0 CDN + 5 smoke 테스트 PASS
- [x] Phase 4 — monitor 사이클 통합 (`_update_pnl_dashboard` 격리 + perf 가드)
- [x] Phase 5 — E2E + perf 테스트 (7 PASS, 30일+390 intraday 시드 < 2s)

## 완료 (2026-05-22)

- 전체 회귀: **672 PASS** (이전 644 → +28 신규)
- 보고서 경로: `reports/pnl_dashboard.html` (1분 주기 덮어쓰기)
- 신규 파일: `agents/executors/pnl_dashboard.py`, `tests/test_database_intraday.py`, `tests/test_pnl_dashboard_data.py`, `tests/test_pnl_dashboard_generate.py`, `tests/test_pnl_dashboard_e2e.py`
- 변경 파일: `core/database.py` (테이블+인덱스+6 메서드), `pipeline.py` (import+init+monitor 통합+`_update_pnl_dashboard`)
