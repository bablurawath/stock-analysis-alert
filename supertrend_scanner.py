import csv
import io
import json
import threading
import time
import urllib.request
import urllib3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from backtester import _adx_series, _ema_series
from fno_service import NSE_FNO_SYMBOLS, refresh_live_nse_fno_symbols
from technicals import calculate_rsi, calculate_supertrend
from config import TELEGRAM_SUPERTREND_CHAT_ID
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

    try:
        highs, lows, closes, vols = [], [], [], []
        cmp_override = None

        # Primary: Official NSE candles from Upstox v2 (for BOTH stocks and NIFTY/BANKNIFTY indices)
        if interval in ("1m", "5m", "15m", "30m", "1h", "1d"):
            try:
                from upstox_client import get_upstox_candles
                days_map = {"1m": 2, "5m": 4, "15m": 5, "30m": 10, "1h": 25, "1d": 120}
                u_bars = get_upstox_candles(raw_upper, interval=interval, days=days_map.get(interval, 10))
                if len(u_bars) >= period + 6:
                    highs = [b["h"] for b in u_bars]
                    lows = [b["l"] for b in u_bars]
                    closes = [b["c"] for b in u_bars]
                    vols = [b["v"] for b in u_bars]
                    cmp_override = closes[-1]
            except Exception:
                pass

        # Fallback: Yahoo Finance chart API (used for indices or when Upstox is offline)
        if len(closes) < period + 6:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval={interval}&range={range_str}"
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
            cmp_override = meta.get("regularMarketPrice")

        if len(closes) < period + 6:
            return None

        # Evaluate ONLY completed/closed candles ([:-1] vs [:-2]) so mid-candle wicks never false-trigger
        curr_st = calculate_supertrend(highs[:-1], lows[:-1], closes[:-1], period=period, multiplier=multiplier)
        prev_st = calculate_supertrend(highs[:-2], lows[:-2], closes[:-2], period=period, multiplier=multiplier)

        cmp = round(float(cmp_override or closes[-1]), 2)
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


_LAST_ST_SCAN_TS_MAP: Dict[str, float] = {}


def _passes_high_conviction_stock_alert(b: Dict[str, Any], min_vol_ratio: float = 1.8) -> bool:
    """
    Multi-timeframe conviction filter for stock-level 15m Supertrend Telegram alerts.
    Requires:
      1. Volume surge >= min_vol_ratio (1.8x)
      2. RSI momentum confirmation (BUY >= 52, SELL <= 48)
      3. Full 1D 20/50/200 EMA + 1D Supertrend + day_chg_pct alignment
      4. 1H Supertrend agreement (blocks counter-trend bounces like MRPL)
    """
    if not b:
        return False
    sig = b.get("signal")
    if sig not in ("BUY", "SELL"):
        return False
    vol_r = float(b.get("vol_ratio") or 0.0)
    if vol_r < min_vol_ratio:
        return False
    rsi = float(b.get("rsi") or 50.0)
    if sig == "BUY" and rsi < 52.0:
        return False
    if sig == "SELL" and rsi > 48.0:
        return False

    sym = b.get("symbol", "")
    try:
        from technicals import get_stock_technicals
        t1d = get_stock_technicals(sym) or {}
        c1d = float(t1d.get("current_price") or b.get("cmp") or 0.0)
        e20 = float(t1d.get("ema20") or 0.0)
        e50 = float(t1d.get("ema50") or 0.0)
        e200 = float(t1d.get("ema200") or 0.0)
        st1d = (t1d.get("supertrend_signal") or "").upper()
        day_chg = float(t1d.get("day_chg_pct") or 0.0)
        if not (e20 > 0 and e50 > 0 and e200 > 0):
            return False
        if sig == "BUY":
            if not (c1d > e20 and c1d > e50 and c1d > e200):
                return False
            if st1d and st1d != "BUY":
                return False
            if day_chg <= 0.0:
                return False
        else:
            if not (c1d < e20 and c1d < e50 and c1d < e200):
                return False
            if st1d and st1d != "SELL":
                return False
            if day_chg >= 0.0:
                return False
    except Exception:
        return False

    try:
        st1h = check_symbol_supertrend_flip(sym, interval="1h", range_str="1mo")
        if not st1h or st1h.get("signal") != sig:
            return False
    except Exception:
        return False

    return True


def broadcast_nifty50_supertrend_alerts(force: bool = False, interval: str = "15m") -> Dict[str, Any]:
    """
    Runs every ~5 minutes during live market hours (09:20-15:25 IST) and sends
    Telegram alerts whenever a NIFTY 50 stock breaks Supertrend(10, 3) in either direction.
    Deduplicated per symbol + direction + interval per day so it never spams.
    """
    now_ts = time.time()
    last_ts = _LAST_ST_SCAN_TS_MAP.get(interval, 0.0)
    if not force and (now_ts - last_ts) < 300:
        return {"status": "COOLDOWN", "message": f"Supertrend {interval} scan cooldown active (5m)."}

    now_ist = _get_ist_now()
    if not force:
        if now_ist.weekday() >= 5:
            return {"status": "SKIPPED", "message": "Weekend — market closed."}
        mins = now_ist.hour * 60 + now_ist.minute
        if mins < (9 * 60 + 20) or mins > (15 * 60 + 25):
            return {"status": "SKIPPED", "message": "Outside live market hours (09:20–15:25 IST)."}

    _LAST_ST_SCAN_TS_MAP[interval] = now_ts
    rng = "5d" if interval in ("5m", "15m") else "3mo"
    scan = scan_nifty50_supertrend_breakouts(interval=interval, range_str=rng)
    breakouts = scan.get("breakouts", [])
    if not breakouts:
        return {"status": "NO_BREAKOUTS", "message": f"Scanned {scan['scanned_count']} NIFTY 50 stocks ({interval}): no fresh Supertrend flips."}

    today_iso = now_ist.strftime("%Y-%m-%d")
    sent_keys = _load_sent_keys()
    fresh = []
    for b in sorted(breakouts, key=lambda x: float(x.get("vol_ratio") or 0.0), reverse=True):
        # For stock alerts, require multi-timeframe high-conviction alignment (Vol >= 1.8x, RSI, 1D EMA/ST, 1H ST)
        if not b.get("is_index") and not _passes_high_conviction_stock_alert(b, min_vol_ratio=1.8):
            continue
        dkey = f"ST_{today_iso}_{b['symbol']}_{b['signal']}_{interval}"
        if dkey not in sent_keys:
            fresh.append((dkey, b))

    if not fresh:
        return {"status": "ALREADY_SENT", "message": "All high-conviction NIFTY 50 Supertrend flips were already notified today."}

    newly_sent = []
    sent_count = 0
    for dkey, b in fresh[:3]:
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
        if send_telegram_alert("\n".join(lines), chat_id=TELEGRAM_SUPERTREND_CHAT_ID):
            newly_sent.append(dkey)
            sent_count += 1

    _mark_sent_keys(newly_sent)
    if sent_count > 0:
        return {"status": "SUCCESS", "sent_count": sent_count, "breakouts": [b for _, b in fresh[:8]]}
    return {"status": "FAILED", "message": "Failed to send Supertrend Telegram alert(s)."}


