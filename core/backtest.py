"""백테스트 엔진 - 전략 시뮬레이션 및 성과 분석

과거 데이터로 전략의 유효성을 검증한다.
핵심 지표: Sharpe Ratio, Max Drawdown, Win Rate, Profit Factor
"""
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime

logger = logging.getLogger(__name__)


@dataclass
class BacktestTrade:
    """백테스트 매매 기록"""
    date: str
    stock_code: str
    stock_name: str
    action: str          # BUY / SELL
    price: float
    quantity: int
    pnl: float = 0       # 매도 시 손익
    pnl_pct: float = 0   # 매도 시 수익률


@dataclass
class BacktestResult:
    """백테스트 결과"""
    start_date: str
    end_date: str
    initial_capital: float
    final_capital: float
    total_return_pct: float
    annualized_return_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float
    win_rate: float
    profit_factor: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    avg_win_pct: float
    avg_loss_pct: float
    best_trade_pct: float
    worst_trade_pct: float
    calmar_ratio: float
    trades: list = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"=== 백테스트 결과 ({self.start_date} ~ {self.end_date}) ===\n"
            f"초기 자금: {self.initial_capital:,.0f}원\n"
            f"최종 자금: {self.final_capital:,.0f}원\n"
            f"총 수익률: {self.total_return_pct:+.2%}\n"
            f"연환산 수익률: {self.annualized_return_pct:+.2%}\n"
            f"최대 낙폭(MDD): {self.max_drawdown_pct:.2%}\n"
            f"샤프 비율: {self.sharpe_ratio:.2f}\n"
            f"칼마 비율: {self.calmar_ratio:.2f}\n"
            f"승률: {self.win_rate:.1%} ({self.winning_trades}승 {self.losing_trades}패)\n"
            f"Profit Factor: {self.profit_factor:.2f}\n"
            f"평균 수익: {self.avg_win_pct:+.2%} / 평균 손실: {self.avg_loss_pct:.2%}\n"
            f"최고: {self.best_trade_pct:+.2%} / 최저: {self.worst_trade_pct:.2%}"
        )


