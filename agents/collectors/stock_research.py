"""종목별 맞춤 조사 에이전트 - 보유 종목 + 관심 종목 개별 조사"""
import logging

from agents.base import AgentResult, CollectorAgent
from core.claude_client import ClaudeClient
from core.database import Database
from services.dart_api import DARTApiService
from services.naver_news import NaverNewsService

logger = logging.getLogger(__name__)


class StockResearchAgent(CollectorAgent):
    """보유 종목 및 관심 종목에 대한 개별 맞춤 조사

    시장 전체 뉴스에서 놓칠 수 있는 종목별 정보를 보완한다.
    """

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)
        self._dart = DARTApiService()
        self._naver = NaverNewsService()

    @property
    def name(self) -> str:
        return "종목조사 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 종목 리서치 전문가야. "
            "각 종목에 대해 수집된 뉴스, 공시, 가격 데이터를 분석해서 "
            "매수/매도/홀드 의견을 제시해. "
            "특히 보유 종목의 리스크 요인과 모멘텀 변화를 주의 깊게 분석해."
        )

    def collect(self) -> dict:
        """보유 종목에 대한 개별 조사 (저녁 수집용, 현재 미사용)"""
        portfolio = self._db.get_portfolio()
        research = {}
        for holding in portfolio:
            code = holding.get("stock_code", "")
            name = holding.get("stock_name", code)
            if not code:
                continue
            logger.info("[종목조사] %s (%s) 조사 시작", name, code)
            research[code] = self._research_stock(code, name, is_holding=True)
        return {
            "stock_research": research,
            "holding_count": len(portfolio),
            "researched_count": len(research),
        }

    def research_candidates(self, candidates: list[dict]) -> dict:
        """테마 발굴 후보 종목 + 보유 종목 조사 (전략 파이프라인 내에서 호출)

        Args:
            candidates: [{stock_code, stock_name}, ...] 테마 발굴에서 나온 후보

        Returns:
            {stock_code: {stock_name, is_holding, disclosures, news}} 맵
        """
        portfolio = self._db.get_portfolio()
        holding_codes = {h.get("stock_code") for h in portfolio if h.get("stock_code")}

        # 후보 + 보유 종목 합치기 (중복 제거)
        targets = {}
        for c in candidates:
            code = c.get("stock_code", "")
            if code:
                targets[code] = c.get("stock_name", code)
        for h in portfolio:
            code = h.get("stock_code", "")
            if code:
                targets[code] = h.get("stock_name", code)

        # DART 공시 1회 조회 후 종목별 필터 (API 중복 호출 방지)
        all_disclosures = self._dart.get_recent_disclosures(days=7, page_count=300)
        logger.info("[종목조사] DART 공시 %d건 일괄 조회 완료", len(all_disclosures))

        research = {}
        for code, name in targets.items():
            is_holding = code in holding_codes
            logger.info("[종목조사] %s (%s) 조사%s", name, code, " [보유]" if is_holding else "")
            research[code] = self._research_stock(
                code, name, is_holding=is_holding, all_disclosures=all_disclosures,
            )

        logger.info("[종목조사] 완료: %d종목 (후보 %d + 보유 %d)",
                    len(research), len(research) - len(holding_codes & targets.keys()),
                    len(holding_codes & targets.keys()))
        return research

    def _research_stock(
        self, code: str, name: str, is_holding: bool = False,
        all_disclosures: list[dict] | None = None,
    ) -> dict:
        """개별 종목 조사"""
        result = {
            "stock_code": code,
            "stock_name": name,
            "is_holding": is_holding,
        }

        # 1. DART 공시 (캐싱된 전체 목록에서 필터)
        if all_disclosures is not None:
            matched = [d for d in all_disclosures if name in d.get("corp_name", "")]
        else:
            matched = self._dart.search_disclosure(name, days=7)
        result["disclosures"] = [
            {"title": d.get("report_nm", ""), "date": d.get("rcept_dt", "")}
            for d in matched[:10]
        ]
        logger.info("[종목조사] %s DART 공시 %d건", name, len(result["disclosures"]))

        # 2. 네이버 검색 API 뉴스
        try:
            news = self._naver.search_news(name, display=10)
            result["news"] = [
                {
                    "title": n["title"],
                    "date": n.get("pubDate", ""),
                    "source": "네이버 뉴스",
                }
                for n in news
            ]
            logger.info("[종목조사] %s 뉴스 %d건", name, len(result["news"]))
        except Exception as e:
            logger.warning("[종목조사] %s 뉴스 실패: %s", name, e)
            result["news"] = []

        return result

    def _build_analysis_prompt(self, data: dict) -> str:
        research = data.get("stock_research", {})

        if not research:
            return "보유 종목이 없어서 종목별 조사 대상이 없습니다."

        sections = []
        for code, info in research.items():
            name = info.get("stock_name", code)
            holding = "보유 중" if info.get("is_holding") else "관심 종목"

            disc_text = "\n".join(
                f"    - [{d.get('date', '')}] {d.get('title', '')}"
                for d in info.get("disclosures", [])
            ) or "    없음"

            news_text = "\n".join(
                f"    - {n.get('title', '')}"
                for n in info.get("news", [])
            ) or "    없음"

            sections.append(
                f"### {name} ({code}) [{holding}]\n"
                f"  공시:\n{disc_text}\n"
                f"  뉴스:\n{news_text}"
            )

        return (
            f"종목별 맞춤 조사 결과 ({data.get('researched_count', 0)}종목):\n\n"
            f"{'\\n\\n'.join(sections)}\n\n"
            "각 종목에 대해:\n"
            "1. 주요 이슈 요약\n"
            "2. 호재/악재 판단\n"
            "3. 매수/매도/홀드 의견 및 근거\n"
            "을 정리해줘."
        )
