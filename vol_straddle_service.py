import hashlib
import json
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from database import load_kv_state, save_kv_state
from fno_service import (
    NSE_FNO_SYMBOLS,
    fetch_live_nse_option_chain,
    get_fno_lot_size,
)
from news_catalyst_service import get_ist_now

YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

BASE_DIR = Path(__file__).resolve().parent
STRADDLE_FILE = BASE_DIR / "vol_straddle_paper.json"
_LOCK = threading.RLock()


def _load_store() -> Dict[str, Any]:
    with _LOCK:
        try:
            db_data = load_kv_state("vol_straddle_state")
            if isinstance(db_data, dict) and "straddles" in db_data:
                db_data.setdefault("target_pct", 28.0)
                db_data.setdefault("straddles", [])
                db_data.setdefault("last_scan", None)
                return db_data
        except Exception:
            pass
        if STRADDLE_FILE.exists():
            try:
                data = json.loads(STRADDLE_FILE.read_text(encoding="utf-8"))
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
            save_kv_state("vol_straddle_state", json.loads(json.dumps(data, default=str)))
        except Exception as e:
            print(f"[VolStraddle] DB save error: {e}")
        try:
            STRADDLE_FILE.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        except Exception as e:
            print(f"[VolStraddle] Save error: {e}")


def _fetch_yesterday_move_and_vol(symbol: str) -> Optional[Dict[str, Any]]:
    """
    Fetches 1mo daily candles from Yahoo Finance and extracts YESTERDAY's
    (previous completed trading session T-1) % move and 20D volume ratio.
    """
    ticker = f"{symbol.replace('&', '%26')}.NS"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1mo"
    try:
        bars = []
        live_cmp_hint = None

        # Primary: Official NSE 1D candles from Upstox v2
        has_upstox = False
        try:
            from upstox_client import get_access_token, get_upstox_candles
            has_upstox = bool(get_access_token())
            if has_upstox:
                u_bars = get_upstox_candles(symbol, interval="1d", days=40)
                if len(u_bars) >= 3:
                    bars = [(b["dt"].date(), b["c"], b["v"]) for b in u_bars]
                    live_cmp_hint = bars[-1][1]
        except Exception:
            pass

        # Fallback: Yahoo Finance 1d candles (only when Upstox is not connected, to avoid 218x slow Yahoo timeouts)
        if len(bars) < 3 and not has_upstox:
            req = urllib.request.Request(url, headers=YAHOO_HEADERS)
            with urllib.request.urlopen(req, timeout=3) as resp:
                payload = json.loads(resp.read().decode())
            res_list = payload.get("chart", {}).get("result", [])
            if not res_list:
                return None
            res = res_list[0]
            timestamps = res.get("timestamp") or []
            quote = (res.get("indicators", {}).get("quote", []) or [{}])[0]
            raw_c = quote.get("close") or []
            raw_v = quote.get("volume") or []

            bars = []
            ist_tz = timezone(timedelta(hours=5, minutes=30))
            for ts, c, v in zip(timestamps, raw_c, raw_v):
                if ts is not None and c is not None:
                    dt_ist = datetime.fromtimestamp(int(ts), tz=ist_tz).date()
                    bars.append((dt_ist, float(c), float(v or 0.0)))
            live_cmp_hint = (res.get("meta") or {}).get("regularMarketPrice")

        if len(bars) < 3:
            return None

        today_ist = get_ist_now().date()
        # If the latest daily bar is today's session, yesterday (T-1) is bars[-2];
        # if before today's bar has formed (pre-market), yesterday (T-1) is bars[-1].
        yest_idx = len(bars) - 2 if bars[-1][0] >= today_ist else len(bars) - 1
        if yest_idx < 1:
            return None

        yest_date, yest_close, yest_vol = bars[yest_idx]
        prev_close = bars[yest_idx - 1][1]
        if prev_close <= 0:
            return None

        yest_chg_pct = ((yest_close - prev_close) / prev_close) * 100.0
        hist_vols = [b[2] for b in bars[max(0, yest_idx - 20):yest_idx] if b[2] > 0]
        avg_vol = (sum(hist_vols) / len(hist_vols)) if hist_vols else yest_vol
        vol_ratio = (yest_vol / avg_vol) if avg_vol > 0 else 1.0
        live_cmp = float(live_cmp_hint or bars[-1][1])

        return {
            "symbol": symbol,
            "yest_date": yest_date.isoformat(),
            "yest_close": round(yest_close, 2),
            "current_price": round(live_cmp, 2),
            "day_chg_pct": round(yest_chg_pct, 2),
            "abs_chg_pct": round(abs(yest_chg_pct), 2),
            "vol_ratio": round(vol_ratio, 2),
        }
    except Exception:
        return None


