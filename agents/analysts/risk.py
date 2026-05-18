"""리스크 에이전트 - 포트폴리오 레벨 리스크 검증 (Opus)

파이프라인 위치:
  테마 발굴 → 1.8 정량검증 → 포트폴리오 매니저 → [리스크] → 코드로직 → 전략 → 매매

역할:
  - 포트폴리오 매니저의 결정을 리스크 관점에서 최종 검증
  - 하드 규칙 (비중, 종목수, 현금) + LLM 판단 (상관관계, 편중, 이벤트)
  - approved=false면 코드 로직에서 CANCEL 처리
  - approved=true면 final_decisions를 전략 에이전트에 전달

코드 보존 정책:
  - LLM 은 approved/risk_score/risk_factors/adjustments 만 결정
  - final_decisions 는 코드가 매니저 decisions + LLM adjustments 로 합성
  - 매니저 type/position_pct 는 LLM 환각 변형으로부터 보호됨
  - SWAP 은 매니저 단계 의도 표현, 이 모듈에서 EXIT/ADD 로 정규화
"""
import json
import logging
import re
from datetime import datetime

from agents.base import AgentResult, AnalystAgent
from core.claude_client import ClaudeClient
from core.database import Database
from core.sanitizer import sanitize_data_for_prompt
from core.sell_calculator import compute_sell_amount
from config.settings import RiskConfig

logger = logging.getLogger(__name__)

# 시장 레짐별 최소 현금 비중
REGIME_CASH_PCT = {
    "상승": 0.15,
    "횡보": 0.20,
    "하락": 0.30,
}

# type → action 매핑 (코드가 결정, LLM 위임 X)
_TYPE_TO_ACTION = {
    "REDUCE": "SELL",
    "EXIT": "SELL",
    "ADD": "BUY",
    "HOLD": "NONE",
    "SKIP": "NONE",
}


def _normalize_swap_decisions(decisions: list[dict]) -> list[dict]:
    """SWAP 결정을 EXIT/ADD 로 정규화 (얕은 복사로 원본 보존).

    - SWAP + position_pct > 0 → ADD (매수측)
    - SWAP + position_pct None/0/무효 → EXIT (매도측)
    - 그 외 type 은 그대로 통과
    """
    normalized: list[dict] = []
    for d in decisions:
        dtype = d.get("type")
        if dtype == "SWAP":
            position_pct = d.get("position_pct")
            is_buy_side = (
                isinstance(position_pct, (int, float))
                and not isinstance(position_pct, bool)
                and position_pct > 0
            )
            new_type = "ADD" if is_buy_side else "EXIT"
            normalized.append({**d, "type": new_type})
        else:
            normalized.append(dict(d))
    return normalized


def _resolve_same_code_conflicts(decisions: list[dict]) -> list[dict]:
    """같은 stock_code 의 매도/매수 결정 모순을 정리.

    매니저가 SWAP 양측 모순 출력 또는 REDUCE + 피라미딩 ADD 모순 결정을
    내린 경우 방어. 매도 신호를 우선하고 ADD 는 다음 사이클에 재결정 양도.

    1) EXIT + ADD / REDUCE + ADD → ADD 제거 (매도 신호 우선)
    2) EXIT + REDUCE → REDUCE 제거 (전량 청산이 더 강한 신호)
       이유: watchlist 테이블에 UNIQUE(date, stock_code) 제약이 있어
       같은 종목에 두 행(EXIT, REDUCE) 삽입 시 IntegrityError 가 발생하면
       save_watchlist 트랜잭션이 통째로 롤백되어 그 사이클 전체 매매가
       침묵의 실패로 사라짐. 빈도는 낮으나 발생 시 영향이 큼.
    """
    # EXIT + REDUCE 동일 코드 → REDUCE 제거 (EXIT 우선)
    exit_codes = {
        d["stock_code"] for d in decisions
        if d.get("type") == "EXIT" and d.get("stock_code")
    }
    deduped: list[dict] = []
    for d in decisions:
        if d.get("type") == "REDUCE" and d.get("stock_code") in exit_codes:
            logger.warning(
                "[리스크] 같은 stock_code=%s 에 EXIT+REDUCE 동시 존재 — "
                "REDUCE 제거 (전량 청산 우선, watchlist UNIQUE 위반 방지)",
                d.get("stock_code"),
            )
            continue
        deduped.append(d)

    # 매도(EXIT/REDUCE) + ADD 동일 코드 → ADD 제거
    sell_codes = {
        d["stock_code"] for d in deduped
        if d.get("type") in ("EXIT", "REDUCE") and d.get("stock_code")
    }
    resolved: list[dict] = []
    for d in deduped:
        if d.get("type") == "ADD" and d.get("stock_code") in sell_codes:
            logger.warning(
                "[리스크] 같은 stock_code=%s 에 매도(EXIT/REDUCE)+ADD 동시 존재 — "
                "ADD 제거 (매도 신호 우선 정책)",
                d.get("stock_code"),
            )
            continue
        resolved.append(d)

    # ADD + ADD 동일 코드 → position_pct 합산 후 한 건만 유지 (35% 상한 캡).
    # 매니저가 같은 종목에 ADD 두 개(예: 신규 + 피라미딩)를 별도 항목으로 출력하면
    # _clip_buy_decisions 가 두 건 모두 합산해 현금 과소 추정 → upper_pass_through
    # 빈발 등 클리핑 정확도 저하. 미리 합쳐 한 건으로 통합.
    final_resolved: list[dict] = []
    add_index_by_code: dict[str, int] = {}
    for d in resolved:
        code = d.get("stock_code")
        if d.get("type") == "ADD" and code:
            if code in add_index_by_code:
                first = final_resolved[add_index_by_code[code]]
                pct_a = first.get("position_pct")
                pct_b = d.get("position_pct")
                pa = pct_a if isinstance(pct_a, (int, float)) and not isinstance(pct_a, bool) else 0.0
                pb = pct_b if isinstance(pct_b, (int, float)) and not isinstance(pct_b, bool) else 0.0
                raw_total = pa + pb
                total = min(raw_total, 0.35)
                if raw_total > 0.35:
                    logger.warning(
                        "[리스크] 같은 stock_code=%s ADD 중복 합산=%.3f > 0.35 — 35%% 캡 적용",
                        code, raw_total,
                    )
                final_resolved[add_index_by_code[code]] = {**first, "position_pct": total}
                logger.warning(
                    "[리스크] 같은 stock_code=%s 에 ADD 중복 — position_pct 합산=%.3f "
                    "으로 한 건 통합 (클리핑 정확도 보호)",
                    code, total,
                )
                continue
            add_index_by_code[code] = len(final_resolved)
        final_resolved.append(d)
    return final_resolved


