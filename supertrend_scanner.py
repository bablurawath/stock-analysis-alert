import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from technicals import calculate_rsi, calculate_supertrend
from telegram_client import send_telegram_alert

BASE_DIR = Path(__file__).resolve().parent
SUPERTREND_SENT_FILE = BASE_DIR / "supertrend_alerts_sent.json"

# Index tickers on Yahoo Finance
INDEX_TICKERS: Dict[str, str] = {
    "NIFTY 50": "%5ENSEI",
    "BANKNIFTY": "%5ENSEBANK",
}

# Official NIFTY 50 constituent symbols
NIFTY_50_SYMBOLS = [
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL",
    "BPCL", "CIPLA", "COALINDIA", "DRREDDY", "EICHERMOT",
    "ETERNAL", "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE",
    "HEROMOTOCO", "HINDALCO", "HINDUNILVR", "ICICIBANK", "INDIGO",
    "INFY", "ITC", "JIOFIN", "JSWSTEEL", "KOTAKBANK",
    "LT", "M&M", "MARUTI", "NESTLEIND", "NTPC",
    "ONGC", "POWERGRID", "RELIANCE", "SBILIFE", "SBIN",
    "SHRIRAMFIN", "SUNPHARMA", "TATACONSUM", "TATASTEEL", "TCS",
    "TECHM", "TITAN", "TMPV", "TRENT", "ULTRACEMCO", "WIPRO",
]

YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

_LAST_ST_SCAN_TS = 0.0


def _get_ist_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def _load_sent_keys() -> set:
    if SUPERTREND_SENT_FILE.exists():
        try:
            with open(SUPERTREND_SENT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return set(data)
        except Exception:
            pass
    return set()


def _mark_sent_keys(keys: List[str]) -> None:
    if not keys:
        return
    existing = list(_load_sent_keys())
    seen = set(existing)
    for k in keys:
        if k and k not in seen:
            existing.append(k)
            seen.add(k)
    try:
        with open(SUPERTREND_SENT_FILE, "w", encoding="utf-8") as f:
            json.dump(existing[-500:], f, indent=2)
    except Exception:
        pass


def check_symbol_supertrend_flip(
    symbol: str,
    interval: str = "15m",
    range_str: str = "5d",
    period: int = 10,
    multiplier: float = 3.0,
) -> Optional[Dict[str, Any]]:
    """
    Fetches OHLCV for `symbol` and checks Supertrend(10, 3) on both the current bar
    and the previous bar to detect fresh breakouts (SELL->BUY or BUY->SELL).
    """
    raw_upper = (symbol or "").strip().upper()
    is_index = raw_upper in INDEX_TICKERS
    ticker = INDEX_TICKERS[raw_upper] if is_index else f"{raw_upper.replace('&', '%26')}.NS"
    if not raw_upper:
        return None

    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval={interval}&range={range_str}"
    try:
        req = urllib.request.Request(url, headers=YAHOO_HEADERS)
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode())
        res_list = payload.get("chart", {}).get("result", [])
        if not res_list:
            return None
        res = res_list[0]
        meta = res.get("meta", {})
        quote = (res.get("indicators", {}).get("quote", []) or [{}])[0]
        raw_h = quote.get("high", [])
        raw_l = quote.get("low", [])
        raw_c = quote.get("close", [])
        raw_v = quote.get("volume", [])

        highs, lows, closes, vols = [], [], [], []
        for h, l, c, v in zip(raw_h, raw_l, raw_c, raw_v):
            if h is not None and l is not None and c is not None:
                highs.append(float(h))
                lows.append(float(l))
                closes.append(float(c))
                vols.append(float(v or 0.0))

        if len(closes) < period + 6:
            return None

        # Evaluate ONLY completed/closed candles ([:-1] vs [:-2]) so mid-candle wicks never false-trigger
        curr_st = calculate_supertrend(highs[:-1], lows[:-1], closes[:-1], period=period, multiplier=multiplier)
        prev_st = calculate_supertrend(highs[:-2], lows[:-2], closes[:-2], period=period, multiplier=multiplier)

        cmp = round(float(meta.get("regularMarketPrice") or closes[-1]), 2)
        rsi = calculate_rsi(closes[:-1], period=14)
        avg_vol = sum(vols[-22:-2]) / max(1, len(vols[-22:-2])) if len(vols) > 2 else 1.0
        vol_ratio = round((vols[-2] / avg_vol) if avg_vol > 0 else 1.0, 2)

        flipped = prev_st["signal"] != curr_st["signal"] and curr_st["signal"] in ("BUY", "SELL")
        return {
            "symbol": raw_upper,
            "is_index": is_index,
            "interval": interval,
            "cmp": cmp,
            "prev_signal": prev_st["signal"],
            "signal": curr_st["signal"],
            "supertrend_level": curr_st["level"],
            "prev_level": prev_st["level"],
            "flipped": flipped,
            "flip_type": ("BULLISH_BREAKOUT" if curr_st["signal"] == "BUY" else "BEARISH_BREAKDOWN") if flipped else "TRENDING",
            "rsi": rsi,
            "vol_ratio": vol_ratio,
        }
    except Exception:
        return None


