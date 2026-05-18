"""LLM 응답 검증 - 스키마 검증 + 환각 체크

LLM 출력을 신뢰하기 전에 반드시 이 모듈로 검증한다.
"""
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ValidationResult:
    """검증 결과"""
    valid: bool
    cleaned_data: dict
    errors: list
    warnings: list


class ResponseValidator:
    """LLM 응답 스키마 + 환각 검증"""

    # 유효한 action 값
    VALID_ACTIONS = {"BUY", "SELL", "HOLD"}
    VALID_OUTLOOKS = {"상승", "하락", "횡보"}
    # 워치리스트 type 허용 집합 (SWAP 은 risk.py 단계에서 EXIT/ADD 로 정규화됨)
    VALID_WATCHLIST_TYPES = {"ADD", "REDUCE", "EXIT"}

    # 목표가 합리성 범위 (전일 종가 대비) - 한국 주식 상한가 +30% 감안
    PRICE_TOLERANCE = 0.20  # +-20% (중기 전략 기준)

    def __init__(self, known_stock_codes: set[str] | None = None, max_position_pct: float = 0.35):
        """
        Args:
            known_stock_codes: 유효한 종목 코드 집합 (한투 API에서 로드)
            max_position_pct: 1종목 최대 비중 (RiskConfig에서 전달)
        """
        self._known_codes = known_stock_codes or set()
        self.MAX_POSITION_PCT = max_position_pct

    def update_known_codes(self, codes: set[str]):
        """유효 종목 코드 업데이트"""
        self._known_codes = codes

    def validate_strategy_response(
        self, response: dict, current_prices: dict | None = None,
    ) -> ValidationResult:
        """전략 에이전트 응답 검증

        스키마:
        {
            "market_outlook": "상승/하락/횡보",
            "confidence": 0.0~1.0,
            "reasoning": str,
            "trades": [
                {
                    "stock_code": str,
                    "stock_name": str,
                    "action": "BUY/SELL/HOLD",
                    "reason": str,
                    "target_price": float (> 0),
                    "position_pct": float (0.0~0.35)
                }
            ]
        }
        """
        errors = []
        warnings = []
        current_prices = current_prices or {}

        # 최상위 필드 검증
        outlook = response.get("market_outlook", "")
        if outlook not in self.VALID_OUTLOOKS:
            warnings.append(f"market_outlook '{outlook}' 비표준 (상승/하락/횡보 권장)")

        confidence = response.get("confidence", 0)
        if not isinstance(confidence, (int, float)) or not (0 <= confidence <= 1):
            errors.append(f"confidence {confidence} 범위 초과 (0.0~1.0)")
            confidence = max(0, min(1, float(confidence) if isinstance(confidence, (int, float)) else 0))

        if not response.get("reasoning"):
            warnings.append("reasoning 누락")

        # trades 검증
        trades = response.get("trades", [])
        if not isinstance(trades, list):
            errors.append("trades가 리스트가 아님")
            trades = []

        cleaned_trades = []
        for i, trade in enumerate(trades):
            result = self._validate_single_trade(trade, i, current_prices)
            errors.extend(result["errors"])
            warnings.extend(result["warnings"])
            if result["valid"]:
                cleaned_trades.append(result["cleaned"])

        cleaned = {
            **response,
            "confidence": confidence,
            "trades": cleaned_trades,
        }

        return ValidationResult(
            valid=len(errors) == 0,
            cleaned_data=cleaned,
            errors=errors,
            warnings=warnings,
        )

    def validate_risk_response(self, response: dict) -> ValidationResult:
        """리스크 에이전트 응답 검증"""
        errors = []
        warnings = []

        approved = response.get("approved")
        if not isinstance(approved, bool):
            errors.append(f"approved가 bool이 아님: {approved}")

        risk_score = response.get("risk_score", 0)
        if not isinstance(risk_score, (int, float)) or not (1 <= risk_score <= 10):
            errors.append(f"risk_score {risk_score} 범위 초과 (1~10)")

        final_watchlist = response.get("final_watchlist", response.get("final_trades", []))
        final_decisions = response.get("final_decisions", [])
        items_to_check = final_decisions if final_decisions else final_watchlist

        if not isinstance(items_to_check, list):
            errors.append("final_decisions/final_watchlist가 리스트가 아님")
        else:
            for i, item in enumerate(items_to_check):
                if not isinstance(item, dict):
                    errors.append(f"final_decisions[{i}]가 dict가 아님")
                    continue
                pct = item.get("position_pct")
                if pct is not None:
                    if not isinstance(pct, (int, float)):
                        errors.append(f"final_decisions[{i}].position_pct 타입 오류: {type(pct).__name__}")
                    elif pct < 0 or pct > self.MAX_POSITION_PCT + 0.05:
                        warnings.append(f"final_decisions[{i}].position_pct={pct:.2f} 범위 의심")
                action = item.get("action", "")
                if action and action not in ("BUY", "SELL", "NONE"):
                    warnings.append(f"final_decisions[{i}].action='{action}' 비표준")

        return ValidationResult(
            valid=len(errors) == 0,
            cleaned_data=response,
            errors=errors,
            warnings=warnings,
        )


    def validate_watchlist_response(self, data: dict) -> ValidationResult:
        """워치리스트 응답 검증

        스키마:
        {
            "watchlist": [{
                "stock_code", "stock_name", "action",
                "entry_price", "chase_limit", "cancel_below",
                "take_profit_price", "stop_loss_price",
                "position_pct",
                "pre_market", "reason"
            }]
        }
        """
        errors = []
        warnings = []

        watchlist = data.get("watchlist", [])
        if not isinstance(watchlist, list):
            errors.append("watchlist가 리스트가 아님")
            return ValidationResult(valid=False, cleaned_data=data, errors=errors, warnings=warnings)

        if len(watchlist) > 8:
            errors.append(f"watchlist 종목 수 초과: {len(watchlist)}개 (최대 8개)")

        cleaned_items = []
        total_pct = 0.0

        for i, item in enumerate(watchlist):
            prefix = f"watchlist[{i}]"
            item_errors = []

            stock_code = str(item.get("stock_code", "")).strip()
            if not stock_code:
                item_errors.append(f"{prefix}: stock_code 누락")

            action = item.get("action", "")
            if action not in ("BUY", "SELL"):
                item_errors.append(f"{prefix}: action '{action}' (BUY/SELL만 허용)")

            entry_price = item.get("entry_price", 0)
            if not isinstance(entry_price, (int, float)) or entry_price <= 0:
                item_errors.append(f"{prefix}: entry_price 유효하지 않음")

            chase_limit = item.get("chase_limit", entry_price)
            if isinstance(chase_limit, (int, float)) and isinstance(entry_price, (int, float)):
                if action == "BUY" and chase_limit < entry_price:
                    warnings.append(f"{prefix}: chase_limit({chase_limit}) < entry_price({entry_price})")

            cancel_below = item.get("cancel_below", 0)
            if isinstance(cancel_below, (int, float)) and isinstance(entry_price, (int, float)):
                if action == "BUY" and cancel_below >= entry_price:
                    item_errors.append(f"{prefix}: cancel_below({cancel_below}) >= entry_price({entry_price})")

            tp = item.get("take_profit_price", 0)
            if action == "BUY" and isinstance(tp, (int, float)) and isinstance(entry_price, (int, float)):
                if tp > 0 and tp <= entry_price:
                    warnings.append(f"{prefix}: take_profit_price({tp}) <= entry_price({entry_price}), 무효화")
                    # 입력 원본 보존: 새 dict 로 교체 (이 함수 내 다른 mutation 패턴과 통일)
                    item = {**item, "take_profit_price": 0}
                elif not tp:
                    warnings.append(f"{prefix}: take_profit_price 미설정 (모니터 익절가 없음)")

            sl = item.get("stop_loss_price", 0)
            if action == "BUY" and isinstance(entry_price, (int, float)):
                if isinstance(sl, (int, float)) and sl > 0:
                    if sl >= entry_price:
                        item_errors.append(f"{prefix}: stop_loss_price({sl}) >= entry_price({entry_price})")
                else:
                    warnings.append(f"{prefix}: stop_loss_price 미설정 (모니터 종목별 손절 비활성)")

            position_pct = item.get("position_pct", 0)
            if isinstance(position_pct, (int, float)):
                if action == "SELL":
                    # SELL/EXIT는 position_pct 0.00 허용 (비중 축소/청산)
                    if position_pct < 0 or position_pct > 0.35:
                        item_errors.append(f"{prefix}: position_pct {position_pct:.2f} 범위 초과 (SELL: 0.00~0.35)")
                elif position_pct < 0.05 or position_pct > 0.35:
                    item_errors.append(f"{prefix}: position_pct {position_pct:.2f} 범위 초과 (0.05~0.35)")
                # BUY 측 비중만 총합에 합산 (SELL 은 현금을 늘리므로 제외)
                if not item_errors and action != "SELL":
                    total_pct += position_pct
            else:
                item_errors.append(f"{prefix}: position_pct 타입 오류")

            # 종목코드 환각 체크
            if self._known_codes and stock_code and stock_code not in self._known_codes:
                item_errors.append(f"{prefix}: 종목코드 '{stock_code}' 미존재 (환각 의심)")

            # type / sell_target_pct 검증 (코드 보존 정책의 2차 방어층)
            type_value = item.get("type") if "type" in item else None
            sell_target = item.get("sell_target_pct")
            if "type" not in item or type_value is None:
                item_errors.append(
                    f"{prefix}: type 미설정 — SELL/BUY 워치리스트는 type 필수 "
                    "(legacy 호환 종료, 누락 시 매도 차단 사고 재발)"
                )
            elif type_value not in self.VALID_WATCHLIST_TYPES:
                item_errors.append(
                    f"{prefix}: type '{type_value}' 비허용 (ADD/REDUCE/EXIT)"
                )
            else:
                # type↔action 일관성
                if type_value in ("REDUCE", "EXIT") and action != "SELL":
                    item_errors.append(
                        f"{prefix}: type={type_value}이면 action=SELL 이어야 함 (현재 {action})"
                    )
                elif type_value == "ADD" and action != "BUY":
                    item_errors.append(
                        f"{prefix}: type=ADD 이면 action=BUY 이어야 함 (현재 {action})"
                    )
                # sell_target_pct 검증
                if type_value == "REDUCE":
                    if not isinstance(sell_target, (int, float)) or isinstance(sell_target, bool):
                        item_errors.append(
                            f"{prefix}: REDUCE 인데 sell_target_pct 누락 또는 잘못된 타입"
                        )
                    elif sell_target < 0 or sell_target > 0.35:
                        item_errors.append(
                            f"{prefix}: sell_target_pct {sell_target:.2f} 범위 초과 (0.00~0.35)"
                        )
                else:  # EXIT, ADD
                    if sell_target is not None:
                        warnings.append(
                            f"{prefix}: type={type_value}인데 sell_target_pct 설정됨 - cleaned에서 None"
                        )
                        item = {**item, "sell_target_pct": None}

            errors.extend(item_errors)
            if not item_errors:
                cleaned_items.append(item)

        if total_pct > 0.80:
            warnings.append(f"watchlist 총 비중 {total_pct:.0%} (현금 부족 위험)")

        cleaned = {**data, "watchlist": cleaned_items}
        return ValidationResult(
            valid=len(errors) == 0,
            cleaned_data=cleaned,
            errors=errors,
            warnings=warnings,
        )

    def _validate_single_trade(
        self, trade: dict, index: int, current_prices: dict,
    ) -> dict:
        """단일 매매 항목 검증"""
        errors = []
        warnings = []
        prefix = f"trades[{index}]"

        # 필수 필드 존재 확인
        stock_code = str(trade.get("stock_code", "")).strip()
        stock_name = trade.get("stock_name", "")
        action = trade.get("action", "")
        target_price = trade.get("target_price", 0)
        position_pct = trade.get("position_pct", 0)

        if not stock_code:
            errors.append(f"{prefix}: stock_code 누락")
            return {"valid": False, "errors": errors, "warnings": warnings, "cleaned": trade}

        # 종목코드 환각 체크
        if self._known_codes and stock_code not in self._known_codes:
            errors.append(f"{prefix}: 종목코드 '{stock_code}' 미존재 (환각 의심)")

        # action 검증
        if action not in self.VALID_ACTIONS:
            errors.append(f"{prefix}: action '{action}' 비표준 (BUY/SELL/HOLD)")

        # 목표가 검증
        if not isinstance(target_price, (int, float)) or target_price <= 0:
            errors.append(f"{prefix}: target_price {target_price} 유효하지 않음 (양수 필요)")
        else:
            # 전일 종가 대비 합리성 체크
            prev_price = current_prices.get(stock_code)
            if prev_price and prev_price > 0:
                deviation = abs(target_price / prev_price - 1)
                if deviation > self.PRICE_TOLERANCE:
                    warnings.append(
                        f"{prefix}: 목표가 {target_price:,.0f}원이 "
                        f"전일 종가 {prev_price:,.0f}원 대비 {deviation:.1%} 괴리 "
                        f"(한도 ±{self.PRICE_TOLERANCE:.0%})"
                    )

        # 비중 검증
        if isinstance(position_pct, (int, float)):
            if position_pct < 0 or position_pct > self.MAX_POSITION_PCT:
                errors.append(f"{prefix}: position_pct {position_pct:.2f} 범위 초과 (0~{self.MAX_POSITION_PCT})")
                position_pct = max(0, min(self.MAX_POSITION_PCT, position_pct))
        else:
            errors.append(f"{prefix}: position_pct 타입 오류")
            position_pct = 0

        cleaned = {
            **trade,
            "stock_code": stock_code,
            "target_price": float(target_price) if isinstance(target_price, (int, float)) else 0,
            "position_pct": position_pct,
        }

        return {
            "valid": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "cleaned": cleaned,
        }