_LAST_VOL_SCAN_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}


def scan_top5_volume_5pct_movers(
    min_move_pct: float = 5.0,
    min_vol_ratio: float = 1.2,
    top_n: int = 5,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """
    Scans all NSE F&O stocks for YESTERDAY's >= 5% movers (5%, 6%, 7%, 8%+) backed by volume,
    and returns the Top 5 for today's Day-2 Hedged CE+PE Straddle.
    """
    now_ts = time.time()
    today_iso = get_ist_now().strftime("%Y-%m-%d")
    cached = _LAST_VOL_SCAN_CACHE.get("data")
    if not force_refresh and cached and (now_ts - float(_LAST_VOL_SCAN_CACHE.get("ts") or 0.0)) < 600:
        return cached
    if not force_refresh:
        try:
            db_scan = load_kv_state("vol_straddle_t1_scan")
            if isinstance(db_scan, dict) and db_scan.get("scan_date") == today_iso and db_scan.get("top5"):
                _LAST_VOL_SCAN_CACHE["ts"] = now_ts
                _LAST_VOL_SCAN_CACHE["data"] = db_scan
                return db_scan
        except Exception:
            pass

    raw_movers: List[Dict[str, Any]] = []
    all_scanned: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=20) as ex:
        for item in ex.map(_fetch_yesterday_move_and_vol, list(NSE_FNO_SYMBOLS)):
            if item:
                item["rank_score"] = round(item["abs_chg_pct"] * max(1.0, item["vol_ratio"]), 2)
                item["move_bucket"] = (
                    "8%+" if item["abs_chg_pct"] >= 8.0
                    else "7%+" if item["abs_chg_pct"] >= 7.0
                    else "6%+" if item["abs_chg_pct"] >= 6.0
                    else ("5%+" if item["abs_chg_pct"] >= 5.0 else f"{int(item['abs_chg_pct'])}%+")
                )
                all_scanned.append(item)
                if item["abs_chg_pct"] >= min_move_pct:
                    raw_movers.append(item)

    # Prefer >=5% movers; if fewer than top_n exist yesterday, step down to >=3.0% high-volume movers
    vol_filtered = [m for m in raw_movers if m["vol_ratio"] >= min_vol_ratio]
    seen = {m["symbol"] for m in vol_filtered}
    candidates = list(vol_filtered) + [m for m in raw_movers if m["symbol"] not in seen]
    if len(candidates) < top_n:
        seen_all = {m["symbol"] for m in candidates}
        stepdown = [
            m for m in all_scanned
            if m["symbol"] not in seen_all and m["abs_chg_pct"] >= 3.0 and m["vol_ratio"] >= min_vol_ratio
        ]
        stepdown.sort(key=lambda x: x["rank_score"], reverse=True)
        candidates.extend(stepdown)

    candidates.sort(key=lambda x: (x["abs_chg_pct"] >= min_move_pct, x["vol_ratio"] >= min_vol_ratio, x["rank_score"]), reverse=True)
    top5 = candidates[:top_n]

    out = {
        "source": "Yesterday (T-1) F&O Close + Vol",
        "scan_date": today_iso,
        "scanned_at": get_ist_now().strftime("%d-%m-%Y %I:%M %p IST"),
        "min_move_pct": min_move_pct,
        "total_5pct_movers": len(raw_movers),
        "top5": top5,
    }
    if all_scanned:
        _LAST_VOL_SCAN_CACHE["ts"] = time.time()
        _LAST_VOL_SCAN_CACHE["data"] = out
        try:
            save_kv_state("vol_straddle_t1_scan", out)
        except Exception:
            pass
    return out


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


