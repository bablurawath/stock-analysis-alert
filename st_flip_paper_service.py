import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from fno_service import NSE_FNO_SYMBOLS, fetch_live_nse_option_chain, get_fno_lot_size
from news_catalyst_service import get_ist_now
from supertrend_scanner import check_symbol_supertrend_flip

BASE_DIR = Path(__file__).resolve().parent
ST_FLIP_FILE = BASE_DIR / "st_flip_20_paper.json"
_LOCK = threading.RLock()
MAX_TRADES = 20


def _pick_5_random_fno() -> List[str]:
    pool = sorted(list(NSE_FNO_SYMBOLS))
    return sorted(random.sample(pool, min(5, len(pool))))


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
                    return data
            except Exception:
                pass
        fresh = {
            "symbols": _pick_5_random_fno(),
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


def scan_and_process_st_flip_20() -> Dict[str, Any]:
    """
    Checks Supertrend(10, 3) on the 5 tracked F&O stocks:
      1. Updates live LTPs for any OPEN trades.
      2. If Supertrend flips against an OPEN trade -> closes immediately (ST_FLIP_EXIT).
      3. If Supertrend flips to BUY/SELL and total_trades < 20 -> opens ATM CE (on BUY) or ATM PE (on SELL).
    """
    store = _load_store()
    symbols = store["symbols"]
    iv = store.get("interval", "15m")
    rng = "5d" if iv in ("5m", "15m") else "1mo"
    max_trades = int(store.get("max_trades", MAX_TRADES))

    with ThreadPoolExecutor(max_workers=5) as ex:
        st_results = list(ex.map(lambda s: check_symbol_supertrend_flip(s, interval=iv, range_str=rng), symbols))

    changed = False
    now_ist = get_ist_now()
    last_states = store.setdefault("last_states", {})
    trades = store["trades"]

    # Update live prices on all open trades first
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

        prev_tracked = last_states.get(sym, {}).get("signal")
        # Detect flip either from Supertrend bar flip OR state change since last poll
        flipped_now = bool(res.get("flipped")) or (prev_tracked in ("BUY", "SELL") and prev_tracked != sig)
        last_states[sym] = {
            "signal": sig,
            "cmp": res.get("cmp"),
            "supertrend_level": res.get("supertrend_level"),
            "rsi": res.get("rsi"),
            "flipped": flipped_now,
            "checked_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
        }
        changed = True

        # 1. Check if an OPEN trade for this symbol now opposes current Supertrend -> EXIT
        open_for_sym = [t for t in trades if t.get("symbol") == sym and t.get("status") == "OPEN"]
        for ot in open_for_sym:
            need_opt = "CE" if sig == "BUY" else "PE"
            if ot.get("option_type") != need_opt:
                _close_trade(ot, f"ST_FLIP_TO_{sig}")
                changed = True

        # 2. If flipped and no open trade in current direction, enter up to MAX_TRADES (20)
        still_open = any(t.get("symbol") == sym and t.get("status") == "OPEN" for t in trades)
        if flipped_now and not still_open and len(trades) < max_trades:
            opt_type = "CE" if sig == "BUY" else "PE"
            atm = _get_atm_option_ltp(sym, opt_type, float(res.get("cmp") or 0.0))
            if atm:
                lot = int(get_fno_lot_size(sym) or 1)
                trades.insert(0, {
                    "id": f"STF_{sym}_{len(trades) + 1}_{int(time.time())}",
                    "trade_no": len(trades) + 1,
                    "symbol": sym,
                    "interval": iv,
                    "signal": sig,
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
    new_data = {
        "symbols": _pick_5_random_fno(),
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
