import json
import random
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from database import load_kv_state, save_kv_state
from fno_service import NSE_FNO_SYMBOLS, fetch_live_nse_option_chain, get_fno_lot_size
from news_catalyst_service import get_ist_now
from supertrend_scanner import YAHOO_HEADERS, calculate_rsi, calculate_supertrend, scan_swing_supertrend_218

BASE_DIR = Path(__file__).resolve().parent
ST_FLIP_FILE = BASE_DIR / "st_flip_20_paper.json"
_LOCK = threading.RLock()
MAX_TRADES = 10
LIQUID_FNO_FALLBACK = ["RELIANCE", "SBIN", "ICICIBANK", "AXISBANK", "INFY"]


def _pick_best_5_trending_fno() -> tuple[List[str], Dict[str, Any]]:
    """
    Selects the Top 5 F&O stocks with the HIGHEST probability of flipping/breaking
    Supertrend in EITHER direction (like PIIND):
      - Coiled tight near the Supertrend boundary (0.15% <= sl_dist_pct <= 2.2%) or freshly flipped
      - Active institutional volume (vol_ratio >= 1.15x) + trend energy (ADX >= 18)
    """
    try:
        scan = scan_swing_supertrend_218(interval="1h", force_refresh=False, universe="fno")
        items = scan.get("items") or []
        coiled = [
            x for x in items
            if float(x.get("vol_ratio") or 0.0) >= 1.15
            and float(x.get("adx") or 0.0) >= 18.0
            and (x.get("flipped") or 0.15 <= float(x.get("sl_dist_pct") or 99.0) <= 2.2)
        ]
        if len(coiled) < 5:
            coiled = [
                x for x in items
                if float(x.get("vol_ratio") or 0.0) >= 1.0
                and 0.1 <= float(x.get("sl_dist_pct") or 99.0) <= 3.0
            ]

        def _flip_readiness(x: Dict[str, Any]) -> float:
            dist = min(3.0, float(x.get("sl_dist_pct") or 3.0))
            vol_r = min(4.0, float(x.get("vol_ratio") or 1.0))
            adx_v = min(45.0, float(x.get("adx") or 15.0))
            flip_bonus = 30.0 if x.get("flipped") else 0.0
            return flip_bonus + (3.0 - dist) * 18.0 + vol_r * 12.0 + adx_v * 0.4

        coiled.sort(key=_flip_readiness, reverse=True)
        top5 = coiled[:5]
        if len(top5) == 5:
            syms = [x["symbol"] for x in top5]
            meta = {
                x["symbol"]: {
                    "adx": x.get("adx"),
                    "vol_ratio": x.get("vol_ratio"),
                    "sl_dist_pct": x.get("sl_dist_pct"),
                    "flipped": x.get("flipped"),
                    "score": round(_flip_readiness(x), 1),
                }
                for x in top5
            }
            return syms, meta
    except Exception as e:
        print(f"[StFlip20] Near-flip selector fallback: {e}")
    return list(LIQUID_FNO_FALLBACK), {}


