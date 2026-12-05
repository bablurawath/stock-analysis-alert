import json
import math
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from technicals import calculate_supertrend

YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

DEFAULT_UNIVERSE = [
    "RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS",
    "SBIN", "AXISBANK", "LT", "BHARTIARTL", "KOTAKBANK",
    "BAJFINANCE", "MARUTI", "SUNPHARMA", "TATASTEEL", "TRENT",
]


def _fetch_ohlcv(symbol: str, interval: str, range_str: str) -> Optional[Tuple[List[float], List[float], List[float], List[float], List[float]]]:
    clean = symbol.strip().upper().replace("&", "%26")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{clean}.NS?interval={interval}&range={range_str}"
    try:
        req = urllib.request.Request(url, headers=YAHOO_HEADERS)
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode())
        res_list = payload.get("chart", {}).get("result", [])
        if not res_list:
            return None
        q = (res_list[0].get("indicators", {}).get("quote", []) or [{}])[0]
        opens, highs, lows, closes, vols = [], [], [], [], []
        for o, h, l, c, v in zip(
            q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", []), q.get("volume", [])
        ):
            if o is not None and h is not None and l is not None and c is not None:
                opens.append(float(o))
                highs.append(float(h))
                lows.append(float(l))
                closes.append(float(c))
                vols.append(float(v or 0.0))
        if len(closes) < 50:
            return None
        return opens, highs, lows, closes, vols
    except Exception:
        return None