class BacktestEngine:
    """백테스트 엔진"""

    def __init__(self, initial_capital: float = 20_000_000):
        self._initial_capital = initial_capital

    def run(
        self,
        daily_decisions: list[dict],
        price_data: dict[str, dict[str, float]],
    ) -> BacktestResult:
        """백테스트 실행

        Args:
            daily_decisions: [
                {
                    "date": "2025-01-02",
                    "trades": [
                        {"stock_code": "005930", "action": "BUY", "quantity": 10, "price": 70000},
                        {"stock_code": "000660", "action": "SELL", "quantity": 5, "price": 150000},
                    ]
                },
                ...
            ]
            price_data: {
                "005930": {"2025-01-02": 70000, "2025-01-03": 71000, ...},
                ...
            }
        """
        cash = self._initial_capital
        positions = {}  # stock_code -> {"quantity": int, "avg_price": float}
        equity_curve = []
        trade_log = []

        dates = sorted(set(d["date"] for d in daily_decisions))

        for decision in daily_decisions:
            date = decision["date"]

            for trade in decision.get("trades", []):
                code = trade["stock_code"]
                action = trade["action"]
                qty = trade["quantity"]
                price = trade["price"]

                if action == "BUY" and cash >= price * qty:
                    cash -= price * qty
                    pos = positions.get(code, {"quantity": 0, "avg_price": 0})
                    total_qty = pos["quantity"] + qty
                    if total_qty > 0:
                        avg = (pos["avg_price"] * pos["quantity"] + price * qty) / total_qty
                    else:
                        avg = price
                    positions[code] = {"quantity": total_qty, "avg_price": avg}
                    trade_log.append(BacktestTrade(
                        date=date, stock_code=code, stock_name=code,
                        action="BUY", price=price, quantity=qty,
                    ))

                elif action == "SELL" and code in positions:
                    pos = positions[code]
                    sell_qty = min(qty, pos["quantity"])
                    pnl = (price - pos["avg_price"]) * sell_qty
                    pnl_pct = (price / pos["avg_price"] - 1) if pos["avg_price"] > 0 else 0
                    cash += price * sell_qty
                    remaining = pos["quantity"] - sell_qty
                    if remaining <= 0:
                        del positions[code]
                    else:
                        positions[code] = {**pos, "quantity": remaining}
                    trade_log.append(BacktestTrade(
                        date=date, stock_code=code, stock_name=code,
                        action="SELL", price=price, quantity=sell_qty,
                        pnl=pnl, pnl_pct=pnl_pct,
                    ))

            # 일일 평가
            stock_value = 0
            for code, pos in positions.items():
                day_price = price_data.get(code, {}).get(date, pos["avg_price"])
                stock_value += day_price * pos["quantity"]

            equity = cash + stock_value
            equity_curve.append({"date": date, "equity": equity})

        # 성과 계산
        return self._compute_metrics(equity_curve, trade_log, dates)

    def _compute_metrics(
        self,
        equity_curve: list[dict],
        trade_log: list[BacktestTrade],
        dates: list[str],
    ) -> BacktestResult:
        """성과 지표 계산"""
        if not equity_curve:
            return self._empty_result()

        equities = [e["equity"] for e in equity_curve]
        final = equities[-1]
        total_return = (final / self._initial_capital) - 1

        # MDD
        peak = equities[0]
        max_dd = 0
        for eq in equities:
            if eq > peak:
                peak = eq
            dd = (eq - peak) / peak
            if dd < max_dd:
                max_dd = dd

        # 일일 수익률
        daily_returns = []
        for i in range(1, len(equities)):
            if equities[i - 1] > 0:
                daily_returns.append(equities[i] / equities[i - 1] - 1)

        # 샤프 비율 (무위험 수익률 3.5% 가정)
        sharpe = 0
        if daily_returns:
            mean_ret = sum(daily_returns) / len(daily_returns)
            rf_daily = 0.035 / 252
            variance = sum((r - mean_ret) ** 2 for r in daily_returns) / max(len(daily_returns) - 1, 1)
            std = math.sqrt(variance)
            sharpe = (mean_ret - rf_daily) / std * math.sqrt(252) if std > 0 else 0

        # 연환산 수익률
        num_days = len(dates)
        years = num_days / 252
        ann_return = (1 + total_return) ** (1 / years) - 1 if years > 0 else 0

        # 칼마 비율
        calmar = ann_return / abs(max_dd) if max_dd != 0 else 0

        # 매매 통계 (매도 기준)
        sell_trades = [t for t in trade_log if t.action == "SELL"]
        wins = [t for t in sell_trades if t.pnl > 0]
        losses = [t for t in sell_trades if t.pnl <= 0]

        win_rate = len(wins) / len(sell_trades) if sell_trades else 0
        avg_win = sum(t.pnl_pct for t in wins) / len(wins) if wins else 0
        avg_loss = sum(t.pnl_pct for t in losses) / len(losses) if losses else 0

        total_profit = sum(t.pnl for t in wins)
        total_loss = abs(sum(t.pnl for t in losses))
        profit_factor = total_profit / total_loss if total_loss > 0 else float("inf")

        pnl_pcts = [t.pnl_pct for t in sell_trades]

        return BacktestResult(
            start_date=dates[0] if dates else "",
            end_date=dates[-1] if dates else "",
            initial_capital=self._initial_capital,
            final_capital=final,
            total_return_pct=total_return,
            annualized_return_pct=ann_return,
            max_drawdown_pct=max_dd,
            sharpe_ratio=sharpe,
            win_rate=win_rate,
            profit_factor=profit_factor,
            total_trades=len(sell_trades),
            winning_trades=len(wins),
            losing_trades=len(losses),
            avg_win_pct=avg_win,
            avg_loss_pct=avg_loss,
            best_trade_pct=max(pnl_pcts) if pnl_pcts else 0,
            worst_trade_pct=min(pnl_pcts) if pnl_pcts else 0,
            calmar_ratio=calmar,
            trades=trade_log,
        )

    def _empty_result(self) -> BacktestResult:
        return BacktestResult(
            start_date="", end_date="",
            initial_capital=self._initial_capital,
            final_capital=self._initial_capital,
            total_return_pct=0, annualized_return_pct=0,
            max_drawdown_pct=0, sharpe_ratio=0,
            win_rate=0, profit_factor=0,
            total_trades=0, winning_trades=0, losing_trades=0,
            avg_win_pct=0, avg_loss_pct=0,
            best_trade_pct=0, worst_trade_pct=0,
            calmar_ratio=0,
        )