_LAST_INDEX_1M_SCAN_TS = 0.0
_INDEX_1M_LAST_ALERT: Dict[str, Dict[str, Any]] = {}
_LAST_INDEX_5M_SCAN_TS = 0.0
_INDEX_5M_LAST_ALERT: Dict[str, Dict[str, Any]] = {}


def scan_index_5m_supertrend_breakouts() -> Dict[str, Any]:
    """Scans NIFTY 50 and BANKNIFTY on 5-minute candles for Supertrend(10, 3) breakouts."""
    with ThreadPoolExecutor(max_workers=2) as ex:
        results = list(ex.map(
            lambda s: check_symbol_supertrend_flip(s, interval="5m", range_str="5d"),
            list(INDEX_TICKERS.keys()),
        ))
    valid = [r for r in results if r is not None]
    breakouts = [r for r in valid if r.get("flipped")]
    return {
        "status": "OK",
        "interval": "5m",
        "scanned_count": len(valid),
        "breakout_count": len(breakouts),
        "indices": valid,
        "breakouts": breakouts,
        "checked_at": _get_ist_now().strftime("%d-%m-%Y %I:%M:%S %p IST"),
    }


_INDEX_TF_STATE: Dict[str, Dict[str, Any]] = {}


def _broadcast_index_tf_supertrend_alerts(
    interval: str,
    range_str: str,
    cooldown_sec: int,
    dedup_sec: int,
    force: bool = False,
) -> Dict[str, Any]:
    """Shared poller/broadcaster for NIFTY 50 & BANKNIFTY Supertrend flips on a given timeframe."""
    state = _INDEX_TF_STATE.setdefault(interval, {"last_ts": 0.0, "alerts": {}})
    now_ts = time.time()
    if not force and (now_ts - float(state["last_ts"])) < cooldown_sec:
        return {"status": "COOLDOWN", "message": f"{interval} index scan cooldown active."}

    now_ist = _get_ist_now()
    if not force:
        if now_ist.weekday() >= 5:
            return {"status": "SKIPPED", "message": "Weekend — market closed."}
        mins = now_ist.hour * 60 + now_ist.minute
        if mins < (9 * 60 + 20) or mins > (15 * 60 + 28):
            return {"status": "SKIPPED", "message": "Outside live market hours (09:20–15:28 IST)."}

    state["last_ts"] = now_ts
    with ThreadPoolExecutor(max_workers=2) as ex:
        results = list(ex.map(
            lambda s: check_symbol_supertrend_flip(s, interval=interval, range_str=range_str),
            list(INDEX_TICKERS.keys()),
        ))
    breakouts = [r for r in results if r is not None and r.get("flipped")]
    if not breakouts:
        return {"status": "NO_BREAKOUTS", "message": f"No {interval} index Supertrend flips right now."}

    today_iso = now_ist.strftime("%Y-%m-%d")
    checked_at = now_ist.strftime("%d-%m-%Y %I:%M:%S %p IST")
    sent_count = 0
    sent_items = []
    for b in breakouts:
        sym = b["symbol"]
        prev_rec = state["alerts"].get(sym) or {}
        if not force and prev_rec.get("date") == today_iso and prev_rec.get("signal") == b["signal"]:
            if (now_ts - float(prev_rec.get("ts") or 0.0)) < dedup_sec:
                continue
        is_bull = b["signal"] == "BUY"
        icon = "🚀" if is_bull else "💥"
        tf_lbl = interval.upper()
        title = f"INDEX {tf_lbl} BULLISH SUPERTREND BREAKOUT" if is_bull else f"INDEX {tf_lbl} BEARISH SUPERTREND BREAKDOWN"
        lines = [
            f"{icon} *{title}: {sym}* ({interval} Supertrend 10,3)",
            f"🔄 *Flip*: {b['prev_signal']} ➔ *{b['signal']}*",
            f"💰 *CMP*: *₹{b['cmp']:,.2f}* | *Supertrend Level*: ₹{b['supertrend_level']:,.2f}",
            f"📊 *RSI ({interval})*: {b['rsi']}",
            f"🕒 _{checked_at}_",
        ]
        if send_telegram_alert("\n".join(lines), chat_id=TELEGRAM_SUPERTREND_CHAT_ID):
            state["alerts"][sym] = {"date": today_iso, "signal": b["signal"], "ts": now_ts}
            sent_count += 1
            sent_items.append(b)
    if sent_count > 0:
        return {"status": "SUCCESS", "sent_count": sent_count, "breakouts": sent_items}
    return {"status": "COOLDOWN_OR_ALREADY_SENT", "message": f"{interval} index flip skipped due to cooldown."}


def broadcast_index_15m_supertrend_alerts(force: bool = False) -> Dict[str, Any]:
    """Broadcasts NIFTY 50 & BANKNIFTY 15m Supertrend(10,3) flips to TELEGRAM_SUPERTREND_CHAT_ID."""
    return _broadcast_index_tf_supertrend_alerts("15m", "5d", cooldown_sec=120, dedup_sec=1800, force=force)


def broadcast_index_1h_supertrend_alerts(force: bool = False) -> Dict[str, Any]:
    """Broadcasts NIFTY 50 & BANKNIFTY 1h Supertrend(10,3) flips to TELEGRAM_SUPERTREND_CHAT_ID."""
    return _broadcast_index_tf_supertrend_alerts("1h", "1mo", cooldown_sec=180, dedup_sec=3600, force=force)


def broadcast_index_5m_supertrend_alerts(force: bool = False) -> Dict[str, Any]:
    """
    Runs every 60 seconds during live market hours (09:20-15:28 IST Mon-Fri) for
    NIFTY 50 & BANKNIFTY 5-minute candles. Sends Telegram alert on fresh Supertrend flip.
    """
    global _LAST_INDEX_5M_SCAN_TS
    now_ts = time.time()
    if not force and (now_ts - _LAST_INDEX_5M_SCAN_TS) < 55:
        return {"status": "COOLDOWN", "message": "5m index scan cooldown active (60s)."}

    now_ist = _get_ist_now()
    if not force:
        if now_ist.weekday() >= 5:
            return {"status": "SKIPPED", "message": "Weekend — market closed."}
        mins = now_ist.hour * 60 + now_ist.minute
        if mins < (9 * 60 + 20) or mins > (15 * 60 + 28):
            return {"status": "SKIPPED", "message": "Outside live market hours (09:20–15:28 IST)."}

    _LAST_INDEX_5M_SCAN_TS = now_ts
    scan = scan_index_5m_supertrend_breakouts()
    breakouts = scan.get("breakouts", [])
    if not breakouts:
        return {"status": "NO_BREAKOUTS", "message": "No 5m index Supertrend flips right now."}

    today_iso = now_ist.strftime("%Y-%m-%d")
    sent_count = 0
    sent_items = []
    for b in breakouts:
        sym = b["symbol"]
        prev_rec = _INDEX_5M_LAST_ALERT.get(sym) or {}
        if not force and prev_rec.get("date") == today_iso and prev_rec.get("signal") == b["signal"]:
            if (now_ts - float(prev_rec.get("ts") or 0.0)) < 900:
                continue
        is_bull = b["signal"] == "BUY"
        icon = "🚀" if is_bull else "💥"
        title = "INDEX 5M BULLISH SUPERTREND BREAKOUT" if is_bull else "INDEX 5M BEARISH SUPERTREND BREAKDOWN"
        lines = [
            f"{icon} *{title}: {sym}* (5m Supertrend 10,3)",
            f"🔄 *Flip*: {b['prev_signal']} ➔ *{b['signal']}*",
            f"💰 *CMP*: *₹{b['cmp']:,.2f}* | *Supertrend Level*: ₹{b['supertrend_level']:,.2f}",
            f"📊 *RSI (5m)*: {b['rsi']}",
            f"🕒 _{scan['checked_at']}_",
        ]
        if send_telegram_alert("\n".join(lines), chat_id=TELEGRAM_SUPERTREND_CHAT_ID):
            _INDEX_5M_LAST_ALERT[sym] = {"date": today_iso, "signal": b["signal"], "ts": now_ts}
            sent_count += 1
            sent_items.append(b)
    if sent_count > 0:
        return {"status": "SUCCESS", "sent_count": sent_count, "breakouts": sent_items}
    return {"status": "COOLDOWN_OR_ALREADY_SENT", "message": "5m index flip skipped due to cooldown."}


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
        if send_telegram_alert("\n".join(lines), chat_id=TELEGRAM_SUPERTREND_CHAT_ID):
            _INDEX_1M_LAST_ALERT[sym] = {"date": today_iso, "signal": b["signal"], "ts": now_ts}
            sent_count += 1
            notified.append(b)

    if sent_count > 0:
        return {"status": "SUCCESS", "sent_count": sent_count, "breakouts": notified}
    return {"status": "COOLDOWN_OR_ALREADY_SENT", "message": "1m index flip skipped due to anti-whipsaw cooldown or same-direction alert."}


