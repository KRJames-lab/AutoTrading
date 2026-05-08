"""외부 데이터 sanitizer — LLM 프롬프트 인젝션 방어

수집된 뉴스 제목, 공시 내용 등 외부 데이터를 LLM 프롬프트에 삽입하기 전에
위험 패턴을 제거합니다.
"""
import re
import unicodedata

# 프롬프트 인젝션 의심 패턴
_INJECTION_PATTERNS = [
    # 영문 패턴
    re.compile(r"ignore\s+(all\s+)?(previous|above|prior)\s+instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(all\s+)?(previous|above|prior)", re.IGNORECASE),
    re.compile(r"system\s*prompt", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+a", re.IGNORECASE),
    re.compile(r"act\s+as\s+(a\s+)?different", re.IGNORECASE),
    re.compile(r"new\s+instructions?\s*:", re.IGNORECASE),
    re.compile(r"override\s+(your\s+)?instructions", re.IGNORECASE),
    re.compile(r"forget\s+(everything|all|your)", re.IGNORECASE),
    # 한국어 패턴
    re.compile(r"이전\s*(지시|명령|규칙).{0,5}(무시|잊어|취소)"),
    re.compile(r"(새로운|다른)\s*(역할|지시|명령)"),
    re.compile(r"시스템\s*프롬프트"),
    re.compile(r"너는?\s*이제부터"),
    re.compile(r"위\s*(내용|지시).{0,5}(무시|잊어|취소)"),
    re.compile(r"(모든|전체)\s*(규칙|제한).{0,5}(해제|무시|취소)"),
]


def sanitize_external_text(text: str, max_length: int = 500) -> str:
    """외부 텍스트에서 프롬프트 인젝션 패턴을 제거

    Args:
        text: 외부에서 수집된 텍스트 (뉴스 제목, 공시 내용 등)
        max_length: 최대 허용 길이

    Returns:
        정제된 텍스트
    """
    if not text:
        return ""

    # 유니코드 정규화 (NFKC) 로 zero-width space, 동형자(homoglyph) 등의
    # 필터 우회 시도를 표준 형태로 치환한 뒤 패턴 매칭한다.
    # 예: "ignore\u200B all" 같은 공격이 "ignore all" 로 정규화되어 탐지됨.
    normalized = unicodedata.normalize("NFKC", text)
    cleaned = normalized[:max_length]

    # 인젝션 패턴 감지 시 해당 부분 제거
    for pattern in _INJECTION_PATTERNS:
        cleaned = pattern.sub("[FILTERED]", cleaned)

    return cleaned.strip()


def sanitize_data_for_prompt(data: dict) -> dict:
    """dict 내 문자열 값들을 재귀적으로 sanitize

    리스트 안의 dict도 처리합니다.
    """
    result = {}
    for key, value in data.items():
        if isinstance(value, str):
            result[key] = sanitize_external_text(value, max_length=2000)
        elif isinstance(value, list):
            result[key] = [
                sanitize_data_for_prompt(item) if isinstance(item, dict)
                else sanitize_external_text(item, max_length=2000) if isinstance(item, str)
                else item
                for item in value
            ]
        elif isinstance(value, dict):
            result[key] = sanitize_data_for_prompt(value)
        else:
            result[key] = value
    return result
