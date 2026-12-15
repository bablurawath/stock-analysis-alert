import json
import random
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from fno_service import NSE_FNO_SYMBOLS, fetch_live_nse_option_chain, get_fno_lot_size
from news_catalyst_service import get_ist_now
from supertrend_scanner import YAHOO_HEADERS, calculate_rsi, calculate_supertrend, scan_swing_supertrend_218

BASE_DIR = Path(__file__).resolve().parent
ST_FLIP_FILE = BASE_DIR / "st_flip_20_paper.json"
_LOCK = threading.RLock()
MAX_TRADES = 20
LIQUID_FNO_FALLBACK = ["RELIANCE", "SBIN", "ICICIBANK", "AXISBANK", "INFY"]


def _pick_best_5_trending_fno() -> tuple[List[str], Dict[str, Any]]:
    """
    Selects the Top 5 F&O stocks where Supertrend works best:
      - High trend strength (ADX >= 22 on 1H) so flips follow through instead of chopping
      - Active volume (vol_ratio >= 1.1x) for tight option spreads
      - Clean ATR/SL distance (0.8% <= sl_dist_pct <= 4.5%)
    """
    try:
        scan = scan_swing_supertrend_218(interval="1h", force_refresh=False, universe="fno")
        items = scan.get("items") or []
        good = [
            x for x in items
            if float(x.get("adx") or 0.0) >= 22.0
            and float(x.get("vol_ratio") or 0.0) >= 1.1
            and 0.8 <= float(x.get("sl_dist_pct") or 0.0) <= 4.5
        ]
        if len(good) < 5:
            good = [x for x in items if float(x.get("adx") or 0.0) >= 20.0]
        good.sort(
            key=lambda x: (
                float(x.get("score") or 0.0),
                float(x.get("adx") or 0.0),
                float(x.get("vol_ratio") or 0.0),
            ),
            reverse=True,
        )
        top5 = good[:5]
        if len(top5) == 5:
            syms = [x["symbol"] for x in top5]
            meta = {
                x["symbol"]: {
                    "adx": x.get("adx"),
                    "vol_ratio": x.get("vol_ratio"),
                    "score": x.get("score"),
                    "ema200_aligned": x.get("ema200_aligned"),
                }
                for x in top5
            }
            return syms, meta
    except Exception as e:
        print(f"[StFlip20] Best-5 trending selector fallback: {e}")
    return list(LIQUID_FNO_FALLBACK), {}


