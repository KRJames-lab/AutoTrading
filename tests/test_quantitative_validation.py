"""_quantitative_validation() 반환 경로 및 호출부 통합 테스트

대상:
  - pipeline.TradingPipeline._quantitative_validation()  (lines 474-597)
  - 호출부 로직 시뮬레이션                              (lines 924-954)

검증 항목:
  1. 반환 타입이 항상 (list, list) 튜플인지 (타입 어노테이션 vs 실제 반환 불일치)
  2. early return 경로별로 올바른 themes 값이 반환되는지
  3. fail_validations dict 구조의 일관성
  4. 호출부의 모든 분기 동작
"""
import sys
import pytest
from unittest.mock import MagicMock, patch

sys.path.insert(0, "D:/01_Projects/04_AutoTrading")


# ---------------------------------------------------------------------------
# 헬퍼
# ---------------------------------------------------------------------------

def _make_theme(theme_name="테마A", candidates=None):
    if candidates is None:
        candidates = [
            {"stock_code": "000001", "stock_name": "종목A"},
            {"stock_code": "000002", "stock_name": "종목B"},
        ]
    return {"theme_name": theme_name, "candidates": candidates}


def _make_prices(codes=("000001", "000002")):
    return {code: {"market_cap": 10_000} for code in codes}


def _make_sector_etf():
    return {}


def _build_pipeline(quant_data=None, llm_result=None, llm_error=False, metrics_exception=False):
    """TradingPipeline 을 외부 의존성 없이 최소 구성으로 생성."""
    import pipeline as pl_mod

    obj = object.__new__(pl_mod.TradingPipeline)

    # KIS mock
    kis = MagicMock()
    if metrics_exception:
        kis.get_investor_trends.side_effect = Exception("KIS 오류")
    else:
        kis.get_investor_trends.return_value = {"foreign_net": 0, "institution_net": 0}
    object.__setattr__(obj, "_kis", kis)

    # Claude mock
    claude = MagicMock()
    if llm_error:
        claude.ask_json.return_value = {"error": "LLM 호출 실패"}
    elif llm_result is not None:
        claude.ask_json.return_value = llm_result
    else:
        # 기본: 모든 종목 PASS
        claude.ask_json.return_value = {
            "validations": [
                {"stock_code": "000001", "verdict": "PASS", "reason": "양호"},
                {"stock_code": "000002", "verdict": "PASS", "reason": "양호"},
            ]
        }
    object.__setattr__(obj, "_claude", claude)

    # _collect_quant_metrics: quant_data가 제공되면 해당 값을 반환하도록 패치
    if quant_data is not None:
        def _fake_collect(self_inner, code, prices, sector, theme_name=""):
            return quant_data.get(code)
        object.__setattr__(obj, "_collect_quant_metrics", lambda *a, **kw: _fake_collect(obj, *a, **kw))
    else:
        # 기본: 유효 메트릭 반환
        def _default_collect(code, prices, sector, theme_name=""):
            return {
                "market_cap": 10_000,
                "return_30d": 0.05,
                "volume_ratio": 1.2,
                "inst_foreign_net": 500,
                "excess_return": 0.02,
                "name": code,
            }
        object.__setattr__(obj, "_collect_quant_metrics", _default_collect)

    return obj


def _run_validation(obj, themes=None, prices=None, sector=None):
    import pipeline as pl_mod
    if themes is None:
        themes = [_make_theme()]
    if prices is None:
        prices = _make_prices()
    if sector is None:
        sector = _make_sector_etf()
    return pl_mod.TradingPipeline._quantitative_validation(obj, themes, prices, sector)


# ---------------------------------------------------------------------------
# 1. 반환 타입 검증 — 모든 경로에서 (list, list) 반환
# ---------------------------------------------------------------------------

