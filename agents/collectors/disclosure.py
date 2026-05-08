"""공시 수집 에이전트 - DART 전자공시"""
import logging

from agents.base import CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.dart_api import DARTApiService

logger = logging.getLogger(__name__)


class DisclosureAgent(CollectorAgent):
    """DART 전자공시 수집 및 분석"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        self._dart = DARTApiService()

    @property
    def name(self) -> str:
        return "공시 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 기업 공시 분석 전문가야. "
            "DART 전자공시를 분석해서 주가에 미칠 영향을 평가해. "
            "실적 공시, 유상증자, 자사주 매입, 대규모 계약, 임원 변동 등 "
            "주가에 직접적 영향이 큰 공시를 우선 분석해. "
            "각 공시의 영향을 '호재/악재/중립'으로 분류하고 근거를 제시해."
        )

    def collect(self) -> dict:
        """DART에서 당일 주요 공시 수집"""
        try:
            major = self._dart.get_major_disclosures(days=1)
            all_disc = self._dart.get_recent_disclosures(days=1, page_count=50)
            logger.info("[공시] 전체 %d건, 주요 %d건 수집", len(all_disc), len(major))
            return {"disclosures": major, "all_count": len(all_disc), "major_count": len(major)}
        except Exception as e:
            logger.error("[공시] 수집 실패: %s", e)
            return {"disclosures": [], "all_count": 0, "major_count": 0}

    def _build_analysis_prompt(self, data: dict) -> str:
        disc_text = "\n".join(
            f"- [{d.get('corp_name', '?')}] {d.get('report_nm', '')} ({d.get('rcept_dt', '')})"
            for d in data.get("disclosures", [])
        )
        return (
            f"오늘 주요 공시 {data.get('major_count', 0)}건 "
            f"(전체 {data.get('all_count', 0)}건 중):\n\n"
            f"{disc_text or '주요 공시 없음'}\n\n"
            "위 공시를 분석해서:\n"
            "1. 주가 영향이 큰 공시 TOP 5\n"
            "2. 각 공시의 호재/악재/중립 판단 및 근거\n"
            "3. 관련 종목 매매 시사점\n"
            "을 정리해줘."
        )
