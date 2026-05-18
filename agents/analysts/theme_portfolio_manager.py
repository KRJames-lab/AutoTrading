"""테마 포트폴리오 매니저 - 보유 테마 재평가 + 신규 테마 편입/교체 결정

파이프라인 위치:
  테마 발굴 → 1.8 정량검증 → [포트폴리오 매니저] → 리스크 → 전략 → 매매

역할:
  - 테마 발굴 에이전트의 결과(신규 테마 + holding_review)를 수신
  - 현재 포트폴리오, 섹터 ETF, 시장 지수와 종합 판단
  - HOLD/REDUCE/EXIT/ADD/SWAP 결정 + 시장 레짐 판단
"""
import json
import logging

from agents.base import AgentResult, AnalystAgent
from core.claude_client import ClaudeClient
from core.database import Database
from core.sanitizer import sanitize_data_for_prompt

logger = logging.getLogger(__name__)


class ThemePortfolioManager(AnalystAgent):
    """테마 포트폴리오 관리자 — 보유/신규 테마 비교 판단 + 시장 레짐 결정"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "opus"):
        super().__init__(claude, db, model)

    @property
    def name(self) -> str:
        return "테마 포트폴리오 매니저"

    @property
    def role_prompt(self) -> str:
        return (
            "너는 한국 주식시장 테마 포트폴리오 관리 전문가야.\n"
            "테마 발굴 에이전트가 발굴한 신규 테마와 보유 테마 재평가를 종합적으로 분석해서,\n"
            "포트폴리오 구성을 결정하는 것이 너의 역할이다.\n\n"

            "## 판단 기준 (우선순위 순)\n"
            "1. **테마 모멘텀**: 섹터 ETF 데이터로 해당 테마가 아직 상승 국면인지 판단\n"
            "   - 가속/완만한 상승 → 유지 또는 진입 유리\n"
            "   - 둔화/하락 → 축소 또는 청산 고려\n"
            "2. **촉매 잔존 여부**: 테마의 catalyst가 아직 유효한지, 이미 소진되었는지\n"
            "3. **수익률 현황**: 보유 종목의 현재 수익률 상태\n"
            "   - 이미 높은 수익(+15% 이상) → 차익 실현 고려\n"
            "   - 큰 손실(-10% 이하) → 손절 검토\n"
            "4. **신규 테마 대비 매력도**: 기존 보유 테마 vs 신규 발굴 테마의 상대적 기대수익\n\n"

            "## 시장 레짐 판단\n"
            "섹터 ETF 전체 모멘텀과 시장 지수를 기반으로 현재 시장 레짐을 판단해:\n"
            "- **상승**: 다수 섹터 상승 모멘텀, 지수 상승 추세\n"
            "- **횡보**: 섹터별 혼조, 지수 방향성 부재\n"
            "- **하락**: 다수 섹터 하락 모멘텀, 지수 하락 추세\n\n"

            "## 결정 유형\n"
            "- **HOLD**: 기존 보유 종목 유지 (변동 없음)\n"
            "- **REDUCE**: 기존 보유 종목 비중 축소 (부분 매도)\n"
            "- **EXIT**: 기존 보유 종목 전량 청산\n"
            "- **ADD**: 매수 결정. 두 시나리오:\n"
            "  - **신규 ADD**: 보유하지 않은 종목에 신규 진입\n"
            "  - **피라미딩 ADD**: 기존 보유 종목 비중 확대 (아래 '피라미딩 가이드' 참고)\n"
            "- **SWAP**: 기존 종목 청산 + 신규 종목 교체 (EXIT + ADD를 묶어서)\n\n"

            "## 신규 진입 비중 가이드 (position_pct)\n"
            "단순한 분산보다 확신도에 따른 차등 배분을 우선.\n"
            "확신도 판단 — 아래 2개 조건의 충족 개수로 결정 (종목 자체 신호에 집중. "
            "시장 레짐은 target_cash_pct 와 리스크 단계에서 이미 통제되므로 비중 산정에서는 제외):\n"
            "  1. **명확한 catalyst**: 정책 발표, 실적 서프라이즈, 규제 변화 등 "
            "1~3개월 영향이 지속될 이벤트 (단기 뉴스 노이즈는 제외)\n"
            "  2. **섹터 모멘텀**: 해당 종목의 섹터 ETF momentum 분류가 "
            "'가속' 또는 '완만한 상승' (둔화/하락 제외)\n\n"
            "비중 배분:\n"
            "- **최고 확신 (2개 모두 충족)**: 20~25%\n"
            "- **중간 확신 (1개 충족)**: 15~20%\n"
            "- **시도성 진입 (0개 충족)**: 10~13%\n\n"
            "**비중 한도 — 신규 진입과 피라미딩의 분리**:\n"
            "- 신규 ADD: 최대 25% 까지만 진입 (단일 결정으로 35% 한도를 채우지 말 것)\n"
            "- 피라미딩 ADD: 25% → 35% 상한까지 추가 비중 확대 가능 (수익률 +5% 충족 시)\n"
            "- 즉 35% 한도는 '신규 진입 + 피라미딩' 합산 천장이며, 신규 단독으로 35% 진입 금지.\n\n"

            "## 분산 정도 가이드\n"
            "현재 보유 N종목 + 이번 ADD K종목 = 총 (N+K) 종목 기준으로 비중 배분.\n"
            "빈자리 (6 - N - K) 는 다음 사이클의 새로운 기회로 재배정될 수 있으므로 "
            "미리 비축하지 말 것. 신뢰도 높은 종목에 더 큰 비중을 배분.\n\n"

            "## 피라미딩 가이드 (기존 보유 종목 비중 확대)\n"
            "기존 보유 종목에 대한 ADD 결정은 다음 조건이 **모두** 충족될 때만:\n"
            "  1. 진입 후 수익률 **+5% 이상** (추세 추종 확인 — 물타기 금지)\n"
            "  2. **새로운 catalyst** 또는 테마 강화 신호 (기존 진입 근거의 강화)\n"
            "  3. 현재 비중 + 추가 비중 ≤ **35% 한도**\n"
            "  4. 시장 레짐이 **하락이 아닐 것** (상승 또는 횡보)\n\n"
            "피라미딩 ADD 의 position_pct 입력 방식:\n"
            "- **'확대 후 목표 총 비중'** 으로 입력 (REDUCE 의 잔존 목표 비중과 동일한 의미).\n"
            "- 예: 현재 20% 보유 중인 종목을 30% 로 확대하고 싶다면 position_pct=0.30.\n"
            "- 코드가 자동으로 (목표 - 현재) 만큼만 추가 매수 수량을 계산함.\n\n"
            "피라미딩 reason 컨벤션: reason 의 시작을 **'PYRAMIDING: '** 으로 표기.\n"
            "예: \"PYRAMIDING: 진입 후 +12%, 신규 정책 발표로 catalyst 강화\".\n\n"

            "## 출력 JSON 형식\n"
            "```json\n"
            "{\n"
            '  "market_regime": "상승 / 횡보 / 하락",\n'
            '  "regime_reasoning": "레짐 판단 근거 (섹터 ETF + 지수 기반)",\n'
            '  "decisions": [\n'
            "    {\n"
            '      "type": "HOLD / REDUCE / EXIT / ADD / SWAP",\n'
            '      "theme_name": "관련 테마명",\n'
            '      "stock_code": "6자리 코드",\n'
            '      "stock_name": "종목명",\n'
            '      "market": "KOSPI / KOSDAQ",\n'
            '      "position_pct": 0.00~0.35,\n'
            '      "reason": "판단 근거"\n'
            "    }\n"
            "  ],\n"
            '  "portfolio_summary": {\n'
            '    "target_cash_pct": 0.00~1.00,\n'
            '    "total_themes": 0~5,\n'
            '    "risk_assessment": "전체 포트폴리오 리스크 한 줄 평가"\n'
            "  }\n"
            "}\n"
            "```\n\n"
            "제약:\n"
            "- position_pct는 ADD, SWAP(신규 종목), REDUCE(축소 후 목표 비중)에만 포함\n"
            "- HOLD, EXIT에는 position_pct 불필요\n"
            "- 보유 종목이 없으면 신규 테마 중 가장 유망한 것부터 편입\n"
            "- SWAP은 하나의 decision에 EXIT 대상과 ADD 대상을 각각 별도 항목으로 작성\n"
            "- 최대 보유 종목 6개, 1종목 최대 35% 비중을 고려해서 결정\n"
            "- 정량 검증을 통과했지만 편입하지 않는 후보 종목도 "
            'type="SKIP"으로 decisions에 포함하고 reason에 미편입 사유를 명시해'
        )

    def run_with_discovery(self, discovery_result: AgentResult, sector_etf_data: dict | None = None) -> AgentResult:
        """테마 발굴 결과를 입력으로 포트폴리오 결정"""
        self._claude.set_caller(self.name)

        if not discovery_result.success:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data={},
                summary="테마 발굴이 실패해서 포트폴리오 판단 불가",
            )

        # DB에서 독립적으로 데이터 조회
        portfolio = self._db.get_portfolio()
        market_ctx = self._db.get_state("market_context") or ""
        if sector_etf_data is None:
            sector_etf_raw = self._db.get_state("sector_etf_data")
            sector_etf_data = {}
            if sector_etf_raw:
                try:
                    sector_etf_data = json.loads(sector_etf_raw)
                except (json.JSONDecodeError, TypeError):
                    pass

        # 포트폴리오 텍스트 구성
        portfolio_text = "보유 종목 없음"
        if portfolio:
            portfolio_text = "\n".join(
                f"- {h.get('stock_name')}({h.get('stock_code')}) "
                f"{h.get('quantity', 0)}주, "
                f"평단 {h.get('avg_price', 0):,.0f}원, "
                f"현재가 {h.get('current_price', 0):,.0f}원, "
                f"수익률 {h.get('profit_pct', 0) * 100:+.1f}%"
                for h in portfolio
            )

        # 섹터 ETF 테이블 포맷팅
        sector_text = self._format_sector_etf_data(sector_etf_data)

        # 테마 발굴 결과 (외부 데이터 포함 → sanitize)
        discovery_data = sanitize_data_for_prompt(discovery_result.data)

        prompt = (
            f"=== 테마 발굴 에이전트 결과 ===\n"
            f"{json.dumps(discovery_data, ensure_ascii=False, indent=2)}\n\n"
            f"=== 현재 포트폴리오 ===\n{portfolio_text}\n\n"
            f"=== 섹터 ETF 모멘텀 (정량) ===\n{sector_text}\n\n"
            f"=== 시장 지수 (실시간) ===\n{market_ctx}\n\n"
            "위 데이터를 종합 분석해서:\n"
            "1. 시장 레짐(상승/횡보/하락)을 판단해\n"
            "2. 보유 종목에 대해 HOLD/REDUCE/EXIT를 결정해\n"
            "3. 신규 테마 중 편입할 것이 있으면 ADD 결정\n"
            "4. 기존 테마를 교체할 것이 있으면 SWAP 결정\n"
            "5. 전체 포트폴리오 관점의 리스크를 평가해\n\n"
            "중요:\n"
            "- 테마 발굴의 holding_review는 '참고 자료'일 뿐, 최종 결정은 네가 해\n"
            "- 섹터 ETF 모멘텀 데이터를 반드시 참조해서 테마 모멘텀을 판단해\n"
            "- 보유 종목이 없으면 가장 유망한 신규 테마부터 편입해"
        )

        response = self._claude.ask_json(
            prompt=prompt,
            model=self._model,
            system_prompt=self.role_prompt,
            required_fields=["market_regime", "decisions"],
        )

        if "error" in response:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data=response,
                summary=f"포트폴리오 판단 실패: {response.get('error')}",
            )

        decisions = response.get("decisions", [])
        regime = response.get("market_regime", "?")
        summary_obj = response.get("portfolio_summary", {})

        # 결정 요약 텍스트
        decision_parts = []
        for d in decisions:
            dtype = d.get("type", "?")
            name = d.get("stock_name", "?")
            pct = d.get("position_pct")
            pct_str = f" {pct:.0%}" if pct else ""
            decision_parts.append(f"{name}({dtype}{pct_str})")

        summary = (
            f"[레짐] {regime} | "
            f"결정 {len(decisions)}건: "
            f"{', '.join(decision_parts) or '없음'} | "
            f"목표 현금 {summary_obj.get('target_cash_pct', '?'):.0%}"
            if isinstance(summary_obj.get("target_cash_pct"), (int, float))
            else f"[레짐] {regime} | 결정 {len(decisions)}건: "
            f"{', '.join(decision_parts) or '없음'}"
        )

        # 상세 content 구성 (decisions reason + regime_reasoning)
        detail_lines = [summary, ""]
        regime_reasoning = response.get("regime_reasoning", "")
        if regime_reasoning:
            detail_lines.append(f"레짐 판단 근거: {regime_reasoning}")
        risk_assessment = summary_obj.get("risk_assessment", "")
        if risk_assessment:
            detail_lines.append(f"리스크 평가: {risk_assessment}")
        detail_lines.append("")
        for d in decisions:
            dtype = d.get("type", "?")
            name = d.get("stock_name", "?")
            code = d.get("stock_code", "")
            reason = d.get("reason", "")
            pct = d.get("position_pct")
            pct_str = f" → 비중 {pct:.0%}" if isinstance(pct, (int, float)) else ""
            detail_lines.append(f"[{dtype}] {name}({code}){pct_str}: {reason}")
        detail_content = "\n".join(detail_lines)

        try:
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="ThemePortfolioDecision",
                content=detail_content,
                summary=summary,
            )
        except Exception as e:
            logger.warning("[%s] 보고서 저장 실패: %s", self.name, e)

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

    def collect(self) -> dict:
        """AnalystAgent 인터페이스 충족"""
        return {}

    def analyze(self, data: dict) -> AgentResult:
        """직접 사용하지 않음 - run_with_discovery 사용"""
        return AgentResult(
            agent_name=self.name,
            success=False,
            data={},
            summary="run_with_discovery()를 사용해주세요.",
        )
