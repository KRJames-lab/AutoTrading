"""Claude CLI 실행 진단 스크립트 — 별도 터미널에서 실행"""
import os
import shutil
import subprocess
import sys


def main():
    print(f"=== Claude CLI 진단 ===")
    print(f"Python: {sys.executable}")
    print(f"CWD: {os.getcwd()}")
    print()

    # 1. PATH 확인
    path_entries = os.environ.get("PATH", "").split(";")
    claude_in_path = [e for e in path_entries if ".local" in e.lower() and "bin" in e.lower()]
    print(f"[1] PATH에 .local\\bin 포함: {bool(claude_in_path)}")
    for e in claude_in_path:
        print(f"    → {e}")
    print()

    # 2. shutil.which 확인
    which_result = shutil.which("claude")
    print(f"[2] shutil.which('claude'): {which_result}")
    if which_result:
        print(f"    파일 존재: {os.path.isfile(which_result)}")
        print(f"    파일 크기: {os.path.getsize(which_result):,} bytes")
        print(f"    실행 가능: {os.access(which_result, os.X_OK)}")
    print()

    # 3. 직접 경로 확인
    home = os.path.expanduser("~")
    direct_path = os.path.join(home, ".local", "bin", "claude.exe")
    print(f"[3] 직접 경로 확인: {direct_path}")
    print(f"    파일 존재: {os.path.isfile(direct_path)}")
    print()

    # 4. --version 테스트
    test_path = which_result or direct_path
    print(f"[4] subprocess.run --version 테스트 (경로: {test_path})")
    try:
        result = subprocess.run(
            [test_path, "--version"],
            capture_output=True, text=True, timeout=10,
        )
        print(f"    성공! 버전: {result.stdout.strip()}")
    except Exception as e:
        print(f"    실패: {type(e).__name__}: {e}")
    print()

    # 5. -p 테스트 (cwd 없이)
    print(f"[5] subprocess.run -p 테스트 (cwd 없음)")
    try:
        result = subprocess.run(
            [test_path, "-p", "say ok", "--model", "haiku", "--output-format", "text"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30,
        )
        print(f"    Return code: {result.returncode}")
        print(f"    Stdout: {result.stdout[:100]}")
        if result.stderr:
            print(f"    Stderr: {result.stderr[:200]}")
    except Exception as e:
        print(f"    실패: {type(e).__name__}: {e}")
    print()

    # 6. -p 테스트 (cwd 포함)
    cwd = r"D:\01_Projects\04_AutoTrading"
    print(f"[6] subprocess.run -p 테스트 (cwd={cwd})")
    try:
        result = subprocess.run(
            [test_path, "-p", "say ok", "--model", "haiku", "--output-format", "text"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=cwd, timeout=30,
        )
        print(f"    Return code: {result.returncode}")
        print(f"    Stdout: {result.stdout[:100]}")
        if result.stderr:
            print(f"    Stderr: {result.stderr[:200]}")
    except Exception as e:
        print(f"    실패: {type(e).__name__}: {e}")
    print()

    print("=== 진단 완료 ===")


if __name__ == "__main__":
    main()
