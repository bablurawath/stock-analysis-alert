import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fno_service import NSE_FNO_SYMBOLS, get_fno_lot_size
from technicals import get_stock_technicals
from news_catalyst_service import (
    classify_catalyst,
    fetch_exchange_announcements_raw,
    fetch_financial_news_rss,
    get_high_impact_news_catalysts,
    get_ist_now,
    parse_news_datetime,
)

BASE_DIR = Path(__file__).resolve().parent
PAPER_TRADES_FILE = BASE_DIR / "paper_trades.json"

YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}


def _normalize_mode(mode: str) -> str:
    return "stock" if (mode or "").strip().lower() == "stock" else "fno"


def get_market_status(now_ist: Optional[datetime] = None) -> Dict[str, Any]:
    """Returns whether NSE cash/F&O market is currently live (Mon-Fri 09:15-15:30 IST)."""
    if now_ist is None:
        now_ist = get_ist_now()
    if now_ist.weekday() >= 5:
        return {
            "is_open": False,
            "is_opening_window": False,
            "phase": "WEEKEND",
            "label": "Market Closed (Weekend) — Queued for Next 09:15 AM Open",
        }
    m_open = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    m_open_end = now_ist.replace(hour=9, minute=20, second=59, microsecond=999999)
    m_close = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)

    if now_ist < m_open:
        return {
            "is_open": False,
            "is_opening_window": False,
            "phase": "PRE_MARKET",
            "label": "Pre-Market — Queued for 09:15 AM Open",
        }
    if m_open <= now_ist <= m_open_end:
        return {
            "is_open": True,
            "is_opening_window": True,
            "phase": "OPENING_WINDOW",
            "label": "Market Open (09:15–09:20 Entry Window)",
        }
    if m_open_end < now_ist <= m_close:
        return {
            "is_open": True,
            "is_opening_window": False,
            "phase": "LIVE_MARKET",
            "label": "Market Open (Live LTP Execution)",
        }
    return {
        "is_open": False,
        "is_opening_window": False,
        "phase": "POST_MARKET",
        "label": "Market Closed (After 3:30 PM) — Queued for Next 09:15 AM Open",
    }


def _empty_bucket() -> Dict[str, Any]:
    return {"trade_date": "", "trades": [], "closed_trades": []}