# ==============================================================================
# 218 F&O CASH SWING SCANNER (1H & 1D): Supertrend(10,3) + ADX>25 + EMA200 + Vol
# ==============================================================================
_SWING_CACHE: Dict[str, Any] = {}
_LAST_SWING_BROADCAST_TS: Dict[str, float] = {"1h": 0.0, "1d": 0.0}
_SMALLCAP100_CACHE: Dict[str, Any] = {"ts": 0.0, "symbols": []}
_MIDCAP100_CACHE: Dict[str, Any] = {"ts": 0.0, "symbols": []}

NIFTY_MIDCAP_100_FALLBACK = [
    "ABCAPITAL", "ACC", "APLAPOLLO", "ASHOKLEY", "ASTRAL", "ATGL", "AUBANK", "AUROPHARMA",
    "BALKRISIND", "BANDHANBNK", "BANKINDIA", "BDL", "BHARATFORG", "BHEL", "BIOCON", "BSE",
    "COCHINSHIP", "COFORGE", "COLPAL", "CONCOR", "CUMMINSIND", "DALBHARAT", "DEEPAKNTR",
    "DIXON", "ESCORTS", "EXIDEIND", "FEDERALBNK", "FORTIS", "GICRE", "GLENMARK", "GMRAIRPORT",
    "GODREJPROP", "GUJGASLTD", "HDFCAMC", "HINDPETRO", "HUDCO", "IDFCFIRSTB", "IGL", "INDHOTEL",
    "INDIANB", "INDUSTOWER", "IRB", "IRCTC", "IREDA", "JINDALSTEL", "JSL", "JSWINFRA",
    "JUBLFOOD", "KALYANKJIL", "KEI", "KPITTECH", "LAURUSLABS", "LICHSGFIN", "LTF", "LTTS",
    "LUPIN", "M&MFIN", "MAHABANK", "MANKIND", "MARICO", "MAXHEALTH", "MAZDOCK", "MFSL",
    "MOTILALOFS", "MPHASIS", "MRF", "MRPL", "MUTHOOTFIN", "NATIONALUM", "NHPC", "NLCINDIA",
    "NMDC", "NYKAA", "OBEROIRLTY", "OFSS", "OIL", "PAGEIND", "PATANJALI", "PAYTM",
    "PERSISTENT", "PETRONET", "PHOENIXLTD", "PIIND", "POLICYBZR", "POLYCAB", "POONAWALLA",
    "PRESTIGE", "RVNL", "SAIL", "SBICARD", "SJVN", "SOLARINDS", "SONACOMS", "SRF",
    "SUNDARMFIN", "SUNDRMFAST", "SUPREMEIND", "SUZLON", "TATACOMM", "TATAELXSI", "TATATECH",
    "TIINDIA", "TORNTPOWER", "UPL", "VOLTAS", "YESBANK"
]

NIFTY_SMALLCAP_100_FALLBACK = [
    "AARTIIND", "ACUTAAS", "AEGISLOG", "AFFLE", "ARE&M", "AMBER", "ANANDRATHI",
    "ANANTRAJ", "ANGELONE", "APOLLOTYRE", "ASTERDM", "ATUL", "BALRAMCHIN", "BATAINDIA",
    "BEML", "BIKAJI", "BSOFT", "BRIGADE", "CAMS", "CASTROLIND", "CEATLTD", "CDSL",
    "CESC", "CHAMBLFERT", "CHOLAHLDNG", "CONCORDBIO", "CREDITACC", "CROMPTON", "CYIENT",
    "DATAPATTNS", "DEEPAKFERT", "DELHIVERY", "DEVYANI", "ELGIEQUIP", "FINCABLES",
    "FINPIPE", "FIRSTCRY", "FSL", "GILLETTE", "GLENMARK", "GMDCLTD", "GNFC", "GODFRYPHLP",
    "GRANULES", "GRAPHITE", "GSPL", "HEG", "HFCL", "HINDCOPPER", "HBLENGINE", "HSCL",
    "IDBI", "IEX", "IFCI", "IIFL", "INDIAMART", "INOXWIND", "INTELLECT", "IRCON",
    "JBCHEPHARM", "JKTYRE", "JMFINANCIL", "JUBLINGREA", "JYOTHYLAB", "KAJARIACER",
    "KARURVYSYA", "KAYNES", "KEC", "KFINTECH", "KPITTECH", "LALPATHLAB", "LATENTVIEW",
    "LAURUSLABS", "MANAPPURAM", "MCX", "METROPOLIS", "MGL", "MOTILALOFS", "NATCOPHARM",
    "NAVINFLUOR", "NBCC", "NCC", "NEULANDLAB", "NEWGEN", "NH", "NLCINDIA", "NUVAMA",
    "OLECTRA", "PEL", "PPLPHARMA", "PNBHOUSING", "POLYMED", "POONAWALLA", "PVRINOX",
    "RADICO", "RAILTEL", "RAMCOCEM", "RBLBANK", "REDINGTON", "RKFORGE", "RPOWER",
    "RRKABEL", "RVNL", "SONATSOFTW", "SWANENERGY", "TANLA", "TATACHEM", "TEJASNET",
    "TITAGARH", "TRIDENT", "TRIVENI", "UCOBANK", "USHAMART", "WELCORP", "WELSPUNLIV",
    "WHIRLPOOL", "ZENSARTECH", "ZEEL"
]


