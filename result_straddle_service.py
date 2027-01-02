import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from database import load_kv_state, save_kv_state
from fno_service import (
    NSE_FNO_SYMBOLS,
    fetch_live_nse_option_chain,
    fetch_today_fno_results,
    get_fno_lot_size,
    get_iv_analytics,
)
from news_catalyst_service import get_ist_now

BASE_DIR = Path(__file__).resolve().parent
RESULT_STRADDLE_FILE = BASE_DIR / "result_straddle_paper.json"
_LOCK = threading.RLock()


def _load_store() -> Dict[str, Any]:
    with _LOCK:
        try:
            db_data = load_kv_state("result_straddle_state")
            if isinstance(db_data, dict) and "straddles" in db_data:
                db_data.setdefault("target_pct", 28.0)
                db_data.setdefault("straddles", [])
                db_data.setdefault("last_scan", None)
                return db_data
        except Exception:
            pass
        if RESULT_STRADDLE_FILE.exists():
            try:
                data = json.loads(RESULT_STRADDLE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("target_pct", 28.0)
                    data.setdefault("straddles", [])
                    data.setdefault("last_scan", None)
                    return data
            except Exception:
                pass
        return {"target_pct": 28.0, "straddles": [], "last_scan": None}


def _save_store(data: Dict[str, Any]) -> None:
    with _LOCK:
        try:
            save_kv_state("result_straddle_state", json.loads(json.dumps(data, default=str)))
        except Exception as e:
            print(f"[ResultStraddle] DB save error: {e}")
        try:
            RESULT_STRADDLE_FILE.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        except Exception as e:
            print(f"[ResultStraddle] Save error: {e}")


def _leg_is_liquid(leg: Dict[str, Any]) -> bool:
    ltp = float(leg.get("lastPrice") or 0.0)
    if ltp <= 0 or int(leg.get("openInterest") or 0) <= 0:
        return False
    bid_qty = int(leg.get("bidQty") or 0)
    ask_qty = int(leg.get("askQty") or 0)
    if bid_qty > 0 and ask_qty <= 0:
        return False
    ask_px = float(leg.get("askPrice") or 0.0)
    bid_px = float(leg.get("bidprice") or 0.0)
    if ask_px > 0 and bid_px > 0 and ((ask_px - bid_px) / ltp) > 0.25:
        return False
    return True


def _select_result_straddle_strikes(symbol: str, spot_hint: float, avg_abs_move: float) -> Optional[Dict[str, Any]]:
    """
    Selects an optimal 1-OTM Strangle (or ATM Straddle when cheap) for a Result-Day stock.
    Checks IVP < 75% and ensures combined option cost <= max(avg_abs_move * 1.35, 3.8)% of spot
    to avoid overpriced IV-crush traps.
    """
    oc = fetch_live_nse_option_chain(symbol)
    strikes = oc.get("strikes") or []
    rows_by_strike = oc.get("rows_by_strike") or {}
    if not strikes or not rows_by_strike:
        return None
    live_spot = float(oc.get("underlying_value") or spot_hint or 0.0)
    if live_spot <= 0:
        return None

    ivp_pct = None
    iv_pct = None
    try:
        iv_info = get_iv_analytics(symbol, live_spot, chosen_be=0.0, avg_abs=max(2.0, avg_abs_move))
        ivp_pct = iv_info.get("ivp_pct")
        iv_pct = iv_info.get("iv_pct")
        if ivp_pct is not None and int(ivp_pct) >= 75:
            return None
    except Exception:
        pass

    max_cost_pct = min(8.5, max(3.8, avg_abs_move * 1.35))
    sorted_strikes = sorted(strikes, key=lambda k: abs(k - live_spot))
    hi_min_ltp = min(15.0, max(1.0, round(live_spot * 0.008, 2)))
    lo_min_ltp = min(5.0, max(0.4, round(live_spot * 0.003, 2)))

    for min_ltp in (hi_min_ltp, lo_min_ltp):
        # 1. Prefer 1-OTM balanced strangle (lower theta & IV crush)
        best_otm = None
        for k_ce in sorted_strikes[:8]:
            if k_ce < live_spot * 1.003 or k_ce > live_spot * 1.035:
                continue
            ce_leg = (rows_by_strike.get(k_ce) or {}).get("CE") or {}
            if not _leg_is_liquid(ce_leg):
                continue
            ce_ltp = float(ce_leg.get("lastPrice") or 0.0)
            if ce_ltp < min_ltp:
                continue
            for k_pe in sorted_strikes[:8]:
                if k_pe > live_spot * 0.997 or k_pe < live_spot * 0.965:
                    continue
                pe_leg = (rows_by_strike.get(k_pe) or {}).get("PE") or {}
                if not _leg_is_liquid(pe_leg):
                    continue
                pe_ltp = float(pe_leg.get("lastPrice") or 0.0)
                if pe_ltp < min_ltp:
                    continue
                cost_pct = ((ce_ltp + pe_ltp) / live_spot) * 100.0
                if cost_pct > max_cost_pct:
                    continue
                diff_ratio = abs(ce_ltp - pe_ltp) / max(ce_ltp, pe_ltp)
                if diff_ratio > 0.22:
                    continue
                dist_sum = abs(k_ce - live_spot) + abs(k_pe - live_spot)
                score = (diff_ratio > 0.15, cost_pct, dist_sum, diff_ratio)
                if best_otm is None or score < best_otm[0]:
                    best_otm = (score, k_ce, k_pe, ce_ltp, pe_ltp, cost_pct)
        if best_otm is not None:
            _, k_ce, k_pe, ce_ltp, pe_ltp, cost_pct = best_otm
            sk_ce = int(k_ce) if float(k_ce).is_integer() else k_ce
            sk_pe = int(k_pe) if float(k_pe).is_integer() else k_pe
            return {
                "strike": f"{sk_ce}/{sk_pe}",
                "ce_strike": sk_ce,
                "pe_strike": sk_pe,
                "expiry": oc.get("expiry") or "",
                "spot": round(live_spot, 2),
                "ce_ltp": round(ce_ltp, 2),
                "pe_ltp": round(pe_ltp, 2),
                "cost_pct": round(cost_pct, 2),
                "iv_pct": iv_pct,
                "ivp_pct": ivp_pct,
            }

        # 2. Fallback to same-strike ATM only when combined cost <= 5.5% and <= max_cost_pct
        atm_limit = min(5.5, max_cost_pct)
        same_cands = []
        for k in sorted_strikes[:4]:
            row = rows_by_strike.get(k) or {}
            ce_leg = row.get("CE") or {}
            pe_leg = row.get("PE") or {}
            if not (_leg_is_liquid(ce_leg) and _leg_is_liquid(pe_leg)):
                continue
            ce_ltp = float(ce_leg.get("lastPrice") or 0.0)
            pe_ltp = float(pe_leg.get("lastPrice") or 0.0)
            if ce_ltp >= min_ltp and pe_ltp >= min_ltp:
                cost_pct = ((ce_ltp + pe_ltp) / live_spot) * 100.0
                diff_ratio = abs(ce_ltp - pe_ltp) / max(ce_ltp, pe_ltp)
                if diff_ratio <= 0.22 and cost_pct <= atm_limit:
                    same_cands.append((diff_ratio, cost_pct, k, ce_ltp, pe_ltp))
        if same_cands:
            same_cands.sort(key=lambda x: (x[0], x[1]))
            _, cost_pct, k, ce_ltp, pe_ltp = same_cands[0]
            sk = int(k) if float(k).is_integer() else k
            return {
                "strike": sk,
                "ce_strike": sk,
                "pe_strike": sk,
                "expiry": oc.get("expiry") or "",
                "spot": round(live_spot, 2),
                "ce_ltp": round(ce_ltp, 2),
                "pe_ltp": round(pe_ltp, 2),
                "cost_pct": round(cost_pct, 2),
                "iv_pct": iv_pct,
                "ivp_pct": ivp_pct,
            }
    return None


def _build_leg(opt_type: str, strike: Any, expiry: str, lot_size: int, ltp: float) -> Dict[str, Any]:
    return {
        "option_type": opt_type,
        "strike": strike,
        "expiry": expiry,
        "lot_size": lot_size,
        "qty": lot_size,
        "entry_price": round(ltp, 2),
        "current_price": round(ltp, 2),
        "exit_price": None,
        "peak_pnl_pct": 0.0,
        "pnl": 0.0,
        "pnl_pct": 0.0,
        "status": "OPEN",
        "exit_reason": None,
        "closed_at": None,
    }


def _compute_straddle_totals(st: Dict[str, Any]) -> None:
    ce = st["ce_leg"]
    pe = st["pe_leg"]
    ce_inv = float(ce["entry_price"]) * int(ce["qty"])
    pe_inv = float(pe["entry_price"]) * int(pe["qty"])
    tot_inv = ce_inv + pe_inv
    net_pnl = round(float(ce["pnl"]) + float(pe["pnl"]), 2)
    net_pct = round((net_pnl / tot_inv) * 100.0, 2) if tot_inv > 0 else 0.0
    st["total_invested"] = round(tot_inv, 2)
    st["net_pnl"] = net_pnl
    st["net_pnl_pct"] = net_pct
    if ce["status"] == "CLOSED" and pe["status"] == "CLOSED":
        st["status"] = "CLOSED"
    elif ce["status"] == "CLOSED" or pe["status"] == "CLOSED":
        st["status"] = "PARTIAL"
    else:
        st["status"] = "OPEN"


def scan_today_result_straddle_candidates() -> Dict[str, Any]:
    """Ranks today's F&O result stocks by Historical Move, Undervalued IVP, and Timing."""
    raw = fetch_today_fno_results() or []
    candidates: List[Dict[str, Any]] = []
    for item in raw:
        sym = (item.get("symbol") or "").strip().upper()
        if not sym or sym not in NSE_FNO_SYMBOLS:
            continue
        avg_abs = float(item.get("avg_abs_4q") or item.get("avg_abs_move") or 0.0)
        ivp = item.get("ivp_pct")
        be_pct = float(item.get("straddle_be_pct") or 0.0)
        if avg_abs < 2.2:
            continue
        if ivp is not None and int(ivp) >= 75:
            continue
        timing = str(item.get("timing_habit") or "Post-Market")
        is_post = "post" in timing.lower() or "after" in timing.lower()
        edge_score = round(
            avg_abs * 12.0
            + (20.0 if (ivp is not None and int(ivp) < 50) else 5.0)
            + (10.0 if (be_pct > 0 and avg_abs > be_pct) else 0.0),
            1,
        )
        candidates.append({
            "symbol": sym,
            "cmp": float(item.get("current_price") or item.get("cmp") or 0.0),
            "avg_abs_move": round(avg_abs, 2),
            "iv_pct": item.get("iv_pct"),
            "ivp_pct": ivp,
            "straddle_be_pct": round(be_pct, 2),
            "timing_habit": timing,
            "is_post_market": is_post,
            "edge_score": edge_score,
        })
    candidates.sort(key=lambda x: x["edge_score"], reverse=True)
    return {
        "scanned_at": get_ist_now().strftime("%d-%m-%Y %I:%M %p IST"),
        "total_results_today": len(raw),
        "qualified_count": len(candidates),
        "top_candidates": candidates,
    }


def auto_enter_result_straddles(target_pct: Optional[float] = None, respect_timing: bool = False) -> Dict[str, Any]:
    """Enters up to 3 Result-Day Straddles/Strangles based on IVP, historical move, and filing timing."""
    store = _load_store()
    eff_target = max(20.0, min(50.0, float(target_pct if target_pct is not None else store.get("target_pct", 28.0))))
    store["target_pct"] = eff_target

    scan = scan_today_result_straddle_candidates()
    store["last_scan"] = scan

    now_ist = get_ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    mins = now_ist.hour * 60 + now_ist.minute
    active_syms = {
        s["symbol"] for s in store["straddles"]
        if s.get("status") in ("OPEN", "PARTIAL") or s.get("trade_date") == today_iso
    }

    added = []
    for c in scan.get("top_candidates", []):
        sym = c["symbol"]
        if sym in active_syms:
            continue
        if respect_timing and c.get("is_post_market") and mins < (14 * 60 + 45):
            continue
        sel = _select_result_straddle_strikes(sym, c["cmp"], c["avg_abs_move"])
        if not sel:
            continue
        lot_size = int(get_fno_lot_size(sym) or 1)
        st_entry = {
            "id": f"RSTR_{sym}_{int(time.time())}",
            "symbol": sym,
            "trade_date": today_iso,
            "entered_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
            "spot_entry": sel["spot"],
            "spot_current": sel["spot"],
            "avg_abs_move": c["avg_abs_move"],
            "timing_habit": c["timing_habit"],
            "is_post_market": bool(c.get("is_post_market")),
            "iv_pct": sel.get("iv_pct") or c.get("iv_pct"),
            "ivp_pct": sel.get("ivp_pct") or c.get("ivp_pct"),
            "cost_pct": sel.get("cost_pct"),
            "strike": sel["strike"],
            "expiry": sel["expiry"],
            "target_pct": eff_target,
            "status": "OPEN",
            "ce_leg": _build_leg("CE", sel["ce_strike"], sel["expiry"], lot_size, sel["ce_ltp"]),
            "pe_leg": _build_leg("PE", sel["pe_strike"], sel["expiry"], lot_size, sel["pe_ltp"]),
        }
        _compute_straddle_totals(st_entry)
        store["straddles"].insert(0, st_entry)
        active_syms.add(sym)
        added.append(sym)

    _save_store(store)
    return {"status": "SUCCESS", "added": added, "scan": scan, "portfolio": get_result_straddle_portfolio(refresh_live=False)}


def _update_leg_price(leg: Dict[str, Any], new_ltp: float) -> None:
    if leg["status"] != "OPEN" or new_ltp <= 0:
        return
    ep = float(leg["entry_price"])
    qty = int(leg["qty"])
    leg["current_price"] = round(new_ltp, 2)
    leg["pnl"] = round((new_ltp - ep) * qty, 2)
    pnl_pct = ((new_ltp - ep) / ep) * 100.0 if ep > 0 else 0.0
    leg["pnl_pct"] = round(pnl_pct, 2)
    leg["peak_pnl_pct"] = round(max(float(leg.get("peak_pnl_pct") or 0.0), pnl_pct), 2)


def _close_leg(leg: Dict[str, Any], reason: str, exit_ltp: Optional[float] = None) -> None:
    if leg["status"] == "CLOSED":
        return
    px = float(exit_ltp if (exit_ltp is not None and exit_ltp > 0) else leg.get("current_price") or leg["entry_price"])
    ep = float(leg["entry_price"])
    qty = int(leg["qty"])
    leg["current_price"] = round(px, 2)
    leg["exit_price"] = round(px, 2)
    leg["pnl"] = round((px - ep) * qty, 2)
    leg["pnl_pct"] = round(((px - ep) / ep) * 100.0, 2) if ep > 0 else 0.0
    leg["status"] = "CLOSED"
    leg["exit_reason"] = reason
    leg["closed_at"] = get_ist_now().strftime("%d-%m-%Y %I:%M %p IST")


def refresh_and_monitor_result_straddles() -> None:
    """Monitors Result-Day Straddles: targets, trailing profit lock, -35% leg SL, and T+1 14:30 post-result exit."""
    store = _load_store()
    now_ist = get_ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    mins = now_ist.hour * 60 + now_ist.minute
    is_eod_window = (now_ist.weekday() < 5) and (mins >= 15 * 60 + 20)
    is_t1_exit_window = (now_ist.weekday() < 5) and (mins >= 14 * 60 + 30)

    active_syms = list({st["symbol"] for st in store["straddles"] if st.get("status") != "CLOSED"})
    oc_map: Dict[str, Dict[str, Any]] = {}
    if active_syms:
        with ThreadPoolExecutor(max_workers=min(5, len(active_syms))) as ex:
            for sym_i, oc_i in zip(active_syms, ex.map(fetch_live_nse_option_chain, active_syms)):
                oc_map[sym_i] = oc_i or {}

    changed = False
    for st in store["straddles"]:
        if st.get("status") == "CLOSED":
            continue
        sym = st["symbol"]
        oc = oc_map.get(sym) or {}
        rows = oc.get("rows_by_strike") or {}
        live_spot = float(oc.get("underlying_value") or 0.0)
        if live_spot > 0:
            st["spot_current"] = round(live_spot, 2)

        ce = st["ce_leg"]
        pe = st["pe_leg"]
        ce_k = float(ce.get("strike") or st["strike"])
        pe_k = float(pe.get("strike") or st["strike"])
        ce_row = rows.get(ce_k) or rows.get(int(ce_k)) or {}
        pe_row = rows.get(pe_k) or rows.get(int(pe_k)) or {}
        ce_ltp = float((ce_row.get("CE") or {}).get("lastPrice") or 0.0)
        pe_ltp = float((pe_row.get("PE") or {}).get("lastPrice") or 0.0)
        if ce_ltp > 0:
            _update_leg_price(ce, ce_ltp)
            changed = True
        if pe_ltp > 0:
            _update_leg_price(pe, pe_ltp)
            changed = True

        _compute_straddle_totals(st)
        st["peak_net_pnl_pct"] = round(max(float(st.get("peak_net_pnl_pct") or 0.0), float(st.get("net_pnl_pct") or 0.0)), 2)
        tgt = float(st.get("target_pct") or store.get("target_pct", 28.0))
        tgt_tag = f"AUTO_TARGET_{int(round(tgt))}PCT"

        # Allow post-market result entries on today_iso to hold overnight for T+1 morning gap
        allow_overnight = bool(st.get("is_post_market")) and (st.get("trade_date") == today_iso)
        prior_day_t1_exit = (st.get("trade_date") != today_iso) and is_t1_exit_window

        if ce["status"] == "OPEN" and pe["status"] == "OPEN" and (
            st["net_pnl_pct"] >= tgt
            or (st["peak_net_pnl_pct"] >= 18.0 and st["net_pnl_pct"] <= st["peak_net_pnl_pct"] - 8.0)
        ):
            reason = "AUTO_COMBINED_TARGET" if st["net_pnl_pct"] >= tgt else "AUTO_COMBINED_TRAIL"
            _close_leg(ce, reason)
            _close_leg(pe, reason)
            changed = True
        else:
            for leg in (ce, pe):
                if leg["status"] == "OPEN" and leg["pnl_pct"] >= tgt:
                    _close_leg(leg, tgt_tag)
                    changed = True

        one_won = (
            (ce["status"] == "CLOSED" and ce["pnl"] > 0 and pe["status"] == "OPEN")
            or (pe["status"] == "CLOSED" and pe["pnl"] > 0 and ce["status"] == "OPEN")
        )
        for leg in (ce, pe):
            if leg["status"] != "OPEN":
                continue
            if one_won:
                if leg["pnl_pct"] <= -25.0:
                    _close_leg(leg, "AUTO_LOSING_LEG_CUTOFF")
                    changed = True
                elif leg["peak_pnl_pct"] >= 15.0 and leg["pnl_pct"] <= leg["peak_pnl_pct"] - 12.0:
                    _close_leg(leg, "AUTO_TRAIL_STOP")
                    changed = True
                elif prior_day_t1_exit or (is_eod_window and not allow_overnight):
                    _close_leg(leg, "AUTO_POST_RESULT_EXIT")
                    changed = True
            else:
                if leg["pnl_pct"] <= -35.0:
                    _close_leg(leg, "AUTO_LEG_SL")
                    changed = True
                elif prior_day_t1_exit or (is_eod_window and not allow_overnight):
                    _close_leg(leg, "AUTO_POST_RESULT_EXIT")
                    changed = True

        _compute_straddle_totals(st)

    if changed:
        _save_store(store)


def get_result_straddle_portfolio(refresh_live: bool = True) -> Dict[str, Any]:
    if refresh_live:
        try:
            refresh_and_monitor_result_straddles()
        except Exception as e:
            print(f"[ResultStraddle] Refresh error: {e}")

    store = _load_store()
    straddles = store.get("straddles", [])
    total_invested = round(sum(float(s.get("total_invested") or 0.0) for s in straddles), 2)
    total_pnl = round(sum(float(s.get("net_pnl") or 0.0) for s in straddles), 2)
    total_pnl_pct = round((total_pnl / total_invested) * 100.0, 2) if total_invested > 0 else 0.0

    closed_or_partial = [s for s in straddles if s.get("status") in ("CLOSED", "PARTIAL")]
    winners = sum(1 for s in closed_or_partial if float(s.get("net_pnl") or 0.0) > 0)
    win_rate = round((winners / len(closed_or_partial)) * 100.0, 1) if closed_or_partial else 0.0

    return {
        "target_pct": store.get("target_pct", 28.0),
        "last_scan": store.get("last_scan"),
        "summary": {
            "total_straddles": len(straddles),
            "open_count": sum(1 for s in straddles if s.get("status") == "OPEN"),
            "partial_count": sum(1 for s in straddles if s.get("status") == "PARTIAL"),
            "closed_count": sum(1 for s in straddles if s.get("status") == "CLOSED"),
            "total_invested": total_invested,
            "total_pnl": total_pnl,
            "total_pnl_pct": total_pnl_pct,
            "win_rate": win_rate,
        },
        "straddles": straddles,
    }


def close_result_straddle_leg(straddle_id: str, leg: str = "BOTH") -> Dict[str, Any]:
    store = _load_store()
    leg_upper = (leg or "BOTH").strip().upper()
    for st in store["straddles"]:
        if st.get("id") == straddle_id:
            if leg_upper in ("CE", "BOTH"):
                _close_leg(st["ce_leg"], "MANUAL_EXIT")
            if leg_upper in ("PE", "BOTH"):
                _close_leg(st["pe_leg"], "MANUAL_EXIT")
            _compute_straddle_totals(st)
            _save_store(store)
            return {"status": "SUCCESS", "portfolio": get_result_straddle_portfolio(refresh_live=False)}
    return {"status": "NOT_FOUND"}


def set_result_straddle_target(target_pct: float) -> Dict[str, Any]:
    store = _load_store()
    eff = max(20.0, min(50.0, float(target_pct)))
    store["target_pct"] = eff
    for st in store["straddles"]:
        if st.get("status") in ("OPEN", "PARTIAL"):
            st["target_pct"] = eff
    _save_store(store)
    return {"status": "SUCCESS", "target_pct": eff, "portfolio": get_result_straddle_portfolio(refresh_live=False)}


def reset_result_straddles() -> Dict[str, Any]:
    store = _load_store()
    store["straddles"] = []
    store["last_scan"] = None
    _save_store(store)
    return {"status": "SUCCESS", "portfolio": get_result_straddle_portfolio(refresh_live=False)}


def ensure_result_straddles_for_today() -> None:
    """Runs during market hours (09:20-15:15 IST) to enter intraday & 14:45 post-market result straddles."""
    now_ist = get_ist_now()
    if now_ist.weekday() >= 5:
        return
    mins = now_ist.hour * 60 + now_ist.minute
    if mins < (9 * 60 + 20) or mins > (15 * 60 + 15):
        return
    try:
        auto_enter_result_straddles(respect_timing=True)
    except Exception as e:
        print(f"[ResultStraddle] auto-entry error: {e}")
