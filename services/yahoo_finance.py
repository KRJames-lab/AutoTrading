"""Yahoo Finance 서비스 - 글로벌 시장, VIX, 환율, 원자재 데이터"""
import logging
from datetime import datetime, timedelta

import yfinance as yf

logger = logging.getLogger(__name__)

# 주요 티커 심볼
TICKERS = {
    # 미국 3대 지수
    "sp500": "^GSPC",
    "nasdaq": "^IXIC",
    "dow": "^DJI",
    # 유럽
    "dax": "^GDAXI",
    "ftse": "^FTSE",
    "stoxx50": "^STOXX50E",
    # 아시아
    "nikkei": "^N225",
    "shanghai": "000001.SS",
    "hangseng": "^HSI",
    # 한국
    "kospi": "^KS11",
    "kosdaq": "^KQ11",
    # 변동성
    "vix": "^VIX",
    # 환율
    "usd_krw": "KRW=X",
    "usd_jpy": "JPY=X",
    "eur_usd": "EURUSD=X",
    # 원자재
    "gold": "GC=F",
    "oil_wti": "CL=F",
    "copper": "HG=F",
    # 미국 국채
    "us10y": "^TNX",
    # 미국 선물
    "sp500_future": "ES=F",
    "nasdaq_future": "NQ=F",
}


class YahooFinanceService:
    """Yahoo Finance 데이터 수집"""

    def get_quote(self, symbol: str) -> dict:
        """단일 종목/지수 현재 데이터"""
        try:
            ticker = yf.Ticker(symbol)
            info = ticker.fast_info
            return {
                "symbol": symbol,
                "price": getattr(info, "last_price", None),
                "previous_close": getattr(info, "previous_close", None),
                "change_pct": self._calc_change(
                    getattr(info, "last_price", 0),
                    getattr(info, "previous_close", 0),
                ),
                "currency": getattr(info, "currency", ""),
            }
        except Exception as e:
            logger.warning("[Yahoo] %s 조회 실패: %s", symbol, e)
            return {"symbol": symbol, "error": str(e)}

    def get_multiple_quotes(self, symbols: list[str]) -> dict[str, dict]:
        """여러 종목 일괄 조회"""
        results = {}
        for symbol in symbols:
            results[symbol] = self.get_quote(symbol)
        return results

    def get_history(self, symbol: str, days: int = 120) -> list[float]:
        """종가 이력 (최근 N일)"""
        try:
            ticker = yf.Ticker(symbol)
            hist = ticker.history(period=f"{days}d")
            if hist.empty:
                return []
            return hist["Close"].tolist()
        except Exception as e:
            logger.warning("[Yahoo] %s 이력 조회 실패: %s", symbol, e)
            return []

    def get_us_market(self) -> dict:
        """미국 3대 지수"""
        symbols = [TICKERS["sp500"], TICKERS["nasdaq"], TICKERS["dow"]]
        quotes = self.get_multiple_quotes(symbols)
        return {
            "sp500": quotes.get(TICKERS["sp500"], {}),
            "nasdaq": quotes.get(TICKERS["nasdaq"], {}),
            "dow": quotes.get(TICKERS["dow"], {}),
        }

    def get_europe_market(self) -> dict:
        """유럽 주요 지수"""
        symbols = [TICKERS["dax"], TICKERS["ftse"], TICKERS["stoxx50"]]
        quotes = self.get_multiple_quotes(symbols)
        return {
            "dax": quotes.get(TICKERS["dax"], {}),
            "ftse": quotes.get(TICKERS["ftse"], {}),
            "stoxx50": quotes.get(TICKERS["stoxx50"], {}),
        }

    def get_asia_market(self) -> dict:
        """아시아 시장"""
        symbols = [TICKERS["nikkei"], TICKERS["shanghai"], TICKERS["hangseng"]]
        quotes = self.get_multiple_quotes(symbols)
        return {
            "nikkei": quotes.get(TICKERS["nikkei"], {}),
            "shanghai": quotes.get(TICKERS["shanghai"], {}),
            "hangseng": quotes.get(TICKERS["hangseng"], {}),
        }

    def get_forex(self) -> dict:
        """주요 환율"""
        symbols = [TICKERS["usd_krw"], TICKERS["usd_jpy"], TICKERS["eur_usd"]]
        quotes = self.get_multiple_quotes(symbols)
        return {
            "usd_krw": quotes.get(TICKERS["usd_krw"], {}),
            "usd_jpy": quotes.get(TICKERS["usd_jpy"], {}),
            "eur_usd": quotes.get(TICKERS["eur_usd"], {}),
        }

    def get_commodities(self) -> dict:
        """원자재"""
        symbols = [TICKERS["gold"], TICKERS["oil_wti"], TICKERS["copper"]]
        quotes = self.get_multiple_quotes(symbols)
        return {
            "gold": quotes.get(TICKERS["gold"], {}),
            "oil_wti": quotes.get(TICKERS["oil_wti"], {}),
            "copper": quotes.get(TICKERS["copper"], {}),
        }

    def get_vix(self) -> dict:
        """VIX 공포 지수"""
        return self.get_quote(TICKERS["vix"])

    def get_us_futures(self) -> dict:
        """미국 선물 (장 시작 전 방향 참고)"""
        symbols = [TICKERS["sp500_future"], TICKERS["nasdaq_future"]]
        quotes = self.get_multiple_quotes(symbols)
        return {
            "sp500_future": quotes.get(TICKERS["sp500_future"], {}),
            "nasdaq_future": quotes.get(TICKERS["nasdaq_future"], {}),
        }

    def get_kospi_history(self, days: int = 120) -> list[float]:
        """코스피 종가 이력 (레짐 분류용)"""
        return self.get_history(TICKERS["kospi"], days)

    def get_news(self, symbol: str = "^KS11") -> list[dict]:
        """Yahoo Finance 뉴스"""
        try:
            ticker = yf.Ticker(symbol)
            news = ticker.news or []
            return [
                {
                    "title": item.get("title", ""),
                    "publisher": item.get("publisher", ""),
                    "link": item.get("link", ""),
                    "published": datetime.fromtimestamp(
                        item.get("providerPublishTime", 0)
                    ).strftime("%Y-%m-%d %H:%M") if item.get("providerPublishTime") else "",
                    "source": "Yahoo Finance",
                }
                for item in news[:20]
            ]
        except Exception as e:
            logger.warning("[Yahoo] 뉴스 조회 실패: %s", e)
            return []

    def _calc_change(self, current: float, previous: float) -> float:
        if not previous or previous == 0:
            return 0
        return (current / previous - 1)