def get_nifty_smallcap_100_symbols(force: bool = False) -> List[str]:
    """Fetches official NIFTY Smallcap 100 symbols from NSE Archives CSV (cached 24h)."""
    now_ts = time.time()
    if not force and _SMALLCAP100_CACHE["symbols"] and (now_ts - _SMALLCAP100_CACHE["ts"] < 86400):
        return _SMALLCAP100_CACHE["symbols"]
    try:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        r = requests.get(
            "https://nsearchives.nseindia.com/content/indices/ind_niftysmallcap100list.csv",
            headers={"User-Agent": YAHOO_HEADERS["User-Agent"]},
            verify=False,
            timeout=10,
        )
        if r.status_code == 200 and "Symbol" in r.text:
            rows = list(csv.DictReader(io.StringIO(r.text)))
            syms = sorted({x["Symbol"].strip().upper() for x in rows if x.get("Symbol")})
            if len(syms) >= 80:
                _SMALLCAP100_CACHE["symbols"] = syms
                _SMALLCAP100_CACHE["ts"] = now_ts
                return syms
    except Exception:
        pass
    return _SMALLCAP100_CACHE["symbols"] or sorted(set(NIFTY_SMALLCAP_100_FALLBACK))


def get_nifty_midcap_100_symbols(force: bool = False) -> List[str]:
    """Fetches official NIFTY Midcap 100 symbols from NSE Archives CSV (cached 24h)."""
    now_ts = time.time()
    if not force and _MIDCAP100_CACHE["symbols"] and (now_ts - _MIDCAP100_CACHE["ts"] < 86400):
        return _MIDCAP100_CACHE["symbols"]
    try:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        r = requests.get(
            "https://nsearchives.nseindia.com/content/indices/ind_niftymidcap100list.csv",
            headers={"User-Agent": YAHOO_HEADERS["User-Agent"]},
            verify=False,
            timeout=10,
        )
        if r.status_code == 200 and "Symbol" in r.text:
            rows = list(csv.DictReader(io.StringIO(r.text)))
            syms = sorted({x["Symbol"].strip().upper() for x in rows if x.get("Symbol")})
            if len(syms) >= 80:
                _MIDCAP100_CACHE["symbols"] = syms
                _MIDCAP100_CACHE["ts"] = now_ts
                return syms
    except Exception:
        pass
    return _MIDCAP100_CACHE["symbols"] or sorted(set(NIFTY_MIDCAP_100_FALLBACK))


def _analyze_swing_symbol(symbol: str, interval: str = "1h") -> Optional[Dict[str, Any]]:
    """
    Evaluates closed-candle Supertrend(10,3) + ADX(14) + 200 EMA + Vol Ratio
    on 1h (60d) or 1d (2y) for Cash Swing trading.
    """
    clean_sym = (symbol or "").strip().upper().replace("&", "%26")
    if not clean_sym:
        return None
    range_str = "60d" if interval == "1h" else "2y"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{clean_sym}.NS?interval={interval}&range={range_str}"
    try:
        highs, lows, closes, vols = [], [], [], []
        cmp_override = None

        # Primary: Official NSE candles from Upstox v2 for 1D (supports 420d); 1H uses Yahoo 60d directly to avoid 30m truncation timeout
        if interval == "1d":
            try:
                from upstox_client import get_upstox_candles
                u_bars = get_upstox_candles(symbol.strip().upper(), interval="1d", days=420)
                if len(u_bars) >= 210:
                    highs = [b["h"] for b in u_bars]
                    lows = [b["l"] for b in u_bars]
                    closes = [b["c"] for b in u_bars]
                    vols = [b["v"] for b in u_bars]
                    cmp_override = closes[-1]
            except Exception:
                pass

        # Fallback: Yahoo Finance
        if len(closes) < 210:
            req = urllib.request.Request(url, headers=YAHOO_HEADERS)
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode())
            res_list = payload.get("chart", {}).get("result", [])
            if not res_list:
                return None
            res = res_list[0]
            meta = res.get("meta", {})
            quote = (res.get("indicators", {}).get("quote", []) or [{}])[0]
            highs, lows, closes, vols = [], [], [], []
            for h, l, c, v in zip(quote.get("high", []), quote.get("low", []), quote.get("close", []), quote.get("volume", [])):
                if h is not None and l is not None and c is not None:
                    highs.append(float(h))
                    lows.append(float(l))
                    closes.append(float(c))
                    vols.append(float(v or 0.0))
            cmp_override = meta.get("regularMarketPrice")

        if len(closes) < 210:
            return None

        # Closed-candle evaluation ([:-1] vs [:-2])
        h_c, l_c, c_c, v_c = highs[:-1], lows[:-1], closes[:-1], vols[:-1]
        curr_st = calculate_supertrend(h_c, l_c, c_c, period=10, multiplier=3.0)
        prev_st = calculate_supertrend(h_c[:-1], l_c[:-1], c_c[:-1], period=10, multiplier=3.0)
        adx_vals = _adx_series(h_c, l_c, c_c, 14)
        ema200_vals = _ema_series(c_c, 200)

        adx_val = round(float(adx_vals[-1] or 0.0), 1)
        ema200_val = round(float(ema200_vals[-1] or 0.0), 2)
        cmp = round(float(cmp_override or closes[-1]), 2)
        last_close = round(c_c[-1], 2)
        rsi = calculate_rsi(c_c, period=14)
        avg_vol = sum(v_c[-21:-1]) / max(1, len(v_c[-21:-1])) if len(v_c) > 1 else 1.0
        vol_ratio = round((v_c[-1] / avg_vol) if avg_vol > 0 else 1.0, 2)

        sig = curr_st["signal"]
        st_lvl = curr_st["level"]
        flipped = (prev_st["signal"] != sig) and (sig in ("BUY", "SELL"))
        ema_aligned = (sig == "BUY" and last_close > ema200_val) or (sig == "SELL" and last_close < ema200_val)
        adx_ok = adx_val > 25.0
        vol_ok = vol_ratio >= 1.5
        is_a_plus_breakout = bool(flipped and ema_aligned and adx_ok and vol_ok)
        is_a_plus_trend = bool(ema_aligned and adx_ok)
        all_ticks_trend = bool(ema_aligned and adx_ok and vol_ok)
        sl_dist_pct = round(abs(cmp - st_lvl) / cmp * 100.0, 2) if cmp > 0 else 0.0
        risk = abs(cmp - st_lvl)
        if sig == "BUY":
            target_1 = round(cmp + risk * 1.5, 2)
            target_2 = round(cmp + risk * 2.5, 2)
        else:
            target_1 = round(max(0.05, cmp - risk * 1.5), 2)
            target_2 = round(max(0.05, cmp - risk * 2.5), 2)
        target_1_pct = round(sl_dist_pct * 1.5, 2)
        target_2_pct = round(sl_dist_pct * 2.5, 2)

        # 0-100 Multi-Tick Probability Score
        score = 0
        if is_a_plus_breakout:
            score += 20
        elif flipped:
            score += 8
        if ema_aligned:
            score += 20
        if 25.0 < adx_val <= 45.0:
            score += 20
        elif adx_val > 45.0:
            score += 16
        elif adx_val >= 20.0:
            score += 8
        if vol_ratio >= 2.0:
            score += 20
        elif vol_ratio >= 1.5:
            score += 16
        elif vol_ratio >= 1.2:
            score += 12
        elif vol_ratio >= 1.0:
            score += 5
        if sig == "BUY":
            if 50.0 <= rsi <= 66.0:
                score += 12
            elif 45.0 <= rsi < 50.0:
                score += 8
            elif rsi > 72.0:
                score -= 5
        else:
            if 34.0 <= rsi <= 50.0:
                score += 12
            elif 50.0 < rsi <= 55.0:
                score += 8
            elif rsi < 28.0:
                score -= 5
        if sl_dist_pct <= 3.5:
            score += 8
        elif sl_dist_pct <= 5.5:
            score += 4
        elif sl_dist_pct > 7.5:
            score -= 4
        swing_score = max(0, min(100, score))

        return {
            "symbol": symbol.strip().upper(),
            "interval": interval,
            "cmp": cmp,
            "prev_signal": prev_st["signal"],
            "signal": sig,
            "supertrend_level": st_lvl,
            "sl_dist_pct": sl_dist_pct,
            "target_1": target_1,
            "target_2": target_2,
            "target_1_pct": target_1_pct,
            "target_2_pct": target_2_pct,
            "adx": adx_val,
            "ema200": ema200_val,
            "ema_aligned": ema_aligned,
            "vol_ratio": vol_ratio,
            "rsi": rsi,
            "flipped": flipped,
            "is_a_plus": is_a_plus_breakout,
            "is_a_plus_trend": is_a_plus_trend,
            "all_ticks": all_ticks_trend,
            "swing_score": swing_score,
        }
    except Exception:
        return None


