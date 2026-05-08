# AutoTrading

AI 에이전트 기반 한국 주식 자동매매 시스템. Claude Code CLI를 LLM 두뇌로 사용해 1~3개월 중기 테마 투자를 실행합니다.

## 요구사항

- Windows 11 + PowerShell
- Python 3.10+
- [Claude Code CLI](https://docs.claude.com/claude-code) 설치
- 한국투자증권 OpenAPI 계정 (모의투자)

## 설치

```powershell
git clone https://github.com/KRJames-lab/AutoTrading.git
cd AutoTrading

# 가상환경 생성
python -m venv .venv

# 패키지 설치
.\.venv\Scripts\pip.exe install -r requirements.txt

# Playwright 브라우저 설치
.\.venv\Scripts\playwright.exe install chromium
```

## 환경 설정

`.env.example`을 `.env`로 복사한 뒤 실제 값을 입력합니다.

```powershell
copy .env.example .env
notepad .env
```

`.env`에 채워야 하는 값:

```
KIS_APP_KEY=한국투자증권_앱키
KIS_APP_SECRET=한국투자증권_앱시크릿
KIS_ACCOUNT_NO=계좌번호
DART_API_KEY=DART_OpenAPI_키
X_BEARER_TOKEN=X_Bearer_Token
```

## 실행

```powershell
.\.venv\Scripts\python.exe main.py --mode schedule
```

지원 모드:

| 모드 | 설명 |
|---|---|
| `schedule` | 자동 스케줄 (평일 23:00/07:30/08:10/.../16:00) — 기본값 |
| `once` | 1회 전체 사이클 실행 |
| `recover` | 정전/재시작 후 미완료 단계부터 복구 |
| `test` | Claude CLI + 인터넷 연결 확인 |
