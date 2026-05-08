"""에이전트 베이스 클래스"""
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

from core.claude_client import ClaudeClient
from core.database import Database
from core.sanitizer import sanitize_data_for_prompt

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentResult:
    """에이전트 실행 결과"""
    agent_name: str
    success: bool
    data: dict
    summary: str
    executive_summary: str = ""
    timestamp: str = ""

    def __post_init__(self):
        if not self.timestamp:
            object.__setattr__(
                self, "timestamp", datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            )


class BaseAgent(ABC):
    """모든 에이전트의 기반 클래스"""

    def __init__(self, claude: ClaudeClient, db: Database, model: str = "sonnet"):
        self._claude = claude
        self._db = db
        self._model = model
        self._logger = logging.getLogger(self.__class__.__name__)

    @property
    @abstractmethod
    def name(self) -> str:
        """에이전트 이름"""

    @property
    @abstractmethod
    def role_prompt(self) -> str:
        """에이전트 역할 정의 시스템 프롬프트"""

    @abstractmethod
    def collect(self) -> dict:
        """데이터 수집 (수집 에이전트) 또는 입력 데이터 준비"""

    @abstractmethod
    def analyze(self, data: dict) -> AgentResult:
        """Claude를 통한 분석 및 판단"""

    def run(self) -> AgentResult:
        """에이전트 실행 파이프라인: 수집 → 분석 → 저장"""
        self._logger.info("[%s] 실행 시작", self.name)

        # 감사 로깅용 호출자 설정
        self._claude.set_caller(self.name)

        try:
            raw_data = self.collect()
            result = self.analyze(raw_data)
        except Exception as e:
            self._logger.error("[%s] 실행 실패: %s", self.name, e)
            return AgentResult(
                agent_name=self.name,
                success=False,
                data={"error": str(e)},
                summary=f"에이전트 실행 실패: {e}",
            )

        # database.py 가이드: content 가 짧은 한 줄(<200자) 이면 summary 에도 같은 헤드라인,
        # 멀티라인 풍부 본문이면 summary 를 비워둬 downstream(theme_discoverer,
        # morning_report) 이 fallback(content[:500]) 으로 본문을 활용하게 한다.
        # CollectorAgent 의 result.summary 는 LLM 응답 전체(수천 자) 라 항상 풍부하므로
        # 여기에 짧은 executive_summary 를 채워 넣으면 fallback 이 무력화돼
        # 다음 단계 LLM 컨텍스트가 빈약해진다 (테마 발굴 → 정량 검증 전멸 회귀).
        content_text = result.summary or ""
        report_summary = (
            result.executive_summary
            if len(content_text) < 200 and result.executive_summary
            else None
        )

        try:
            self._db.save_agent_report(
                agent_name=self.name,
                report_type=self.__class__.__name__,
                content=result.summary,
                summary=report_summary,
            )
        except Exception as e:
            self._logger.warning("[%s] 보고서 저장 실패: %s", self.name, e)

        self._logger.info("[%s] 실행 완료 (성공=%s)", self.name, result.success)
        return result


class CollectorAgent(BaseAgent):
    """정보 수집 전용 에이전트 베이스"""

    def _has_meaningful_data(self, data: dict) -> bool:
        """수집 데이터에 실질적 내용이 있는지 판별

        모든 컬렉션 값(list, dict)이 비어있으면 False.
        하나라도 데이터가 있으면 True.
        """
        if not data:
            return False
        # 컬렉션 타입(list, dict) 값들만 추출
        collections = [
            v for v in data.values()
            if isinstance(v, (list, dict))
        ]
        # 컬렉션이 없으면 (스칼라만 있으면) 데이터 있음으로 간주
        if not collections:
            return True
        # 하나라도 비어있지 않은 컬렉션이 있으면 True
        return any(len(c) > 0 for c in collections)

    def analyze(self, data: dict) -> AgentResult:
        """수집된 데이터를 Claude로 분석/요약"""
        if not self._has_meaningful_data(data):
            return AgentResult(
                agent_name=self.name,
                success=False,
                data=data or {},
                summary="수집된 데이터 없음 (실질적 내용 부재)",
            )

        # 외부 데이터 sanitize (프롬프트 인젝션 방어)
        safe_data = sanitize_data_for_prompt(data)
        prompt = self._finalize_prompt(self._build_analysis_prompt(safe_data))
        response = self._claude.ask(
            prompt=prompt,
            model=self._model,
            system_prompt=self.role_prompt,
        )

        if not response.success:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data=data,
                summary=f"분석 실패: {response.error}",
            )

        exec_summary = self._extract_executive_summary(response.content)

        return AgentResult(
            agent_name=self.name,
            success=True,
            data={**data, "analysis": response.content},
            summary=response.content,
            executive_summary=exec_summary,
        )

    def _build_analysis_prompt(self, data: dict) -> str:
        """분석 프롬프트 생성 (서브클래스에서 오버라이드 가능)"""
        return f"다음 데이터를 분석하고 시장 영향을 평가해줘:\n\n{data}"

    def _finalize_prompt(self, prompt: str) -> str:
        """모든 분석 프롬프트에 핵심 요약 작성 지시 추가"""
        return (
            prompt + "\n\n"
            "중요: 응답 맨 처음에 '## 핵심 요약' 섹션을 3~5줄 이내 불릿(-)으로 작성하고, "
            "그 아래에 상세 분석을 작성해."
        )

    @staticmethod
    def _extract_executive_summary(content: str) -> str:
        """'## 핵심 요약' 섹션을 추출. 없으면 첫 5줄 반환."""
        match = re.search(
            r"^##(?!#)\s*핵심\s*요약\s*\n(.*?)(?=\n##|\Z)", content, re.DOTALL | re.MULTILINE,
        )
        if match:
            return match.group(1).strip()
        lines = [line for line in content.strip().split("\n") if line.strip()]
        return "\n".join(lines[:5])


class AnalystAgent(BaseAgent):
    """분석/판단 에이전트 베이스"""

    def collect(self) -> dict:
        """이전 에이전트들의 보고서를 DB에서 수집"""
        today = datetime.now().strftime("%Y-%m-%d")
        reports = self._db.get_latest_reports(date=today)
        return {"reports": reports, "date": today}