_SWING_REFRESHING = set()


def scan_swing_supertrend_218(interval: str = "1h", force_refresh: bool = False, universe: str = "fno") -> Dict[str, Any]:
    """
    Scans NSE F&O (218), NIFTY Smallcap 100, or Both on 1h or 1d candles for backtested
    Cash Swing setups: Supertrend(10,3) + ADX(14) > 25 + 200 EMA + Vol >= 1.2x.
    """
    iv = "1d" if (interval or "").strip().lower() == "1d" else "1h"
    uni = (universe or "fno").strip().lower()
    if uni not in ("fno", "smallcap100", "midcap100", "cash", "all"):
        uni = "fno"
    cache_key = f"{iv}_{uni}"
    ttl = 3600 if iv == "1d" else 300
    now_ts = time.time()
    if not force_refresh and cache_key not in _SWING_CACHE:
        try:
            from database import load_kv_state
            db_cached = load_kv_state(f"swing_cache_{cache_key}")
            if isinstance(db_cached, dict) and isinstance(db_cached.get("payload"), dict):
                loaded_ts = float(db_cached.get("ts") or 0.0)
                if not db_cached["payload"].get("top5"):
                    loaded_ts = 0.0
                _SWING_CACHE[cache_key] = (loaded_ts, db_cached["payload"])
        except Exception:
            pass
    if not force_refresh and cache_key in _SWING_CACHE:
        c_ts, c_data = _SWING_CACHE[cache_key]
        if now_ts - c_ts >= ttl and cache_key not in _SWING_REFRESHING:
            _SWING_REFRESHING.add(cache_key)
            def _bg_swing_refresh():
                try:
                    scan_swing_supertrend_218(interval=iv, force_refresh=True, universe=uni)
                finally:
                    _SWING_REFRESHING.discard(cache_key)
            threading.Thread(target=_bg_swing_refresh, daemon=True).start()
        return c_data

    refresh_live_nse_fno_symbols()
    sc100 = set(get_nifty_smallcap_100_symbols())
    mc100 = set(get_nifty_midcap_100_symbols())
    if uni == "smallcap100":
        targets = sorted(sc100)
    elif uni == "midcap100":
        targets = sorted(mc100)
    elif uni == "cash":
        targets = sorted(mc100 | sc100)
    elif uni == "all":
        targets = sorted(NSE_FNO_SYMBOLS | mc100 | sc100)
    else:
        targets = sorted(NSE_FNO_SYMBOLS)

    with ThreadPoolExecutor(max_workers=12) as ex:
        raw_res = list(ex.map(lambda s: _analyze_swing_symbol(s, interval=iv), targets))

    items = []
    for r in raw_res:
        if r is not None:
            sym = r["symbol"]
            in_fno = sym in NSE_FNO_SYMBOLS
            in_sc = sym in sc100
            r["segment"] = "F&O + SC100" if (in_fno and in_sc) else ("SMALLCAP 100" if in_sc else "F&O")
            items.append(r)
    # Sort: A+ Breakouts first, then All-Ticks Trends, then highest Swing Score (0-100)
    items.sort(
        key=lambda x: (
            1 if x["is_a_plus"] else 0,
            1 if x.get("all_ticks") else 0,
            x.get("swing_score", 0),
            x["vol_ratio"],
            x["adx"],
        ),
        reverse=True,
    )

    a_plus_breakouts = [x for x in items if x["is_a_plus"]]
    a_plus_bull = [x for x in a_plus_breakouts if x["signal"] == "BUY"]
    a_plus_bear = [x for x in a_plus_breakouts if x["signal"] == "SELL"]
    all_flips = [x for x in items if x["flipped"]]
    active_trends = [x for x in items if x["is_a_plus_trend"]]

    # Build intelligent Top 5 Picks across top 40 stocks: rewards tight SL (<=5%), high Delivery %, News, and early/contra setups
    # (avoids repeating extended 7-10% SL chases already sitting at the top of the raw score table)
    top5: List[Dict[str, Any]] = []
    try:
        pool = [x for x in items if float(x.get("sl_dist_pct") or 99.0) <= 5.5][:35]
        if len(pool) < 5:
            pool = items[:35]

        news_by_sym: Dict[str, Dict[str, Any]] = {}
        try:
            from news_catalyst_service import get_high_impact_news_catalysts
            for nc in get_high_impact_news_catalysts(force_refresh=False, include_case_studies=False):
                nsym = (nc.get("symbol") or "").strip().upper()
                if nsym and nsym not in news_by_sym:
                    news_by_sym[nsym] = nc
        except Exception:
            pass

        del_map: Dict[str, float] = {}
        try:
            from technicals import get_stock_technicals
            pool_syms = [x["symbol"] for x in pool]
            with ThreadPoolExecutor(max_workers=min(10, max(1, len(pool_syms)))) as ex:
                for s_k, t_k in zip(pool_syms, ex.map(get_stock_technicals, pool_syms)):
                    if t_k:
                        del_map[s_k] = float(t_k.get("delivery_pct") or 50.0)
        except Exception:
            pass

        scored_top = []
        for x in pool:
            sym = x["symbol"]
            sig = x["signal"]
            sl_d = float(x.get("sl_dist_pct") or 5.0)
            rsi_v = float(x.get("rsi") or 50.0)
            conv = float(x.get("swing_score") or 0.0)
            reasons = []

            # 1. Anti-chase Tight SL bonus (early entry near Supertrend beats 7-10% extended chases)
            if sl_d <= 2.5:
                conv += 16.0
                reasons.append(f"Tight SL {sl_d}%")
            elif sl_d <= 4.0:
                conv += 10.0
                reasons.append(f"SL {sl_d}%")
            elif sl_d > 5.5:
                conv -= 18.0

            # 2. Delivery % check (institutional accumulation vs operator froth)
            del_pct = round(del_map.get(sym, 50.0), 1)
            if del_pct >= 60.0:
                conv += 16.0
                reasons.append(f"Del {del_pct}%")
            elif del_pct >= 52.0:
                conv += 8.0
                reasons.append(f"Del {del_pct}%")
            elif del_pct < 35.0:
                conv -= 10.0

            # 3. Live News Catalyst alignment
            nc = news_by_sym.get(sym)
            news_headline = ""
            if nc:
                n_score = int((nc.get("sentiment_analysis") or {}).get("score") or 0)
                n_dir = (nc.get("classification") or {}).get("direction", "")
                n_bear = ("BEARISH" in n_dir) or (n_score < 0)
                if (sig == "BUY" and not n_bear and n_score >= 4) or (sig == "SELL" and n_bear and n_score <= -4):
                    conv += 18.0
                    news_headline = (nc.get("headline") or "")[:75]
                    reasons.append(f"News {n_score:+d}")
                elif (sig == "BUY" and n_bear) or (sig == "SELL" and not n_bear):
                    conv -= 15.0

            # 4. Early / Contra Value + RSI Momentum
            if (sig == "BUY" and 45.0 <= rsi_v <= 62.0) or (sig == "SELL" and 38.0 <= rsi_v <= 55.0):
                conv += 10.0
                reasons.append(f"RSI {rsi_v}")
            elif sig == "BUY" and rsi_v <= 38.0 and del_pct >= 55.0:
                conv += 12.0
                reasons.append("Contra Oversold+Del")
            elif (sig == "BUY" and rsi_v > 70.0) or (sig == "SELL" and rsi_v < 30.0):
                conv -= 10.0

            if x.get("flipped"):
                conv += 10.0
                reasons.insert(0, "Fresh Flip")

            row = dict(x)
            row["conv_score"] = round(max(0.0, min(100.0, conv)), 1)
            row["delivery_pct"] = del_pct
            row["news_headline"] = news_headline
            row["top_reasons"] = reasons[:4]
            scored_top.append(row)

        scored_top.sort(key=lambda r: (r["conv_score"], r.get("delivery_pct", 50.0), -float(r.get("sl_dist_pct") or 5.0)), reverse=True)
        top5 = scored_top[:5]
    except Exception:
        top5 = items[:5]

    backtest_stats = (
        {"win_rate": "43.8%", "profit_factor": "2.14", "avg_win": "+17.58%", "avg_loss": "-6.39%", "max_dd": "4.95%"}
        if iv == "1d"
        else {"win_rate": "47.1%", "profit_factor": "1.81", "avg_win": "+4.58%", "avg_loss": "-2.25%", "max_dd": "2.72%"}
    )

    payload = {
        "status": "OK",
        "interval": iv,
        "universe": uni,
        "universe_count": len(targets),
        "scanned_count": len(items),
        "a_plus_count": len(a_plus_breakouts),
        "a_plus_bull_count": len(a_plus_bull),
        "a_plus_bear_count": len(a_plus_bear),
        "flip_count": len(all_flips),
        "active_trend_count": len(active_trends),
        "backtest_stats": backtest_stats,
        "top5": top5,
        "items": items,
        "checked_at": _get_ist_now().strftime("%d-%m-%Y %I:%M:%S %p IST"),
    }
    _SWING_CACHE[cache_key] = (now_ts, payload)
    try:
        from database import save_kv_state
        save_kv_state(f"swing_cache_{cache_key}", {"ts": now_ts, "payload": payload})
    except Exception:
        pass
    return payload