def _load_store() -> Dict[str, Any]:
    with _LOCK:
        if ST_FLIP_FILE.exists():
            try:
                data = json.loads(ST_FLIP_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("symbols"):
                    data.setdefault("interval", "15m")
                    data.setdefault("max_trades", MAX_TRADES)
                    data.setdefault("trades", [])
                    data.setdefault("last_states", {})
                    data.setdefault("selection_meta", {})
                    return data
            except Exception:
                pass
        syms, meta = _pick_best_5_trending_fno()
        fresh = {
            "symbols": syms,
            "selection_meta": meta,
            "interval": "15m",
            "max_trades": MAX_TRADES,
            "trades": [],
            "last_states": {},
        }
        _save_store(fresh)
        return fresh


def _save_store(data: Dict[str, Any]) -> None:
    with _LOCK:
        try:
            ST_FLIP_FILE.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        except Exception as e:
            print(f"[StFlip20] Save error: {e}")


def _get_atm_option_ltp(symbol: str, opt_type: str, spot_hint: float) -> Optional[Dict[str, Any]]:
    oc = fetch_live_nse_option_chain(symbol)
    strikes = oc.get("strikes") or []
    rows = oc.get("rows_by_strike") or {}
    if not strikes or not rows:
        return None
    live_spot = float(oc.get("underlying_value") or spot_hint or 0.0)
    if live_spot <= 0:
        return None
    atm_k = min(strikes, key=lambda k: abs(k - live_spot))
    leg = (rows.get(atm_k) or {}).get(opt_type) or {}
    ltp = float(leg.get("lastPrice") or 0.0)
    if ltp <= 0:
        return None
    return {
        "strike": int(atm_k) if float(atm_k).is_integer() else atm_k,
        "expiry": oc.get("expiry") or "",
        "spot": round(live_spot, 2),
        "ltp": round(ltp, 2),
        "rows_by_strike": rows,
    }


def _update_open_trade_ltp(tr: Dict[str, Any]) -> None:
    if tr.get("status") != "OPEN":
        return
    oc = fetch_live_nse_option_chain(tr["symbol"])
    rows = oc.get("rows_by_strike") or {}
    live_spot = float(oc.get("underlying_value") or 0.0)
    if live_spot > 0:
        tr["spot_current"] = round(live_spot, 2)
    k = float(tr["strike"])
    leg = (rows.get(k) or rows.get(int(k)) or {}).get(tr["option_type"]) or {}
    ltp = float(leg.get("lastPrice") or 0.0)
    if ltp > 0:
        ep = float(tr["entry_price"])
        qty = int(tr["qty"])
        tr["current_price"] = round(ltp, 2)
        tr["pnl"] = round((ltp - ep) * qty, 2)
        tr["pnl_pct"] = round(((ltp - ep) / ep) * 100.0, 2) if ep > 0 else 0.0


def _close_trade(tr: Dict[str, Any], reason: str) -> None:
    if tr.get("status") == "CLOSED":
        return
    _update_open_trade_ltp(tr)
    px = float(tr.get("current_price") or tr["entry_price"])
    ep = float(tr["entry_price"])
    qty = int(tr["qty"])
    tr["exit_price"] = round(px, 2)
    tr["pnl"] = round((px - ep) * qty, 2)
    tr["pnl_pct"] = round(((px - ep) / ep) * 100.0, 2) if ep > 0 else 0.0
    tr["status"] = "CLOSED"
    tr["exit_reason"] = reason
    tr["exited_at"] = get_ist_now().strftime("%d-%m-%Y %I:%M %p IST")


def _ema_series(vals: List[float], period: int) -> List[float]:
    if not vals:
        return []
    k = 2.0 / (period + 1.0)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _analyze_st_fractal3_macd(symbol: str, interval: str = "15m", range_str: str = "5d") -> Optional[Dict[str, Any]]:
    """
    Evaluates closed-candle:
      1. Supertrend(10, 3)
      2. Williams Fractal(3) (3 bars left + 3 bars right) breakout levels
      3. MACD(12, 26, 9) Histogram color state:
         - DARK_GREEN: hist > 0 and hist >= prev_hist (strong bullish momentum)
         - LIGHT_GREEN: hist > 0 and hist < prev_hist (fading bullish)
         - DARK_RED: hist < 0 and hist <= prev_hist (strong bearish momentum)
         - LIGHT_RED: hist < 0 and hist > prev_hist (recovering bearish)
    """
    ticker = f"{symbol.strip().upper().replace('&', '%26')}.NS"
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
        highs, lows, closes = [], [], []
        for h, l, c in zip(quote.get("high", []), quote.get("low", []), quote.get("close", [])):
            if h is not None and l is not None and c is not None:
                highs.append(float(h))
                lows.append(float(l))
                closes.append(float(c))
        if len(closes) < 40:
            return None

        # Closed candles only
        h_c, l_c, c_c = highs[:-1], lows[:-1], closes[:-1]
        curr_st = calculate_supertrend(h_c, l_c, c_c, period=10, multiplier=3.0)
        prev_st = calculate_supertrend(h_c[:-1], l_c[:-1], c_c[:-1], period=10, multiplier=3.0)
        flipped = prev_st["signal"] != curr_st["signal"] and curr_st["signal"] in ("BUY", "SELL")

        # Fractal(3): bar i is fractal high if h[i] >= max(h[i-3:i+4]); fractal low if l[i] <= min(l[i-3:i+4])
        last_frac_high = None
        last_frac_low = None
        for i in range(3, len(h_c) - 3):
            win_h = h_c[i - 3 : i + 4]
            win_l = l_c[i - 3 : i + 4]
            if h_c[i] >= max(win_h):
                last_frac_high = h_c[i]
            if l_c[i] <= min(win_l):
                last_frac_low = l_c[i]

        last_close = c_c[-1]
        cmp = round(float(meta.get("regularMarketPrice") or closes[-1]), 2)
        fractal_bull = (last_frac_high is not None) and (last_close > last_frac_high)
        fractal_bear = (last_frac_low is not None) and (last_close < last_frac_low)

        # MACD(12, 26, 9)
        ema12 = _ema_series(c_c, 12)
        ema26 = _ema_series(c_c, 26)
        macd_line = [a - b for a, b in zip(ema12, ema26)]
        sig_line = _ema_series(macd_line, 9)
        hist = macd_line[-1] - sig_line[-1]
        prev_hist = macd_line[-2] - sig_line[-2]
        if hist > 0:
            macd_state = "DARK_GREEN" if hist >= prev_hist else "LIGHT_GREEN"
        else:
            macd_state = "DARK_RED" if hist <= prev_hist else "LIGHT_RED"

        return {
            "symbol": symbol.strip().upper(),
            "interval": interval,
            "cmp": cmp,
            "prev_signal": prev_st["signal"],
            "signal": curr_st["signal"],
            "supertrend_level": curr_st["level"],
            "flipped": flipped,
            "rsi": calculate_rsi(c_c, period=14),
            "fractal_high": round(last_frac_high, 2) if last_frac_high is not None else None,
            "fractal_low": round(last_frac_low, 2) if last_frac_low is not None else None,
            "fractal_bull": fractal_bull,
            "fractal_bear": fractal_bear,
            "macd_hist": round(hist, 3),
            "macd_state": macd_state,
        }
    except Exception:
        return None


def scan_and_process_st_flip_20() -> Dict[str, Any]:
    """
    Checks Supertrend(10, 3) + Fractal(3) + Dark/Light MACD on the 5 tracked F&O stocks:
      1. Updates live LTPs for any OPEN trades.
      2. Exits immediately when Supertrend flips against the trade (or MACD flips to opposite Dark momentum).
      3. Enters ATM CE on (ST BUY + Fractal-3 High Breakout + DARK_GREEN MACD),
         or ATM PE on (ST SELL + Fractal-3 Low Breakdown + DARK_RED MACD), up to 20 trades.
    """
    store = _load_store()
    symbols = store["symbols"]
    iv = store.get("interval", "15m")
    rng = "5d" if iv in ("5m", "15m") else "1mo"
    max_trades = int(store.get("max_trades", MAX_TRADES))

    with ThreadPoolExecutor(max_workers=5) as ex:
        st_results = list(ex.map(lambda s: _analyze_st_fractal3_macd(s, interval=iv, range_str=rng), symbols))

    changed = False
    now_ist = get_ist_now()
    last_states = store.setdefault("last_states", {})
    trades = store["trades"]

    for tr in trades:
        if tr.get("status") == "OPEN":
            _update_open_trade_ltp(tr)
            changed = True

    for res in st_results:
        if not res:
            continue
        sym = res["symbol"]
        sig = res.get("signal")
        if sig not in ("BUY", "SELL"):
            continue

        macd_state = res.get("macd_state", "")
        frac_bull = bool(res.get("fractal_bull"))
        frac_bear = bool(res.get("fractal_bear"))

        last_states[sym] = {
            "signal": sig,
            "cmp": res.get("cmp"),
            "supertrend_level": res.get("supertrend_level"),
            "rsi": res.get("rsi"),
            "fractal_high": res.get("fractal_high"),
            "fractal_low": res.get("fractal_low"),
            "fractal_bull": frac_bull,
            "fractal_bear": frac_bear,
            "macd_state": macd_state,
            "macd_hist": res.get("macd_hist"),
            "checked_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
        }
        changed = True

        # 1. Exit OPEN trade when Supertrend reverses direction (or MACD turns opposite Dark)
        open_for_sym = [t for t in trades if t.get("symbol") == sym and t.get("status") == "OPEN"]
        for ot in open_for_sym:
            is_ce = ot.get("option_type") == "CE"
            if is_ce and (sig == "SELL" or macd_state == "DARK_RED"):
                _close_trade(ot, f"ST_FLIP_TO_{sig}" if sig == "SELL" else "MACD_DARK_RED_EXIT")
                changed = True
            elif (not is_ce) and (sig == "BUY" or macd_state == "DARK_GREEN"):
                _close_trade(ot, f"ST_FLIP_TO_{sig}" if sig == "BUY" else "MACD_DARK_GREEN_EXIT")
                changed = True

        # 2. Entry requires full 3-way confluence: Supertrend + Fractal(3) breakout + Dark MACD
        bull_entry = (sig == "BUY" and frac_bull and macd_state == "DARK_GREEN")
        bear_entry = (sig == "SELL" and frac_bear and macd_state == "DARK_RED")
        still_open = any(t.get("symbol") == sym and t.get("status") == "OPEN" for t in trades)

        if (bull_entry or bear_entry) and not still_open and len(trades) < max_trades:
            opt_type = "CE" if bull_entry else "PE"
            atm = _get_atm_option_ltp(sym, opt_type, float(res.get("cmp") or 0.0))
            if atm:
                lot = int(get_fno_lot_size(sym) or 1)
                trades.insert(0, {
                    "id": f"STF_{sym}_{len(trades) + 1}_{int(time.time())}",
                    "trade_no": len(trades) + 1,
                    "symbol": sym,
                    "interval": iv,
                    "signal": sig,
                    "fractal_level": res.get("fractal_high") if bull_entry else res.get("fractal_low"),
                    "macd_state": macd_state,
                    "option_type": opt_type,
                    "strike": atm["strike"],
                    "expiry": atm["expiry"],
                    "lot_size": lot,
                    "qty": lot,
                    "spot_entry": atm["spot"],
                    "spot_current": atm["spot"],
                    "entry_price": atm["ltp"],
                    "current_price": atm["ltp"],
                    "exit_price": None,
                    "pnl": 0.0,
                    "pnl_pct": 0.0,
                    "status": "OPEN",
                    "exit_reason": None,
                    "entered_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
                    "exited_at": None,
                })
                changed = True

    if changed:
        _save_store(store)
    return get_st_flip_20_portfolio(refresh_live=False)


def get_st_flip_20_portfolio(refresh_live: bool = True) -> Dict[str, Any]:
    if refresh_live:
        try:
            return scan_and_process_st_flip_20()
        except Exception as e:
            print(f"[StFlip20] Refresh error: {e}")

    store = _load_store()
    trades = store.get("trades", [])
    closed = [t for t in trades if t.get("status") == "CLOSED"]
    wins = sum(1 for t in closed if float(t.get("pnl") or 0.0) > 0)
    total_pnl = round(sum(float(t.get("pnl") or 0.0) for t in trades), 2)
    total_inv = round(sum(float(t.get("entry_price") or 0.0) * int(t.get("qty") or 0) for t in trades), 2)

    return {
        "symbols": store["symbols"],
        "selection_meta": store.get("selection_meta", {}),
        "interval": store.get("interval", "15m"),
        "max_trades": int(store.get("max_trades", MAX_TRADES)),
        "last_states": store.get("last_states", {}),
        "summary": {
            "total_trades": len(trades),
            "remaining_trades": max(0, int(store.get("max_trades", MAX_TRADES)) - len(trades)),
            "open_count": sum(1 for t in trades if t.get("status") == "OPEN"),
            "closed_count": len(closed),
            "wins": wins,
            "losses": len(closed) - wins,
            "win_rate": round((wins / len(closed)) * 100.0, 1) if closed else 0.0,
            "total_pnl": total_pnl,
            "total_invested": total_inv,
        },
        "trades": trades,
    }


def reroll_5_random_fno_and_reset(interval: Optional[str] = None) -> Dict[str, Any]:
    store = _load_store()
    iv = interval if interval in ("5m", "15m", "1h") else store.get("interval", "15m")
    syms, meta = _pick_best_5_trending_fno()
    new_data = {
        "symbols": syms,
        "selection_meta": meta,
        "interval": iv,
        "max_trades": MAX_TRADES,
        "trades": [],
        "last_states": {},
    }
    _save_store(new_data)
    return scan_and_process_st_flip_20()


def set_st_flip_interval(interval: str) -> Dict[str, Any]:
    store = _load_store()
    if interval in ("5m", "15m", "1h"):
        store["interval"] = interval
        _save_store(store)
    return scan_and_process_st_flip_20()


def close_st_flip_trade(trade_id: str) -> Dict[str, Any]:
    store = _load_store()
    for tr in store["trades"]:
        if tr.get("id") == trade_id:
            _close_trade(tr, "MANUAL_EXIT")
            _save_store(store)
            break
    return get_st_flip_20_portfolio(refresh_live=False)