def _build_final_decisions(
    manager_decisions: list[dict],
    adjustments: list[dict],
) -> list[dict]:
    """매니저 decisions + LLM adjustments → final_decisions 합성.

    코드가 직접 만들기 때문에 LLM 환각으로 type/action 이 변형되지 않는다.

    - type: 매니저 결정 그대로 (LLM 변형 차단)
    - action: type 으로부터 코드가 결정 (_TYPE_TO_ACTION)
    - position_pct: type=="ADD" 인 경우에만 LLM adjustments[].adjusted_pct 적용.
      REDUCE 의 position_pct 는 "잔존 목표 비중" 이라 의미가 달라 LLM 변형 차단.
      EXIT/HOLD/SKIP 도 position_pct 가 의사결정 정보가 아니므로 차단.
    - 매니저 결정에 없는 stock_code 의 adjustments 는 무시
    """
    adj_by_code: dict[str, dict] = {}
    for a in adjustments or []:
        code = a.get("stock_code")
        if code:
            adj_by_code[code] = a

    final: list[dict] = []
    for d in manager_decisions:
        code = d.get("stock_code")
        dtype = d.get("type")
        action = _TYPE_TO_ACTION.get(dtype, "NONE")
        position_pct = d.get("position_pct")

        # ADD 만 adjustments 대상. REDUCE 잔존목표 / EXIT / HOLD / SKIP 은 매니저 결정 보존
        adj = adj_by_code.get(code)
        if adj is not None and dtype == "ADD":
            new_pct = adj.get("adjusted_pct")
            if isinstance(new_pct, (int, float)) and not isinstance(new_pct, bool):
                position_pct = new_pct

        # LLM 이 adjusted_pct ≤ 0 으로 "오늘 매수 보류" 권고한 ADD 는 final_decisions
        # 에서 제외. 이대로 BUY action + position_pct=0 을 통과시키면 strategy 가
        # watchlist 에 0 비중으로 주입 → response_validator 가 0.05~0.35 범위 위반으로
        # 워치리스트 통째 reject → 정상 항목까지 매수 시도 실패(5/15 셀트리온 사고).
        # 메모리 #18 (qty=0 영구 상태 → EXPIRED) 의 동형: "의도적 0" 은 명시적 제외.
        if dtype == "ADD" and isinstance(position_pct, (int, float)) \
                and not isinstance(position_pct, bool) and position_pct <= 0:
            adj_reason = (adj or {}).get("reason", "") if adj else ""
            logger.warning(
                "[리스크] %s ADD 보류 권고 (adjusted_pct=%.4f ≤ 0) — "
                "final_decisions 에서 제외. LLM 사유: %s",
                code, position_pct, adj_reason[:200] if adj_reason else "(없음)",
            )
            continue

        # 신규 ADD 25% 캡 (정책 코드 강제 — LLM 환각 차단).
        # 매니저 컨벤션: 피라미딩 ADD 는 reason 이 "PYRAMIDING: " prefix 로 시작.
        # 신규 ADD 는 단독으로 최대 25% 까지, 피라미딩 ADD 로만 25%→35% 상한 도달.
        # 이 캡이 _clip_buy_decisions 의 현금 클리핑보다 먼저 적용되어야 클리핑이
        # 줄인 비중을 다시 늘릴 수 없음.
        if dtype == "ADD" and isinstance(position_pct, (int, float)) \
                and not isinstance(position_pct, bool):
            reason = d.get("reason", "") or ""
            # `PYRAMIDING:` 뒤에 공백이 있는 경우만 인정 (매니저 컨벤션과 정확히 일치).
            # 공백 누락(`PYRAMIDING:확신도`) 케이스를 가짜 피라미딩으로 통과시키면
            # 신규 ADD 가 25% 캡을 우회하므로 정규식으로 엄격 매칭.
            is_pyramiding = isinstance(reason, str) and bool(
                re.match(r"^PYRAMIDING:\s", reason)
            )
            if not is_pyramiding and position_pct > 0.25:
                logger.warning(
                    "[리스크] %s 신규 ADD position_pct=%.3f > 0.25 — 25%% 캡 적용 "
                    "(피라미딩이면 reason 에 'PYRAMIDING: ' prefix 필요)",
                    code, position_pct,
                )
                position_pct = 0.25

        item = {**d, "type": dtype, "action": action}
        if position_pct is not None:
            item["position_pct"] = position_pct
        final.append(item)
    return final