def broadcast_swing_supertrend_alerts(force: bool = False, interval: str = "1h", universe: str = "all") -> Dict[str, Any]:
    """
    Sends Telegram alerts ONLY for A+ Cash Swing Breakouts (Supertrend Flip +
    ADX > 25 + 200 EMA aligned + Vol >= 1.2x) across F&O + NIFTY Smallcap 100.
    """
    iv = "1d" if (interval or "").strip().lower() == "1d" else "1h"
    now_ts = time.time()
    min_gap = 3600 if iv == "1d" else 1800
    if not force and (now_ts - _LAST_SWING_BROADCAST_TS.get(iv, 0.0)) < min_gap:
        return {"status": "COOLDOWN", "message": f"Swing {iv} cooldown active."}

    now_ist = _get_ist_now()
    if not force:
        if now_ist.weekday() >= 5:
            return {"status": "SKIPPED", "message": "Weekend — market closed."}
        mins = now_ist.hour * 60 + now_ist.minute
        if iv == "1d" and mins < (15 * 60 + 15):
            return {"status": "SKIPPED", "message": "1D swing scan runs after 3:15 PM IST."}
        if iv == "1h" and (mins < (9 * 60 + 25) or mins > (15 * 60 + 25)):
            return {"status": "SKIPPED", "message": "Outside market hours."}

    _LAST_SWING_BROADCAST_TS[iv] = now_ts
    scan = scan_swing_supertrend_218(interval=iv, force_refresh=True, universe=universe)
    a_plus = [x for x in scan.get("items", []) if x["is_a_plus"]]
    if not a_plus:
        return {"status": "NO_BREAKOUTS", "message": f"No A+ {iv} Swing breakouts across {scan['scanned_count']} F&O stocks."}

    today_iso = now_ist.strftime("%Y-%m-%d")
    sent_keys = _load_sent_keys()
    fresh = []
    for b in a_plus:
        dkey = f"ST_SWING_{today_iso}_{b['symbol']}_{b['signal']}_{iv}"
        if dkey not in sent_keys:
            fresh.append((dkey, b))

    if not fresh:
        return {"status": "ALREADY_SENT", "message": f"All A+ {iv} Swing breakouts already notified today."}

    newly_sent = []
    sent_count = 0
    for dkey, b in fresh[:8]:
        is_bull = b["signal"] == "BUY"
        icon = "🚀" if is_bull else "💥"
        title = f"A+ {iv.upper()} CASH SWING {'BUY' if is_bull else 'SELL'}"
        lines = [
            f"{icon} *{title}: {b['symbol']}*",
            f"🔄 *Supertrend(10,3) Flip*: {b['prev_signal']} ➔ *{b['signal']}*",
            f"💰 *CMP*: *₹{b['cmp']:,.2f}* | *SL (Supertrend)*: ₹{b['supertrend_level']:,.2f} ({b['sl_dist_pct']}%)",
            f"🎯 *Targets*: T1 *₹{b.get('target_1', 0):,.2f}* (+{b.get('target_1_pct', 0)}%) | T2 *₹{b.get('target_2', 0):,.2f}* (+{b.get('target_2_pct', 0)}%)",
            f"📈 *Confluence*: ADX *{b['adx']}* (>25) | 200 EMA ₹{b['ema200']:,.2f} | Vol *{b['vol_ratio']}x* | RSI {b['rsi']}",
            f"🕒 _{scan['checked_at']}_",
        ]
        if send_telegram_alert("\n".join(lines), chat_id=TELEGRAM_SUPERTREND_CHAT_ID):
            newly_sent.append(dkey)
            sent_count += 1

    _mark_sent_keys(newly_sent)
    if sent_count > 0:
        return {"status": "SUCCESS", "sent_count": sent_count, "breakouts": [b for _, b in fresh[:8]]}
    return {"status": "FAILED", "message": "Failed to send Swing Supertrend Telegram alert(s)."}


_LAST_CASH_ST_SCAN_TS: Dict[str, float] = {}


