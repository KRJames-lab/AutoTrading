"""config.mode_params 테스트 — KIS_MODE 분기 정확성 + demo 호환성 검증.

목적:
1. 환경변수 KIS_MODE 가 demo/live 로 올바르게 매핑되는지
2. fallback 정책 (누락=조용히 demo / 오타=demo + WARNING) 검증
3. demo/live 양쪽이 동일한 키 셋 보유 (누락 방지, 패턴 #22)
4. demo 기본값이 기존 RiskConfig 와 일치 (KIS_MODE 미설정 시 동작 변화 없음)
"""
import logging

import pytest

from config import mode_params


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    """각 테스트 시작 시 KIS_MODE 환경변수 초기화."""
    monkeypatch.delenv("KIS_MODE", raising=False)
    yield


class TestGetMode:
    """KIS_MODE 환경변수 해석 — fallback 정책 포함."""

    def test_default_is_demo_when_env_missing(self):
        assert mode_params.get_mode() == "demo"

    def test_demo_explicit(self, monkeypatch):
        monkeypatch.setenv("KIS_MODE", "demo")
        assert mode_params.get_mode() == "demo"

    def test_live_explicit(self, monkeypatch):
        monkeypatch.setenv("KIS_MODE", "live")
        assert mode_params.get_mode() == "live"

    def test_uppercase_lowercased(self, monkeypatch):
        monkeypatch.setenv("KIS_MODE", "LIVE")
        assert mode_params.get_mode() == "live"

    def test_whitespace_stripped(self, monkeypatch):
        monkeypatch.setenv("KIS_MODE", "  live  ")
        assert mode_params.get_mode() == "live"

    def test_invalid_falls_back_to_demo(self, monkeypatch):
        """오타/잘못된 값은 demo 로 fallback (kis_api.py 와 동일 정책)."""
        monkeypatch.setenv("KIS_MODE", "production")
        assert mode_params.get_mode() == "demo"

    def test_invalid_value_logs_warning(self, monkeypatch, caplog):
        """오타 fallback 시 WARNING 로그 출력 — kis_api 와 정책 일관성."""
        monkeypatch.setenv("KIS_MODE", "production")
        with caplog.at_level(logging.WARNING, logger="config.mode_params"):
            mode_params.get_mode()
        warning_msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("KIS_MODE" in m and "fallback" in m for m in warning_msgs), (
            f"오타 fallback WARNING 누락. caplog: {warning_msgs}"
        )

    def test_empty_string_falls_back_to_demo_silently(self, monkeypatch, caplog):
        """빈 문자열은 누락 취급 → 조용히 demo (WARNING 없음)."""
        monkeypatch.setenv("KIS_MODE", "")
        with caplog.at_level(logging.WARNING, logger="config.mode_params"):
            result = mode_params.get_mode()
        assert result == "demo"
        warning_msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert not any("KIS_MODE" in m and "fallback" in m for m in warning_msgs)

    def test_numeric_string_falls_back_to_demo(self, monkeypatch):
        """숫자 문자열도 invalid → demo fallback."""
        monkeypatch.setenv("KIS_MODE", "1")
        assert mode_params.get_mode() == "demo"


class TestGetParamDemo:
    """demo 모드 값 — 기존 운영 동작과 동일해야 함."""

    def test_emergency_sell_discount(self, monkeypatch):
        monkeypatch.setenv("KIS_MODE", "demo")
        assert mode_params.get_param("emergency_sell_discount") == 0.02

    def test_max_price_gap_pct(self, monkeypatch):
        monkeypatch.setenv("KIS_MODE", "demo")
        assert mode_params.get_param("max_price_gap_pct") == 0.05


class TestGetParamLive:
    """live 모드 값 — 실전 보수적 첫 발 수치."""

    def test_emergency_sell_discount(self, monkeypatch):
        """live 는 슬리피지 최소화 -1% (demo -2% 대비 절반)."""
        monkeypatch.setenv("KIS_MODE", "live")
        assert mode_params.get_param("emergency_sell_discount") == 0.01

    def test_max_price_gap_pct(self, monkeypatch):
        """live 는 실전 첫 발 보수적 3% (demo 5%)."""
        monkeypatch.setenv("KIS_MODE", "live")
        assert mode_params.get_param("max_price_gap_pct") == 0.03


class TestGetParamErrors:
    def test_unknown_key_raises(self, monkeypatch):
        monkeypatch.setenv("KIS_MODE", "demo")
        with pytest.raises(KeyError):
            mode_params.get_param("nonexistent_key")

    def test_empty_key_raises(self, monkeypatch):
        """빈 문자열 키도 fail-fast."""
        monkeypatch.setenv("KIS_MODE", "demo")
        with pytest.raises(KeyError):
            mode_params.get_param("")

    def test_demo_live_have_same_keys(self):
        """demo/live 양쪽이 같은 키 셋 — 신규 키 추가 시 한쪽만 누락 방지.

        패턴 #22 (__new__ fixture 동기화) 의 mode_params 버전.
        """
        demo_keys = set(mode_params._PARAMS["demo"].keys())
        live_keys = set(mode_params._PARAMS["live"].keys())
        assert demo_keys == live_keys, (
            f"demo only: {demo_keys - live_keys}, live only: {live_keys - demo_keys}"
        )


class TestParityWithRiskConfig:
    """demo 모드 max_price_gap_pct 가 RiskConfig 기본값과 일치 —
    KIS_MODE 미설정 환경(기존 테스트/운영)에서 동작 변화 없음 보장."""

    def test_max_price_gap_pct_matches_risk_config_default(self, monkeypatch):
        from config.settings import RiskConfig
        monkeypatch.setenv("KIS_MODE", "demo")
        assert mode_params.get_param("max_price_gap_pct") == RiskConfig().max_price_gap_pct