def _compute_cash_clip_bounds(
    anchor: dict | None,
    today_regime: str,
    max_change_pct: float,
    max_change_pct_regime_shift: float,
) -> tuple[float | None, float | None]:
    """target_cash_pct 클리핑 허용 범위 (lo, hi) 계산.

    - anchor 없음 / target_cash_pct 키 누락·None·비수치 → (None, None) bypass 신호
    - 앵커 레짐 != 오늘 레짐 → 앵커 ± max_change_pct_regime_shift
    - 앵커 레짐 == 오늘 레짐 → 앵커 ± max_change_pct
    - 결과는 [0.0, 1.0] 으로 클램프
    """
    if anchor is None:
        return (None, None)
    raw_pct = anchor.get("target_cash_pct")
    if raw_pct is None:
        return (None, None)
    try:
        base = float(raw_pct)
    except (TypeError, ValueError):
        return (None, None)
    change = (
        max_change_pct_regime_shift
        if anchor.get("market_regime") != today_regime
        else max_change_pct
    )
    lo = max(0.0, base - change)
    hi = min(1.0, base + change)
    return (lo, hi)


def _compute_sell_proceeds(
    decisions: list[dict],
    holdings: list[dict] | None,
    total_asset: float,
) -> float:
    """REDUCE/EXIT/SWAP-EXIT 의 매도 수익 합산 (장 시작 전 대비 현금 증가분).

    공식 동형성: core.sell_calculator.compute_sell_amount() 호출로 단일화.
    trading.py:_calc_quantity 의 부분 매도 수량 계산도 같은 함수 사용 →
    클리핑 추정과 실제 매도가 동일 공식 적용.

    이중 계상 방지: 같은 stock_code 에 여러 매도 결정이 중복될 경우
    합산 후 보유 금액(`current_pct * total_asset`)으로 cap.
    """
    if not holdings or total_asset <= 0:
        return 0.0

    holdings_by_code: dict[str, float] = {}
    for h in holdings:
        code = h.get("stock_code")
        if not code:
            continue
        price = h.get("current_price") or h.get("avg_price") or 0
        quantity = h.get("quantity") or 0
        value = price * quantity
        holdings_by_code[code] = value / total_asset

    sell_by_code: dict[str, float] = {}
    for d in decisions:
        code = d.get("stock_code")
        if not code:
            continue
        current_pct = holdings_by_code.get(code, 0.0)
        if current_pct <= 0:
            continue
        dtype = d.get("type")
        # NOTE: REDUCE 의 잔존 목표 비중은 매니저 decisions 에서 `position_pct` 키로
        # 저장된다. 별도 sell_target_pct 컬럼은 watchlist DB 단계(strategy.py 변환 후)
        # 에서 추가되는 것이며 final_decisions 단계에는 존재하지 않는다.
        # trading.py:_calc_sell_quantity 는 watchlist 단계의 sell_target_pct 를 사용하나,
        # 두 값의 source 는 동일(final_decisions[].position_pct)하여 일관성 보장됨.
        #
        # SWAP 처리: _compute_sell_proceeds 는 _normalize_swap_decisions 가 SWAP 을
        # EXIT+ADD 로 변환한 뒤(final_decisions_pre_clip) 호출되므로 SWAP 은 도달하지
        # 않는다. position_pct=None 명시로 dead 분기 제거.
        sell_target_pct = d.get("position_pct") if dtype == "REDUCE" else None
        amount = compute_sell_amount(
            decision_type=dtype,
            sell_target_pct=sell_target_pct,
            position_pct=None,
            current_pct=current_pct,
            total_asset=total_asset,
        )
        if amount > 0:
            sell_by_code[code] = sell_by_code.get(code, 0.0) + amount

    sell_total = 0.0
    for code, amount in sell_by_code.items():
        current_value = holdings_by_code.get(code, 0.0) * total_asset
        sell_total += min(amount, current_value)
    return sell_total


