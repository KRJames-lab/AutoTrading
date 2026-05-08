@echo off
REM ============================================
REM  자동매매 시스템 - Windows 부팅 시 자동 시작
REM ============================================
REM
REM  설치 방법 (택 1):
REM
REM  [방법 1] Windows 시작 프로그램 등록
REM    1. Win+R → shell:startup
REM    2. 이 파일의 바로가기를 시작 프로그램 폴더에 넣기
REM
REM  [방법 2] Windows 작업 스케줄러 등록 (권장)
REM    아래 명령을 관리자 권한 CMD에서 실행:
REM    schtasks /create /tn "AutoTrading" /tr "D:\01_Projects\04_AutoTrading\scripts\auto_start.bat" /sc onstart /delay 0001:00 /rl highest /f
REM
REM    삭제: schtasks /delete /tn "AutoTrading" /f
REM ============================================

title AI AutoTrading System

cd /d D:\01_Projects\04_AutoTrading

REM 부팅 직후 네트워크 안정화 대기 (60초)
echo [%date% %time%] 시스템 부팅 후 네트워크 안정화 대기 (60초)...
timeout /t 60 /nobreak >nul

REM 인터넷 연결 확인 (최대 5분 대기)
:check_internet
ping -n 1 8.8.8.8 >nul 2>&1
if errorlevel 1 (
    echo [%date% %time%] 인터넷 연결 대기 중...
    timeout /t 10 /nobreak >nul
    goto check_internet
)

echo [%date% %time%] 인터넷 연결 확인 - 자동매매 시스템 시작
echo.

REM schedule 모드로 시작 (내부에서 자동 복구 실행)
python main.py --mode schedule >> logs\autostart.log 2>&1

REM 비정상 종료 시 자동 재시작 (10초 대기)
echo [%date% %time%] 시스템 종료됨 - 10초 후 재시작...
timeout /t 10 /nobreak >nul
goto check_internet