def broadcast_cash_supertrend_alerts(force: bool = False, interval: str = "15m") -> Dict[str, Any]:
    """
    Scans NIFTY Midcap 100 + Smallcap 100 (200 stocks) on 5m/15m Supertrend(10,3)
    and sends Telegram alerts ONLY for fresh flips backed by Volume >= 1.5x.
    """
    iv = interval if interval in ("5m", "15m") else "15m"
    now_ts = time.time()
    if not force and (now_ts - _LAST_CASH_ST_SCAN_TS.get(iv, 0.0)) < 300:
        return {"status": "COOLDOWN", "message": f"Cash {iv} cooldown active."}

    now_ist = _get_ist_now()
    if not force:
        if now_ist.weekday() >= 5:
            return {"status": "SKIPPED", "message": "Weekend — market closed."}
        mins = now_ist.hour * 60 + now_ist.minute
        if mins < (9 * 60 + 25) or mins > (15 * 60 + 20):
            return {"status": "SKIPPED", "message": "Outside market hours."}

    _LAST_CASH_ST_SCAN_TS[iv] = now_ts
    mc100 = set(get_nifty_midcap_100_symbols())
    sc100 = set(get_nifty_smallcap_100_symbols())
    targets = sorted(mc100 | sc100 | set(NSE_FNO_SYMBOLS))

    with ThreadPoolExecutor(max_workers=12) as ex:
        raw_res = list(ex.map(lambda s: check_symbol_supertrend_flip(s, interval=iv, range_str="5d"), targets))

    breakouts = [
        r for r in raw_res
        if r is not None and r.get("flipped") and float(r.get("vol_ratio") or 0.0) >= 1.8
    ]
    if not breakouts:
        return {"status": "NO_BREAKOUTS", "message": f"No {iv} Mid/Smallcap flips with Vol >= 1.8x."}

    today_iso = now_ist.strftime("%Y-%m-%d")
    sent_keys = _load_sent_keys()
    fresh = []
    for b in sorted(breakouts, key=lambda x: float(x.get("vol_ratio") or 0.0), reverse=True):
        if not _passes_high_conviction_stock_alert(b, min_vol_ratio=1.8):
            continue
        dkey = f"ST_CASH_{today_iso}_{b['symbol']}_{b['signal']}_{iv}"
        if dkey not in sent_keys:
            fresh.append((dkey, b))

    if not fresh:
        return {"status": "ALREADY_SENT", "message": f"All high-conviction {iv} Mid/Smallcap flips already notified today."}

    newly_sent = []
    sent_count = 0
    for dkey, b in fresh[:3]:
        sym = b["symbol"]
        tag = "MIDCAP 100" if sym in mc100 else ("SMALLCAP 100" if sym in sc100 else "F&O")
        is_bull = b["signal"] == "BUY"
        icon = "🚀" if is_bull else "💥"
        title = f"{tag} {iv.upper()} ST {'BREAKOUT' if is_bull else 'BREAKDOWN'}"
        lines = [
            f"{icon} *{title}: {sym}*",
            f"🔄 *Flip*: {b['prev_signal']} ➔ *{b['signal']}* ({iv} Supertrend 10,3)",
            f"💰 *CMP*: *₹{b['cmp']:,.2f}* | *SL*: ₹{b['supertrend_level']:,.2f}",
            f"📊 *RSI*: {b['rsi']} | *Volume*: *{b['vol_ratio']}x Avg*",
            f"🕒 _{now_ist.strftime('%d-%m-%Y %I:%M %p IST')}_",
        ]
        if send_telegram_alert("\n".join(lines), chat_id=TELEGRAM_SUPERTREND_CHAT_ID):
            newly_sent.append(dkey)
            sent_count += 1

    _mark_sent_keys(newly_sent)
    if sent_count > 0:
        return {"status": "SUCCESS", "sent_count": sent_count}
    return {"status": "FAILED", "message": "Failed to send Mid/Smallcap Telegram alert(s)."}


def broadcast_rvnl_watch_alerts() -> None:
    """
    Special 2-day (2026-12-16 & 2026-12-17) RVNL Telegram price/trend alerts
    so the user knows exactly when to Average (reclaim >= 183.45 / 15m ST BUY),
    Book/Exit at Resistance (>= 185.70), or Cut Loss (break <= 181.80).
    """
    now_ist = _get_ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    if today_iso not in ("2026-12-16", "2026-12-17") or now_ist.weekday() >= 5:
        return
    mins = now_ist.hour * 60 + now_ist.minute
    if mins < (9 * 60 + 16) or mins > (15 * 60 + 25):
        return

    cmp = 0.0
    try:
        from upstox_client import get_access_token, get_batch_quotes
        if get_access_token():
            q = (get_batch_quotes(["RVNL"]) or {}).get("RVNL") or {}
            cmp = float(q.get("current_price") or 0.0)
    except Exception:
        pass

    st15 = check_symbol_supertrend_flip("RVNL", interval="15m", range_str="5d")
    if cmp <= 0 and st15:
        cmp = float(st15.get("cmp") or 0.0)
    if cmp <= 0:
        return

    sent_keys = _load_sent_keys()
    newly_sent = []

    # 1. Breakdown Danger (below S1 181.86)
    k_break = f"RVNL_WATCH_{today_iso}_BREAK_181_80"
    if cmp <= 181.80 and k_break not in sent_keys:
        msg = (
            f"🚨 *RVNL EXIT / DANGER ALERT*\n"
            f"💰 *CMP*: *₹{cmp:,.2f}* broke below S1 (₹181.86)\n"
            f"📉 Next supports: ₹179.85 (S2) / ₹177.86 (52W Low)\n"
            f"⚠️ _Avoid averaging here — protect capital / exit on weak bounce._\n"
            f"🕒 _{now_ist.strftime('%d-%m-%Y %I:%M %p IST')}_"
        )
        if send_telegram_alert(msg):
            newly_sent.append(k_break)

    # 2. Average / Reversal Trigger (15m ST BUY or reclaim >= 183.45)
    k_avg = f"RVNL_WATCH_{today_iso}_AVG_183_45"
    st15_buy = bool(st15 and st15.get("signal") == "BUY")
    if (cmp >= 183.45 or st15_buy) and k_avg not in sent_keys:
        msg = (
            f"🟢 *RVNL AVERAGE / REVERSAL TRIGGER*\n"
            f"💰 *CMP*: *₹{cmp:,.2f}* | 15m ST: *{st15.get('signal', '—') if st15 else '—'}*\n"
            f"🎯 Reclaimed ₹183.41+ Pivot/ST zone — momentum turning up toward *₹185.70 – ₹186.00*\n"
            f"✅ _Safe zone to average or hold with SL below ₹181.80._\n"
            f"🕒 _{now_ist.strftime('%d-%m-%Y %I:%M %p IST')}_"
        )
        if send_telegram_alert(msg):
            newly_sent.append(k_avg)

    # 3. Target / Resistance Exit (>= 185.70)
    k_tgt = f"RVNL_WATCH_{today_iso}_EXIT_185_70"
    if cmp >= 185.70 and k_tgt not in sent_keys:
        msg = (
            f"🎯 *RVNL RESISTANCE / BOOK PROFIT ALERT*\n"
            f"💰 *CMP*: *₹{cmp:,.2f}* reached 1H Supertrend / R1 wall (₹185.73 – ₹186.02)\n"
            f"🛑 _Ideal zone to EXIT / book profit into resistance!_\n"
            f"🕒 _{now_ist.strftime('%d-%m-%Y %I:%M %p IST')}_"
        )
        if send_telegram_alert(msg):
            newly_sent.append(k_tgt)

    if newly_sent:
        _mark_sent_keys(newly_sent)


_BREAKOUT_20D_CACHE: Dict[str, Any] = {}


