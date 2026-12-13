import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from paper_trading_service import get_market_status, get_open_and_live_price
from technicals import get_stock_technicals
from telegram_client import send_telegram_alert

IST = timezone(timedelta(hours=5, minutes=30))

SECTOR_BASKETS: Dict[str, List[str]] = {
    "Banking & PSU Banks": ["HDFCBANK", "ICICIBANK", "SBIN", "AXISBANK", "KOTAKBANK", "BANKBARODA", "PNB"],
    "IT & AI Tech": ["TCS", "INFY", "HCLTECH", "TECHM", "WIPRO", "PERSISTENT", "COFORGE", "MPHASIS"],
    "Defence & Railways": ["HAL", "BEL", "BDL", "MAZDOCK", "RVNL", "IRFC", "TIINDIA"],
    "Auto & EV": ["M&M", "MARUTI", "BAJAJ-AUTO", "EICHERMOT", "TVSMOTOR", "HEROMOTOCO", "ASHOKLEY"],
    "Pharma & Healthcare": ["SUNPHARMA", "CIPLA", "DRREDDY", "DIVISLAB", "AUROPHARMA", "APOLLOHOSP", "LUPIN"],
    "Metals & Mining": ["TATASTEEL", "JSWSTEEL", "HINDALCO", "VEDL", "NMDC", "NATIONALUM", "SAIL"],
    "Energy & Power": ["RELIANCE", "NTPC", "POWERGRID", "TATAPOWER", "ONGC", "COALINDIA", "ADANIGREEN", "ADANIENSOL"],
    "Capital Goods & Infra": ["LT", "SIEMENS", "ABB", "CGPOWER", "CUMMINSIND", "BHEL", "POLYCAB"],
    "Realty & Cement": ["DLF", "GODREJPROP", "OBEROIRLTY", "PRESTIGE", "LODHA", "ULTRACEMCO", "AMBUJACEM"],
    "FMCG & Consumer": ["ITC", "HINDUNILVR", "TITAN", "TRENT", "VBL", "TATACONSUM", "BRITANNIA"],
}

_SECTOR_LOCK = threading.Lock()
_SECTOR_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_LAST_TELEGRAM_SLOT: Dict[str, str] = {}


def _fetch_all_sector_quotes(symbols: List[str]) -> Dict[str, Dict[str, float]]:
    """Uses 1 Upstox batch call when connected; otherwise parallel Yahoo Finance."""
    try:
        from upstox_client import get_access_token, get_batch_quotes
        if get_access_token():
            u_quotes = get_batch_quotes(symbols)
            if len(u_quotes) >= len(symbols) * 0.5:
                return u_quotes
    except Exception:
        pass

    out: Dict[str, Dict[str, float]] = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        results = list(ex.map(get_open_and_live_price, symbols))
    for sym, info in zip(symbols, results):
        cp = float(info.get("current_price") or 0.0)
        pc = float(info.get("prev_close") or 0.0)
        op = float(info.get("open_price") or cp)
        closes = info.get("chart_closes") or []
        if cp > 0 and (pc <= 0 or pc == cp) and len(closes) >= 2 and float(closes[-2]) > 0:
            pc = float(closes[-2])
        if cp > 0:
            chg = round(((cp - pc) / pc) * 100.0, 2) if pc > 0 else 0.0
            out[sym] = {
                "open_price": op,
                "current_price": cp,
                "prev_close": pc,
                "day_chg_pct": chg,
            }
    return out