def _find_atm_ce_pe(symbol: str, spot_price: float) -> Optional[Dict[str, Any]]:
    oc = fetch_live_nse_option_chain(symbol)
    strikes = oc.get("strikes") or []
    rows_by_strike = oc.get("rows_by_strike") or {}
    if not strikes or not rows_by_strike:
        return None
    live_spot = float(oc.get("underlying_value") or spot_price or 0.0)
    if live_spot <= 0:
        return None

    # Only block extreme IV crush traps (IVP >= 85%); 5%+ movers naturally sit at 50-75% IVP
    try:
        from fno_service import get_iv_analytics
        iv_info = get_iv_analytics(symbol, live_spot, chosen_be=0.0, avg_abs=5.0)
        ivp = iv_info.get("ivp_pct")
        if ivp is not None and int(ivp) >= 85:
            return None
    except Exception:
        pass

    # Search 1-OTM balanced strangle first (lower cost, less theta bleed, higher gamma ROI);
    # only use same-strike ATM when combined straddle cost <= 5.5% of spot.
    # Reject extreme IV traps where combined cost > 9.5% of spot.
    sorted_strikes = sorted(strikes, key=lambda k: abs(k - live_spot))
    hi_min_ltp = min(15.0, max(1.0, round(live_spot * 0.008, 2)))
    lo_min_ltp = min(5.0, max(0.4, round(live_spot * 0.003, 2)))
    for min_ltp in (hi_min_ltp, lo_min_ltp):
        # 1. Collect same-strike ATM candidates
        same_candidates = []
        for k in sorted_strikes[:4]:
            row = rows_by_strike.get(k) or {}
            ce_leg = row.get("CE") or {}
            pe_leg = row.get("PE") or {}
            if not (_leg_is_liquid(ce_leg) and _leg_is_liquid(pe_leg)):
                continue
            ce_ltp = float(ce_leg.get("lastPrice") or 0.0)
            pe_ltp = float(pe_leg.get("lastPrice") or 0.0)
            if ce_ltp >= min_ltp and pe_ltp >= min_ltp:
                diff_ratio = abs(ce_ltp - pe_ltp) / max(ce_ltp, pe_ltp)
                cost_pct = ((ce_ltp + pe_ltp) / live_spot) * 100.0
                same_candidates.append((diff_ratio, abs(ce_ltp - pe_ltp), k, ce_ltp, pe_ltp, cost_pct))

        # 2. Pro-Trader Priority: 1-OTM / near-OTM balanced strangle (CE >= spot*1.003, PE <= spot*0.997, within 3.5% of spot)
        best_otm_pair = None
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
                if cost_pct > 9.5:
                    continue
                diff_ratio = abs(ce_ltp - pe_ltp) / max(ce_ltp, pe_ltp)
                if diff_ratio > 0.20:
                    continue
                dist_sum = abs(k_ce - live_spot) + abs(k_pe - live_spot)
                score = (diff_ratio > 0.15, cost_pct, dist_sum, diff_ratio)
                if best_otm_pair is None or score < best_otm_pair[0]:
                    best_otm_pair = (score, k_ce, k_pe, ce_ltp, pe_ltp)
        if best_otm_pair is not None:
            _, k_ce, k_pe, ce_ltp, pe_ltp = best_otm_pair
            sk_ce = int(k_ce) if float(k_ce).is_integer() else k_ce
            sk_pe = int(k_pe) if float(k_pe).is_integer() else k_pe
            return {
                "strike": sk_ce if sk_ce == sk_pe else f"{sk_ce}/{sk_pe}",
                "ce_strike": sk_ce,
                "pe_strike": sk_pe,
                "expiry": oc.get("expiry") or "",
                "spot": round(live_spot, 2),
                "ce_ltp": round(ce_ltp, 2),
                "pe_ltp": round(pe_ltp, 2),
                "rows_by_strike": rows_by_strike,
            }

        # 3. Same-strike ATM only when combined straddle cost is reasonable (<= 6.5% of spot) and balanced
        balanced_same = [c for c in same_candidates if c[0] <= 0.20 and c[5] <= 6.5]
        if balanced_same:
            balanced_same.sort(key=lambda x: (x[0], x[5], x[1]))
            _, _, k, ce_ltp, pe_ltp, _ = balanced_same[0]
            sk = int(k) if float(k).is_integer() else k
            return {
                "strike": sk,
                "ce_strike": sk,
                "pe_strike": sk,
                "expiry": oc.get("expiry") or "",
                "spot": round(live_spot, 2),
                "ce_ltp": round(ce_ltp, 2),
                "pe_ltp": round(pe_ltp, 2),
                "rows_by_strike": rows_by_strike,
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


def auto_enter_vol_straddles(
    target_pct: Optional[float] = None,
    min_move_pct: float = 5.0,
) -> Dict[str, Any]:
    """
    Scans Top 5 F&O volume >= 5% movers and enters up to 3 ATM CE + ATM PE straddles.
    """
    store = _load_store()
    eff_target = float(target_pct if target_pct is not None else store.get("target_pct", 28.0))
    eff_target = max(20.0, min(50.0, eff_target))
    store["target_pct"] = eff_target

    scan = scan_top5_volume_5pct_movers(min_move_pct=min_move_pct, min_vol_ratio=1.2, top_n=5)
    store["last_scan"] = scan

    now_ist = get_ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    active_syms = {
        s["symbol"] for s in store["straddles"]
        if s.get("status") in ("OPEN", "PARTIAL") or s.get("trade_date") == today_iso
    }

    added = []
    for m in scan.get("top5", []):
        if len(added) >= 3:
            break
        sym = m["symbol"]
        if sym in active_syms:
            continue
        open_slots = sum(1 for s in store["straddles"] if s.get("status") in ("OPEN", "PARTIAL"))
        if open_slots >= 3:
            break
        # Skip completely flat/dead Day-2 movers after 10:15 AM IST
        yest_c = float(m.get("yest_close") or 0.0)
        curr_p = float(m.get("current_price") or 0.0)
        if yest_c > 0 and curr_p > 0 and (now_ist.hour > 10 or (now_ist.hour == 10 and now_ist.minute >= 15)):
            day2_mv = abs((curr_p - yest_c) / yest_c) * 100.0
            if day2_mv < 0.35:
                continue
        atm = _find_atm_ce_pe(sym, m["current_price"])
        if not atm:
            continue
        lot_size = int(get_fno_lot_size(sym) or 1)
        st_entry = {
            "id": f"VSTR_{sym}_{int(time.time())}",
            "symbol": sym,
            "trade_date": today_iso,
            "entered_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
            "spot_entry": atm["spot"],
            "spot_current": atm["spot"],
            "day_chg_pct": m["day_chg_pct"],
            "vol_ratio": m["vol_ratio"],
            "move_bucket": m["move_bucket"],
            "strike": atm["strike"],
            "expiry": atm["expiry"],
            "target_pct": eff_target,
            "status": "OPEN",
            "ce_leg": _build_leg("CE", atm.get("ce_strike", atm["strike"]), atm["expiry"], lot_size, atm["ce_ltp"]),
            "pe_leg": _build_leg("PE", atm.get("pe_strike", atm["strike"]), atm["expiry"], lot_size, atm["pe_ltp"]),
        }
        _compute_straddle_totals(st_entry)
        store["straddles"].insert(0, st_entry)
        active_syms.add(sym)
        added.append(sym)

    _save_store(store)
    return {"status": "SUCCESS", "added": added, "scan": scan, "portfolio": get_vol_straddle_portfolio(refresh_live=False)}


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


def refresh_and_monitor_vol_straddles() -> None:
    """
    Updates live CE & PE LTPs for all OPEN/PARTIAL straddles and executes:
      - 25-30% target exit on whichever leg (CE or PE) hits target_pct
      - Combined straddle >= target_pct exit on both legs
      - Opposite-leg protection (tighter SL/trail once one leg has already won, + 15:20 EOD square-off)
    """
    store = _load_store()
    now_ist = get_ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    is_eod_window = (now_ist.weekday() < 5) and (
        (now_ist.hour == 15 and now_ist.minute >= 20) or now_ist.hour >= 16
    )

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

        # 1. Combined straddle hits +25–30% net profit, OR trails back 8% from >= +18% peak -> lock both legs
        if ce["status"] == "OPEN" and pe["status"] == "OPEN" and (
            st["net_pnl_pct"] >= tgt
            or (st["peak_net_pnl_pct"] >= 18.0 and st["net_pnl_pct"] <= st["peak_net_pnl_pct"] - 8.0)
        ):
            reason = "AUTO_COMBINED_TARGET" if st["net_pnl_pct"] >= tgt else "AUTO_COMBINED_TRAIL"
            _close_leg(ce, reason)
            _close_leg(pe, reason)
            changed = True
            _compute_straddle_totals(st)
            changed = True
            continue

        # 1b. Hard Combined Stop-Loss at -18% anytime + afternoon theta bleed guard at -15%
        is_afternoon = (now_ist.weekday() < 5) and (now_ist.hour > 12 or (now_ist.hour == 12 and now_ist.minute >= 30))
        if ce["status"] == "OPEN" and pe["status"] == "OPEN" and (
            st["net_pnl_pct"] <= -18.0 or (is_afternoon and st["net_pnl_pct"] <= -15.0)
        ):
            reason_tag = "AUTO_COMBINED_SL" if st["net_pnl_pct"] <= -18.0 else "AUTO_THETA_BLEED_EXIT"
            _close_leg(ce, reason_tag)
            _close_leg(pe, reason_tag)
            _compute_straddle_totals(st)
            changed = True
            continue

        # 2. Individual leg hits +25–30% target -> exit winning leg immediately
        if ce["status"] == "OPEN" and ce["pnl_pct"] >= tgt:
            _close_leg(ce, tgt_tag)
            changed = True
        if pe["status"] == "OPEN" and pe["pnl_pct"] >= tgt:
            _close_leg(pe, tgt_tag)
            changed = True

        # 3. Manage opposite leg after one leg already won (protect straddle profit)
        one_won = (
            (ce["status"] == "CLOSED" and ce["pnl"] > 0 and pe["status"] == "OPEN")
            or (pe["status"] == "CLOSED" and pe["pnl"] > 0 and ce["status"] == "OPEN")
        )
        for leg in (ce, pe):
            if leg["status"] != "OPEN":
                continue
            if one_won:
                # Tighter cutoff on losing side once winner is booked, or trail if recovering
                if leg["pnl_pct"] <= -25.0:
                    _close_leg(leg, "AUTO_LOSING_LEG_CUTOFF")
                    changed = True
                elif leg["peak_pnl_pct"] >= 15.0 and leg["pnl_pct"] <= leg["peak_pnl_pct"] - 12.0:
                    _close_leg(leg, "AUTO_TRAIL_STOP")
                    changed = True
                elif is_eod_window:
                    _close_leg(leg, "AUTO_EOD_SQUAREOFF")
                    changed = True
            else:
                # Neither leg hit target yet: hard SL -35%, stale prior-day cleanup, or EOD square-off
                if leg["pnl_pct"] <= -35.0:
                    _close_leg(leg, "AUTO_LEG_SL")
                    changed = True
                elif st.get("trade_date") and st.get("trade_date") != today_iso:
                    _close_leg(leg, "AUTO_STALE_EOD_SQUAREOFF")
                    changed = True
                elif is_eod_window:
                    _close_leg(leg, "AUTO_EOD_SQUAREOFF")
                    changed = True

        _compute_straddle_totals(st)

    if changed:
        _save_store(store)


def get_vol_straddle_portfolio(refresh_live: bool = True) -> Dict[str, Any]:
    if refresh_live:
        try:
            refresh_and_monitor_vol_straddles()
        except Exception as e:
            print(f"[VolStraddle] Refresh error: {e}")

    store = _load_store()
    straddles = store.get("straddles", [])
    total_invested = round(sum(float(s.get("total_invested") or 0.0) for s in straddles), 2)
    total_pnl = round(sum(float(s.get("net_pnl") or 0.0) for s in straddles), 2)
    total_pnl_pct = round((total_pnl / total_invested) * 100.0, 2) if total_invested > 0 else 0.0

    closed_or_partial = [s for s in straddles if s.get("status") in ("CLOSED", "PARTIAL")]
    winners = sum(1 for s in closed_or_partial if float(s.get("net_pnl") or 0.0) > 0)
    win_rate = round((winners / len(closed_or_partial)) * 100.0, 1) if closed_or_partial else 0.0

    ce_wins = sum(1 for s in straddles if s["ce_leg"]["status"] == "CLOSED" and float(s["ce_leg"]["pnl"]) > 0)
    pe_wins = sum(1 for s in straddles if s["pe_leg"]["status"] == "CLOSED" and float(s["pe_leg"]["pnl"]) > 0)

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
            "ce_wins": ce_wins,
            "pe_wins": pe_wins,
        },
        "straddles": straddles,
    }


