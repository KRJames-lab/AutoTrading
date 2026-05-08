"""미국 섹터 에이전트 - SPDR 섹터 ETF 기반 한국 연관주 분석"""
import json
import logging

from agents.base import CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.yahoo_finance import YahooFinanceService

logger = logging.getLogger(__name__)

# SPDR 섹터 ETF + 반도체 ETF
_SECTOR_ETFS = [
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU",
    "XLRE", "XLB", "XLC", "SMH", "SOXX",
]

_KOREA_MAP = {
    "XLK": "삼성전자, SK하이닉스, 네이버, 카카오",
    "XLF": "KB금융, 신한지주, 하나금융",
    "XLE": "SK이노베이션, S-Oil, 한국가스공사",
    "XLV": "삼성바이오로직스, 셀트리온, 알테오젠",
    "XLI": "현대건설, 두산에너빌리티, HD현대",
    "XLY": "현대차, 기아, LG전자",
    "XLP": "CJ제일제당, 농심, 오리온",
    "XLU": "한국전력, 한국가스공사",
    "XLRE": "리츠 ETF",
    "XLB": "포스코홀딩스, LG화학, 롯데케미칼",
    "XLC": "카카오, 네이버, 엔씨소프트",
    "SMH": "삼성전자, SK하이닉스, 한미반도체, DB하이텍",
    "SOXX": "삼성전자, SK하이닉스",
}


class USSectorAgent(CollectorAgent):
    """미국 섹터 ETF 성과 수집 및 한국 연관주 매핑"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "sonnet"):
        super().__init__(claude, db, model)
        self._yahoo = YahooFinanceService()

    @property
    def name(self) -> str:
        return "미국 섹터 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 미국 섹터 로테이션 전문가야. "
            "SPDR 섹터 ETF와 반도체 ETF의 성과를 추적하고, "
            "각 섹터의 등락이 한국 시장 관련주에 미칠 영향을 분석해. "
            "특히 반도체 섹터(SMH, SOXX)는 한국 수출·시가총액의 핵심이므로 "
            "별도로 심층 분석해줘."
        )

    def collect(self) -> dict:
        """섹터 ETF 시세 일괄 수집"""
        try:
            quotes = self._yahoo.get_multiple_quotes(_SECTOR_ETFS)
            logger.info("[미국섹터] %d개 ETF 수집 완료", len(quotes))
            return {"sectors": quotes}
        except Exception as e:
            logger.error("[미국섹터] ETF 수집 실패: %s", e)
            return {"sectors": {}}

    def _build_analysis_prompt(self, data: dict) -> str:
        sectors_json = json.dumps(
            data.get("sectors", {}), ensure_ascii=False, indent=1,
        )
        korea_map_json = json.dumps(_KOREA_MAP, ensure_ascii=False, indent=1)

        return (
            f"미국 섹터 ETF 데이터:\n{sectors_json}\n\n"
            f"한국 연관주 매핑:\n{korea_map_json}\n\n"
            "위 데이터를 기반으로 다음을 분석해줘:\n"
            "1. 섹터 성과 순위 (상위 3개 리더 / 하위 3개 래거드)\n"
            "2. 각 섹터별 한국 연관주 영향 (매핑 테이블 참고)\n"
            "3. 한국 시장 섹터 로테이션 예측 (자금 유입/유출 방향)\n"
            "4. 반도체 섹터 심층 분석 (SMH·SOXX → 삼성전자·SK하이닉스 영향)\n"
        )
