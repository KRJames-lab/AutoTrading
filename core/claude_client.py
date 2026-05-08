"""Claude Code CLI 래퍼 - 에이전트 두뇌 + 감사 로깅 + 네트워크 복원력"""
import json
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from core.retry import check_internet, wait_for_internet


@dataclass(frozen=True)
class ClaudeResponse:
    """Claude CLI 응답"""
    content: str
    success: bool
    error: str = ""
    duration_ms: int = 0


class ClaudeClient:
    """Claude Code CLI를 통한 LLM 호출 (감사 로깅 포함)"""

    def __init__(self, working_dir: str | None = None, audit_logger=None):
        self._working_dir = working_dir or str(Path.cwd())
        self._audit = audit_logger  # AuditLogger 인스턴스 (선택)
        self._caller_local = threading.local()  # 스레드별 호출자 이름
        # Claude CLI 절대경로 (PATH 문제 방지)
        self._claude_path = self._find_claude_path()

    def set_caller(self, agent_name: str):
        """현재 호출 에이전트 이름 설정 (감사 로깅용, 스레드 안전)"""
        self._caller_local.name = agent_name

    @property
    def _caller_name(self) -> str:
        return getattr(self._caller_local, "name", "")

    def _find_claude_path(self) -> str:
        """Claude CLI 절대경로 탐색"""
        import shutil
        path = shutil.which("claude")
        if path:
            return path
        # Windows 기본 설치 경로
        home = Path.home()
        for candidate in [
            home / ".local" / "bin" / "claude.EXE",
            home / ".local" / "bin" / "claude",
            home / "AppData" / "Local" / "Programs" / "claude" / "claude.exe",
        ]:
            if candidate.exists():
                return str(candidate)
        return "claude"  # fallback

    def ask(
        self,
        prompt: str,
        model: str = "sonnet",
        system_prompt: str = "",
        output_format: str = "text",
        max_retries: int = 3,
    ) -> ClaudeResponse:
        """Claude Code CLI에 프롬프트를 보내고 응답을 받는다.

        네트워크 오류 시 자동으로 인터넷 복구를 대기한 후 재시도합니다.
        """
        last_error = ""

        for attempt in range(max_retries + 1):
            if attempt > 0:
                import logging
                _logger = logging.getLogger(__name__)

                if self._is_cli_timeout(last_error):
                    # CLI 타임아웃: 인터넷은 정상, 짧은 대기 후 즉시 재시도
                    _logger.warning(
                        "[Claude] 재시도 %d/%d - CLI 타임아웃, 즉시 재시도",
                        attempt, max_retries,
                    )
                    time.sleep(5.0)
                else:
                    # 네트워크 에러: 인터넷 복구 대기 후 재시도
                    _logger.warning(
                        "[Claude] 재시도 %d/%d - 인터넷 연결 확인 중...",
                        attempt, max_retries,
                    )
                    if not wait_for_internet(
                        check_interval=10, max_wait=300,
                    ):
                        last_error = "인터넷 연결 복구 실패"
                        break

                    # 지수 백오프 대기
                    delay = min(5.0 * (2 ** (attempt - 1)), 60.0)
                    time.sleep(delay)

            response = self._try_ask(
                prompt, model, system_prompt, output_format,
            )

            # 성공이면 즉시 반환
            if response.success:
                return response

            # CLI 타임아웃 또는 네트워크 오류 → 재시도
            if self._is_cli_timeout(response.error) or self._is_network_error(response.error):
                last_error = response.error
                continue

            # 그 외 오류 → 재시도 없이 반환
            return response

        return ClaudeResponse(
            content="",
            success=False,
            error=f"최대 재시도 초과: {last_error}",
            duration_ms=0,
        )

    def _is_cli_timeout(self, error: str) -> bool:
        """Claude CLI 자체 타임아웃인지 판별 (네트워크 에러와 구분)"""
        return "claude cli timeout" in error.lower()

    def _is_network_error(self, error: str) -> bool:
        """오류 메시지가 네트워크 관련인지 판별

        CLI 타임아웃(응답 자체가 느린 경우)은 네트워크 에러와 구분합니다.
        네트워크 에러 → 인터넷 복구 대기 후 재시도
        CLI 타임아웃 → 즉시 재시도 (인터넷은 정상)
        """
        # CLI 타임아웃은 네트워크 에러가 아님
        if self._is_cli_timeout(error):
            return False

        network_keywords = [
            "timeout", "timed out", "connection",
            "network", "unreachable", "refused",
            "reset by peer", "broken pipe",
            "getaddrinfo", "name resolution",
            "ssl", "eof", "econnreset",
        ]
        error_lower = error.lower()
        return any(kw in error_lower for kw in network_keywords)

    def _try_ask(
        self,
        prompt: str,
        model: str,
        system_prompt: str,
        output_format: str,
    ) -> ClaudeResponse:
        """단일 CLI 호출 시도 (stdin 파이프로 프롬프트 전달)

        Windows 커맨드라인 길이 제한(32K)을 우회하기 위해
        프롬프트를 커맨드라인 인수 대신 stdin으로 전달합니다.
        """
        import logging
        _logger = logging.getLogger(__name__)

        # -p 플래그만 사용 (프롬프트는 stdin으로 전달)
        cmd = [
            self._claude_path,
            "-p",
            "--model", model,
            "--output-format", output_format,
        ]

        if system_prompt:
            cmd.extend(["--system-prompt", system_prompt])

        start_time = time.time()

        try:
            result = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=self._working_dir,
                timeout=600,
            )

            duration_ms = int((time.time() - start_time) * 1000)

            if result.returncode != 0:
                error = result.stderr or f"Exit code: {result.returncode}"
                self._log_audit(model, system_prompt, prompt, "", False, duration_ms, error)
                return ClaudeResponse(
                    content="", success=False, error=error, duration_ms=duration_ms,
                )

            content = result.stdout.strip()
            self._log_audit(model, system_prompt, prompt, content, True, duration_ms)
            return ClaudeResponse(content=content, success=True, duration_ms=duration_ms)

        except subprocess.TimeoutExpired:
            duration_ms = int((time.time() - start_time) * 1000)
            error = "Claude CLI timeout (600s)"
            self._log_audit(model, system_prompt, prompt, "", False, duration_ms, error)
            return ClaudeResponse(content="", success=False, error=error, duration_ms=duration_ms)

        except OSError as e:
            duration_ms = int((time.time() - start_time) * 1000)
            error = f"claude CLI 실행 실패: {e}"
            _logger.error("[Claude] OSError: %s (경로: %s)", e, self._claude_path)
            self._log_audit(model, system_prompt, prompt, "", False, duration_ms, error)
            return ClaudeResponse(content="", success=False, error=error)

    def ask_json(
        self,
        prompt: str,
        model: str = "sonnet",
        system_prompt: str = "",
        required_fields: list[str] | None = None,
    ) -> dict:
        """JSON 형식으로 응답을 받는다.

        Args:
            required_fields: 필수 필드 목록. 누락 시 error dict 반환.
        """
        json_prompt = (
            f"{prompt}\n\n"
            "반드시 유효한 JSON 형식으로만 응답해. "
            "다른 텍스트 없이 JSON만 출력해."
        )
        response = self.ask(
            prompt=json_prompt,
            model=model,
            system_prompt=system_prompt,
            output_format="text",
        )

        if not response.success:
            return {"error": response.error}

        try:
            parsed = json.loads(response.content)
            # LLM이 JSON 배열을 반환할 수 있음 - dict로 래핑
            if isinstance(parsed, list):
                result = {"items": parsed}
            elif isinstance(parsed, dict):
                result = parsed
            else:
                result = {"value": parsed}
        except json.JSONDecodeError:
            content = response.content
            start = content.find("{")
            end = content.rfind("}") + 1
            if start != -1 and end > start:
                try:
                    result = json.loads(content[start:end])
                except json.JSONDecodeError:
                    return {"error": "JSON parsing failed", "raw": content}
            else:
                return {"error": "JSON parsing failed", "raw": content}

        # 필수 필드 검증
        if required_fields and "error" not in result:
            missing = [f for f in required_fields if f not in result]
            if missing:
                import logging
                logging.getLogger(__name__).warning(
                    "[Claude] JSON 필수 필드 누락: %s (받은 키: %s)",
                    missing, list(result.keys()),
                )
                return {"error": f"필수 필드 누락: {missing}", "partial": result}

        return result

    def _log_audit(
        self,
        model: str,
        system_prompt: str,
        user_prompt: str,
        response: str,
        success: bool,
        duration_ms: int = 0,
        error: str = "",
    ):
        """감사 로그 기록 (AuditLogger가 있을 때만)"""
        if self._audit is None:
            return
        try:
            self._audit.log(
                agent_name=self._caller_name or "unknown",
                model=model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                response=response,
                success=success,
                duration_ms=duration_ms,
                error=error,
            )
        except Exception:
            pass  # 감사 로깅 실패가 매매를 막으면 안 됨
