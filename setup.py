"""자동매매 시스템 초기 설정 스크립트

최초 1회만 실행하면 됩니다:
    python setup.py
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent


def main():
    print("=== AI 자동매매 시스템 초기 설정 ===\n")

    # 1. Python 패키지 설치
    print("[1/5] Python 패키지 설치...")
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt"), "-q"],
        check=True,
    )
    print("  OK\n")

    # 2. Playwright 브라우저 설치
    print("[2/5] Playwright 브라우저 설치 (Chromium)...")
    subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        check=True,
    )
    print("  OK\n")

    # 3. 디렉토리 생성
    print("[3/5] 디렉토리 생성...")
    for d in ["data", "reports", "logs"]:
        (BASE_DIR / d).mkdir(exist_ok=True)
        print(f"  {d}/")
    print()

    # 4. .env 파일
    env_file = BASE_DIR / ".env"
    env_example = BASE_DIR / ".env.example"
    if not env_file.exists() and env_example.exists():
        shutil.copy(env_example, env_file)
        print("[4/5] .env 파일 생성됨 - API 키를 입력해주세요:")
        print(f"  파일 위치: {env_file}")
    elif env_file.exists():
        print("[4/5] .env 파일 이미 존재")
    else:
        print("[4/5] .env.example 없음 - 건너뜀")
    print()

    # 5. Claude Code 연결 테스트
    print("[5/5] Claude Code CLI 연결 테스트...")
    claude_path = shutil.which("claude")
    if claude_path:
        print(f"  Claude CLI 경로: {claude_path}")
        result = subprocess.run(
            ["claude", "-p", "Say OK", "--output-format", "text"],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0:
            print(f"  응답: {result.stdout.strip()[:50]}")
            print("  연결 성공!")
        else:
            print(f"  연결 실패: {result.stderr}")
    else:
        print("  WARNING: claude CLI를 찾을 수 없습니다.")
        print("  Claude Code가 설치되어 있는지 확인해주세요.")
    print()

    print("=== 설정 완료 ===")
    print()
    print("실행 방법:")
    print(f"  테스트:   python {BASE_DIR / 'main.py'} --mode test")
    print(f"  1회 실행: python {BASE_DIR / 'main.py'} --mode once")
    print(f"  자동 운영: python {BASE_DIR / 'main.py'} --mode schedule")


if __name__ == "__main__":
    main()
