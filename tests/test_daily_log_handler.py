"""DailyFileHandler 단위 테스트 — 날짜 파일명 + 자정 자동 전환 + Archive 이동."""
import logging
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, r"D:/01_Projects/04_AutoTrading")

from main import DailyFileHandler


def _patch_now(monkeypatch, *, year, month, day, hour=10, minute=0):
    """main 모듈의 datetime.now() 를 고정값으로 모킹."""
    fixed = datetime(year, month, day, hour, minute, 0)

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr("main.datetime", FakeDatetime)


def _emit(handler, message):
    record = logging.LogRecord(
        "t", logging.INFO, "", 0, message, None, None,
    )
    handler.emit(record)
    handler.flush()


class TestDailyFileHandlerFilename:
    """활성 파일명에 오늘 날짜 포함 (사용자 명시 요구)."""

    def test_active_file_has_today_date(self, tmp_path, monkeypatch):
        _patch_now(monkeypatch, year=2026, month=5, day=14)
        handler = DailyFileHandler(tmp_path, keep_days=14)
        try:
            assert Path(handler.baseFilename).name == "trading_2026-05-14.log"
        finally:
            handler.close()

    def test_log_message_written_to_dated_file(self, tmp_path, monkeypatch):
        _patch_now(monkeypatch, year=2026, month=5, day=14)
        handler = DailyFileHandler(tmp_path, keep_days=14)
        handler.setFormatter(logging.Formatter("%(message)s"))
        try:
            _emit(handler, "hello")
            content = (tmp_path / "trading_2026-05-14.log").read_text(encoding="utf-8")
            assert "hello" in content
        finally:
            handler.close()


class TestDailyFileHandlerMidnightRotation:
    """자정 전환 시 다음 날 파일로 자동 전환."""

    def test_emit_after_midnight_creates_new_file(self, tmp_path, monkeypatch):
        _patch_now(monkeypatch, year=2026, month=5, day=14, hour=23, minute=59)
        handler = DailyFileHandler(tmp_path, keep_days=14)
        handler.setFormatter(logging.Formatter("%(message)s"))
        try:
            _emit(handler, "before midnight")

            _patch_now(monkeypatch, year=2026, month=5, day=15, hour=0, minute=0)
            _emit(handler, "after midnight")
        finally:
            handler.close()

        f1 = (tmp_path / "trading_2026-05-14.log").read_text(encoding="utf-8")
        f2 = (tmp_path / "trading_2026-05-15.log").read_text(encoding="utf-8")
        assert "before midnight" in f1
        assert "after midnight" not in f1, "5/14 파일에 5/15 로그가 섞임"
        assert "after midnight" in f2
        assert "before midnight" not in f2

    def test_no_rotation_within_same_day(self, tmp_path, monkeypatch):
        _patch_now(monkeypatch, year=2026, month=5, day=14, hour=10)
        handler = DailyFileHandler(tmp_path, keep_days=14)
        handler.setFormatter(logging.Formatter("%(message)s"))
        try:
            _emit(handler, "morning")
            _patch_now(monkeypatch, year=2026, month=5, day=14, hour=23)
            _emit(handler, "night")
        finally:
            handler.close()

        # 같은 날이면 한 파일에 누적, 다음 날 파일은 생성 안 됨
        content = (tmp_path / "trading_2026-05-14.log").read_text(encoding="utf-8")
        assert "morning" in content
        assert "night" in content
        assert not (tmp_path / "trading_2026-05-15.log").exists()


class TestDailyFileHandlerArchive:
    """keep_days 초과 파일은 Archive/ 로 이동 (삭제하지 않음)."""

    def test_old_files_moved_to_archive_on_rotation(self, tmp_path, monkeypatch):
        # 사전: 오래된 파일 + 최근 파일 미리 생성
        # 오늘 = 5/15, cutoff = 5/15 - 14일 = 5/1. 5/1 이전이 archive.
        old_file = tmp_path / "trading_2026-04-20.log"
        boundary_file = tmp_path / "trading_2026-05-01.log"  # 정확히 cutoff = 유지
        recent_file = tmp_path / "trading_2026-05-10.log"
        old_file.write_text("old", encoding="utf-8")
        boundary_file.write_text("boundary", encoding="utf-8")
        recent_file.write_text("recent", encoding="utf-8")

        # 5/14 23:59 시작 → 자정 전환 시 archive trigger
        _patch_now(monkeypatch, year=2026, month=5, day=14, hour=23, minute=59)
        handler = DailyFileHandler(tmp_path, keep_days=14)
        try:
            _patch_now(monkeypatch, year=2026, month=5, day=15, hour=0, minute=1)
            _emit(handler, "trigger")
        finally:
            handler.close()

        # old: archive 이동, boundary/recent: logs/ 유지
        assert not old_file.exists(), "오래된 파일이 logs/ 에 남음"
        assert (tmp_path / "Archive" / "trading_2026-04-20.log").exists(), (
            "Archive 로 이동 안 됨 — 사용자 요구는 삭제 말고 보존"
        )
        assert boundary_file.exists(), "cutoff 경계 파일이 잘못 이동됨"
        assert recent_file.exists()
        assert not (tmp_path / "Archive" / "trading_2026-05-10.log").exists()

    def test_legacy_trading_log_not_affected(self, tmp_path, monkeypatch):
        """레거시 trading.log (5.4MB 누적) 는 사용자가 보존 요구 — 패턴 매칭 차단."""
        legacy = tmp_path / "trading.log"
        legacy.write_text("legacy preserved", encoding="utf-8")

        _patch_now(monkeypatch, year=2026, month=5, day=14, hour=23, minute=59)
        handler = DailyFileHandler(tmp_path, keep_days=14)
        try:
            _patch_now(monkeypatch, year=2026, month=5, day=15, hour=0, minute=1)
            _emit(handler, "trigger")
        finally:
            handler.close()

        assert legacy.exists(), "legacy trading.log 가 영향받음"
        assert legacy.read_text(encoding="utf-8") == "legacy preserved"
        assert not (tmp_path / "Archive" / "trading.log").exists()

    def test_unparseable_filename_skipped(self, tmp_path, monkeypatch):
        """trading_BAD.log 처럼 날짜 파싱 실패 항목은 건너뜀 (예외 차단)."""
        bad = tmp_path / "trading_BAD.log"
        bad.write_text("malformed", encoding="utf-8")

        _patch_now(monkeypatch, year=2026, month=5, day=14, hour=23, minute=59)
        handler = DailyFileHandler(tmp_path, keep_days=14)
        try:
            _patch_now(monkeypatch, year=2026, month=5, day=15, hour=0, minute=1)
            _emit(handler, "trigger")
        finally:
            handler.close()

        # 파싱 실패한 파일은 logs/ 에 그대로, archive 시도 자체 안 함
        assert bad.exists()
        assert not (tmp_path / "Archive" / "trading_BAD.log").exists()