def _load_paper_store() -> Dict[str, Any]:
    if PAPER_TRADES_FILE.exists():
        try:
            with open(PAPER_TRADES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    if "fno" in data or "stock" in data:
                        return {
                            "fno": data.get("fno") or _empty_bucket(),
                            "stock": data.get("stock") or _empty_bucket(),
                        }
                    # Migrate legacy single-bucket format into "fno"
                    return {
                        "fno": {
                            "trade_date": data.get("trade_date", ""),
                            "trades": data.get("trades", []),
                            "closed_trades": data.get("closed_trades", []),
                        },
                        "stock": _empty_bucket(),
                    }
        except Exception:
            pass
    return {"fno": _empty_bucket(), "stock": _empty_bucket()}


def _save_paper_store(store: Dict[str, Any]) -> None:
    try:
        with open(PAPER_TRADES_FILE, "w", encoding="utf-8") as f:
            json.dump(store, f, indent=2)
    except Exception as e:
        print(f"[Paper Trading] Failed to save store: {e}")


def get_open_and_live_price(symbol: str) -> Dict[str, float]:
    """
    Fetches today's market opening price and live current price for an NSE/BSE stock.
    Falls back gracefully if market is pre-open or an individual bar field is None.
    """
    clean_sym = (symbol or "").strip().upper().replace("&", "%26")
    if not clean_sym:
        return {"open_price": 0.0, "current_price": 0.0, "prev_close": 0.0}

    for ticker in (f"{clean_sym}.NS", f"{clean_sym}.BO"):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1mo"
        try:
            req = urllib.request.Request(url, headers=YAHOO_HEADERS)
            with urllib.request.urlopen(req, timeout=8) as resp:
                payload = json.loads(resp.read().decode())
            res_list = payload.get("chart", {}).get("result", [])
            if not res_list:
                continue

            res = res_list[0]
            meta = res.get("meta", {})
            quote = (res.get("indicators", {}).get("quote", []) or [{}])[0]

            opens = [o for o in quote.get("open", []) if o is not None]
            closes = [c for c in quote.get("close", []) if c is not None]

            current_price = round(
                float(meta.get("regularMarketPrice") or (closes[-1] if closes else 0.0)),
                2,
            )
            open_price = round(
                float(
                    meta.get("regularMarketOpen")
                    or (opens[-1] if opens else current_price)
                ),
                2,
            )
            prev_close = round(
                float(
                    meta.get("chartPreviousClose")
                    or (closes[-2] if len(closes) >= 2 else current_price)
                ),
                2,
            )
            chart_closes = [round(float(c), 2) for c in closes[-20:]]
            return {
                "open_price": open_price if open_price > 0 else current_price,
                "current_price": current_price,
                "prev_close": prev_close,
                "chart_closes": chart_closes,
            }
        except Exception:
            continue

    return {"open_price": 0.0, "current_price": 0.0, "prev_close": 0.0, "chart_closes": []}


def _score_catalyst_for_paper(item: Dict[str, Any], yesterday_start: datetime) -> tuple:
    """Ranks news catalysts by recency (yesterday/today), severity, and sentiment strength."""
    news_dt = parse_news_datetime(item.get("announced_at", ""))
    is_recent = 1 if news_dt >= yesterday_start else 0

    sev = item.get("classification", {}).get("severity", "NORMAL")
    sev_rank = 2 if sev in ("CRITICAL_SHOCK", "CRITICAL_RALLY") else (1 if sev == "HIGH_IMPACT" else 0)

    sentiment_score = abs(int(item.get("sentiment_analysis", {}).get("score", 0) or 0))
    undigested_rank = 1 if not item.get("is_digested") else 0

    return (is_recent, sev_rank, sentiment_score, undigested_rank, news_dt.timestamp())


def _scan_all_equity_news_candidates() -> List[Dict[str, Any]]:
    """
    Scans NSE corporate announcements (including non-F&O stocks) and RSS feeds
    for Stock Paper Trading without polluting the F&O-only Telegram catalyst cache.
    """
    candidates: List[Dict[str, Any]] = []
    seen = set()

    raw_nse = fetch_exchange_announcements_raw()
    for item in raw_nse:
        sym = (item.get("symbol") or "").strip().upper()
        if not sym or sym in seen:
            continue
        desc = (item.get("desc") or "") + " " + (item.get("attchmntText") or "")
        desc_lower = desc.lower()
        if not desc.strip() or any(nw in desc_lower for nw in [
            "loss of share", "duplicate share", "trading window", "newspaper",
            "compliance certificate", "investor meet", "analysts/institutional",
            "postal ballot", "intimation of schedule"
        ]):
            continue
        clf = classify_catalyst(desc)
        if not clf.get("is_catalyst"):
            continue
        seen.add(sym)
        direction = clf.get("direction", "MODERATE_BULLISH")
        score = 8 if direction == "EXPLOSIVE_BULLISH" else (-9 if direction == "SEVERE_BEARISH" else (-5 if "BEARISH" in direction else 5))
        candidates.append({
            "symbol": sym,
            "company_name": item.get("sm_name") or sym,
            "headline": (item.get("desc") or "").strip(),
            "source": "NSE Corporate Filing (Official)",
            "announced_at": item.get("an_dt") or item.get("dt") or "Today",
            "pdf_url": item.get("attchmntFile") or "https://www.nseindia.com",
            "is_fno": sym in NSE_FNO_SYMBOLS,
            "is_digested": False,
            "classification": clf,
            "sentiment_analysis": {
                "score": score,
                "rating": f"{'BEARISH' if score < 0 else 'BULLISH'} ({score}/10)",
            },
        })

    for it in fetch_financial_news_rss():
        sym = (it.get("symbol") or "").strip().upper()
        if not sym or sym in seen:
            continue
        clf = classify_catalyst((it.get("title") or "") + " " + (it.get("desc") or ""))
        if not clf.get("is_catalyst"):
            continue
        seen.add(sym)
        direction = clf.get("direction", "MODERATE_BULLISH")
        score = 8 if direction == "EXPLOSIVE_BULLISH" else (-9 if direction == "SEVERE_BEARISH" else (-5 if "BEARISH" in direction else 5))
        candidates.append({
            "symbol": sym,
            "company_name": sym,
            "headline": it.get("title", ""),
            "source": it.get("source", "Market News"),
            "announced_at": it.get("time_str") or "Today",
            "pdf_url": it.get("url", ""),
            "is_fno": sym in NSE_FNO_SYMBOLS,
            "is_digested": False,
            "classification": clf,
            "sentiment_analysis": {
                "score": score,
                "rating": f"{'BEARISH' if score < 0 else 'BULLISH'} ({score}/10)",
            },
        })

    return candidates


def _score_stock_with_chart(item: Dict[str, Any], tech: Optional[Dict[str, Any]], yesterday_start: datetime) -> Dict[str, Any]:
    """
    Combines News Catalyst + Chart/Technicals + Delivery + Pivot criteria into a 0-100 Conviction Score.
    """
    news_dt = parse_news_datetime(item.get("announced_at", ""))
    is_recent = 1 if news_dt >= yesterday_start else 0

    direction = item.get("classification", {}).get("direction", "MODERATE_BULLISH")
    is_bearish = "BEARISH" in direction
    raw_sent = abs(int(item.get("sentiment_analysis", {}).get("score", 0) or 0))
    sev = item.get("classification", {}).get("severity", "NORMAL")

    # 1. News Score (max 45 pts)
    news_pts = min(45, (raw_sent * 4) + (10 if sev in ("CRITICAL_SHOCK", "CRITICAL_RALLY") else 4))
    criteria_tags: List[str] = [f"News {'Bearish' if is_bearish else 'Bullish'} ({raw_sent}/10)"]

    # 2. Chart / Technicals Score (max 55 pts)
    rsi = float(tech.get("rsi", 50.0)) if tech else 50.0
    del_pct = float(tech.get("delivery_pct", 50.0)) if tech else 50.0
    range_pct = float(tech.get("range_pct", 50.0)) if tech else 50.0
    cmp = float(tech.get("current_price", 0.0)) if tech else 0.0
    pivots = (tech.get("pivots") or {}) if tech else {}
    pivot_val = float(pivots.get("pivot", 0.0) or 0.0)
    s1 = float(pivots.get("s1", 0.0) or 0.0)
    r1 = float(pivots.get("r1", 0.0) or 0.0)

    chart_pts = 15  # baseline if tech unavailable
    if tech:
        chart_pts = 0
        # RSI alignment
        if not is_bearish:
            if 45 <= rsi <= 68:
                chart_pts += 20
                criteria_tags.append(f"RSI {rsi} (Momentum Zone)")
            elif rsi < 45:
                chart_pts += 16
                criteria_tags.append(f"RSI {rsi} (Oversold Rebound)")
            else:
                chart_pts += 8
                criteria_tags.append(f"RSI {rsi} (Overbought)")
        else:
            if rsi <= 55:
                chart_pts += 20
                criteria_tags.append(f"RSI {rsi} (Weakness Confirmed)")
            else:
                chart_pts += 10
                criteria_tags.append(f"RSI {rsi}")

        # Institutional Delivery %
        if del_pct >= 60:
            chart_pts += 20
            criteria_tags.append(f"Delivery {del_pct}% (Whale)")
        elif del_pct >= 52:
            chart_pts += 12
            criteria_tags.append(f"Delivery {del_pct}%")
        else:
            chart_pts += 5

        # Pivot & 52W Chart Structure
        if pivot_val > 0 and cmp > 0:
            if (not is_bearish and cmp >= pivot_val) or (is_bearish and cmp <= pivot_val):
                chart_pts += 15
                criteria_tags.append("Pivot Aligned" if not is_bearish else "Below Pivot")
            else:
                chart_pts += 6
        if not is_bearish and range_pct >= 65:
            criteria_tags.append(f"52W Strength {range_pct}%")

    conviction = min(100, news_pts + chart_pts)
    return {
        "is_recent": is_recent,
        "conviction_score": conviction,
        "criteria_tags": criteria_tags,
        "rsi": rsi,
        "rsi_badge": tech.get("rsi_badge", "Neutral") if tech else "Neutral",
        "delivery_pct": del_pct,
        "delivery_status": tech.get("delivery_status", "Normal") if tech else "Normal",
        "support_1": s1,
        "resistance_1": r1,
        "range_pct": range_pct,
        "current_price": cmp,
        "news_ts": news_dt.timestamp(),
    }


def select_top5_news_stocks(mode: str = "fno", force_refresh: bool = True) -> List[Dict[str, Any]]:
    """
    Selects the top 5 stocks based on yesterday & today's high-impact news catalysts.
    - mode == 'fno': strictly NSE F&O stocks
    - mode == 'stock': all NSE stocks (including non-F&O), ranked by News + Chart + Delivery + Pivot criteria
    """
    mode = _normalize_mode(mode)
    now_ist = get_ist_now()
    yesterday_start = (now_ist - timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    if mode == "fno":
        catalysts = get_high_impact_news_catalysts(
            force_refresh=force_refresh,
            include_case_studies=False,
        )
        candidates = [
            c for c in catalysts
            if c.get("is_fno")
            and not c.get("is_case_study")
            and (c.get("symbol") or "").strip().upper() in NSE_FNO_SYMBOLS
        ]
    else:
        candidates = _scan_all_equity_news_candidates()

    recent_only = [
        c for c in candidates
        if parse_news_datetime(c.get("announced_at", "")) >= yesterday_start
    ]
    pool = recent_only if len(recent_only) >= 5 else candidates

    # First pre-sort by news strength & take top 15 to enrich with Chart/Technicals
    pool.sort(key=lambda c: _score_catalyst_for_paper(c, yesterday_start), reverse=True)
    shortlist = pool[:15]

    syms = [(c.get("symbol") or "").strip().upper() for c in shortlist]
    tech_map: Dict[str, Optional[Dict[str, Any]]] = {}
    if syms:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for sym, tech in zip(syms, list(ex.map(get_stock_technicals, syms))):
                tech_map[sym] = tech

    enriched_pool: List[Dict[str, Any]] = []
    for c in shortlist:
        sym = (c.get("symbol") or "").strip().upper()
        t = tech_map.get(sym)
        meta_score = _score_stock_with_chart(c, t, yesterday_start)
        enriched = dict(c)
        enriched.update(meta_score)
        enriched_pool.append(enriched)

    if mode == "stock":
        enriched_pool.sort(
            key=lambda x: (x.get("is_recent", 0), x.get("conviction_score", 0), x.get("news_ts", 0)),
            reverse=True,
        )

    selected: List[Dict[str, Any]] = []
    seen = set()
    for item in enriched_pool:
        sym = (item.get("symbol") or "").strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        selected.append(item)
        if len(selected) >= 5:
            break

    return selected


def _build_trade_from_catalyst(
    item: Dict[str, Any],
    price_info: Dict[str, float],
    today_str: str,
    mode: str = "fno",
    market: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    mode = _normalize_mode(mode)
    if market is None:
        market = get_market_status()

    sym = (item.get("symbol") or "").strip().upper()
    open_price = price_info.get("open_price") or float(item.get("current_price") or 0.0)
    current_price = price_info.get("current_price") or open_price
    if current_price <= 0:
        return None

    # Real-price execution rule (zero hindsight / zero assumption):
    # - During 09:15-09:20 opening window: enter at real today's open_price (status=OPEN)
    # - During live market after 09:20: enter at real live current_price (status=OPEN, starts at ₹0 P&L)
    # - When market is closed: queue as PENDING_OPEN at last LTP (status=PENDING_OPEN, ₹0 P&L until 09:15 open)
    if market.get("is_open"):
        exec_price = open_price if (market.get("is_opening_window") and open_price > 0) else current_price
        status = "OPEN"
        exec_label = "at 09:15 AM Open" if market.get("is_opening_window") else "at Live Market Price"
    else:
        exec_price = current_price
        status = "PENDING_OPEN"
        exec_label = "Queued for Next 09:15 AM Open"

    direction = item.get("classification", {}).get("direction", "MODERATE_BULLISH")
    side = "SHORT" if "BEARISH" in direction else "LONG"

    if mode == "fno":
        instrument = "FUTURES"
        lot_size = get_fno_lot_size(sym, exec_price)
        if lot_size <= 0:
            lot_size = max(1, int(round(50000 / exec_price)))
        lots = 1
        quantity = lot_size * lots
        notional_value = round(exec_price * quantity, 2)
        est_margin = round(notional_value * 0.20, 2)
        entry_note = f"{'Bought' if side == 'LONG' else 'Shorted'} Futures {exec_label}"
    else:
        instrument = "EQUITY"
        lot_size = 1
        lots = 0
        # Default ₹50,000 allocation per stock (user can freely adjust multiple qty)
        quantity = max(1, int(round(50000 / exec_price)))
        notional_value = round(exec_price * quantity, 2)
        est_margin = notional_value
        entry_note = f"{'Bought' if side == 'LONG' else 'Shorted'} Stock {exec_label}"

    return {
        "id": f"paper_{mode}_{today_str}_{sym}_{int(time.time())}",
        "mode": mode,
        "trade_date": today_str,
        "symbol": sym,
        "company_name": item.get("company_name") or sym,
        "is_fno": bool(item.get("is_fno", sym in NSE_FNO_SYMBOLS)),
        "instrument": instrument,
        "side": side,
        "lots": lots,
        "lot_size": lot_size,
        "quantity": quantity,
        "entry_price": round(exec_price, 2),
        "entry_note": entry_note,
        "current_price": round(current_price, 2),
        "notional_value": notional_value,
        "est_margin": est_margin,
        "status": status,
        "exit_price": None,
        "realized_pnl": 0.0,
        "news_headline": item.get("headline", ""),
        "news_source": item.get("source", ""),
        "announced_at": item.get("announced_at", ""),
        "news_url": item.get("pdf_url", ""),
        "sentiment_score": item.get("sentiment_analysis", {}).get("score", 0),
        "sentiment_rating": item.get("sentiment_analysis", {}).get("rating", ""),
        "trigger_keyword": item.get("classification", {}).get("trigger_keyword", "NEWS"),
        "conviction_score": item.get("conviction_score", 70),
        "criteria_tags": item.get("criteria_tags", []),
        "rsi": item.get("rsi", 50.0),
        "rsi_badge": item.get("rsi_badge", "Neutral"),
        "delivery_pct": item.get("delivery_pct", 50.0),
        "support_1": item.get("support_1", 0.0),
        "resistance_1": item.get("resistance_1", 0.0),
        "range_pct": item.get("range_pct", 50.0),
        "chart_closes": price_info.get("chart_closes", []),
        "created_at": get_ist_now().strftime("%d-%m-%Y %I:%M %p IST"),
    }


def _enrich_live_pnl(trade: Dict[str, Any], live_price_map: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    t = dict(trade)
    sym = t.get("symbol", "")
    entry = float(t.get("entry_price") or 0.0)
    qty = int(t.get("quantity") or 0)
    side = t.get("side", "LONG")
    margin = float(t.get("est_margin") or 0.0)
    status = t.get("status", "OPEN")

    if status == "PENDING_OPEN":
        pinfo = live_price_map.get(sym, {})
        cmp = float(pinfo.get("current_price") or t.get("current_price") or entry)
        if pinfo.get("chart_closes"):
            t["chart_closes"] = pinfo["chart_closes"]
        t["current_price"] = round(cmp, 2)
        t["notional_value"] = round(entry * qty, 2)
        t["pnl"] = 0.0
        t["pnl_pct"] = 0.0
        t["margin_roi_pct"] = 0.0
        return t

    if status == "CLOSED":
        cmp = float(t.get("exit_price") or entry)
        pnl = float(t.get("realized_pnl") or 0.0)
    else:
        pinfo = live_price_map.get(sym, {})
        cmp = float(pinfo.get("current_price") or t.get("current_price") or entry)
        if pinfo.get("chart_closes"):
            t["chart_closes"] = pinfo["chart_closes"]
        pnl = (cmp - entry) * qty if side == "LONG" else (entry - cmp) * qty

    pnl = round(pnl, 2)
    notional = round(entry * qty, 2)
    pnl_pct = round(((cmp - entry) / entry) * 100, 2) if (entry > 0 and side == "LONG") else (
        round(((entry - cmp) / entry) * 100, 2) if entry > 0 else 0.0
    )
    margin_roi_pct = round((pnl / margin) * 100, 2) if margin > 0 else 0.0

    t["current_price"] = round(cmp, 2)
    t["notional_value"] = notional
    t["pnl"] = pnl
    t["pnl_pct"] = pnl_pct
    t["margin_roi_pct"] = margin_roi_pct
    return t


def auto_pick_and_buy_top5(mode: str = "fno", force_refresh: bool = True) -> Dict[str, Any]:
    """
    Picks top 5 stocks from yesterday & today's news and opens paper trades
    at today's market opening price.
    """
    mode = _normalize_mode(mode)
    now_ist = get_ist_now()
    today_str = now_ist.strftime("%Y-%m-%d")
    market = get_market_status(now_ist)

    picks = select_top5_news_stocks(mode=mode, force_refresh=force_refresh)
    if not picks:
        return {
            "status": "NO_NEWS",
            "mode": mode,
            "market_status": market,
            "message": "No news catalysts found for yesterday or today.",
            "summary": {},
            "trades": [],
            "closed_trades": [],
        }

    symbols = [(p.get("symbol") or "").strip().upper() for p in picks]
    price_map: Dict[str, Dict[str, float]] = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(get_open_and_live_price, symbols))
        for sym, info in zip(symbols, results):
            price_map[sym] = info

    new_trades: List[Dict[str, Any]] = []
    for item in picks:
        sym = (item.get("symbol") or "").strip().upper()
        built = _build_trade_from_catalyst(item, price_map.get(sym, {}), today_str, mode=mode, market=market)
        if built:
            new_trades.append(built)

    store = _load_paper_store()
    store[mode]["trade_date"] = today_str
    store[mode]["trades"] = new_trades
    _save_paper_store(store)

    return get_paper_portfolio(mode=mode, auto_create=False)


def get_paper_portfolio(mode: str = "fno", auto_create: bool = True) -> Dict[str, Any]:
    """Returns the paper trading portfolio with live MTM P&L for the requested mode ('fno' or 'stock')."""
    mode = _normalize_mode(mode)
    now_ist = get_ist_now()
    today_str = now_ist.strftime("%Y-%m-%d")
    market = get_market_status(now_ist)
    store = _load_paper_store()
    bucket = store.get(mode) or _empty_bucket()

    if auto_create and (bucket.get("trade_date") != today_str or not bucket.get("trades")):
        return auto_pick_and_buy_top5(mode=mode, force_refresh=False)

    trades = bucket.get("trades", [])
    closed_trades = bucket.get("closed_trades", [])

    active_symbols = list({t["symbol"] for t in trades if t.get("status") in ("OPEN", "PENDING_OPEN")})
    live_map: Dict[str, Dict[str, float]] = {}
    if active_symbols:
        with ThreadPoolExecutor(max_workers=5) as ex:
            results = list(ex.map(get_open_and_live_price, active_symbols))
            for sym, info in zip(active_symbols, results):
                live_map[sym] = info

    # If market is now open:
    # - If trades were queued on a PREVIOUS day (trade_date < today_str) and never opened,
    #   re-pick fresh Top 5 so overnight & morning news are included!
    # - If trades were queued TODAY pre-market (trade_date == today_str), execute them at real open/LTP.
    if market.get("is_open"):
        all_pending_from_prev_day = (
            bool(trades)
            and bucket.get("trade_date") != today_str
            and all(t.get("status") == "PENDING_OPEN" for t in trades)
        )
        if all_pending_from_prev_day:
            return auto_pick_and_buy_top5(mode=mode, force_refresh=True)

        activated = False
        for t in trades:
            if t.get("status") == "PENDING_OPEN":
                pinfo = live_map.get(t["symbol"], {})
                real_open = pinfo.get("open_price") or pinfo.get("current_price") or t.get("entry_price") or 0.0
                real_live = pinfo.get("current_price") or real_open
                exec_price = real_open if (market.get("is_opening_window") and real_open > 0) else real_live
                if exec_price > 0:
                    t["entry_price"] = round(float(exec_price), 2)
                    t["current_price"] = round(float(real_live), 2)
                    t["trade_date"] = today_str
                    t["status"] = "OPEN"
                    t["entry_note"] = "Executed at 09:15 AM Open" if market.get("is_opening_window") else "Executed at Live Market Price"
                    t["notional_value"] = round(t["entry_price"] * int(t.get("quantity") or 0), 2)
                    t["est_margin"] = round(t["notional_value"] * (0.20 if mode == "fno" else 1.0), 2)
                    activated = True
        if activated:
            store[mode]["trade_date"] = today_str
            store[mode]["trades"] = trades
            _save_paper_store(store)

    enriched_trades = [_enrich_live_pnl(t, live_map) for t in trades]
    enriched_closed = [_enrich_live_pnl(t, {}) for t in closed_trades]

    unrealized_pnl = round(sum(t["pnl"] for t in enriched_trades if t.get("status") == "OPEN"), 2)
    realized_pnl = round(sum(t["pnl"] for t in enriched_closed), 2)
    total_pnl = round(unrealized_pnl + realized_pnl, 2)
    total_margin = round(sum(t.get("est_margin", 0.0) for t in enriched_trades if t.get("status") in ("OPEN", "PENDING_OPEN")), 2)
    total_notional = round(sum(t.get("notional_value", 0.0) for t in enriched_trades if t.get("status") in ("OPEN", "PENDING_OPEN")), 2)
    margin_roi_pct = round((unrealized_pnl / total_margin) * 100, 2) if total_margin > 0 else 0.0

    wins = sum(1 for t in enriched_trades if t.get("status") != "PENDING_OPEN" and t["pnl"] > 0)
    losses = sum(1 for t in enriched_trades if t.get("status") != "PENDING_OPEN" and t["pnl"] < 0)

    return {
        "status": "OK",
        "mode": mode,
        "market_status": market,
        "trade_date": bucket.get("trade_date") or today_str,
        "updated_at": now_ist.strftime("%d-%m-%Y %I:%M:%S %p IST"),
        "summary": {
            "active_count": sum(1 for t in enriched_trades if t.get("status") == "OPEN"),
            "pending_count": sum(1 for t in enriched_trades if t.get("status") == "PENDING_OPEN"),
            "total_count": len(enriched_trades),
            "unrealized_pnl": unrealized_pnl,
            "realized_pnl": realized_pnl,
            "total_pnl": total_pnl,
            "total_margin": total_margin,
            "total_notional": total_notional,
            "margin_roi_pct": margin_roi_pct,
            "wins": wins,
            "losses": losses,
        },
        "trades": enriched_trades,
        "closed_trades": enriched_closed[-20:][::-1],
    }


def update_paper_trade_qty(
    trade_id: str,
    mode: str = "fno",
    lots: Optional[int] = None,
    quantity: Optional[int] = None,
) -> Dict[str, Any]:
    mode = _normalize_mode(mode)
    store = _load_paper_store()
    bucket = store.get(mode) or _empty_bucket()
    updated = False

    for t in bucket.get("trades", []):
        if t.get("id") == trade_id and t.get("status") in ("OPEN", "PENDING_OPEN"):
            if mode == "fno":
                new_lots = max(1, min(50, int(lots if lots is not None else t.get("lots", 1))))
                t["lots"] = new_lots
                t["quantity"] = int(t.get("lot_size", 1)) * new_lots
                t["notional_value"] = round(float(t.get("entry_price", 0.0)) * t["quantity"], 2)
                t["est_margin"] = round(t["notional_value"] * 0.20, 2)
            else:
                new_qty = max(1, min(100000, int(quantity if quantity is not None else t.get("quantity", 1))))
                t["quantity"] = new_qty
                t["notional_value"] = round(float(t.get("entry_price", 0.0)) * new_qty, 2)
                t["est_margin"] = t["notional_value"]
            updated = True
            break

    if updated:
        store[mode] = bucket
        _save_paper_store(store)
    return get_paper_portfolio(mode=mode, auto_create=False)


def close_paper_trade(trade_id: str, mode: str = "fno") -> Dict[str, Any]:
    mode = _normalize_mode(mode)
    store = _load_paper_store()
    bucket = store.get(mode) or _empty_bucket()

    for idx, t in enumerate(bucket.get("trades", [])):
        if t.get("id") == trade_id and t.get("status") in ("OPEN", "PENDING_OPEN"):
            if t.get("status") == "PENDING_OPEN":
                bucket["trades"].pop(idx)
                break
            pinfo = get_open_and_live_price(t["symbol"])
            exit_price = pinfo.get("current_price") or float(t.get("current_price") or t.get("entry_price") or 0.0)
            entry = float(t.get("entry_price") or 0.0)
            qty = int(t.get("quantity") or 0)
            side = t.get("side", "LONG")
            pnl = (exit_price - entry) * qty if side == "LONG" else (entry - exit_price) * qty

            t["status"] = "CLOSED"
            t["exit_price"] = round(exit_price, 2)
            t["current_price"] = round(exit_price, 2)
            t["realized_pnl"] = round(pnl, 2)
            t["closed_at"] = get_ist_now().strftime("%d-%m-%Y %I:%M %p IST")
            bucket.setdefault("closed_trades", []).append(dict(t))
            break

    store[mode] = bucket
    _save_paper_store(store)
    return get_paper_portfolio(mode=mode, auto_create=False)


def reset_paper_portfolio(mode: str = "fno") -> Dict[str, Any]:
    mode = _normalize_mode(mode)
    store = _load_paper_store()
    store[mode] = _empty_bucket()
    _save_paper_store(store)
    return auto_pick_and_buy_top5(mode=mode, force_refresh=True)


def prepare_premarket_paper_trades_for_today() -> None:
    """
    Called by background_worker during pre-market (08:45-09:14 AM IST) on weekdays.
    Re-scans yesterday + overnight + morning news once before market open and queues
    today's fresh Top 5 F&O and Stock picks as PENDING_OPEN for 09:15 AM execution.
    """
    now_ist = get_ist_now()
    market = get_market_status(now_ist)
    if market.get("phase") != "PRE_MARKET":
        return
    today_str = now_ist.strftime("%Y-%m-%d")
    store = _load_paper_store()
    for m in ("fno", "stock"):
        bucket = store.get(m) or _empty_bucket()
        if bucket.get("trade_date") != today_str:
            try:
                auto_pick_and_buy_top5(mode=m, force_refresh=True)
                print(f"[Paper Trading] Pre-market rescan queued Top 5 {m.upper()} picks for {today_str} 09:15 AM open.")
            except Exception as e:
                print(f"[Paper Trading] Pre-market rescan error for {m}: {e}")


def ensure_opening_paper_trades_for_today() -> None:
    """
    Called by background_worker from 09:15 AM IST onwards on market days.
    Activates any PENDING_OPEN trades or opens today's Top 5 F&O and Top 5 Stock
    paper trades at real market open/live prices.
    """
    now_ist = get_ist_now()
    market = get_market_status(now_ist)
    if not market.get("is_open"):
        return
    today_str = now_ist.strftime("%Y-%m-%d")
    store = _load_paper_store()
    for m in ("fno", "stock"):
        bucket = store.get(m) or _empty_bucket()
        has_pending_today = (
            bucket.get("trade_date") == today_str
            and any(t.get("status") == "PENDING_OPEN" for t in bucket.get("trades", []))
        )
        if has_pending_today:
            get_paper_portfolio(mode=m, auto_create=False)
        elif bucket.get("trade_date") != today_str or not bucket.get("trades"):
            try:
                auto_pick_and_buy_top5(mode=m, force_refresh=True)
                print(f"[Paper Trading] Auto-entered Top 5 {m.upper()} trades at market open ({today_str}).")
            except Exception as e:
                print(f"[Paper Trading] Auto-entry error for {m}: {e}")


_LAST_INTRADAY_SCAN_TS = 0.0


def scan_intraday_breaking_paper_trades(max_extra_per_day: int = 2) -> None:
    """
    Runs during live market hours (09:20 AM - 15:15 PM IST) every ~5 minutes.
    If very bullish (EXPLOSIVE_BULLISH / score >= 8) or very bearish (SEVERE_BEARISH / score <= -8)
    breaking news arrives mid-day, adds up to `max_extra_per_day` (1-2) extra stocks at real live LTP.
    """
    global _LAST_INTRADAY_SCAN_TS
    now_ts = time.time()
    if now_ts - _LAST_INTRADAY_SCAN_TS < 300:
        return

    now_ist = get_ist_now()
    market = get_market_status(now_ist)
    if not market.get("is_open") or market.get("is_opening_window"):
        return
    # Stop adding new intraday positions in the last 15 mins (after 15:15 PM)
    if now_ist.hour == 15 and now_ist.minute > 15:
        return

    _LAST_INTRADAY_SCAN_TS = now_ts
    today_str = now_ist.strftime("%Y-%m-%d")
    today_open_dt = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    store = _load_paper_store()

    for m in ("fno", "stock"):
        bucket = store.get(m) or _empty_bucket()
        if bucket.get("trade_date") != today_str:
            continue

        existing_trades = bucket.get("trades", [])
        intraday_added = sum(1 for t in existing_trades if t.get("is_intraday_add"))
        remaining_slots = max_extra_per_day - intraday_added
        if remaining_slots <= 0:
            continue

        existing_syms = {t.get("symbol") for t in existing_trades}
        if m == "fno":
            raw_pool = get_high_impact_news_catalysts(force_refresh=True, include_case_studies=False)
            pool = [
                c for c in raw_pool
                if c.get("is_fno")
                and not c.get("is_case_study")
                and (c.get("symbol") or "").strip().upper() in NSE_FNO_SYMBOLS
            ]
        else:
            pool = _scan_all_equity_news_candidates()

        strong_candidates: List[Dict[str, Any]] = []
        for c in pool:
            sym = (c.get("symbol") or "").strip().upper()
            if not sym or sym in existing_syms:
                continue
            clf = c.get("classification", {})
            sev = clf.get("severity", "NORMAL")
            direction = clf.get("direction", "NEUTRAL")
            score = abs(int(c.get("sentiment_analysis", {}).get("score", 0) or 0))
            is_very_strong = (
                sev in ("CRITICAL_SHOCK", "CRITICAL_RALLY")
                or direction in ("EXPLOSIVE_BULLISH", "SEVERE_BEARISH")
                or score >= 8
            )
            if not is_very_strong:
                continue
            news_dt = parse_news_datetime(c.get("announced_at", ""))
            if news_dt < today_open_dt and c.get("is_digested"):
                continue
            strong_candidates.append(c)

        if not strong_candidates:
            continue

        strong_candidates.sort(
            key=lambda x: abs(int(x.get("sentiment_analysis", {}).get("score", 0) or 0)),
            reverse=True,
        )
        chosen = strong_candidates[:remaining_slots]
        syms = [(x.get("symbol") or "").strip().upper() for x in chosen]
        price_map: Dict[str, Dict[str, float]] = {}
        with ThreadPoolExecutor(max_workers=2) as ex:
            for sym, info in zip(syms, list(ex.map(get_open_and_live_price, syms))):
                price_map[sym] = info

        added_any = False
        for item in chosen:
            sym = (item.get("symbol") or "").strip().upper()
            built = _build_trade_from_catalyst(item, price_map.get(sym, {}), today_str, mode=m, market=market)
            if built:
                built["is_intraday_add"] = True
                built["entry_note"] = "Intraday Breaking News Add (Live LTP)"
                existing_trades.append(built)
                added_any = True
                print(f"[Paper Trading] Added intraday breaking-news {m.upper()} stock: {sym} @ ₹{built['entry_price']}")

        if added_any:
            bucket["trades"] = existing_trades
            store[m] = bucket
            _save_paper_store(store)