class TestReturnType:
    """모든 반환 경로가 tuple[list, list] 를 반환해야 한다.

    타입 어노테이션(-> list[dict])은 실제 구현과 불일치하는 버그가 있음(HIGH).
    """

    def test_return_type_empty_candidates(self):
        """경로1: candidates 없음 → 반환이 tuple이어야 한다."""
        obj = _build_pipeline()
        themes = [{"theme_name": "테마X", "candidates": []}]
        result = _run_validation(obj, themes=themes)
        assert isinstance(result, tuple), f"tuple 아님: {type(result)}"
        assert len(result) == 2, f"요소 수 오류: {len(result)}"
        assert isinstance(result[0], list)
        assert isinstance(result[1], list)

    def test_return_type_all_data_fetch_fail(self):
        """경로2: 데이터 수집 전체 실패 → tuple 반환."""
        obj = _build_pipeline(quant_data={"000001": None, "000002": None})
        result = _run_validation(obj)
        assert isinstance(result, tuple)
        assert isinstance(result[0], list)
        assert isinstance(result[1], list)

    def test_return_type_llm_error(self):
        """경로3: LLM 실패 → tuple 반환."""
        obj = _build_pipeline(llm_error=True)
        result = _run_validation(obj)
        assert isinstance(result, tuple)
        assert isinstance(result[0], list)
        assert isinstance(result[1], list)

    def test_return_type_all_pass(self):
        """경로4: 전종목 PASS → tuple 반환."""
        obj = _build_pipeline()
        result = _run_validation(obj)
        assert isinstance(result, tuple)
        assert isinstance(result[0], list)
        assert isinstance(result[1], list)

    def test_return_type_some_fail(self):
        """경로5: 일부 FAIL → tuple 반환."""
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "PASS", "reason": "양호"},
                {"stock_code": "000002", "verdict": "FAIL", "reason": "모멘텀 부재"},
            ]
        }
        obj = _build_pipeline(llm_result=llm_result)
        result = _run_validation(obj)
        assert isinstance(result, tuple)
        assert isinstance(result[0], list)
        assert isinstance(result[1], list)


# ---------------------------------------------------------------------------
# 2. 각 early return 경로에서 반환 값의 의미 검증
# ---------------------------------------------------------------------------

class TestEarlyReturnValues:
    """early return 경로에서 themes 원본을 보존하는지 검증."""

    def test_empty_candidates_returns_original_themes(self):
        """경로1: 후보 없으면 원본 themes를 그대로 반환해야 한다."""
        obj = _build_pipeline()
        themes = [{"theme_name": "테마X", "candidates": []}]
        result_themes, result_fails = _run_validation(obj, themes=themes)
        assert result_themes is themes, (
            "early return 시 원본 themes 참조가 아님 — 호출부(line 926)의 후처리가 기대한 것과 다름"
        )
        assert result_fails == []

    def test_data_fetch_fail_returns_original_themes(self):
        """경로2: 데이터 수집 실패 시 원본 themes 반환."""
        obj = _build_pipeline(quant_data={"000001": None, "000002": None})
        themes = [_make_theme()]
        result_themes, result_fails = _run_validation(obj, themes=themes)
        assert result_themes is themes
        assert result_fails == []

    def test_llm_error_returns_original_themes(self):
        """경로3: LLM 오류 시 원본 themes 반환."""
        obj = _build_pipeline(llm_error=True)
        themes = [_make_theme()]
        result_themes, result_fails = _run_validation(obj, themes=themes)
        assert result_themes is themes
        assert result_fails == []

    def test_all_pass_returns_original_themes(self):
        """경로4: 전종목 PASS 시 원본 themes 반환 (필터링 없음)."""
        obj = _build_pipeline()
        themes = [_make_theme()]
        result_themes, result_fails = _run_validation(obj, themes=themes)
        assert result_themes is themes
        assert result_fails == []

    def test_some_fail_returns_filtered_themes(self):
        """경로5: 일부 FAIL 시 filtered 목록이 반환되고, 원본 참조가 아님."""
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "PASS", "reason": "양호"},
                {"stock_code": "000002", "verdict": "FAIL", "reason": "거래량 감소"},
            ]
        }
        obj = _build_pipeline(llm_result=llm_result)
        themes = [_make_theme()]
        result_themes, result_fails = _run_validation(obj, themes=themes)

        # filtered 결과는 원본 참조가 아님
        assert result_themes is not themes

        # PASS 종목만 남아야 함
        all_remaining_codes = [
            c.get("stock_code")
            for t in result_themes
            for c in t.get("candidates", [])
        ]
        assert "000001" in all_remaining_codes
        assert "000002" not in all_remaining_codes

    def test_all_fail_drops_all_themes(self):
        """경로5 변형: 테마 내 전종목 FAIL → filtered가 빈 리스트."""
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "FAIL", "reason": "모멘텀 없음"},
                {"stock_code": "000002", "verdict": "FAIL", "reason": "거래량 감소"},
            ]
        }
        obj = _build_pipeline(llm_result=llm_result)
        result_themes, result_fails = _run_validation(obj)
        assert result_themes == []
        assert len(result_fails) == 2