def _analyze_20d_breakout_symbol(symbol: str) -> Optional[Dict[str, Any]]:
    """Checks 20D High Breakout (3-5 Day Swing: C > 20D High, > 20/50 EMA, Vol >= 1.5x)."""
    sym = (symbol or "").strip().upper()
    if not sym:
        return None
    try:
        highs, lows, closes, vols = [], [], [], []
        has_upstox = False
        try:
            from upstox_client import get_access_token, get_upstox_candles
            has_upstox = bool(get_access_token())
            if has_upstox:
                u_bars = get_upstox_candles(sym, interval="1d", days=400)
                if len(u_bars) >= 55:
                    highs = [b["h"] for b in u_bars]
                    lows = [b["l"] for b in u_bars]
                    closes = [b["c"] for b in u_bars]
                    vols = [b["v"] for b in u_bars]
        except Exception:
            pass
        if len(closes) < 55 and not has_upstox:
            ticker = f"{sym.replace('&', '%26')}.NS"
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=2y"
            req = urllib.request.Request(url, headers=YAHOO_HEADERS)
            with urllib.request.urlopen(req, timeout=4) as resp:
                payload = json.loads(resp.read().decode())
            res_list = payload.get("chart", {}).get("result", [])
            if not res_list:
                return None
            q = (res_list[0].get("indicators", {}).get("quote", []) or [{}])[0]
            for h, l, c, v in zip(q.get("high", []), q.get("low", []), q.get("close", []), q.get("volume", [])):
                if h is not None and l is not None and c is not None:
                    highs.append(float(h))
                    lows.append(float(l))
                    closes.append(float(c))
                    vols.append(float(v or 0.0))
        if len(closes) < 55:
            return None

        cmp = round(closes[-1], 2)
        prev_c = closes[-2]
        day_chg = round(((cmp - prev_c) / prev_c * 100.0), 2) if prev_c > 0 else 0.0
        ema20 = _ema_series(closes, 20)[-1]
        ema50 = _ema_series(closes, 50)[-1]
        rsi = calculate_rsi(closes, period=14)
        avg_vol = sum(vols[-21:-1]) / 20.0 if len(vols) >= 21 else 1.0
        vol_ratio = round((vols[-1] / avg_vol) if avg_vol > 0 else 1.0, 2)

        h20 = max(highs[-21:-1])
        h100 = max(highs[-101:-1]) if len(highs) >= 101 else h20
        h252 = max(highs[-253:-1]) if len(highs) >= 253 else h100
        dist_20d = round(((cmp - h20) / h20 * 100.0), 2) if h20 > 0 else -99.0

        is_breakout = cmp > h20 and cmp > ema20 and cmp > ema50 and vol_ratio >= 1.5
        is_coiled = (not is_breakout) and (-1.5 <= dist_20d <= 0.5) and cmp > ema20 and cmp > ema50 and vol_ratio >= 1.2
        if not (is_breakout or is_coiled):
            return None

        if cmp > h252:
            badge = "52W HIGH 🔥"
        elif cmp > h100:
            badge = "5M HIGH ⚡"
        elif is_breakout:
            badge = "20D BREAKOUT ✅"
        else:
            badge = "COILED 🎯"

        score = round(
            (30.0 if is_breakout else 10.0)
            + (15.0 if cmp > h252 else (8.0 if cmp > h100 else 0.0))
            + min(30.0, vol_ratio * 10.0)
            + (10.0 if 52.0 <= rsi <= 72.0 else 0.0),
            1,
        )
        return {
            "symbol": sym,
            "is_fno": sym in NSE_FNO_SYMBOLS,
            "cmp": cmp,
            "day_chg_pct": day_chg,
            "high_20d": round(h20, 2),
            "high_100d": round(h100, 2),
            "high_252d": round(h252, 2),
            "dist_20d_pct": dist_20d,
            "ema20": round(ema20, 2),
            "ema50": round(ema50, 2),
            "rsi": rsi,
            "vol_ratio": vol_ratio,
            "sl_price": round(cmp * 0.97, 2),
            "target_price": round(cmp * 1.06, 2),
            "is_breakout": is_breakout,
            "badge": badge,
            "score": score,
        }
    except Exception:
        return None


def scan_20d_breakout_swing(force_refresh: bool = False, universe: str = "fno") -> Dict[str, Any]:
    """Scans F&O (218) or Cash (Mid+Smallcap 200) for backtested 20D High Breakout (3-5 Day Swing)."""
    uni = "cash" if (universe or "").strip().lower() == "cash" else "fno"
    now_ts = time.time()
    cached = _BREAKOUT_20D_CACHE.get(uni)
    if not force_refresh and cached and (now_ts - float(cached.get("ts") or 0.0)) < 600:
        return cached["data"]

    if uni == "fno":
        refresh_live_nse_fno_symbols()
        syms = sorted(list(NSE_FNO_SYMBOLS))
    else:
        syms = sorted(list(set(NIFTY_SMALLCAP_100 + NIFTY_MIDCAP_100) - NSE_FNO_SYMBOLS))

    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=16) as ex:
        for item in ex.map(_analyze_20d_breakout_symbol, syms):
            if item:
                results.append(item)

    results.sort(key=lambda x: (x["is_breakout"], x["score"], x["vol_ratio"]), reverse=True)
    breakouts = [r for r in results if r["is_breakout"]]
    out = {
        "status": "OK",
        "universe": uni,
        "scanned_count": len(syms),
        "breakout_count": len(breakouts),
        "total_matches": len(results),
        "items": results[:30],
        "checked_at": _get_ist_now().strftime("%d-%m-%Y %I:%M %p IST"),
    }
    _BREAKOUT_20D_CACHE[uni] = {"ts": time.time(), "data": out}
    return out


def broadcast_20d_breakout_swing(force: bool = False, universe: str = "fno") -> Dict[str, Any]:
    """Sends top 20D Breakout (3-5 Day Swing) setups to Telegram once per day."""
    now_ist = _get_ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    dkey = f"BREAKOUT_20D_{universe}_{today_iso}"
    if not force and dkey in _get_sent_keys():
        return {"status": "SKIPPED", "message": "Already sent 20D Breakout report today."}

    scan = scan_20d_breakout_swing(force_refresh=force, universe=universe)
    picks = [x for x in scan.get("items", []) if x.get("is_breakout")][:5]
    if not picks:
        return {"status": "NO_BREAKOUTS", "message": "No 20D High breakouts with >=1.5x volume right now."}

    lines = [
        f"📦 *20D HIGH BREAKOUT (3–5 DAY SWING • {universe.upper()})*",
        "_Rule: >20D High + >20/50 EMA + Vol ≥1.5x | Target +6% | SL -3% | Max 5D_",
        "",
    ]
    for p in picks:
        lines.append(
            f"• *{p['symbol']}* ({p['badge']}) | CMP *₹{p['cmp']:,.2f}* ({p['day_chg_pct']:+.2f}%)\n"
            f"  Vol *{p['vol_ratio']}x* | Tgt *₹{p['target_price']:,.2f}* | SL ₹{p['sl_price']:,.2f}"
        )
    lines.append(f"\n🕒 _{scan['checked_at']}_")
    if send_telegram_alert("\n".join(lines)):
        _mark_sent_keys([dkey])
        return {"status": "SUCCESS", "sent_count": len(picks), "items": picks}
    return {"status": "FAILED", "message": "Failed to send Telegram alert."}