def _score_pick_for_sector(sym: str, q: Dict[str, float], tech: Dict[str, Any], is_bull: bool) -> Dict[str, Any]:
    cp = float(q.get("current_price") or tech.get("current_price") or 0.0)
    op = float(q.get("open_price") or cp)
    chg = float(q.get("day_chg_pct") or tech.get("day_chg_pct") or 0.0)
    ema20 = float(tech.get("ema20") or 0.0)
    ema50 = float(tech.get("ema50") or 0.0)
    ema200 = float(tech.get("ema200") or 0.0)
    rsi = float(tech.get("rsi") or 50.0)
    st = tech.get("supertrend_signal") or "NEUTRAL"
    vol_r = float(tech.get("vol_ratio") or 1.0)
    del_pct = float(tech.get("delivery_pct") or 50.0)
    pivots = tech.get("pivots") or {}

    score = 50
    reasons: List[str] = []
    if is_bull:
        if cp > op > 0:
            score += 8
            reasons.append("Above Open")
        if ema20 > 0 and cp > ema20:
            score += 10
        if ema50 > 0 and cp > ema50:
            score += 8
        if ema200 > 0 and cp > ema200:
            score += 6
            reasons.append("EMA Aligned")
        if st == "BUY":
            score += 12
            reasons.append("ST BUY")
        elif st == "SELL":
            score -= 12
            reasons.append("ST SELL ⚠️")
        if 48 <= rsi <= 70:
            score += 6
        elif rsi > 75:
            score -= 10
            reasons.append("Overbought")
        if chg > 5.5:
            score -= 10
            reasons.append("Extended")
    else:
        if op > 0 and cp < op:
            score += 8
            reasons.append("Below Open")
        if ema20 > 0 and cp < ema20:
            score += 10
        if ema50 > 0 and cp < ema50:
            score += 8
        if ema200 > 0 and cp < ema200:
            score += 6
            reasons.append("Below EMAs")
        if st == "SELL":
            score += 12
            reasons.append("ST SELL")
        elif st == "BUY":
            score -= 12
            reasons.append("ST BUY ⚠️")
        if 30 <= rsi <= 52:
            score += 6
        elif rsi < 25:
            score -= 10
        if chg < -5.5:
            score -= 10

    if vol_r >= 1.8:
        score += 10
        reasons.append(f"Vol {vol_r}x")
    elif vol_r >= 1.3:
        score += 6
        reasons.append(f"Vol {vol_r}x")
    if del_pct >= 58:
        score += 4

    score = max(0, min(100, score))
    return {
        "symbol": sym,
        "current_price": round(cp, 2),
        "open_price": round(op, 2),
        "day_chg_pct": round(chg, 2),
        "rsi": round(rsi, 1),
        "supertrend_signal": st,
        "vol_ratio": round(vol_r, 2),
        "delivery_pct": round(del_pct, 1),
        "support_1": float(pivots.get("s1") or 0.0),
        "resistance_1": float(pivots.get("r1") or 0.0),
        "bet_score": score,
        "action": "LONG / BUY CE" if is_bull else "SHORT / BUY PE",
        "reasons": reasons[:4],
    }


def get_sector_pulse(force_refresh: bool = False) -> Dict[str, Any]:
    """
    Ranks all 10 NSE sectors by live % performance & breadth, then identifies
    the strongest stocks worth betting on from Bullish (and Bearish) sectors.
    """
    is_open = bool(get_market_status().get("is_open"))
    ttl = 120.0 if is_open else 300.0
    now_ts = time.time()

    with _SECTOR_LOCK:
        if not force_refresh and _SECTOR_CACHE["data"] and (now_ts - _SECTOR_CACHE["ts"] < ttl):
            return _SECTOR_CACHE["data"]

    all_syms = sorted({s for syms in SECTOR_BASKETS.values() for s in syms})
    quotes = _fetch_all_sector_quotes(all_syms)

    sectors_out: List[Dict[str, Any]] = []
    candidate_picks_meta: List[tuple] = []  # (sector_name, sym, q, is_bull)

    for sec_name, syms in SECTOR_BASKETS.items():
        members = []
        for s in syms:
            q = quotes.get(s)
            if not q or float(q.get("current_price") or 0.0) <= 0:
                continue
            members.append((s, q))
        if not members:
            continue

        avg_chg = round(sum(m[1]["day_chg_pct"] for m in members) / len(members), 2)
        green_cnt = sum(1 for _, q in members if q["day_chg_pct"] > 0)
        above_open_cnt = sum(1 for _, q in members if q["current_price"] >= q["open_price"])
        breadth_pct = round((green_cnt / len(members)) * 100.0, 1)

        if avg_chg >= 0.35 and breadth_pct >= 55.0:
            trend = "BULLISH"
        elif avg_chg <= -0.35 and breadth_pct <= 45.0:
            trend = "BEARISH"
        else:
            trend = "NEUTRAL"

        members_sorted = sorted(members, key=lambda x: x[1]["day_chg_pct"], reverse=(trend != "BEARISH"))
        top_movers = [
            {
                "symbol": s,
                "current_price": q["current_price"],
                "day_chg_pct": q["day_chg_pct"],
            }
            for s, q in members_sorted[:3]
        ]

        sec_obj = {
            "sector": sec_name,
            "trend": trend,
            "avg_chg_pct": avg_chg,
            "breadth_pct": breadth_pct,
            "green_count": green_cnt,
            "total_count": len(members),
            "above_open_count": above_open_cnt,
            "top_movers": top_movers,
            "worth_betting": [],
        }
        sectors_out.append(sec_obj)

        if trend in ("BULLISH", "BEARISH"):
            is_bull = (trend == "BULLISH")
            # Pick top 3 non-overextended leaders from this trending sector to run technicals on
            for s, q in members_sorted[:4]:
                if abs(q["day_chg_pct"]) <= 6.5:
                    candidate_picks_meta.append((sec_name, s, q, is_bull))

    # Enrich candidate picks with technicals in parallel
    unique_pick_syms = list({m[1] for m in candidate_picks_meta})
    tech_map: Dict[str, Dict[str, Any]] = {}
    if unique_pick_syms:
        with ThreadPoolExecutor(max_workers=10) as ex:
            t_res = list(ex.map(get_stock_technicals, unique_pick_syms))
        for sym, t in zip(unique_pick_syms, t_res):
            tech_map[sym] = t or {}

    picks_by_sec: Dict[str, List[Dict[str, Any]]] = {}
    all_bet_picks: List[Dict[str, Any]] = []
    for sec_name, sym, q, is_bull in candidate_picks_meta:
        scored = _score_pick_for_sector(sym, q, tech_map.get(sym, {}), is_bull)
        scored["sector"] = sec_name
        scored["trend"] = "BULLISH" if is_bull else "BEARISH"
        if scored["bet_score"] >= 64:
            picks_by_sec.setdefault(sec_name, []).append(scored)
            all_bet_picks.append(scored)

    for sec_obj in sectors_out:
        sec_picks = sorted(picks_by_sec.get(sec_obj["sector"], []), key=lambda x: x["bet_score"], reverse=True)
        sec_obj["worth_betting"] = sec_picks[:3]

    sectors_out.sort(key=lambda x: x["avg_chg_pct"], reverse=True)
    bullish_sectors = [s for s in sectors_out if s["trend"] == "BULLISH"]
    bearish_sectors = sorted([s for s in sectors_out if s["trend"] == "BEARISH"], key=lambda x: x["avg_chg_pct"])
    all_bet_picks.sort(key=lambda x: x["bet_score"], reverse=True)

    payload = {
        "status": "OK",
        "updated_at": datetime.now(IST).strftime("%d-%m-%Y %I:%M %p IST"),
        "bullish_count": len(bullish_sectors),
        "bearish_count": len(bearish_sectors),
        "sectors": sectors_out,
        "bullish_sectors": bullish_sectors,
        "bearish_sectors": bearish_sectors,
        "top_5_overall": all_bet_picks[:5],
        "top_bet_picks": all_bet_picks[:8],
    }

    with _SECTOR_LOCK:
        _SECTOR_CACHE["ts"] = time.time()
        _SECTOR_CACHE["data"] = payload
    return payload