# ---------------------------------------------------------------------------
# 3. fail_validations dict 구조 일관성
# ---------------------------------------------------------------------------

class TestFailValidationsStructure:
    """소비 측(line 943-946)이 기대하는 키: stock_code, name, reason"""

    def test_fail_validations_required_keys(self):
        """FAIL 항목의 dict에 stock_code, name, reason 키가 모두 있어야 한다."""
        llm_result = {
            "validations": [
                {"stock_code": "000002", "verdict": "FAIL", "reason": "외국인 순매도 지속"},
            ]
        }
        # LLM 이 판정한 종목만 후보로 등록 (누락 탐지 경로로 인한 추가 FAIL 방지).
        quant_data = {"000002": {
            "name": "종목B",
            "market_cap": 10_000,
            "return_30d": 0.05,
            "volume_ratio": 1.2,
            "inst_foreign_net": 500,
            "excess_return": 0.02,
        }}
        themes = [_make_theme(candidates=[{"stock_code": "000002", "stock_name": "종목B"}])]
        prices = _make_prices(codes=("000002",))
        obj = _build_pipeline(quant_data=quant_data, llm_result=llm_result)
        _, fail_validations = _run_validation(obj, themes=themes, prices=prices)

        assert len(fail_validations) == 1
        fv = fail_validations[0]
        assert "stock_code" in fv, "stock_code 키 누락"
        assert "name" in fv, "name 키 누락"
        assert "reason" in fv, "reason 키 누락"

    def test_fail_validations_stock_code_matches(self):
        """fail_validations의 stock_code가 LLM 반환값과 일치해야 한다."""
        llm_result = {
            "validations": [
                {"stock_code": "000002", "verdict": "FAIL", "reason": "이유"},
            ]
        }
        obj = _build_pipeline(llm_result=llm_result)
        _, fail_validations = _run_validation(obj)

        assert fail_validations[0]["stock_code"] == "000002"

    def test_fail_validations_name_fallback_to_code(self):
        """candidate 에 stock_name 이 없을 때 name 자리가 stock_code 로 fallback 되어야 한다.

        파이프라인은 quant_data[code]["name"] 을 candidate["stock_name"] 으로 덮어쓰므로
        fallback 은 후보 단계에서 stock_name 이 누락됐을 때 발동한다.
        """
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "FAIL", "reason": "이유"},
            ]
        }
        quant_data = {"000001": {
            "market_cap": 10_000,
            "return_30d": 0.05,
            "volume_ratio": 1.2,
            "inst_foreign_net": 500,
            "excess_return": 0.02,
        }}
        # stock_name 없는 후보 → pipeline 이 stock_code 를 name 자리에 사용
        themes = [_make_theme(candidates=[{"stock_code": "000001"}])]
        prices = _make_prices(codes=("000001",))
        obj = _build_pipeline(quant_data=quant_data, llm_result=llm_result)
        _, fail_validations = _run_validation(obj, themes=themes, prices=prices)

        assert len(fail_validations) == 1
        assert fail_validations[0]["name"] == "000001"

    def test_fail_validations_reason_empty_string_allowed(self):
        """reason이 빈 문자열이어도 KeyError 없이 처리되어야 한다."""
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "FAIL", "reason": ""},
            ]
        }
        obj = _build_pipeline(llm_result=llm_result)
        _, fail_validations = _run_validation(obj)

        assert fail_validations[0]["reason"] == ""

    def test_pass_verdict_not_in_fail_validations(self):
        """PASS 종목은 fail_validations에 포함되지 않아야 한다."""
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "PASS", "reason": "양호"},
                {"stock_code": "000002", "verdict": "FAIL", "reason": "부진"},
            ]
        }
        obj = _build_pipeline(llm_result=llm_result)
        _, fail_validations = _run_validation(obj)

        fail_codes = [fv["stock_code"] for fv in fail_validations]
        assert "000001" not in fail_codes
        assert "000002" in fail_codes

    def test_lowercase_verdict_treated_as_fail(self):
        """verdict가 소문자('fail')일 때 FAIL로 처리되어야 한다 (.upper() 적용)."""
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "fail", "reason": "이유"},
            ]
        }
        # 판정받은 종목만 후보로 등록
        quant_data = {"000001": {
            "name": "종목A",
            "market_cap": 10_000,
            "return_30d": 0.05,
            "volume_ratio": 1.2,
            "inst_foreign_net": 500,
            "excess_return": 0.02,
        }}
        themes = [_make_theme(candidates=[{"stock_code": "000001", "stock_name": "종목A"}])]
        prices = _make_prices(codes=("000001",))
        obj = _build_pipeline(quant_data=quant_data, llm_result=llm_result)
        _, fail_validations = _run_validation(obj, themes=themes, prices=prices)

        assert len(fail_validations) == 1
        assert fail_validations[0]["stock_code"] == "000001"