def _clip_buy_decisions(
    decisions: list[dict],
    cash: float,
    total_asset: float,
    lo: float | None,
    hi: float | None,
    holdings: list[dict] | None = None,
) -> tuple[list[dict], dict]:
    """final_decisions 의 BUY(ADD·SWAP-ADD측) position_pct 를 비례 축소하여
    projected_cash_pct 가 [lo, hi] 범위에 들어오도록 조정.

    상방 초과(현금 과다)는 BUY 자동 증액 금지 → pass-through.
    하방 초과(현금 부족)는 BUY 비례 축소. 매수 자체가 없으면 축소 불가.

    holdings 를 전달하면 같은 사이클의 REDUCE/EXIT/SWAP-EXIT 매도 수익을
    `cash` 에 선반영하여 target_buy_total 계산에도 포함함 (Q5 B안).

    반환: (새 decisions 리스트, clip_info)
      clip_info = {
        "applied": bool,
        "reason": "bypass" | "pass_through" | "upper_pass_through" | "lower_clipped" | "lower_no_buy",
        "original_buy_total": float,
        "adjusted_buy_total": float,
        "original_projected_cash_pct": float,
        "adjusted_projected_cash_pct": float,
        "scale_factor": float,  # 1.0 = 무변, <1.0 = 축소
      }
    """
    # Q5 B안: 매도 수익을 cash 에 재주입하여 target_buy_total 계산에도 반영
    cash = cash + _compute_sell_proceeds(decisions, holdings, total_asset)

    # 외부 주입 방어: lo > hi 인 비정상 범위는 bypass
    if lo is None or hi is None or total_asset <= 0 or lo > hi:
        return (list(decisions), {
            "applied": False,
            "reason": "bypass",
            "original_buy_total": 0.0,
            "adjusted_buy_total": 0.0,
            "original_projected_cash_pct": 0.0,
            "adjusted_projected_cash_pct": 0.0,
            "scale_factor": 1.0,
        })

    buy_total = sum(
        d["position_pct"] * total_asset
        for d in decisions
        if d.get("type") in ("ADD", "SWAP")
        and isinstance(d.get("position_pct"), (int, float))
        and not isinstance(d.get("position_pct"), bool)
        and d["position_pct"] > 0
    )
    projected_cash = cash - buy_total
    projected_cash_pct = projected_cash / total_asset

    base_info = {
        "original_buy_total": buy_total,
        "original_projected_cash_pct": projected_cash_pct,
    }

    if lo <= projected_cash_pct <= hi:
        return (list(decisions), {
            **base_info,
            "applied": False,
            "reason": "pass_through",
            "adjusted_buy_total": buy_total,
            "adjusted_projected_cash_pct": projected_cash_pct,
            "scale_factor": 1.0,
        })

    if projected_cash_pct > hi:
        # 앵커 드리프트 방어: LLM 원본값(projected) 대신 hi 로 캡하여 저장값 안정화.
        # decisions 는 변경하지 않음 (상방 초과 시 BUY 증액 금지 정책 유지).
        return (list(decisions), {
            **base_info,
            "applied": False,
            "reason": "upper_pass_through",
            "adjusted_buy_total": buy_total,
            "adjusted_projected_cash_pct": hi,
            "scale_factor": 1.0,
        })

    if buy_total <= 0:
        return (list(decisions), {
            **base_info,
            "applied": False,
            "reason": "lower_no_buy",
            "adjusted_buy_total": 0.0,
            "adjusted_projected_cash_pct": projected_cash_pct,
            "scale_factor": 1.0,
        })

    target_buy_total = max(0.0, cash - lo * total_asset)
    k = target_buy_total / buy_total
    adjusted = [
        {**d, "position_pct": d["position_pct"] * k}
        if (d.get("type") in ("ADD", "SWAP")
            and isinstance(d.get("position_pct"), (int, float))
            and not isinstance(d.get("position_pct"), bool)
            and d["position_pct"] > 0)
        else d
        for d in decisions
    ]
    adjusted_buy_total = buy_total * k
    adjusted_cash_pct = (cash - adjusted_buy_total) / total_asset

    return (adjusted, {
        **base_info,
        "applied": True,
        "reason": "lower_clipped",
        "adjusted_buy_total": adjusted_buy_total,
        "adjusted_projected_cash_pct": adjusted_cash_pct,
        "scale_factor": k,
    })