def scan_nifty50_supertrend_breakouts(interval: str = "15m", range_str: str = "5d") -> Dict[str, Any]:
    """Scans NIFTY 50 & BANKNIFTY indices plus all NIFTY 50 stocks in parallel for fresh Supertrend (10, 3) breakouts."""
    targets = list(INDEX_TICKERS.keys()) + NIFTY_50_SYMBOLS
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda s: check_symbol_supertrend_flip(s, interval=interval, range_str=range_str), targets))

    valid = [r for r in results if r is not None]
    breakouts = [r for r in valid if r.get("flipped")]
    # Prioritize index breakouts first
    breakouts.sort(key=lambda r: (0 if r.get("is_index") else 1, r["symbol"]))
    bullish = [r for r in breakouts if r["signal"] == "BUY"]
    bearish = [r for r in breakouts if r["signal"] == "SELL"]

    return {
        "status": "OK",
        "interval": interval,
        "scanned_count": len(valid),
        "breakout_count": len(breakouts),
        "bullish_breakouts": bullish,
        "bearish_breakouts": bearish,
        "breakouts": breakouts,
        "checked_at": _get_ist_now().strftime("%d-%m-%Y %I:%M:%S %p IST"),
    }


def broadcast_nifty50_supertrend_alerts(force: bool = False, interval: str = "15m") -> Dict[str, Any]:
    """
    Runs every ~5 minutes during live market hours (09:20-15:25 IST) and sends
    Telegram alerts whenever a NIFTY 50 stock breaks Supertrend(10, 3) in either direction.
    Deduplicated per symbol + direction per day so it never spams.
    """
    global _LAST_ST_SCAN_TS
    now_ts = time.time()
    if not force and (now_ts - _LAST_ST_SCAN_TS) < 300:
        return {"status": "COOLDOWN", "message": "Supertrend scan cooldown active (5m)."}

    now_ist = _get_ist_now()
    if not force:
        if now_ist.weekday() >= 5:
            return {"status": "SKIPPED", "message": "Weekend — market closed."}
        mins = now_ist.hour * 60 + now_ist.minute
        if mins < (9 * 60 + 20) or mins > (15 * 60 + 25):
            return {"status": "SKIPPED", "message": "Outside live market hours (09:20–15:25 IST)."}

    _LAST_ST_SCAN_TS = now_ts
    scan = scan_nifty50_supertrend_breakouts(interval=interval, range_str="5d" if interval == "15m" else "3mo")
    breakouts = scan.get("breakouts", [])
    if not breakouts:
        return {"status": "NO_BREAKOUTS", "message": f"Scanned {scan['scanned_count']} NIFTY 50 stocks ({interval}): no fresh Supertrend flips."}

    today_iso = now_ist.strftime("%Y-%m-%d")
    sent_keys = _load_sent_keys()
    fresh = []
    for b in breakouts:
        dkey = f"ST_{today_iso}_{b['symbol']}_{b['signal']}_{interval}"
        if dkey not in sent_keys:
            fresh.append((dkey, b))

    if not fresh:
        return {"status": "ALREADY_SENT", "message": "All current NIFTY 50 Supertrend flips were already notified today."}

    newly_sent = []
    sent_count = 0
    for dkey, b in fresh[:8]:
        is_bull = b["signal"] == "BUY"
        icon = "🚀" if is_bull else "💥"
        prefix = "INDEX " if b.get("is_index") else ""
        title = f"{prefix}BULLISH SUPERTREND BREAKOUT" if is_bull else f"{prefix}BEARISH SUPERTREND BREAKDOWN"
        metrics_line = (
            f"📊 *RSI*: {b['rsi']}"
            if b.get("is_index")
            else f"📊 *RSI*: {b['rsi']} | *Volume*: {b['vol_ratio']}x Avg"
        )
        lines = [
            f"{icon} *{title}: {b['symbol']}* ({interval} Supertrend 10,3)",
            f"🔄 *Flip*: {b['prev_signal']} ➔ *{b['signal']}*",
            f"💰 *CMP*: *₹{b['cmp']:,.2f}* | *Supertrend Level*: ₹{b['supertrend_level']:,.2f}",
            metrics_line,
            f"🕒 _{scan['checked_at']}_",
        ]
        if send_telegram_alert("\n".join(lines)):
            newly_sent.append(dkey)
            sent_count += 1

    _mark_sent_keys(newly_sent)
    if sent_count > 0:
        return {"status": "SUCCESS", "sent_count": sent_count, "breakouts": [b for _, b in fresh[:8]]}
    return {"status": "FAILED", "message": "Failed to send Supertrend Telegram alert(s)."}