# ---------------------------------------------------------------------------
# 4. 호출부 분기 시뮬레이션 (lines 924-954)
# ---------------------------------------------------------------------------

class TestCallerBranchCoverage:
    """호출부가 _quantitative_validation 결과를 올바르게 처리하는지 시뮬레이션."""

    def _simulate_caller(self, themes_in, fail_validations_in):
        """lines 926-946 로직을 직접 모방하여 호출부 동작 검증."""
        # line 926
        themes = [t for t in themes_in if t.get("candidates")]
        # line 927-930: early return 조건
        pipeline_returned_early = not themes

        quant_lines = None
        if not pipeline_returned_early:
            # lines 936-946
            remaining = sum(len(t.get("candidates", [])) for t in themes)
            quant_lines = [f"정량 검증 완료: {len(themes)}개 테마, {remaining}개 종목 통과"]
            for t in themes:
                cands = ", ".join(
                    f"{c.get('stock_name', '?')}({c.get('stock_code', '?')})"
                    for c in t.get("candidates", [])
                )
                quant_lines.append(f"  PASS [{t.get('theme_name', '?')}] {cands}")
            for fv in fail_validations_in:
                quant_lines.append(
                    f"  FAIL [{fv.get('name', fv['stock_code'])}({fv['stock_code']})] — {fv.get('reason', '')}"
                )

        return pipeline_returned_early, quant_lines

    def test_empty_themes_after_filter_triggers_early_return(self):
        """themes가 빈 리스트면 파이프라인이 조기 리턴해야 한다."""
        early, lines = self._simulate_caller(themes_in=[], fail_validations_in=[])
        assert early is True
        assert lines is None

    def test_themes_with_empty_candidates_triggers_early_return(self):
        """candidates가 없는 테마만 있을 때도 조기 리턴해야 한다."""
        themes = [{"theme_name": "테마X", "candidates": []}]
        early, lines = self._simulate_caller(themes_in=themes, fail_validations_in=[])
        assert early is True

    def test_valid_themes_generate_quant_lines(self):
        """유효 themes가 있을 때 quant_lines가 생성되어야 한다."""
        themes = [_make_theme()]
        early, lines = self._simulate_caller(themes_in=themes, fail_validations_in=[])
        assert early is False
        assert lines is not None
        assert any("정량 검증 완료" in line for line in lines)

    def test_fail_validations_appear_in_quant_lines(self):
        """fail_validations 항목이 FAIL 형식으로 quant_lines에 포함되어야 한다."""
        themes = [_make_theme()]
        fail_validations = [
            {"stock_code": "000002", "name": "종목B", "reason": "거래량 감소"}
        ]
        early, lines = self._simulate_caller(themes_in=themes, fail_validations_in=fail_validations)
        assert early is False
        fail_lines = [l for l in lines if "FAIL" in l]
        assert len(fail_lines) == 1
        assert "000002" in fail_lines[0]
        assert "거래량 감소" in fail_lines[0]

    def test_empty_fail_validations_produces_no_fail_lines(self):
        """fail_validations가 비어있으면 FAIL 라인이 없어야 한다."""
        themes = [_make_theme()]
        early, lines = self._simulate_caller(themes_in=themes, fail_validations_in=[])
        fail_lines = [l for l in lines if "FAIL" in l]
        assert fail_lines == []

    def test_missing_name_falls_back_to_stock_code_in_caller(self):
        """호출부에서 name 없을 때 stock_code로 fallback (line 945: fv.get('name', fv['stock_code']))."""
        themes = [_make_theme()]
        # name 키 누락 케이스 — KeyError 발생 여부 확인
        fail_validations = [{"stock_code": "000002", "reason": "이유"}]
        try:
            early, lines = self._simulate_caller(themes_in=themes, fail_validations_in=fail_validations)
        except KeyError as e:
            pytest.fail(
                f"name 키 누락 시 KeyError 발생: {e}\n"
                "fail_validations 생성부(line 576-580)가 항상 name 키를 포함해야 함"
            )

    def test_quant_lines_pass_entries_include_stock_code(self):
        """PASS 종목 라인에 stock_code가 포함되어야 한다."""
        themes = [_make_theme()]
        early, lines = self._simulate_caller(themes_in=themes, fail_validations_in=[])
        pass_lines = [l for l in lines if "PASS" in l]
        assert len(pass_lines) == 1
        assert "000001" in pass_lines[0]
        assert "000002" in pass_lines[0]


