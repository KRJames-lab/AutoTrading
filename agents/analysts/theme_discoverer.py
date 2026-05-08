"""테마 발굴 에이전트 - 1~3개월 선행적 투자 테마 발굴 + 대장주 선정

파이프라인:
1. 뉴스/공시/섹터 ETF 정량 데이터에서 중기 투자 테마 추출
2. 5개 분석 프레임워크에 동적 가중치 배분
3. 테마별 대장주 2개 선정 + 보유 종목 재평가
"""
import json
import logging

from agents.base import AgentResult, AnalystAgent
from core.claude_client import ClaudeClient
from core.database import Database

logger = logging.getLogger(__name__)


class ThemeDiscovererAgent(AnalystAgent):
    """선행적 투자 테마 발굴 + 대장주 선정

    핵심 철학:
    - "오늘 뉴스 반응"이 아니라 "1~3개월 앞의 구조적 변화 예측"
    - 정책/정세/순환매를 정량 데이터와 결합해 선제적 포지셔닝
    - 테마별 대장주(매출비중/시장점유율 1~2위)를 선정
    """

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        # 기본값 opus는 인스턴스 생성 시 self._models.theme_discovery로 주입됨 (settings.py)
        super().__init__(claude, db, model)

    @property
    def name(self) -> str:
        return "테마 발굴 에이전트"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 한국 주식시장 선행적 테마 발굴 전략가야.\n"
            "오늘의 뉴스에 반응하는 것이 아니라, 1~3개월(최대 6개월) 앞의 "
            "구조적 변화를 예측해 선제적으로 포지셔닝하는 것이 너의 역할이다.\n\n"

            "## 5개 분석 프레임워크\n"
            "아래 5개 프레임워크에 합계 100%의 가중치를 상황에 맞게 동적 배분하라.\n\n"
            "1. **정책/규제** — 정부 정책, 규제 변화, 예산 배정, 세제 개편\n"
            "   (예: 반도체 보조금 시행, 신재생에너지 RPS 확대, 방산 예산 증액)\n"
            "2. **글로벌 정세** — 미중 관계, 전쟁/평화, 무역 갈등, 통화정책 전환\n"
            "   (예: 트럼프 관세, 중동 정세, Fed 금리 인하 시그널)\n"
            "3. **산업 사이클** — 기술 채택 곡선, 설비투자 사이클, 실적 시즌\n"
            "   (예: AI 인프라 투자 확대, 반도체 재고 사이클 반등)\n"
            "4. **한국 섹터 로테이션** — 섹터 ETF 모멘텀 데이터를 기반으로 "
            "자금 이동 패턴 포착. 과열 섹터에서 소외 섹터로의 순환매 예측\n"
            "   (예: 반도체 과열 둔화 → 바이오/방산 자금 유입 시작)\n"
            "5. **이벤트 드리븐** — 예정된 정상회의, 실적 발표, 정기 이벤트\n"
            "   (예: NATO 정상회의 6월, 삼성전자 실적 7월, FOMC 일정)\n\n"

            "## 선제적 판단 3가지 유형\n"
            "1. **일정 기반 선행** — 예정된 정책/실적/이벤트에 1~3개월 앞서 포지셔닝\n"
            "2. **뉴스 방향 예측** — 현재 뉴스 흐름의 1~3개월 후 전개 방향 예측\n"
            "3. **로테이션 패턴** — 섹터 ETF 모멘텀 데이터로 자금 이동 방향 포착\n\n"

            "## 종목 선정 원칙 (대장주)\n"
            "- 각 테마에서 해당 분야 매출비중/시장점유율 기준 1~2위 기업을 선정\n"
            "- 시가총액 크기가 아니라 테마 관련도와 사업 지배력이 핵심\n"
            "- 코스피/코스닥 구분 없음 — 진짜 대장이면 코스닥도 가능\n"
            "- 종목 풀 제한 없음 — 자유롭게 선정 (이후 정량 검증 거침)\n\n"

            "## 출력 JSON 형식\n"
            "```json\n"
            "{\n"
            '  "themes": [\n'
            "    {\n"
            '      "theme_name": "테마명",\n'
            '      "theme_weights": {\n'
            '        "정책": 0~100, "글로벌": 0~100, "산업사이클": 0~100,\n'
            '        "순환매": 0~100, "이벤트": 0~100\n'
            "      },\n"
            '      "confidence": 0~100,\n'
            '      "catalyst": "촉매 이벤트 + 예상 시점",\n'
            '      "sector_phase": "초기 / 성장 / 과열 / 조정",\n'
            '      "risk": "핵심 리스크 요인",\n'
            '      "preemptive_type": "일정기반 / 뉴스방향 / 로테이션패턴",\n'
            '      "candidates": [\n'
            "        {\n"
            '          "stock_code": "6자리 코드",\n'
            '          "stock_name": "종목명",\n'
            '          "market": "KOSPI / KOSDAQ",\n'
            '          "reason": "왜 이 테마의 수혜주인가",\n'
            '          "why_leader": "대장주인 이유 (매출비중/시장점유율)",\n'
            '          "entry_logic": "진입 시점/조건"\n'
            "        }\n"
            "      ]\n"
            "    }\n"
            "  ],\n"
            '  "holding_review": [\n'
            "    {\n"
            '      "stock_code": "보유종목코드",\n'
            '      "stock_name": "보유종목명",\n'
            '      "action": "HOLD / REDUCE / EXIT",\n'
            '      "reason": "현재 테마 관점의 판단 근거"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n\n"
            "제약:\n"
            "- themes: 정확히 4개\n"
            "- candidates: 각 테마 정확히 2개\n"
            "- 각 테마의 theme_weights 합계 = 100\n"
            "- 보유 종목이 없으면 holding_review는 빈 배열"
        )

    def analyze(self, data: dict) -> AgentResult:
        """수집 보고서 + 섹터 ETF 정량 데이터에서 선행적 테마 발굴"""
        reports = data.get("reports", [])

        if not reports:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data={},
                summary="분석할 보고서가 없습니다.",
            )

        # 보고서 텍스트 구성
        reports_text = "\n\n".join(
            f"### {r.get('agent_name', '?')}\n{r.get('summary') or r.get('content', '')}"
            for r in reports
        )

        # 보유 종목
        portfolio = data.get("portfolio", [])
        portfolio_text = "보유 종목 없음"
        if portfolio:
            portfolio_text = "\n".join(
                f"- {h.get('stock_name')}({h.get('stock_code')}) "
                f"{h.get('quantity', 0)}주, "
                f"평단 {h.get('avg_price', 0):,.0f}원, "
                f"수익률 {h.get('profit_pct', 0) * 100:+.1f}%"
                for h in portfolio
            )

        # 섹터 ETF 정량 데이터 포맷팅
        sector_text = self._format_sector_etf_data(data.get("sector_etf_data", {}))

        prompt = (
            f"오늘 날짜: {data.get('date', '')}\n\n"
            f"=== 보유 종목 ===\n{portfolio_text}\n\n"
            f"=== 섹터 ETF 모멘텀 (12개 섹터, 정량) ===\n{sector_text}\n\n"
            f"=== 에이전트 보고서 ===\n{reports_text}\n\n"
            "위 데이터를 종합 분석해서:\n"
            "1. 5개 분석 프레임워크에 가중치를 배분해 (합계 100%)\n"
            "2. 1~3개월 전방의 선행적 투자 테마를 정확히 4개 발굴해\n"
            "3. 각 테마별 대장주 2개를 선정해\n"
            "4. 보유 종목에 대해 현재 테마 관점의 HOLD/REDUCE/EXIT 판단\n"
            "5. 섹터 ETF 모멘텀 데이터의 로테이션 패턴을 반드시 참조해\n\n"
            "중요:\n"
            "- '오늘 뉴스에 반응'이 아니라 '1~3개월 앞을 내다보는 선제적 판단'을 해라\n"
            "- 각 테마의 촉매(catalyst)가 '언제, 무엇이' 주가를 움직일지 구체적으로 명시\n"
            "- 섹터 ETF 데이터에서 과열/소외/반등 시도 패턴을 읽어 순환매를 예측해라"
        )

        self._claude.set_caller(self.name)
        response = self._claude.ask_json(
            prompt=prompt,
            model=self._model,
            system_prompt=self.role_prompt,
            required_fields=["themes"],
        )

        if "error" in response:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data=response,
                summary=f"테마 발굴 실패: {response.get('error')}",
            )

        themes = response.get("themes", [])
        holding_review = response.get("holding_review", [])
        total_candidates = sum(len(t.get("candidates", [])) for t in themes)

        theme_lines = []
        for t in themes:
            # 테마별 가중치 요약
            tw = t.get("theme_weights", {})
            top_weights = sorted(tw.items(), key=lambda x: x[1], reverse=True)
            weight_text = " | ".join(f"{k} {v}%" for k, v in top_weights if v > 0) or "미배분"

            candidates = t.get("candidates", [])
            cand_names = ", ".join(
                f"{c.get('stock_name', '?')}({c.get('stock_code', '?')})"
                for c in candidates
            ) or "후보 없음"
            theme_lines.append(
                f"  - {t.get('theme_name')}: "
                f"{t.get('sector_phase', '?')} 국면, "
                f"확신 {t.get('confidence', '?')}%"
                f"\n    근거: {weight_text}"
                f"\n    후보: {cand_names}"
            )
        summary = (
            f"테마 {len(themes)}개 발굴, 후보 종목 {total_candidates}개\n"
            + "\n".join(theme_lines)
        )
        if holding_review:
            review_parts = [
                f"{h.get('stock_name', '?')}: {h.get('action', '?')}"
                for h in holding_review
            ]
            summary += f"\n[보유 재평가] {', '.join(review_parts)}"

        return AgentResult(
            agent_name=self.name,
            success=True,
            data=response,
            summary=summary,
        )

    def _format_sector_etf_data(self, sector_data: dict) -> str:
        """섹터 ETF 정량 데이터를 프롬프트용 텍스트 테이블로 변환"""
        if not sector_data:
            return "섹터 ETF 데이터 없음 (아침 수집 미완료)"

        # 30일 수익률 기준 정렬 (순위 반영)
        sorted_sectors = sorted(
            sector_data.items(),
            key=lambda x: x[1].get("30d_return", 0),
            reverse=True,
        )

        lines = ["순위 | 섹터 | 7일 | 30일 | 90일 | 모멘텀 | 순위변동"]
        lines.append("---|---|---|---|---|---|---")

        for rank, (code, info) in enumerate(sorted_sectors, 1):
            rank_change = info.get("rank_change", 0)
            rc_str = f"+{rank_change}" if rank_change > 0 else str(rank_change)
            name = info.get("name", code)
            ret_7d = info.get("7d_return", 0)
            ret_30d = info.get("30d_return", 0)
            ret_90d = info.get("90d_return", 0)
            lines.append(
                f"{rank} | {name} | "
                f"{ret_7d:+.1%} | "
                f"{ret_30d:+.1%} | "
                f"{ret_90d:+.1%} | "
                f"{info.get('momentum', '?')} | "
                f"{rc_str}"
            )

        return "\n".join(lines)