def _ema_series(closes: List[float], period: int) -> List[float]:
    n = len(closes)
    out = [0.0] * n
    if n < period:
        return out
    k = 2.0 / (period + 1)
    ema = sum(closes[:period]) / period
    out[period - 1] = ema
    for i in range(period, n):
        ema = closes[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def _adx_series(highs: List[float], lows: List[float], closes: List[float], period: int = 14) -> List[float]:
    n = len(closes)
    adx = [0.0] * n
    if n < period * 2 + 2:
        return adx

    tr_list = [0.0] * n
    pdm = [0.0] * n
    ndm = [0.0] * n
    for i in range(1, n):
        tr_list[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        ndm[i] = dn if (dn > up and dn > 0) else 0.0

    atr = sum(tr_list[1:period + 1])
    s_pdm = sum(pdm[1:period + 1])
    s_ndm = sum(ndm[1:period + 1])
    dx_list = [0.0] * n

    for i in range(period, n):
        if i > period:
            atr = atr - (atr / period) + tr_list[i]
            s_pdm = s_pdm - (s_pdm / period) + pdm[i]
            s_ndm = s_ndm - (s_ndm / period) + ndm[i]
        if atr <= 0:
            continue
        pdi = 100.0 * (s_pdm / atr)
        ndi = 100.0 * (s_ndm / atr)
        denom = pdi + ndi
        dx_list[i] = 100.0 * abs(pdi - ndi) / denom if denom > 0 else 0.0

    start_adx = period * 2
    if start_adx < n:
        val = sum(dx_list[period:start_adx]) / period
        adx[start_adx - 1] = val
        for i in range(start_adx, n):
            val = ((val * (period - 1)) + dx_list[i]) / period
            adx[i] = val
    return adx


def _supertrend_signals(highs: List[float], lows: List[float], closes: List[float], period: int = 10, mult: float = 3.0) -> List[str]:
    n = len(closes)
    sigs = ["NEUTRAL"] * n
    if n < period + 2:
        return sigs
    trs = [highs[0] - lows[0]] + [
        max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        for i in range(1, n)
    ]
    atr = [0.0] * n
    atr[period - 1] = sum(trs[:period]) / period
    for i in range(period, n):
        atr[i] = (atr[i - 1] * (period - 1) + trs[i]) / period

    fub = [0.0] * n
    flb = [0.0] * n
    trend_up = True
    for i in range(period - 1, n):
        hl2 = (highs[i] + lows[i]) / 2.0
        bub = hl2 + mult * atr[i]
        blb = hl2 - mult * atr[i]
        if i == period - 1:
            fub[i], flb[i] = bub, blb
            trend_up = closes[i] >= hl2
            sigs[i] = "BUY" if trend_up else "SELL"
            continue
        fub[i] = bub if (bub < fub[i - 1] or closes[i - 1] > fub[i - 1]) else fub[i - 1]
        flb[i] = blb if (blb > flb[i - 1] or closes[i - 1] < flb[i - 1]) else flb[i - 1]
        if trend_up and closes[i] < flb[i]:
            trend_up = False
        elif not trend_up and closes[i] > fub[i]:
            trend_up = True
        sigs[i] = "BUY" if trend_up else "SELL"
    return sigs


def _simulate_symbol(
    symbol: str,
    interval: str,
    range_str: str,
    cost_pct: float,
    filtered: bool,
) -> List[float]:
    data = _fetch_ohlcv(symbol, interval, range_str)
    if not data:
        return []
    opens, highs, lows, closes, vols = data
    n = len(closes)
    sigs = _supertrend_signals(highs, lows, closes, 10, 3.0)
    ema200 = _ema_series(closes, 200) if filtered else []
    adx = _adx_series(highs, lows, closes, 14) if filtered else []

    trade_returns: List[float] = []
    in_pos = False
    entry_px = 0.0
    start_idx = 205 if (filtered and n > 210) else 25

    for i in range(start_idx, n - 1):
        prev_s = sigs[i - 1]
        curr_s = sigs[i]
        if not in_pos:
            if prev_s == "SELL" and curr_s == "BUY":
                if filtered:
                    if n > 210 and ema200[i] > 0 and closes[i] <= ema200[i]:
                        continue
                    if adx[i] <= 25.0:
                        continue
                    avg_v = sum(vols[max(0, i - 20):i]) / max(1, min(20, i))
                    if avg_v > 0 and (vols[i] / avg_v) < 1.2:
                        continue
                # Enter at next bar's open (zero look-ahead)
                entry_px = opens[i + 1] if opens[i + 1] > 0 else closes[i]
                in_pos = True
        else:
            if curr_s == "SELL":
                exit_px = opens[i + 1] if opens[i + 1] > 0 else closes[i]
                raw_ret = ((exit_px - entry_px) / entry_px) * 100.0
                net_ret = raw_ret - cost_pct
                trade_returns.append(round(net_ret, 3))
                in_pos = False
    return trade_returns


def run_timeframe_backtest(
    interval: str,
    range_str: str,
    cost_pct: float,
    filtered: bool,
    universe: List[str] = DEFAULT_UNIVERSE,
) -> Dict[str, Any]:
    with ThreadPoolExecutor(max_workers=6) as ex:
        per_sym = list(ex.map(lambda s: _simulate_symbol(s, interval, range_str, cost_pct, filtered), universe))

    all_trades = [r for sub in per_sym for r in sub]
    if not all_trades:
        return {
            "interval": interval,
            "range": range_str,
            "filtered": filtered,
            "trades": 0,
            "win_rate_pct": 0.0,
            "avg_win_pct": 0.0,
            "avg_loss_pct": 0.0,
            "profit_factor": 0.0,
            "total_net_pct": 0.0,
            "max_consec_losses": 0,
            "max_drawdown_pct": 0.0,
        }

    wins = [t for t in all_trades if t > 0]
    losses = [t for t in all_trades if t <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else 99.0

    # Max consecutive losses & equity drawdown (assuming equal 10% position sizing per trade or cumulative % curve)
    max_consec = 0
    cur_consec = 0
    eq = 100.0
    peak = 100.0
    max_dd = 0.0
    for t in all_trades:
        if t <= 0:
            cur_consec += 1
            max_consec = max(max_consec, cur_consec)
        else:
            cur_consec = 0
        # 20% portfolio allocation per swing/trade
        eq = eq * (1.0 + (t / 100.0) * 0.20)
        peak = max(peak, eq)
        dd = ((peak - eq) / peak) * 100.0
        max_dd = max(max_dd, dd)

    return {
        "interval": interval,
        "range": range_str,
        "filtered": filtered,
        "trades": len(all_trades),
        "win_rate_pct": round((len(wins) / len(all_trades)) * 100.0, 1),
        "avg_win_pct": round(sum(wins) / len(wins), 2) if wins else 0.0,
        "avg_loss_pct": round(sum(losses) / len(losses), 2) if losses else 0.0,
        "profit_factor": pf,
        "total_net_pct": round(sum(all_trades), 2),
        "portfolio_ret_pct": round(eq - 100.0, 2),
        "max_consec_losses": max_consec,
        "max_drawdown_pct": round(max_dd, 2),
    }


if __name__ == "__main__":
    configs = [
        ("1m", "7d", 0.08),
        ("15m", "60d", 0.08),
        ("1h", "730d", 0.15),
        ("1d", "5y", 0.25),
    ]
    for interval, rng, cost in configs:
        for filt in (False, True):
            res = run_timeframe_backtest(interval, rng, cost, filt)
            label = "FILTERED (ST+ADX>25+EMA200+Vol)" if filt else "RAW Supertrend(10,3)         "
            print(
                f"{interval:3s} ({rng:4s}) | {label} | "
                f"Trades: {res['trades']:4d} | Win: {res['win_rate_pct']:5.1f}% | "
                f"AvgW: +{res['avg_win_pct']:4.2f}% AvgL: {res['avg_loss_pct']:5.2f}% | "
                f"PF: {res['profit_factor']:4.2f} | NetSum: {res['total_net_pct']:+7.2f}% | "
                f"PortRet: {res.get('portfolio_ret_pct', 0):+6.2f}% | MaxDD: {res['max_drawdown_pct']:5.2f}% | "
                f"MaxStreakL: {res['max_consec_losses']}"
            )
