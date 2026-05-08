"""종목 유니버스 관리 - 매매 후보 종목 풀

전략 에이전트에게 "이 종목들 중에서 골라"라고 범위를 제공한다.
유니버스가 없으면 LLM이 아는 종목만 추천 → 편향/환각 위험.
"""
import logging
from datetime import datetime, timedelta

from services.kis_api import KISApiService

logger = logging.getLogger(__name__)

# 대표 ETF (항상 유니버스에 포함)
CORE_ETFS = [
    {"code": "069500", "name": "KODEX 200", "type": "ETF"},
    {"code": "229200", "name": "KODEX 코스닥150", "type": "ETF"},
    {"code": "122630", "name": "KODEX 레버리지", "type": "ETF_LEVERAGE"},
    {"code": "252670", "name": "KODEX 200선물인버스2X", "type": "ETF_INVERSE"},
    {"code": "305720", "name": "KODEX 2차전지산업", "type": "ETF_SECTOR"},
    {"code": "091160", "name": "KODEX 반도체", "type": "ETF_SECTOR"},
    {"code": "266370", "name": "KODEX AI&로봇", "type": "ETF_SECTOR"},
]

# 시가총액 상위 대형주 (기본 유니버스)
LARGE_CAPS = [
    {"code": "005930", "name": "삼성전자", "sector": "반도체"},
    {"code": "000660", "name": "SK하이닉스", "sector": "반도체"},
    {"code": "005380", "name": "현대차", "sector": "자동차"},
    {"code": "000270", "name": "기아", "sector": "자동차"},
    {"code": "005490", "name": "POSCO홀딩스", "sector": "철강"},
    {"code": "035420", "name": "NAVER", "sector": "IT"},
    {"code": "035720", "name": "카카오", "sector": "IT"},
    {"code": "006400", "name": "삼성SDI", "sector": "2차전지"},
    {"code": "373220", "name": "LG에너지솔루션", "sector": "2차전지"},
    {"code": "051910", "name": "LG화학", "sector": "화학"},
    {"code": "055550", "name": "신한지주", "sector": "금융"},
    {"code": "105560", "name": "KB금융", "sector": "금융"},
    {"code": "003670", "name": "포스코퓨처엠", "sector": "2차전지"},
    {"code": "034730", "name": "SK", "sector": "지주"},
    {"code": "000810", "name": "삼성화재", "sector": "보험"},
    {"code": "012330", "name": "현대모비스", "sector": "자동차부품"},
    {"code": "066570", "name": "LG전자", "sector": "가전"},
    {"code": "028260", "name": "삼성물산", "sector": "건설"},
    {"code": "003550", "name": "LG", "sector": "지주"},
    {"code": "032830", "name": "삼성생명", "sector": "보험"},
    {"code": "207940", "name": "삼성바이오로직스", "sector": "바이오"},
    {"code": "068270", "name": "셀트리온", "sector": "바이오"},
    {"code": "009150", "name": "삼성전기", "sector": "전자부품"},
    {"code": "017670", "name": "SK텔레콤", "sector": "통신"},
    {"code": "030200", "name": "KT", "sector": "통신"},
    {"code": "086790", "name": "하나금융지주", "sector": "금융"},
    {"code": "010130", "name": "고려아연", "sector": "비철금속"},
    {"code": "018260", "name": "삼성에스디에스", "sector": "IT서비스"},
    {"code": "036570", "name": "엔씨소프트", "sector": "게임"},
    {"code": "259960", "name": "크래프톤", "sector": "게임"},
]


class StockUniverse:
    """매매 후보 종목 풀 관리"""

    def __init__(self, kis: KISApiService | None = None):
        self._kis = kis
        self._universe = []
        self._last_updated = None

    def get_universe(self) -> list[dict]:
        """현재 유니버스 반환 (대형주 + ETF)"""
        if not self._universe:
            self._build_default_universe()
        return self._universe

    def get_universe_codes(self) -> set[str]:
        """유니버스 종목코드 집합 (환각 검증용)"""
        return {s["code"] for s in self.get_universe()}

    def get_universe_text(self) -> str:
        """전략 에이전트 프롬프트에 넣을 유니버스 텍스트"""
        universe = self.get_universe()

        sectors = {}
        for stock in universe:
            sector = stock.get("sector") or stock.get("type", "기타")
            if sector not in sectors:
                sectors[sector] = []
            sectors[sector].append(stock)

        lines = ["## 매매 후보 종목 (이 중에서 선택할 것)\n"]
        for sector, stocks in sectors.items():
            names = ", ".join(f"{s['name']}({s['code']})" for s in stocks)
            lines.append(f"**{sector}**: {names}")

        lines.append(f"\n총 {len(universe)}종목")
        return "\n".join(lines)

    def _build_default_universe(self):
        """기본 유니버스 구성"""
        self._universe = LARGE_CAPS + CORE_ETFS
        self._last_updated = datetime.now()
        logger.info("[유니버스] 기본 유니버스 구성: %d종목", len(self._universe))
