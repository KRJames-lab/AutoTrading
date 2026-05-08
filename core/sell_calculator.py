"""매도 금액 계산 - 단일 진실 출처 (single source of truth).

risk.py:_compute_sell_proceeds (클리핑용 매도 수익 추정)와
trading.py:_calc_quantity (실제 매도 수량 결정)가 같은 공식을 따로
구현하면 동기화 누락 위험이 생긴다. 두 곳에서 모두 이 모듈의
compute_sell_amount() 를 호출해 동형성을 코드 레벨에서 보장한다.
"""


def compute_sell_amount(
    decision_type: str | None,
    sell_target_pct: float | None,
    position_pct: float | None,
    current_pct: float,
    total_asset: float,
) -> float:
    """매니저 결정 → 매도해야 하는 자산 금액 (원).

    Args:
        decision_type: 매니저 결정 유형. "EXIT", "REDUCE", "SWAP" 외에는 0 반환.
        sell_target_pct: REDUCE 시 잔존 목표 비중 (0.0~1.0). EXIT/SWAP에선 무시.
        position_pct: SWAP 의 매수측(position_pct>0) 식별용. 매도측은 None/0.
        current_pct: 현재 보유 비중 (= current_price × quantity / total_asset).
        total_asset: 일일 요약의 총자산.

    Returns:
        매도해야 하는 금액 (원). 무효 입력이면 0.0.

        - EXIT, SWAP-매도측: current_pct × total_asset (전량)
        - REDUCE: max(0, current_pct - sell_target_pct) × total_asset
        - 그 외 (HOLD/ADD/None/SWAP-매수측/무효 입력): 0.0
    """
    if total_asset <= 0 or current_pct <= 0:
        return 0.0

    if decision_type == "EXIT":
        return current_pct * total_asset

    if decision_type == "REDUCE":
        # bool 은 int 의 서브타입이라 isinstance(x, (int, float)) 만으로는 거른지 못함
        if not isinstance(sell_target_pct, (int, float)) or isinstance(sell_target_pct, bool):
            return 0.0
        if sell_target_pct < 0:
            return 0.0
        return max(0.0, current_pct - sell_target_pct) * total_asset

    if decision_type == "SWAP":
        is_buy_side = (
            isinstance(position_pct, (int, float))
            and not isinstance(position_pct, bool)
            and position_pct > 0
        )
        if is_buy_side:
            return 0.0
        return current_pct * total_asset

    return 0.0