class RiskAgent(AnalystAgent):
    """포트폴리오 레벨 리스크 검증 — 최종 관문"""

    def __init__(
        self,
        claude: ClaudeClient,
        db: Database,
        risk_config: RiskConfig,
        model: str = "opus",
    ):
        super().__init__(claude, db, model)
        self._risk_config = risk_config

    @property
    def name(self) -> str:
        return "리스크 에이전트"

    @property
    def role_prompt(self) -> str:
        rc = self._risk_config
        return (
            "너는 리스크 관리 전문가야. 포트폴리오 매니저의 결정을 "
            "리스크 관점에서 최종 검증하는 것이 너의 역할이다.\n\n"

            "## 하드 규칙 (무조건 적용)\n"
            f"1. 1종목 최대 비중: {rc.max_position_pct:.0%}\n"
            f"2. 최대 보유 종목 수: {rc.max_holdings}개\n"
            "3. 최소 현금 비중 (시장 레짐별):\n"
            "   - 상승장: 15%\n"
            "   - 횡보장: 20%\n"
            "   - 하락장: 30%\n"
            "   → 포트폴리오 매니저가 전달한 market_regime에 따라 적용\n\n"

            "## LLM 판단 항목\n"
            "4. **테마 상관관계**: 복수 테마가 같은 매크로 리스크에 동시 노출되는지\n"
            "   (예: 반도체+AI → 둘 다 미중 갈등에 피격 가능)\n"
            "5. **섹터 편중**: 한 섹터에 50% 이상 집중되지 않았는지\n"
            "   (섹터 ETF 데이터로 섹터 분류 참고)\n"
            "6. **시장 레짐 연동**: 레짐에 따라 현금 비중 기준을 조절하고,\n"
            "   하락장에서 과도한 신규 편입이 없는지 검증\n"
            "7. **이벤트 리스크**: 오늘 예정된 대형 이벤트(FOMC, 실적 등)가\n"
            "   보유 테마/종목에 미칠 수 있는 잠재적 영향을 평가하고,\n"
            "   중기 보유 관점에서 사전 대응이 필요한 경우에만 비중 조정을 제안\n\n"

            "## 조정 방식\n"
            "- 하드 규칙 위반 시: 비중을 직접 조정해서 규칙 내로 맞춤\n"
            "- LLM 판단 위험 시: severity를 매기고, HIGH 이상이면 비중 조정\n"
            "- 조정한 결과를 final_decisions에 반영\n\n"

            "## 출력 JSON 형식\n"
            "```json\n"
            "{\n"
            '  "approved": true/false,\n'
            '  "risk_score": 1~10,\n'
            '  "risk_factors": [\n'
            "    {\n"
            '      "category": "테마 상관관계 / 섹터 편중 / 시장 레짐 / 이벤트 리스크 / 하드 규칙 위반",\n'
            '      "severity": "CRITICAL / HIGH / MEDIUM / LOW",\n'
            '      "description": "리스크 설명",\n'
            '      "mitigation": "조정 내용 (있으면)"\n'
            "    }\n"
            "  ],\n"
            '  "adjustments": [\n'
            "    {\n"
            '      "stock_code": "종목코드",\n'
            '      "original_pct": 0.25,\n'
            '      "adjusted_pct": 0.20,\n'
            '      "reason": "조정 사유"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n\n"
            "중요:\n"
            "- 매니저의 type/action 결정은 너가 변경하지 않는다 (시스템이 보존)\n"
            "- 너의 역할은 신규 매수(ADD) 비중(position_pct)만 조정하는 것\n"
            "- 조정이 필요한 ADD 종목만 adjustments 에 포함 (조정 불필요면 빈 배열)\n"
            "- adjustments[].adjusted_pct 는 0.00~0.35 범위 숫자\n"
            "- ADD 가 아닌 type (HOLD/EXIT/REDUCE/SKIP) 은 adjustments 대상이 아님:\n"
            "  - HOLD/EXIT/SKIP: 매도 또는 보유 유지라 비중 조정이 의미 없음\n"
            "  - REDUCE: 매니저의 잔존 목표 비중이 이미 의사결정. LLM 추가 조정은 의미 모호\n\n"
            "제약:\n"
            "- approved=false 는 CRITICAL 리스크가 조정으로도 해결 불가능한 경우에만\n"
            "- 대부분의 경우 비중 조정(adjustments)으로 approved=true 를 유지"
        )

    def run_with_portfolio(self, portfolio_decision: AgentResult, sector_etf_data: dict | None = None) -> AgentResult:
        """포트폴리오 매니저 결과를 입력으로 리스크 검증"""
        self._claude.set_caller(self.name)

        if not portfolio_decision.success:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data={},
                summary="포트폴리오 결정이 실패해서 리스크 검증 불가",
            )

        # DB에서 독립적으로 데이터 조회
        portfolio = self._db.get_portfolio()
        rc = self._risk_config
        summary_db = self._db.get_daily_summary()
        total_asset = (summary_db or {}).get("total_asset", rc.initial_capital)
        cash = (summary_db or {}).get("cash", rc.initial_capital)

        # 현재 보유 비중 계산
        holding_count = len(portfolio)
        holding_pcts = {}
        for h in portfolio:
            val = (h.get("current_price") or h.get("avg_price", 0)) * h.get(
                "quantity", 0
            )
            if total_asset > 0:
                holding_pcts[h.get("stock_name", "?")] = val / total_asset

        # 시장 레짐에 따른 현금 비중 기준 (LLM 출력 sanitize)
        pm_data = sanitize_data_for_prompt(portfolio_decision.data)
        market_regime = pm_data.get("market_regime", "횡보")
        min_cash_pct = REGIME_CASH_PCT.get(market_regime, 0.20)

        # 현금 비중 계산
        cash_pct_text = f"{cash / total_asset:.0%}" if total_asset > 0 else "N/A"

        # 일일 현금 변화 한도 (클리핑 앵커 조회)
        today = datetime.now().strftime("%Y-%m-%d")
        cash_anchor = self._db.get_last_target_cash_anchor(
            today, max_age_days=rc.cash_anchor_max_age_days,
        )
        clip_lo, clip_hi = _compute_cash_clip_bounds(
            anchor=cash_anchor,
            today_regime=market_regime,
            max_change_pct=rc.max_daily_cash_change_pct,
            max_change_pct_regime_shift=rc.max_daily_cash_change_pct_regime_shift,
        )

        # 매니저 decisions 추출 + SWAP → EXIT/ADD 정규화 + 같은 stock_code 충돌 해결
        # (코드 보존 정책 1단계) LLM 에게는 정규화·정리된 view 만 노출해 혼동 차단.
        # 같은 stock_code 의 EXIT+ADD 모순은 EXIT 우선 (옵션 B), ADD 제거.
        raw_decisions = pm_data.get("decisions", [])
        decisions = _normalize_swap_decisions(raw_decisions)
        decisions = _resolve_same_code_conflicts(decisions)
        pm_data_for_prompt = {**pm_data, "decisions": decisions}

        # 매수 예상 금액 합산 (정규화 후엔 SWAP 없고 ADD 만 카운트)
        buy_total = sum(
            d["position_pct"] * total_asset
            for d in decisions
            if d.get("type") == "ADD"
            and isinstance(d.get("position_pct"), (int, float))
            and not isinstance(d.get("position_pct"), bool)
            and d["position_pct"] > 0
        )
        post_buy_cash = cash - buy_total
        post_buy_cash_pct = (
            f"{post_buy_cash / total_asset:.0%}" if total_asset > 0 else "N/A"
        )

        # 섹터 ETF 데이터 (섹터 편중 판단용)
        sector_text = "섹터 ETF 데이터 없음"
        if sector_etf_data is None:
            sector_etf_raw = self._db.get_state("sector_etf_data")
            if sector_etf_raw:
                try:
                    sector_etf_data = json.loads(sector_etf_raw)
                except (json.JSONDecodeError, TypeError):
                    sector_etf_data = {}
        if sector_etf_data:
            # 관련 섹터만 추출: 결정/보유 테마 키워드 매칭 + 상위 3개
            relevant_codes = set()
            keywords = set()
            for d in decisions:
                for field in ("theme_name", "stock_name", "reason"):
                    val = d.get(field, "")
                    if val:
                        keywords.add(val)
            for h in portfolio:
                keywords.add(h.get("stock_name", ""))
            for code, info in sector_etf_data.items():
                name = info.get("name", "")
                # 섹터 이름이 키워드(테마명/종목명/reason) 안에 포함되는지 검사.
                # 이전 `name in kw` 는 "섹터명 안에 키워드가 포함" 인데, 일반적으로
                # 섹터명("반도체")이 키워드("AI 반도체 테마") 안에 포함되어야 매칭됨.
                if name and any(kw and kw in name for kw in keywords):
                    relevant_codes.add(code)
            # 상위 3개 (시장 전체 맥락용)
            top3 = sorted(
                sector_etf_data.items(),
                key=lambda x: x[1].get("30d_return", 0),
                reverse=True,
            )[:3]
            for code, _ in top3:
                relevant_codes.add(code)

            sector_lines = [
                f"- {info.get('name', code)}: "
                f"30d {info.get('30d_return', 0):+.1%}, "
                f"모멘텀 {info.get('momentum', '?')}"
                for code, info in sector_etf_data.items()
                if code in relevant_codes
            ]
            sector_text = "\n".join(sector_lines)

        # 오늘 예정 이벤트
        events_section = ""
        events_raw = self._db.get_state("today_events")
        if events_raw and events_raw.strip():
            try:
                today_events = json.loads(events_raw)
                if today_events:
                    elines = []
                    for e in today_events:
                        sectors_val = e.get("affected_sectors", [])
                        sectors = (
                            ", ".join(sectors_val)
                            if isinstance(sectors_val, list)
                            else str(sectors_val)
                        )
                        elines.append(
                            f"- [{e.get('predicted_impact', '?')}] "
                            f"{e.get('time', '?')} {e.get('title', '?')} | "
                            f"영향 섹터: {sectors}"
                        )
                    events_section = (
                        f"\n=== 오늘 예정 이벤트 ({len(today_events)}건) ===\n"
                        + "\n".join(elines)
                    )
            except (json.JSONDecodeError, TypeError):
                pass

        # 일일 한도 프롬프트 섹션
        if clip_lo is not None and clip_hi is not None and cash_anchor is not None:
            regime_shifted = cash_anchor["market_regime"] != market_regime
            clip_section = (
                f"\n=== 일일 현금 변화 한도 ===\n"
                f"앵커: {cash_anchor['target_cash_pct']:.0%} "
                f"({cash_anchor['date']}, 레짐 {cash_anchor['market_regime']})\n"
                f"오늘 허용 범위: {clip_lo:.0%} ~ {clip_hi:.0%} "
                f"({'레짐 전환 완화 ±{:.0%}'.format(rc.max_daily_cash_change_pct_regime_shift) if regime_shifted else '±{:.0%}'.format(rc.max_daily_cash_change_pct)})\n"
                f"제약: 집행 후 현금 비중이 이 범위에 들어와야 함. "
                f"초과 시 ADD 비중 조정(adjustments) 권고\n"
            )
        else:
            clip_section = (
                "\n=== 일일 현금 변화 한도 ===\n"
                f"(앵커 없음 또는 {rc.cash_anchor_max_age_days}일 초과 → 한도 미적용)\n"
            )

        prompt = (
            f"=== 포트폴리오 매니저 결정 (SWAP 은 EXIT/ADD 로 정규화됨) ===\n"
            f"{json.dumps(pm_data_for_prompt, ensure_ascii=False, indent=2)}\n\n"
            f"=== 현재 포트폴리오 ===\n"
            f"{json.dumps(portfolio, ensure_ascii=False, indent=2)}\n\n"
            f"=== 합산 검증 ===\n"
            f"현금 비중: {cash_pct_text}\n"
            f"현재 보유: {holding_count}종목 (한도 {rc.max_holdings}개)\n"
            f"현재 보유 비중: "
            f"{', '.join(f'{n} {p:.0%}' for n, p in holding_pcts.items()) or '없음'}\n"
            f"매수 후 예상 현금 비중: {post_buy_cash_pct}\n"
            f"시장 레짐: {market_regime} → 최소 현금 비중: {min_cash_pct:.0%}\n"
            f"{clip_section}"
            f"\n=== 섹터 ETF 모멘텀 ===\n{sector_text}\n"
            f"{events_section}\n\n"
            "위 데이터를 기반으로 리스크 검증을 수행해:\n"
            f"1. 하드 규칙 (비중 {rc.max_position_pct:.0%}, 종목수 {rc.max_holdings}개, 현금 비중) 위반 여부 확인\n"
            "2. 테마 간 상관관계 (동일 매크로 리스크 노출) 분석\n"
            "3. 섹터 편중 (50% 한도) 확인\n"
            "4. 이벤트 리스크 평가\n"
            "5. 일일 현금 변화 한도 위반 여부 확인 (위 섹션 참조)\n"
            "6. 위반/위험 시 비중 조정 사항을 adjustments 에 기재 (type/action 변경 X)"
        )

        response = self._claude.ask_json(
            prompt=prompt,
            model=self._model,
            system_prompt=self.role_prompt,
            required_fields=["approved", "risk_score"],
        )

        if "error" in response:
            return AgentResult(
                agent_name=self.name,
                success=False,
                data=response,
                summary=f"리스크 검증 실패: {response.get('error')}",
            )

        risk_factors = response.get("risk_factors", [])
        adjustments = response.get("adjustments", [])
        approved = response.get("approved", False)
        score = response.get("risk_score", "?")

        # 코드 보존 정책 2단계: 매니저 정규화 decisions + LLM adjustments → final_decisions
        # LLM 은 type/action 을 결정하지 않는다 (코드가 보존)
        final_decisions_pre_clip = _build_final_decisions(decisions, adjustments)

        # 결정적 클리핑 재검증: 한도 내로 조정
        # holdings 를 전달해 REDUCE/EXIT/SWAP-EXIT 매도 수익을 cash 에 선반영
        final_decisions, clip_info = _clip_buy_decisions(
            decisions=final_decisions_pre_clip,
            cash=cash,
            total_asset=total_asset,
            lo=clip_lo,
            hi=clip_hi,
            holdings=portfolio,
        )
        response["final_decisions"] = final_decisions

        # 클리핑 이벤트 로깅
        if clip_info["applied"]:
            try:
                self._db.save_agent_report(
                    agent_name=self.name,
                    report_type="CashClip",
                    content=json.dumps({
                        "date": today,
                        "anchor": cash_anchor,
                        "today_regime": market_regime,
                        "bounds": {"lo": clip_lo, "hi": clip_hi},
                        "regime_shifted": cash_anchor is not None
                            and cash_anchor["market_regime"] != market_regime,
                        "clip_info": clip_info,
                    }, ensure_ascii=False),
                    summary=(
                        f"[CashClip] {clip_info['reason']} | "
                        f"원 현금비중 {clip_info['original_projected_cash_pct']:.1%} → "
                        f"조정 후 {clip_info['adjusted_projected_cash_pct']:.1%} "
                        f"(허용 {clip_lo:.0%}~{clip_hi:.0%}, 축소율 {clip_info['scale_factor']:.3f})"
                    ),
                )
            except Exception as e:
                logger.warning("[%s] CashClip 로그 저장 실패: %s", self.name, e)

        # 당일 확정 target_cash_pct 를 앵커로 저장 (내일 참조용)
        # bypass / lower_no_buy 경로는 신뢰할 수 있는 기준점이 아니고,
        # approved=False 는 비정상 결정이므로 저장하지 않는다.
        # (저장 시 다음날 [0%, 10%] 제약이 고착되어 매수가 사실상 봉쇄됨)
        #
        # upper_pass_through: 현금 과다(projected > hi)라 매수 다 해도 hi 이하로
        # 못 내려가는 경우. adjusted = hi(상한값) 으로 클램프되어 있는데, 이를
        # 그대로 앵커에 저장하면 실제 예상보다 낮은 값이 기록 → 다음날 매수 범위가
        # 부당하게 축소되어 누적 드리프트 발생. 따라서 실제 예상 현금
        # (original_projected_cash_pct) 을 그대로 저장해 정확도 유지.
        skip_reasons = ("bypass", "lower_no_buy")
        if approved and total_asset > 0 and clip_info["reason"] not in skip_reasons:
            anchor_value = (
                clip_info["original_projected_cash_pct"]
                if clip_info["reason"] == "upper_pass_through"
                else clip_info["adjusted_projected_cash_pct"]
            )
            try:
                self._db.save_target_cash_anchor(
                    date=today,
                    target_cash_pct=anchor_value,
                    market_regime=market_regime,
                )
            except Exception as e:
                logger.warning("[%s] 앵커 저장 실패: %s", self.name, e)

        # severity 별 카운트
        severity_counts = {}
        for rf in risk_factors:
            sev = rf.get("severity", "?")
            severity_counts[sev] = severity_counts.get(sev, 0) + 1
        severity_text = ", ".join(f"{k}:{v}" for k, v in severity_counts.items())

        clip_summary_tag = (
            f" | 클리핑 {clip_info['reason']}({clip_info['scale_factor']:.2f})"
            if clip_info["applied"] else ""
        )
        summary = (
            f"승인: {'O' if approved else 'X'} | "
            f"리스크 점수: {score}/10 | "
            f"리스크 요인: {len(risk_factors)}건 ({severity_text}) | "
            f"조정: {len(adjustments)}건"
            f"{clip_summary_tag}"
        )

        try:
            self._db.save_agent_report(
                agent_name=self.name,
                report_type="RiskCheck",
                content=summary,
                summary=summary,
            )
        except Exception as e:
            logger.warning("[%s] 보고서 저장 실패: %s", self.name, e)

        # market_regime을 통과시켜 전략 에이전트가 참조할 수 있도록
        response_with_regime = {**response, "market_regime": market_regime}

        return AgentResult(
            agent_name=self.name,
            success=True,
            data=response_with_regime,
            summary=summary,
            executive_summary=summary,
        )

    def collect(self) -> dict:
        """AnalystAgent 인터페이스 충족"""
        return {}

    def analyze(self, data: dict) -> AgentResult:
        """직접 사용하지 않음 - run_with_portfolio 사용"""
        return AgentResult(
            agent_name=self.name,
            success=False,
            data={},
            summary="run_with_portfolio()를 사용해주세요.",
        )