_LAST_INDEX_1M_SCAN_TS = 0.0
_INDEX_1M_LAST_ALERT: Dict[str, Dict[str, Any]] = {}


def scan_index_1m_supertrend_breakouts() -> Dict[str, Any]:
    """Scans NIFTY 50 and BANKNIFTY on 1-minute candles for Supertrend(10, 3) breakouts."""
    with ThreadPoolExecutor(max_workers=2) as ex:
        results = list(ex.map(
            lambda s: check_symbol_supertrend_flip(s, interval="1m", range_str="1d"),
            list(INDEX_TICKERS.keys()),
        ))
    valid = [r for r in results if r is not None]
    breakouts = [r for r in valid if r.get("flipped")]
    return {
        "status": "OK",
        "interval": "1m",
        "scanned_count": len(valid),
        "breakout_count": len(breakouts),
        "indices": valid,
        "breakouts": breakouts,
        "checked_at": _get_ist_now().strftime("%d-%m-%Y %I:%M:%S %p IST"),
    }


def broadcast_index_1m_supertrend_alerts(force: bool = False) -> Dict[str, Any]:
    """
    Runs every 30 seconds during live market hours (09:16-15:28 IST Mon-Fri) for
    NIFTY 50 & BANKNIFTY 1-minute candles. Sends Telegram alert on fresh Supertrend flip
    with a 5-minute per-index anti-whipsaw cooldown and flip-direction tracking.
    """
    global _LAST_INDEX_1M_SCAN_TS
    now_ts = time.time()
    if not force and (now_ts - _LAST_INDEX_1M_SCAN_TS) < 28:
        return {"status": "COOLDOWN", "message": "1m index scan cooldown active (30s)."}

    now_ist = _get_ist_now()
    if not force:
        if now_ist.weekday() >= 5:
            return {"status": "SKIPPED", "message": "Weekend — market closed."}
        mins = now_ist.hour * 60 + now_ist.minute
        if mins < (9 * 60 + 16) or mins > (15 * 60 + 28):
            return {"status": "SKIPPED", "message": "Outside live market hours (09:16–15:28 IST)."}

    _LAST_INDEX_1M_SCAN_TS = now_ts
    scan = scan_index_1m_supertrend_breakouts()
    breakouts = scan.get("breakouts", [])
    if not breakouts:
        return {"status": "NO_BREAKOUTS", "message": "No 1m index Supertrend flips right now."}

    today_iso = now_ist.strftime("%Y-%m-%d")
    sent_count = 0
    notified = []
    for b in breakouts:
        sym = b["symbol"]
        prev_rec = _INDEX_1M_LAST_ALERT.get(sym) or {}
        # Anti-whipsaw: skip if same date + same signal already alerted, or alerted < 5 min ago
        if prev_rec.get("date") == today_iso:
            if prev_rec.get("signal") == b["signal"]:
                continue
            if (now_ts - float(prev_rec.get("ts") or 0.0)) < 300:
                continue

        is_bull = b["signal"] == "BUY"
        icon = "🚀" if is_bull else "💥"
        title = "INDEX 1M BULLISH SUPERTREND BREAKOUT" if is_bull else "INDEX 1M BEARISH SUPERTREND BREAKDOWN"
        lines = [
            f"{icon} *{title}: {sym}* (1m Supertrend 10,3)",
            f"🔄 *Flip*: {b['prev_signal']} ➔ *{b['signal']}*",
            f"💰 *CMP*: *₹{b['cmp']:,.2f}* | *Supertrend Level*: ₹{b['supertrend_level']:,.2f}",
            f"📊 *RSI (1m)*: {b['rsi']}",
            f"🕒 _{scan['checked_at']}_",
        ]
        if send_telegram_alert("\n".join(lines)):
            _INDEX_1M_LAST_ALERT[sym] = {"date": today_iso, "signal": b["signal"], "ts": now_ts}
            sent_count += 1
            notified.append(b)

    if sent_count > 0:
        return {"status": "SUCCESS", "sent_count": sent_count, "breakouts": notified}
    return {"status": "COOLDOWN_OR_ALREADY_SENT", "message": "1m index flip skipped due to anti-whipsaw cooldown or same-direction alert."}