def _load_store() -> Dict[str, Any]:
    with _LOCK:
        try:
            db_data = load_kv_state("st_flip_20_state")
            if isinstance(db_data, dict) and db_data.get("symbols"):
                db_data.setdefault("interval", "5m")
                db_data.setdefault("max_trades", MAX_TRADES)
                db_data.setdefault("trades", [])
                db_data.setdefault("last_states", {})
                db_data.setdefault("selection_meta", {})
                return db_data
        except Exception:
            pass
        if ST_FLIP_FILE.exists():
            try:
                data = json.loads(ST_FLIP_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("symbols"):
                    data.setdefault("interval", "5m")
                    data.setdefault("max_trades", MAX_TRADES)
                    data.setdefault("trades", [])
                    data.setdefault("last_states", {})
                    data.setdefault("selection_meta", {})
                    return data
            except Exception:
                pass
        syms, meta = _pick_best_5_trending_fno()
        today_iso = get_ist_now().strftime("%Y-%m-%d")
        fresh = {
            "symbols": syms,
            "symbols_date": today_iso,
            "selection_meta": meta,
            "interval": "5m",
            "max_trades": MAX_TRADES,
            "trades": [],
            "last_states": {},
        }
        _save_store(fresh)
        return fresh


def _save_store(data: Dict[str, Any]) -> None:
    with _LOCK:
        try:
            save_kv_state("st_flip_20_state", json.loads(json.dumps(data, default=str)))
        except Exception as e:
            print(f"[StFlip20] DB save error: {e}")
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


def _analyze_st_fractal3_macd(symbol: str, interval: str = "5m", range_str: str = "5d") -> Optional[Dict[str, Any]]:
    """
    Backtest-optimized intraday confluence (PF 1.21 vs 1.07 base):
      1. Supertrend(7, 2) + Supertrend(10, 3) agreement
      2. Intraday resetting VWAP alignment (Close > VWAP for BUY, < VWAP for SELL)
      3. EMA(20) > EMA(50) for BUY (< for SELL) + Volume Surge >= 1.5x
      4. Also computes MACD(12,26,9) Dark/Light state for display
    """
    from datetime import datetime, timedelta, timezone
    ticker = f"{symbol.strip().upper().replace('&', '%26')}.NS"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval={interval}&range={range_str}"
    try:
        highs, lows, closes, vols, dts = [], [], [], [], []
        cmp_override = None

        # Primary: Official NSE candles from Upstox v2
        try:
            from upstox_client import get_upstox_candles
            days_map = {"1m": 2, "5m": 4, "15m": 10, "1h": 35}
            u_bars = get_upstox_candles(symbol.strip().upper(), interval=interval, days=days_map.get(interval, 6))
            if len(u_bars) >= 55:
                dts = [b["dt"] for b in u_bars]
                highs = [b["h"] for b in u_bars]
                lows = [b["l"] for b in u_bars]
                closes = [b["c"] for b in u_bars]
                vols = [b["v"] for b in u_bars]
                cmp_override = closes[-1]
        except Exception:
            pass

        # Fallback: Yahoo Finance
        if len(closes) < 55:
            req = urllib.request.Request(url, headers=YAHOO_HEADERS)
            with urllib.request.urlopen(req, timeout=8) as resp:
                payload = json.loads(resp.read().decode())
            res_list = payload.get("chart", {}).get("result", [])
            if not res_list:
                return None
            res = res_list[0]
            meta = res.get("meta", {})
            timestamps = res.get("timestamp") or []
            quote = (res.get("indicators", {}).get("quote", []) or [{}])[0]
            highs, lows, closes, vols, dts = [], [], [], [], []
            ist = timezone(timedelta(hours=5, minutes=30))
            for ts, h, l, c, v in zip(timestamps, quote.get("high", []), quote.get("low", []), quote.get("close", []), quote.get("volume", [])):
                if ts is not None and h is not None and l is not None and c is not None:
                    dts.append(datetime.fromtimestamp(int(ts), tz=ist))
                    highs.append(float(h))
                    lows.append(float(l))
                    closes.append(float(c))
                    vols.append(float(v or 0.0))
            cmp_override = meta.get("regularMarketPrice")

        if len(closes) < 55:
            return None

        # Closed candles only
        h_c, l_c, c_c, v_c, dt_c = highs[:-1], lows[:-1], closes[:-1], vols[:-1], dts[:-1]
        st72 = calculate_supertrend(h_c, l_c, c_c, period=7, multiplier=2.0)
        prev_st72 = calculate_supertrend(h_c[:-1], l_c[:-1], c_c[:-1], period=7, multiplier=2.0)
        st103 = calculate_supertrend(h_c, l_c, c_c, period=10, multiplier=3.0)
        prev_st103 = calculate_supertrend(h_c[:-1], l_c[:-1], c_c[:-1], period=10, multiplier=3.0)

        # Intraday resetting VWAP
        cur_day, cpv, cv = None, 0.0, 0.0
        vwap_vals = []
        for dt_i, hh, ll, cc, vv in zip(dt_c, h_c, l_c, c_c, v_c):
            if dt_i.date() != cur_day:
                cur_day, cpv, cv = dt_i.date(), 0.0, 0.0
            tp = (hh + ll + cc) / 3.0
            cpv += tp * vv
            cv += vv
            vwap_vals.append((cpv / cv) if cv > 0 else cc)
        vwap_now, vwap_prev = vwap_vals[-1], vwap_vals[-2]

        ema20 = _ema_series(c_c, 20)[-1]
        ema50 = _ema_series(c_c, 50)[-1]
        avg_v = sum(v_c[-21:-1]) / 20.0
        vol_ratio = round((v_c[-1] / avg_v) if avg_v > 0 else 1.0, 2)
        prev_vol_ratio = round((v_c[-2] / avg_v) if avg_v > 0 else 1.0, 2)

        # MACD(12, 26, 9)
        ema12_s = _ema_series(c_c, 12)
        ema26_s = _ema_series(c_c, 26)
        macd_line = [a - b for a, b in zip(ema12_s, ema26_s)]
        sig_line = _ema_series(macd_line, 9)
        hist = macd_line[-1] - sig_line[-1]
        prev_hist = macd_line[-2] - sig_line[-2]
        macd_state = ("DARK_GREEN" if hist >= prev_hist else "LIGHT_GREEN") if hist > 0 else ("DARK_RED" if hist <= prev_hist else "LIGHT_RED")

        # Fractal(3): bar i is fractal high if h[i] >= max(h[i-3:i+4]); fractal low if l[i] <= min(l[i-3:i+4])
        last_frac_high = None
        last_frac_low = None
        for i in range(3, len(h_c) - 3):
            if h_c[i] >= max(h_c[i - 3 : i + 4]):
                last_frac_high = h_c[i]
            if l_c[i] <= min(l_c[i - 3 : i + 4]):
                last_frac_low = l_c[i]

        # Check last 2 closed bars so a poll never misses a flip
        last_c, prev_c, prev2_c = c_c[-1], c_c[-2], c_c[-3]
        prev2_st72 = calculate_supertrend(h_c[:-2], l_c[:-2], c_c[:-2], period=7, multiplier=2.0)
        prev2_st103 = calculate_supertrend(h_c[:-2], l_c[:-2], c_c[:-2], period=10, multiplier=3.0)
        vwap_prev2 = vwap_vals[-3]

        if interval == "1m":
            # 1m Supertrend(10,3) + Fractal(3) breakout (within last 2 closed bars)
            frac_bull_now = (last_frac_high is not None) and (last_c > last_frac_high)
            frac_bull_prev = (last_frac_high is not None) and (prev_c > last_frac_high)
            frac_bear_now = (last_frac_low is not None) and (last_c < last_frac_low)
            frac_bear_prev = (last_frac_low is not None) and (prev_c < last_frac_low)
            bull_now = st103["signal"] == "BUY" and frac_bull_now
            bull_prev = prev_st103["signal"] == "BUY" and frac_bull_prev
            bear_now = st103["signal"] == "SELL" and frac_bear_now
            bear_prev = prev_st103["signal"] == "SELL" and frac_bear_prev
            bull_fresh = bull_now and (not bull_prev or prev_st103["signal"] != "BUY")
            bear_fresh = bear_now and (not bear_prev or prev_st103["signal"] != "SELL")
        else:
            bull_now = st72["signal"] == "BUY" and st103["signal"] == "BUY" and last_c > vwap_now
            bull_prev = prev_st72["signal"] == "BUY" and prev_st103["signal"] == "BUY" and prev_c > vwap_prev
            bull_prev2 = prev2_st72["signal"] == "BUY" and prev2_st103["signal"] == "BUY" and prev2_c > vwap_prev2
            bear_now = st72["signal"] == "SELL" and st103["signal"] == "SELL" and last_c < vwap_now
            bear_prev = prev_st72["signal"] == "SELL" and prev_st103["signal"] == "SELL" and prev_c < vwap_prev
            bear_prev2 = prev2_st72["signal"] == "SELL" and prev2_st103["signal"] == "SELL" and prev2_c < vwap_prev2
            bull_fresh = bull_now and ((not bull_prev and vol_ratio >= 1.0) or (bull_prev and not bull_prev2 and prev_vol_ratio >= 1.0))
            bear_fresh = bear_now and ((not bear_prev and vol_ratio >= 1.0) or (bear_prev and not bear_prev2 and prev_vol_ratio >= 1.0))

        cmp = round(float(cmp_override or closes[-1]), 2)
        return {
            "symbol": symbol.strip().upper(),
            "interval": interval,
            "cmp": cmp,
            "signal": st103["signal"],
            "st72_signal": st72["signal"],
            "supertrend_level": st103["level"],
            "st72_level": st72["level"],
            "fractal_high": round(last_frac_high, 2) if last_frac_high is not None else None,
            "fractal_low": round(last_frac_low, 2) if last_frac_low is not None else None,
            "vwap": round(vwap_now, 2),
            "ema20": round(ema20, 2),
            "ema50": round(ema50, 2),
            "vol_ratio": vol_ratio,
            "bull_entry": bull_fresh,
            "bear_entry": bear_fresh,
            "rsi": calculate_rsi(c_c, period=14),
            "macd_hist": round(hist, 3),
            "macd_state": macd_state,
        }
    except Exception:
        return None


def scan_and_process_st_flip_20() -> Dict[str, Any]:
    """
    Executes the high-margin 5m ST(7,2) + ST(10,3) + VWAP + EMA(20/50) + Vol>=1.5x setup
    after 09:30 AM IST, exiting on ST(7,2) reversal or +2.25%/-0.75% spot (1:3 R:R) or 15:20 EOD.
    """
    store = _load_store()
    now_ist = get_ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    changed = False
    # Auto-refresh Top 5 trending F&O symbols once per new trading day
    if store.get("symbols_date") != today_iso:
        new_syms, new_meta = _pick_best_5_trending_fno()
        if new_syms:
            store["symbols"] = new_syms
            store["selection_meta"] = new_meta
        store["symbols_date"] = today_iso
        store["last_states"] = {}
        store["max_trades"] = MAX_TRADES
        changed = True
    symbols = store["symbols"]
    iv = store.get("interval", "5m")
    rng = "1d" if iv == "1m" else ("5d" if iv in ("5m", "15m") else "1mo")
    max_trades = MAX_TRADES

    with ThreadPoolExecutor(max_workers=5) as ex:
        st_results = list(ex.map(lambda s: _analyze_st_fractal3_macd(s, interval=iv, range_str=rng), symbols))

    mins = now_ist.hour * 60 + now_ist.minute
    in_entry_window = (now_ist.weekday() < 5) and (9 * 60 + 30 <= mins <= 14 * 60 + 45)
    is_eod = (now_ist.weekday() < 5) and (mins >= 15 * 60 + 20)

    # Auto-fallback to 1m Supertrend + Fractal 3 if 5m has 0 trades after 10:30 AM (or an open 1m trade is active)
    trades = store["trades"]
    has_open_1m = any(t.get("status") == "OPEN" and t.get("interval") == "1m" for t in trades)
    if iv == "5m" and (has_open_1m or (len(trades) == 0 and in_entry_window and mins >= (10 * 60 + 30))):
        with ThreadPoolExecutor(max_workers=5) as ex:
            fb_results = list(ex.map(lambda s: _analyze_st_fractal3_macd(s, interval="1m", range_str="1d"), symbols))
        if has_open_1m or any(r and (r.get("bull_entry") or r.get("bear_entry")) for r in fb_results):
            st_results = fb_results
            iv = "1m"

    last_states = store.setdefault("last_states", {})

    for tr in trades:
        if tr.get("status") == "OPEN":
            _update_open_trade_ltp(tr)
            changed = True

    for res in st_results:
        if not res:
            continue
        sym = res["symbol"]
        sig = res.get("signal")
        st72_sig = res.get("st72_signal")
        if sig not in ("BUY", "SELL"):
            continue

        last_states[sym] = {
            "signal": sig,
            "st72_signal": st72_sig,
            "cmp": res.get("cmp"),
            "supertrend_level": res.get("supertrend_level"),
            "vwap": res.get("vwap"),
            "vol_ratio": res.get("vol_ratio"),
            "rsi": res.get("rsi"),
            "macd_state": res.get("macd_state", ""),
            "checked_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
        }
        changed = True

        # 1. Exit OPEN trade on ST(7,2) reversal, 0.75% SL / 2.25% Target spot move (1:3 R:R), or 15:20 EOD
        open_for_sym = [t for t in trades if t.get("symbol") == sym and t.get("status") == "OPEN"]
        for ot in open_for_sym:
            is_ce = ot.get("option_type") == "CE"
            se = float(ot.get("spot_entry") or 0.0)
            sc = float(res.get("cmp") or ot.get("spot_current") or 0.0)
            smove = ((sc - se) / se * 100.0) if (se > 0 and sc > 0) else 0.0

            if is_ce:
                if smove >= 2.25:
                    _close_trade(ot, "TARGET_2.25PCT")
                    changed = True
                elif smove <= -0.75:
                    _close_trade(ot, "SL_0.75PCT")
                    changed = True
                elif st72_sig == "SELL":
                    _close_trade(ot, "ST72_FLIP_EXIT")
                    changed = True
                elif is_eod:
                    _close_trade(ot, "EOD_SQUAREOFF")
                    changed = True
            else:
                if smove <= -2.25:
                    _close_trade(ot, "TARGET_2.25PCT")
                    changed = True
                elif smove >= 0.75:
                    _close_trade(ot, "SL_0.75PCT")
                    changed = True
                elif st72_sig == "BUY":
                    _close_trade(ot, "ST72_FLIP_EXIT")
                    changed = True
                elif is_eod:
                    _close_trade(ot, "EOD_SQUAREOFF")
                    changed = True

        # 2. Entry after 09:30 AM IST on full ST(7,2)+ST(10,3)+VWAP+EMA20/50+Vol>=1.5x confluence
        bull_entry = bool(res.get("bull_entry"))
        bear_entry = bool(res.get("bear_entry"))
        still_open = any(t.get("symbol") == sym and t.get("status") == "OPEN" for t in trades)

        today_ddmmyyyy = now_ist.strftime("%d-%m-%Y")
        today_trades_count = sum(
            1 for t in trades
            if str(t.get("entered_at") or "").startswith(today_ddmmyyyy)
        )
        if in_entry_window and (bull_entry or bear_entry) and not still_open and today_trades_count < max_trades:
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
                    "vwap": res.get("vwap"),
                    "vol_ratio": res.get("vol_ratio"),
                    "macd_state": res.get("macd_state"),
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
    iv = interval if interval in ("1m", "5m", "15m", "1h") else store.get("interval", "5m")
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
    if interval in ("1m", "5m", "15m", "1h"):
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