def broadcast_sector_pulse(force: bool = False) -> Dict[str, Any]:
    """Sends a concise Telegram Sector Pulse + Top Picks summary."""
    now_ist = datetime.now(IST)
    slot_key = f"{now_ist.strftime('%Y-%m-%d')}_{now_ist.hour}"
    if not force and _LAST_TELEGRAM_SLOT.get("sent") == slot_key:
        return {"status": "SKIPPED", "message": "Already sent for this hour."}

    data = get_sector_pulse(force_refresh=force)
    bull = data.get("bullish_sectors") or []
    bear = data.get("bearish_sectors") or []
    picks = data.get("top_bet_picks") or []
    if not bull and not bear:
        return {"status": "NO_TREND", "message": "No clear bullish/bearish sectors right now."}

    lines = [f"📊 *SECTOR PULSE & TOP BETS* ({data.get('updated_at')})"]
    if bull:
        lines.append("\n🟢 *Bullish Sectors Today:*")
        for s in bull[:3]:
            lines.append(f"• *{s['sector']}*: `+{s['avg_chg_pct']}%` ({s['green_count']}/{s['total_count']} green)")
    if bear:
        lines.append("\n🔴 *Bearish Sectors Today:*")
        for s in bear[:2]:
            lines.append(f"• *{s['sector']}*: `{s['avg_chg_pct']}%` ({s['green_count']}/{s['total_count']} green)")
    if picks:
        lines.append("\n🎯 *Stocks Worth Betting:*")
        for p in picks[:5]:
            lines.append(
                f"• *{p['symbol']}* ({p['sector']}) — *{p['action']}* | CMP ₹{p['current_price']} (`{p['day_chg_pct']:+}%`) | Score {p['bet_score']}/100 | Vol {p['vol_ratio']}x"
            )

    if send_telegram_alert("\n".join(lines)):
        _LAST_TELEGRAM_SLOT["sent"] = slot_key
        return {"status": "SENT", "picks_count": len(picks)}
    return {"status": "FAILED", "message": "Telegram send failed."}