# ---------------------------------------------------------------------------
# 5. 중복 종목 코드 처리
# ---------------------------------------------------------------------------

class TestDeduplication:
    """동일 stock_code가 여러 테마에 있을 때 중복 없이 처리."""

    def test_same_code_in_multiple_themes_deduplicated(self):
        """중복 코드는 seen_codes로 dedup — 두 테마가 같은 종목을 가져도 1회만 검증."""
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "FAIL", "reason": "부진"},
            ]
        }
        obj = _build_pipeline(llm_result=llm_result)
        themes = [
            _make_theme("테마A", [{"stock_code": "000001", "stock_name": "종목A"}]),
            _make_theme("테마B", [{"stock_code": "000001", "stock_name": "종목A"}]),
        ]
        result_themes, fail_validations = _run_validation(obj, themes=themes)

        # 두 테마 모두에서 000001이 제거되어야 함
        all_remaining = [
            c.get("stock_code")
            for t in result_themes
            for c in t.get("candidates", [])
        ]
        assert "000001" not in all_remaining
        # fail_validations에는 1건만 있어야 함
        fail_codes = [fv["stock_code"] for fv in fail_validations]
        assert fail_codes.count("000001") == 1


# ---------------------------------------------------------------------------
# 6. 엣지 케이스
# ---------------------------------------------------------------------------

class TestEdgeCases:
    def test_empty_themes_list(self):
        """themes가 완전히 빈 리스트일 때 (all_candidates 없음 경로)."""
        obj = _build_pipeline()
        result_themes, result_fails = _run_validation(obj, themes=[])
        assert result_themes == []
        assert result_fails == []

    def test_llm_returns_empty_validations_list(self):
        """LLM이 validations를 빈 리스트로 반환하면 전 종목이 '응답 누락'으로 FAIL 처리된다.

        빈 판정을 '전종목 통과' 로 해석하면 LLM 장애·버그·환각 시 위험한 후보가
        무차별 통과될 수 있어, 보수적으로 전 종목 탈락으로 취급한다.
        """
        obj = _build_pipeline(llm_result={"validations": []})
        result_themes, result_fails = _run_validation(obj)

        # 두 종목 모두 LLM 누락 경로로 FAIL 처리
        assert len(result_fails) == 2, f"전 종목 FAIL 기대, 실제: {result_fails}"
        fail_codes = {fv["stock_code"] for fv in result_fails}
        assert fail_codes == {"000001", "000002"}
        # 전 종목 FAIL 이면 해당 테마 전체가 드롭됨 → filtered 는 빈 리스트
        assert result_themes == []

    def test_llm_missing_verdict_treated_as_fail(self):
        """verdict 키가 없으면 빈 문자열 → upper() → 'PASS' 아님 → FAIL 처리."""
        llm_result = {
            "validations": [
                {"stock_code": "000001", "reason": "판정 없음"},  # verdict 키 누락
            ]
        }
        obj = _build_pipeline(llm_result=llm_result)
        _, fail_validations = _run_validation(obj)
        # verdict가 없으면 FAIL로 처리되어야 함
        assert any(fv["stock_code"] == "000001" for fv in fail_validations)

    def test_partial_data_fetch_fail_proceeds_with_available(self):
        """일부 종목만 데이터 수집 성공해도 수집된 종목으로 LLM 검증 진행해야 한다."""
        # 000001만 성공, 000002는 None
        quant_data = {"000001": {
            "market_cap": 10_000,
            "return_30d": 0.05,
            "volume_ratio": 1.2,
            "inst_foreign_net": 500,
            "excess_return": 0.02,
            "name": "종목A",
        }, "000002": None}
        llm_result = {
            "validations": [
                {"stock_code": "000001", "verdict": "PASS", "reason": "양호"},
            ]
        }
        obj = _build_pipeline(quant_data=quant_data, llm_result=llm_result)
        result_themes, result_fails = _run_validation(obj)
        # LLM이 호출되었어야 하므로 result_themes는 원본이거나 filtered
        assert isinstance(result_themes, list)