def close_vol_straddle_leg(straddle_id: str, leg: str = "BOTH") -> Dict[str, Any]:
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
            return {"status": "SUCCESS", "portfolio": get_vol_straddle_portfolio(refresh_live=False)}
    return {"status": "NOT_FOUND"}


def set_vol_straddle_target(target_pct: float) -> Dict[str, Any]:
    store = _load_store()
    eff = max(20.0, min(50.0, float(target_pct)))
    store["target_pct"] = eff
    for st in store["straddles"]:
        if st.get("status") in ("OPEN", "PARTIAL"):
            st["target_pct"] = eff
    _save_store(store)
    return {"status": "SUCCESS", "target_pct": eff, "portfolio": get_vol_straddle_portfolio(refresh_live=False)}


def reset_vol_straddles() -> Dict[str, Any]:
    store = _load_store()
    store["straddles"] = []
    store["last_scan"] = None
    store["last_auto_entry_date"] = None
    _save_store(store)
    return {"status": "SUCCESS", "portfolio": get_vol_straddle_portfolio(refresh_live=False)}


def _get_vol_straddle_code_version() -> str:
    try:
        return hashlib.md5(Path(__file__).read_bytes()).hexdigest()[:12]
    except Exception:
        return "v1"


def ensure_opening_vol_straddles_for_today() -> None:
    """
    Automatically enters up to 3 of Yesterday's Top Volume Movers (1-OTM / ATM CE + PE)
    once per market day between 09:20 AM and 14:30 PM IST.
    If vol_straddle_service.py code changed after a new deploy, wipes ONLY today's prior
    straddles (preserving past History) and re-picks fresh for today.
    """
    now_ist = get_ist_now()
    if now_ist.weekday() >= 5:
        return
    mins = now_ist.hour * 60 + now_ist.minute
    if mins < (9 * 60 + 20) or mins > (14 * 60 + 30):
        return
    today_iso = now_ist.strftime("%Y-%m-%d")
    store = _load_store()
    code_ver = _get_vol_straddle_code_version()
    if store.get("code_version") != code_ver:
        store["straddles"] = [s for s in store.get("straddles", []) if s.get("trade_date") != today_iso]
        if store.get("last_auto_entry_date") == today_iso:
            store["last_auto_entry_date"] = None
        store["code_version"] = code_ver
        _save_store(store)
        print(f"[VolStraddle] Code changed ({code_ver}); cleared today's ({today_iso}) straddles for fresh re-pick.")
    if store.get("last_auto_entry_date") == today_iso:
        return
    try:
        res = auto_enter_vol_straddles()
        if res.get("added"):
            latest = _load_store()
            latest["last_auto_entry_date"] = today_iso
            latest["code_version"] = code_ver
            _save_store(latest)
    except Exception as e:
        print(f"[VolStraddle] auto-entry error: {e}")
