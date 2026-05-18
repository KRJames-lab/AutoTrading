"""전역 설정"""
from dataclasses import dataclass, field
from pathlib import Path

# 프로젝트 루트
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
REPORTS_DIR = BASE_DIR / "reports"
LOGS_DIR = BASE_DIR / "logs"


@dataclass(frozen=True)
class ModelConfig:
    """Claude 모델 설정"""
    opus: str = "opus"
    sonnet: str = "sonnet"


@dataclass(frozen=True)
class ScheduleConfig:
    """스케줄 설정 (24시간 형식)"""
    evening_collection: str = "23:00"    # 저녁 정보 수집 (뉴스/정책/공시 마무리 후)
    morning_collection: str = "07:30"    # 아침 글로벌 수집 (미국장 마감 분석 후)
    strategy_planning: str = "08:10"     # 전략 수립
    risk_check: str = "08:20"            # 리스크 검증
    market_open: str = "09:00"           # 장 시작, 매매 실행
    market_close: str = "15:30"          # 장 마감
    report_generation: str = "16:00"     # 보고서 생성
    monitor_interval_minutes: int = 1    # 장중 모니터링 간격 (1분 단위)
    premarket_order: str = "08:30"        # 동시호가 주문 시간
    morning_report: str = "08:40"         # 모닝 리포트 시간
    watchlist_expiry: str = "15:30"       # 워치리스트 만료 시간


@dataclass(frozen=True)
class RiskConfig:
    """리스크 관리 설정"""
    max_position_pct: float = 0.35       # 1종목 최대 비중 35% (2026-05-18 30%→35% 확장: 적극 진입 가이드 강화)
    max_holdings: int = 6                # 최대 보유 종목 수
    stop_loss_pct: float = -0.15         # 손절 -15% (중기 1~3개월 보유 기준)
    take_profit_pct: float = 0.0         # 자동 익절 비활성화 (트레일링으로 대체)
    trailing_stop_pct: float = 0.10      # 트레일링 스탑 기본 10% (구간별 적용)
    weekly_loss_soft_pct: float = -0.08  # 서킷 브레이커 soft (주간 -8%, 신규 매수 차단)
    weekly_loss_hard_pct: float = -0.15  # 서킷 브레이커 hard (주간 -15%, 전량 청산)
    min_cash_pct: float = 0.20           # 최소 현금 비중 20% (횡보장 기본)
    initial_capital: int = 30_000_000    # 초기 자금 3천만원
    allow_leverage_etf: bool = True      # 레버리지 ETF 허용
    max_price_gap_pct: float = 0.05      # 동시호가 갭 허용 범위 5%
    intraday_entry_band_pct: float = 0.03  # 장중 재진입 밴드 3%
    max_watchlist_items: int = 8          # 워치리스트 최대 종목 수
    max_daily_cash_change_pct: float = 0.25           # 목표 현금 일일 변화 한도 (레짐 유지). 2026-05-15: ±10%p → ±20%p / 2026-05-18: ±20%p → ±25%p (신규 ADD 25% 진입 수용)
    max_daily_cash_change_pct_regime_shift: float = 0.35  # 레짐 전환 시 완화 한도. 2026-05-15: → ±30%p / 2026-05-18: → ±35%p (유지 한도 +10%p 전환 보너스 유지)
    cash_anchor_max_age_days: int = 7    # 앵커 참조 최대 거래일 (초과 시 bypass)


@dataclass(frozen=True)
class AgentModelMapping:
    """에이전트별 모델 배정"""
    # Opus - 핵심 의사결정
    theme_discovery: str = "opus"      # 테마 발굴 (2026-04-30 sonnet→opus 격상)
    risk: str = "opus"
    theme_portfolio_manager: str = "opus"  # 테마 포트폴리오 매니저
    # Sonnet - 주문 변환
    strategy: str = "sonnet"           # 주문 변환 (토론 삭제로 sonnet 충분)
    # Opus - 추론력 필요한 수집/분석
    news: str = "opus"
    global_news: str = "opus"
    policy: str = "opus"
    global_market: str = "opus"
    sentiment: str = "opus"
    # Sonnet - 모니터링 (DART 공시 분석만 LLM 사용)
    monitor: str = "sonnet"
    # Sonnet - 정형 데이터 수집/정리
    disclosure: str = "sonnet"
    market_data: str = "sonnet"
    supply_demand: str = "sonnet"
    us_sector: str = "sonnet"
    # Sonnet - 실행/보고서
    trading: str = "sonnet"
    report: str = "sonnet"


@dataclass(frozen=True)
class ConcurrencyConfig:
    """병렬 실행 설정"""
    pass  # 토론/앙상블 삭제로 현재 설정 없음 (향후 병렬화 시 추가)


@dataclass(frozen=True)
class KISConfig:
    """한국투자증권 API 설정 (모의투자)"""
    base_url: str = "https://openapivts.koreainvestment.com:29443"  # 모의투자
    app_key: str = ""
    app_secret: str = ""
    account_no: str = ""
    account_product_code: str = "01"


@dataclass(frozen=True)
class XConfig:
    """X (Twitter) API 설정"""
    bearer_token: str = ""


@dataclass(frozen=True)
class DARTConfig:
    """DART 공시 API 설정"""
    base_url: str = "https://opendart.fss.or.kr/api"
    api_key: str = ""


@dataclass
class AppConfig:
    """앱 전체 설정"""
    model: ModelConfig = field(default_factory=ModelConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    agent_models: AgentModelMapping = field(default_factory=AgentModelMapping)
    concurrency: ConcurrencyConfig = field(default_factory=ConcurrencyConfig)
    kis: KISConfig = field(default_factory=KISConfig)
    x: XConfig = field(default_factory=XConfig)
    dart: DARTConfig = field(default_factory=DARTConfig)
    db_path: str = str(DATA_DIR / "trading.db")
    log_level: str = "INFO"
