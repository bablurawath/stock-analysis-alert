import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from database import (
    get_paper_trade_history,
    load_paper_trading_state,
    save_paper_trading_state,
    upsert_paper_trades_history,
)
from fno_service import (
    NSE_FNO_SYMBOLS,
    _bs_option_greeks,
    _bs_option_price,
    fetch_live_nse_option_chain,
    get_days_to_monthly_expiry,
    get_fno_lot_size,
    get_iv_analytics,
    get_strike_step,
)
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
_PAPER_STORE_LOCK = threading.RLock()
_CACHE_LOCK = threading.Lock()
_PRICE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_OC_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}

YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}


_LAST_HISTORY_SYNC: Dict[str, float] = {}


def _sync_history_if_needed(mode: str, trades: List[Dict[str, Any]], force: bool = False) -> None:
    if not trades:
        return
    now_ts = time.time()
    if not force and (now_ts - _LAST_HISTORY_SYNC.get(mode, 0.0)) < 60.0:
        return
    _LAST_HISTORY_SYNC[mode] = now_ts
    try:
        upsert_paper_trades_history(mode, trades)
    except Exception as e:
        print(f"[Paper Trading] History sync error: {e}")


def get_paper_history_report(mode: Optional[str] = None, limit: int = 200) -> Dict[str, Any]:
    norm_mode = _normalize_mode(mode) if mode else None
    rep = get_paper_trade_history(mode=norm_mode, limit=limit)
    rep["today_date"] = _get_display_session_date()
    return rep


def _normalize_mode(mode: str) -> str:
    m = (mode or "").strip().lower()
    if m == "stock":
        return "stock"
    if m in ("options", "option", "ce_pe"):
        return "options"
    return "fno"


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
    m_open_end = now_ist.replace(hour=9, minute=29, second=59, microsecond=999999)
    m_close = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)

    if now_ist < m_open:
        return {
            "is_open": False,
            "is_opening_window": False,
            "phase": "PRE_MARKET",
            "label": "Pre-Market — Queued for 09:30 AM Confirmation",
        }
    if m_open <= now_ist <= m_open_end:
        return {
            "is_open": True,
            "is_opening_window": True,
            "phase": "OPENING_WINDOW",
            "label": "09:15–09:30 AM Wait (Avoiding Morning Gap Traps)",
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


def _get_display_session_date(now_ist: Optional[datetime] = None) -> str:
    """
    Returns the active paper-trading display session date (YYYY-MM-DD).
    A session starts at 08:45 AM IST on a weekday and stays active until 08:45 AM IST
    on the next trading morning (so picks remain displayed overnight and through weekends).
    """
    if now_ist is None:
        now_ist = get_ist_now()
    d = now_ist
    is_weekday = d.weekday() < 5
    after_morning_rollover = d.hour > 8 or (d.hour == 8 and d.minute >= 45)
    if is_weekday and after_morning_rollover:
        return d.strftime("%Y-%m-%d")
    d = d - timedelta(days=1)
    while d.weekday() >= 5:
        d = d - timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _empty_bucket() -> Dict[str, Any]:
    return {"trade_date": "", "trades": [], "closed_trades": []}


def _normalize_store_dict(data: Dict[str, Any]) -> Dict[str, Any]:
    if "fno" in data or "stock" in data or "options" in data:
        return {
            "fno": data.get("fno") or _empty_bucket(),
            "options": data.get("options") or _empty_bucket(),
            "stock": data.get("stock") or _empty_bucket(),
        }
    return {
        "fno": {
            "trade_date": data.get("trade_date", ""),
            "trades": data.get("trades", []),
            "closed_trades": data.get("closed_trades", []),
        },
        "options": _empty_bucket(),
        "stock": _empty_bucket(),
    }


def _load_paper_store() -> Dict[str, Any]:
    with _PAPER_STORE_LOCK:
        db_data = load_paper_trading_state()
        if isinstance(db_data, dict):
            return _normalize_store_dict(db_data)

        if PAPER_TRADES_FILE.exists():
            try:
                with open(PAPER_TRADES_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        normalized = _normalize_store_dict(data)
                        save_paper_trading_state(normalized)
                        return normalized
            except Exception:
                pass
        return {"fno": _empty_bucket(), "options": _empty_bucket(), "stock": _empty_bucket()}


def _save_paper_store(store: Dict[str, Any]) -> None:
    with _PAPER_STORE_LOCK:
        save_paper_trading_state(store)
        try:
            tmp_path = PAPER_TRADES_FILE.with_suffix(".json.tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(store, f, indent=2)
            os.replace(tmp_path, PAPER_TRADES_FILE)
        except Exception as e:
            print(f"[Paper Trading] Failed to save store: {e}")


def _price_cache_ttl() -> float:
    return 15.0 if get_market_status().get("is_open") else 60.0


def _get_cached_option_chain(symbol: str, expiry: Optional[str] = None) -> Dict[str, Any]:
    clean_sym = (symbol or "").strip().upper()
    if not clean_sym:
        return {}
    key = (clean_sym, expiry or "")
    ttl = _price_cache_ttl()
    now_ts = time.time()
    with _CACHE_LOCK:
        cached = _OC_CACHE.get(key)
        if cached and (now_ts - cached[0]) < ttl:
            return cached[1]
    oc_info = {}
    try:
        from upstox_client import fetch_upstox_option_chain, get_access_token
        if get_access_token():
            oc_info = fetch_upstox_option_chain(clean_sym, expiry=expiry)
    except Exception:
        pass
    if not oc_info:
        oc_info = fetch_live_nse_option_chain(clean_sym, expiry=expiry)
    if oc_info:
        with _CACHE_LOCK:
            _OC_CACHE[key] = (time.time(), oc_info)
    return oc_info


def get_open_and_live_price(symbol: str) -> Dict[str, float]:
    """
    Fetches today's market opening price and live current price for an NSE/BSE stock.
    Uses a short TTL cache (15s live / 60s closed) to prevent UI lag.
    """
    clean_sym = (symbol or "").strip().upper().replace("&", "%26")
    if not clean_sym:
        return {"open_price": 0.0, "current_price": 0.0, "prev_close": 0.0, "chart_closes": []}

    ttl = _price_cache_ttl()
    now_ts = time.time()
    with _CACHE_LOCK:
        cached = _PRICE_CACHE.get(clean_sym)
        if cached and (now_ts - cached[0]) < ttl:
            return cached[1]

    # Prefer Upstox v2 live quotes when connected (zero Yahoo/NSE throttling)
    try:
        from upstox_client import get_access_token, get_batch_quotes
        if get_access_token() and get_market_status().get("is_open"):
            uq = get_batch_quotes([clean_sym]).get(clean_sym)
            if uq and float(uq.get("current_price") or 0.0) > 0:
                res_u = {
                    "open_price": uq["open_price"],
                    "current_price": uq["current_price"],
                    "prev_close": uq["prev_close"],
                    "chart_closes": [],
                }
                with _CACHE_LOCK:
                    _PRICE_CACHE[clean_sym] = (time.time(), res_u)
                return res_u
    except Exception:
        pass

    tickers = (clean_sym,) if clean_sym.startswith("^") else (f"{clean_sym}.NS", f"{clean_sym}.BO")
    for ticker in tickers:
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
            # Only trust regularMarketOpen if it is > 0; otherwise fall back to latest bar open
            raw_rm_open = meta.get("regularMarketOpen")
            open_price = round(
                float(raw_rm_open if (raw_rm_open is not None and float(raw_rm_open) > 0) else (opens[-1] if opens else current_price)),
                2,
            )
            ts_list = res.get("timestamp") or []
            today_ist = get_ist_now().date()
            ist_tz = today_ist and get_ist_now().tzinfo
            last_bar_is_today = bool(ts_list and datetime.fromtimestamp(ts_list[-1], ist_tz).date() == today_ist)
            if last_bar_is_today and len(closes) >= 2:
                raw_prev = closes[-2]
            elif not last_bar_is_today and closes:
                raw_prev = closes[-1]
            else:
                raw_prev = meta.get("regularMarketPreviousClose") or meta.get("previousClose") or (closes[-2] if len(closes) >= 2 else current_price)
            prev_close = round(float(raw_prev), 2)
            chart_closes = [round(float(c), 2) for c in closes[-20:]]
            result = {
                "open_price": open_price if open_price > 0 else current_price,
                "current_price": current_price,
                "prev_close": prev_close,
                "chart_closes": chart_closes,
            }
            if current_price > 0:
                with _CACHE_LOCK:
                    _PRICE_CACHE[clean_sym] = (time.time(), result)
            return result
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
        hl_only = (item.get("desc") or "").strip().lower()
        if not desc.strip() or any(nw in desc_lower for nw in [
            "loss of share", "duplicate share", "trading window", "newspaper",
            "compliance certificate", "investor meet", "analysts/institutional",
            "postal ballot", "intimation of schedule",
            "clarification", "sought clarification",
            "intimation of board meeting", "notice of board meeting",
        ]):
            continue
        clf = classify_catalyst(desc)
        if not clf.get("is_catalyst"):
            continue
        direction = clf.get("direction", "MODERATE_BULLISH")
        score = 8 if direction == "EXPLOSIVE_BULLISH" else (-9 if direction == "SEVERE_BEARISH" else (-5 if "BEARISH" in direction else 5))
        # Skip vague "General Updates" unless the attachment text triggers a CRITICAL/EXPLOSIVE score
        if hl_only in ("general updates", "updates") and abs(score) < 8:
            continue
        seen.add(sym)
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
        clf = classify_catalyst(it.get("title") or "")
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


_NIFTY_REGIME_CACHE: Dict[str, Any] = {"ts": 0.0, "regime": "NEUTRAL"}


def _is_non_catalyst_headline(headline: str) -> bool:
    """Filters out multi-stock roundups, macro interviews, and opinion pieces."""
    hl = (headline or "").strip().lower()
    if not hl:
        return True
    noise_phrases = [
        "stocks to watch", "top stocks", "stocks in news", "stocks in focus",
        "stocks to buy", "buzzing stocks", "gainers and losers", "share market live",
        "market wrap", "closing bell", "opening bell", "brokerage calls", "buy or sell",
        "why indian stocks", "economic dividends", "outperform china", "on why ",
        "market outlook", "sensex today", "nifty today", "fii", "dii",
        "weekly recap", "stock pick of the week", "target price", "should you buy",
        "pnb housing", "sbi securities", "lic raises", "what market experts say",
    ]
    return any(p in hl for p in noise_phrases)


def _get_nifty_regime() -> str:
    """
    Returns 'BULLISH', 'BEARISH', or 'NEUTRAL' for NIFTY 50 (^NSEI), cached 2 min.
    Combines 1D trend with live intraday NIFTY move so a red intraday selloff
    never stays stuck as BULLISH from yesterday's close.
    """
    now_ts = time.time()
    if now_ts - _NIFTY_REGIME_CACHE["ts"] < 120:
        return _NIFTY_REGIME_CACHE["regime"]
    regime = "NEUTRAL"
    try:
        nt = get_stock_technicals("^NSEI")
        np = get_open_and_live_price("^NSEI")
        ltp = float(np.get("current_price") or (nt.get("current_price") if nt else 0.0) or 0.0)
        prev_c = float(np.get("prev_close") or 0.0)
        open_p = float(np.get("open_price") or 0.0)
        intraday_chg = ((ltp - prev_c) / prev_c) * 100.0 if (ltp > 0 and prev_c > 0) else 0.0
        open_chg = ((ltp - open_p) / open_p) * 100.0 if (ltp > 0 and open_p > 0) else 0.0

        daily_regime = "NEUTRAL"
        if nt:
            ema20 = float(nt.get("ema20") or 0.0)
            st = nt.get("supertrend_signal") or "NEUTRAL"
            if ltp > ema20 and st == "BUY":
                daily_regime = "BULLISH"
            elif ltp < ema20 and st == "SELL":
                daily_regime = "BEARISH"

        # Intraday override: if NIFTY is down >= 0.40% on the day or from open, treat as BEARISH
        if intraday_chg <= -0.40 or (open_chg <= -0.40 and intraday_chg < 0):
            regime = "BEARISH"
        elif intraday_chg >= 0.40 or (open_chg >= 0.40 and intraday_chg > 0):
            regime = "BULLISH"
        elif daily_regime == "BULLISH" and intraday_chg <= -0.15:
            regime = "NEUTRAL"
        elif daily_regime == "BEARISH" and intraday_chg >= 0.15:
            regime = "NEUTRAL"
        else:
            regime = daily_regime
    except Exception:
        pass
    _NIFTY_REGIME_CACHE["ts"] = now_ts
    _NIFTY_REGIME_CACHE["regime"] = regime
    return regime


def _score_stock_with_chart(
    item: Dict[str, Any],
    tech: Optional[Dict[str, Any]],
    yesterday_start: datetime,
    nifty_regime: str = "NEUTRAL",
) -> Dict[str, Any]:
    """
    Combines News Catalyst (35 pts) + Technical Confluence (65 pts: 20/50/200 EMA,
    Supertrend, Volume Spike/Delivery, RSI, Pivot) into a 0-100 Conviction Score.
    """
    news_dt = parse_news_datetime(item.get("announced_at", ""))
    is_recent = 1 if news_dt >= yesterday_start else 0

    direction = item.get("classification", {}).get("direction", "MODERATE_BULLISH")
    is_bearish = "BEARISH" in direction
    raw_sent = abs(int(item.get("sentiment_analysis", {}).get("score", 0) or 0))
    sev = item.get("classification", {}).get("severity", "NORMAL")

    # 1. News Score (max 35 pts)
    news_pts = min(35, (raw_sent * 3) + (8 if sev in ("CRITICAL_SHOCK", "CRITICAL_RALLY") else 3))
    criteria_tags: List[str] = [f"News {'Bearish' if is_bearish else 'Bullish'} ({raw_sent}/10)"]

    # 2. Chart / Technicals Score (max 65 pts)
    rsi = float(tech.get("rsi", 50.0)) if tech else 50.0
    del_pct = float(tech.get("delivery_pct", 50.0)) if tech else 50.0
    range_pct = float(tech.get("range_pct", 50.0)) if tech else 50.0
    cmp = float(tech.get("current_price", 0.0)) if tech else 0.0
    ema20 = float(tech.get("ema20", 0.0)) if tech else 0.0
    ema50 = float(tech.get("ema50", 0.0)) if tech else 0.0
    ema200 = float(tech.get("ema200", 0.0)) if tech else 0.0
    st_sig = (tech.get("supertrend_signal") or "NEUTRAL") if tech else "NEUTRAL"
    vol_ratio = float(tech.get("vol_ratio", 1.0)) if tech else 1.0
    pivots = (tech.get("pivots") or {}) if tech else {}
    pivot_val = float(pivots.get("pivot", 0.0) or 0.0)
    s1 = float(pivots.get("s1", 0.0) or 0.0)
    r1 = float(pivots.get("r1", 0.0) or 0.0)

    chart_pts = 0  # require real technicals; never assume baseline points when data is missing
    if tech:
        chart_pts = 0
        # A. 20 / 50 / 200 EMA Trend Alignment (max 20 pts, -8 counter-trend penalty)
        if cmp > 0 and ema20 > 0 and ema50 > 0:
            if not is_bearish:
                if cmp > ema20:
                    chart_pts += 8
                if ema20 > ema50 or cmp > ema50:
                    chart_pts += 7
                if ema200 > 0 and cmp > ema200:
                    chart_pts += 5
                if cmp > ema20 and cmp > ema50 and (ema200 == 0 or cmp > ema200):
                    criteria_tags.append("EMA 20/50/200 Bullish")
                elif cmp < ema50 and (ema200 > 0 and cmp < ema200):
                    chart_pts -= 8
                    criteria_tags.append("Below 50/200 EMA ⚠️")
            else:
                if cmp < ema20:
                    chart_pts += 8
                if ema20 < ema50 or cmp < ema50:
                    chart_pts += 7
                if ema200 > 0 and cmp < ema200:
                    chart_pts += 5
                if cmp < ema20 and cmp < ema50 and (ema200 == 0 or cmp < ema200):
                    criteria_tags.append("EMA 20/50/200 Bearish")
                elif cmp > ema50 and (ema200 > 0 and cmp > ema200):
                    chart_pts -= 8
                    criteria_tags.append("Above 50/200 EMA ⚠️")

        # B. Supertrend (10, 3) Confirmation (max 15 pts)
        if (not is_bearish and st_sig == "BUY") or (is_bearish and st_sig == "SELL"):
            chart_pts += 15
            criteria_tags.append(f"Supertrend {st_sig}")

        # C. Volume Spike & Institutional Delivery % (max 15 pts)
        vol_pts = 0
        if vol_ratio >= 2.0:
            vol_pts = 15
            criteria_tags.append(f"Vol {vol_ratio}x Surge")
        elif vol_ratio >= 1.4:
            vol_pts = 10
            criteria_tags.append(f"Vol {vol_ratio}x")
        elif vol_ratio >= 1.1:
            vol_pts = 5
        if del_pct >= 60:
            vol_pts = min(15, vol_pts + 5)
            criteria_tags.append(f"Delivery {del_pct}% (Whale)")
        elif del_pct >= 52 and vol_pts < 10:
            vol_pts = min(15, vol_pts + 3)
        chart_pts += vol_pts

        # D. RSI & Pivot Structure (max 15 pts)
        if not is_bearish:
            if 45 <= rsi <= 68:
                chart_pts += 8
                criteria_tags.append(f"RSI {rsi} (Momentum)")
            elif rsi < 45:
                chart_pts += 6
                criteria_tags.append(f"RSI {rsi} (Rebound)")
            else:
                chart_pts += 3
                criteria_tags.append(f"RSI {rsi} (Overbought)")
        else:
            if rsi <= 55:
                chart_pts += 8
                criteria_tags.append(f"RSI {rsi} (Weakness)")
            else:
                chart_pts += 4

        if pivot_val > 0 and cmp > 0:
            if (not is_bearish and cmp >= pivot_val) or (is_bearish and cmp <= pivot_val):
                chart_pts += 7
                criteria_tags.append("Pivot Aligned" if not is_bearish else "Below Pivot")
            else:
                chart_pts += 2
        if not is_bearish and range_pct >= 65:
            criteria_tags.append(f"52W Strength {range_pct}%")

        # E. Overextension / Chasing Guard & NIFTY Regime Alignment
        day_chg_pct = float(tech.get("day_chg_pct", 0.0))
        if (not is_bearish and (rsi > 70 or day_chg_pct > 4.5)) or (is_bearish and (rsi < 30 or day_chg_pct < -4.5)):
            chart_pts -= 12
            criteria_tags.append("Overextended ⚠️")
        if nifty_regime != "NEUTRAL":
            if (not is_bearish and nifty_regime == "BULLISH") or (is_bearish and nifty_regime == "BEARISH"):
                chart_pts += 5
                criteria_tags.append(f"NIFTY {nifty_regime} Aligned")
            else:
                chart_pts -= 6
                criteria_tags.append(f"Vs NIFTY {nifty_regime} ⚠️")

    conviction = max(0, min(100, news_pts + chart_pts))
    return {
        "is_recent": is_recent,
        "conviction_score": conviction,
        "criteria_tags": criteria_tags,
        "rsi": rsi,
        "rsi_badge": tech.get("rsi_badge", "Neutral") if tech else "Neutral",
        "ema20": ema20,
        "ema50": ema50,
        "ema200": ema200,
        "supertrend_signal": st_sig,
        "vol_ratio": vol_ratio,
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

    if mode in ("fno", "options"):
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
        raw_eq = _scan_all_equity_news_candidates()
        # Cash Stock mode is strictly standalone (non-F&O only, never clone F&O picks)
        candidates = [c for c in raw_eq if (c.get("symbol") or "").strip().upper() not in NSE_FNO_SYMBOLS]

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

    nifty_regime = _get_nifty_regime()
    enriched_pool: List[Dict[str, Any]] = []
    for c in shortlist:
        sym = (c.get("symbol") or "").strip().upper()
        t = tech_map.get(sym)
        meta_score = _score_stock_with_chart(c, t, yesterday_start, nifty_regime=nifty_regime)
        enriched = dict(c)
        enriched.update(meta_score)
        enriched_pool.append(enriched)

    # Rank all 3 modes (fno, options, stock) by recency + News+Technical conviction score
    enriched_pool.sort(
        key=lambda x: (x.get("is_recent", 0), x.get("conviction_score", 0), x.get("news_ts", 0)),
        reverse=True,
    )

    # Strict Quality Gate (Scenario A: News + Trend Confluence):
    # 1. Require conviction >= 66
    # 2. Reject counter-trend setups (Below/Above 50/200 EMA)
    # 3. Require Supertrend OR EMA 20/50/200 alignment
    # 4. Do not chase overextended moves (>4.5% or RSI>70) unless conviction >= 82
    # 5. Do not fight NIFTY regime on routine news (require |sentiment| >= 8 or CRITICAL)
    # 6. Require minimum volume/delivery confirmation
    high_quality = []
    for x in enriched_pool:
        score = x.get("conviction_score", 0)
        if score < 66:
            continue
        tags = x.get("criteria_tags") or []
        if "Below 50/200 EMA ⚠️" in tags or "Above 50/200 EMA ⚠️" in tags:
            continue
        has_trend_confirm = any(
            t.startswith("Supertrend ") or t.startswith("EMA 20/50/200")
            for t in tags
        )
        if not has_trend_confirm:
            continue
        if "Overextended ⚠️" in tags and score < 82:
            continue
        # Skip multi-stock roundups, macro interviews, and opinion headlines
        if _is_non_catalyst_headline(x.get("headline") or ""):
            continue
        direction = (x.get("classification") or {}).get("direction", "MODERATE_BULLISH")
        is_bearish = "BEARISH" in direction
        sent_abs = abs(int((x.get("sentiment_analysis") or {}).get("score", 0) or 0))
        # Cash equity (stock mode): LONG-only, avoid < ₹25 penny-stock traps & vague "General Updates"
        if mode == "stock":
            if is_bearish or float(x.get("current_price") or 0.0) < 25.0:
                continue
            if (x.get("headline") or "").strip().lower() in ("general updates", "updates") and sent_abs < 8:
                continue
        # Never fight NIFTY regime using RSS blog news; only allow counter-NIFTY from official NSE/BSE filings
        vs_nifty = any(t.startswith("Vs NIFTY") for t in tags)
        sev = (x.get("classification") or {}).get("severity", "NORMAL")
        src_upper = (x.get("source") or "").upper()
        is_official_filing = ("NSE" in src_upper or "BSE" in src_upper)
        if vs_nifty and not (is_official_filing and sev in ("CRITICAL_SHOCK", "CRITICAL_RALLY") and sent_abs >= 8):
            continue
        if float(x.get("vol_ratio") or 1.0) < 0.9 and float(x.get("delivery_pct") or 50.0) < 50.0:
            continue
        if mode == "options" and float(x.get("vol_ratio") or 1.0) < 1.25 and sev not in ("CRITICAL_SHOCK", "CRITICAL_RALLY"):
            continue
        high_quality.append(x)

    selected: List[Dict[str, Any]] = []
    seen = set()
    # Reserve up to 2 slots for News+Trend so 1D Swing ST Breakout can also participate in Top 3
    for item in high_quality:
        sym = (item.get("symbol") or "").strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        selected.append(item)
        if len(selected) >= 2:
            break

    # Scenario B (All Modes: Stock, F&O Futures, Options Buyer):
    # Always include top 1D Swing ST Breakouts (ST + ADX>25 + 200 EMA + Vol>=1.5x, Score>=75)
    # alongside News+Trend picks up to 5 total; fall back to 1H only if total < 3.
    # For 'stock' mode: LONG-only and prefer Midcap 100 + Smallcap 100 ('cash') before 'all' so it doesn't clone F&O.
    try:
        from supertrend_scanner import scan_swing_supertrend_218, check_symbol_supertrend_flip
        uni = "fno" if mode in ("fno", "options") else "cash"

        # Fetch NIFTY live % change once for Relative Strength check (borrowed from Daily Top-1)
        n_chg_live = 0.0
        try:
            nq = get_open_and_live_price("^NSEI")
            n_pc = float(nq.get("prev_close") or 0.0)
            n_cp = float(nq.get("current_price") or 0.0)
            if n_pc > 0 and n_cp > 0:
                n_chg_live = ((n_cp - n_pc) / n_pc) * 100.0
        except Exception:
            pass

        def _append_swing_picks(
            interval_str: str,
            max_swing_slots: int,
            target_uni: str,
            allow_continuation: bool = False,
            relaxed_fallback: bool = False,
        ) -> None:
            swing_res = scan_swing_supertrend_218(interval=interval_str, force_refresh=False, universe=target_uni)
            raw_items = swing_res.get("items", [])
            cand_syms = [(it.get("symbol") or "").strip().upper() for it in raw_items[:25] if it.get("symbol")]
            batch_q_map: Dict[str, Dict[str, Any]] = {}
            if cand_syms:
                try:
                    from upstox_client import get_access_token, get_batch_quotes
                    if get_access_token():
                        batch_q_map = get_batch_quotes(cand_syms) or {}
                except Exception:
                    pass
            added_swing = 0
            for sw in raw_items:
                if added_swing >= max_swing_slots or len(selected) >= 3:
                    break
                sym = (sw.get("symbol") or "").strip().upper()
                if not sym or sym in seen:
                    continue
                if mode in ("fno", "options") and sym not in NSE_FNO_SYMBOLS:
                    continue
                # Keep Cash Stock mode standalone (non-F&O) when scanning cash universe
                if mode == "stock" and target_uni == "cash" and sym in NSE_FNO_SYMBOLS:
                    continue
                sw_score = int(sw.get("swing_score") or 0)
                is_fresh_flip = bool(sw.get("is_a_plus"))
                vol_r = float(sw.get("vol_ratio") or 0.0)
                min_score = 68 if relaxed_fallback else 72
                if not is_fresh_flip:
                    if not (allow_continuation or relaxed_fallback) or sw_score < min_score:
                        continue
                min_vol = 1.5 if relaxed_fallback else (2.0 if mode == "options" else 1.8)
                if vol_r < min_vol:
                    continue
                sig = sw.get("signal", "BUY")
                if mode == "stock" and sig != "BUY":
                    continue
                if not relaxed_fallback:
                    if nifty_regime == "BULLISH" and sig == "SELL":
                        continue
                    if nifty_regime == "BEARISH" and sig == "BUY":
                        continue
                # Top-1 Style Intraday Confirmation Gates:
                # 1. Always confirm live candle direction vs today's open & prev_close (never buy a red dip)
                # 2. Circuit & orderbook lock guard
                # 3. Hold in Top 35% of day's range (BUY) or Bottom 35% (SELL)
                # 4. Relative Strength vs NIFTY (>= 0.5% in normal/continuation)
                # 5. Anti-chasing cap + 5m/15m intraday Supertrend alignment
                bq = batch_q_map.get(sym) or {}
                pinfo = get_open_and_live_price(sym) if not bq else {
                    "prev_close": bq.get("prev_close") or 0.0,
                    "open_price": bq.get("open_price") or 0.0,
                    "current_price": bq.get("current_price") or 0.0,
                }
                prev_c = float(pinfo.get("prev_close") or 0.0)
                open_p = float(pinfo.get("open_price") or 0.0)
                curr_p = float(pinfo.get("current_price") or sw.get("current_price") or 0.0)
                hi = float(bq.get("high") or 0.0)
                lo = float(bq.get("low") or 0.0)
                if hi > 0 and lo > 0 and hi == lo and curr_p == hi:
                    continue
                uc_lim = float(bq.get("upper_circuit") or 0.0)
                lc_lim = float(bq.get("lower_circuit") or 0.0)
                tbq = int(bq.get("total_buy_qty") or 0)
                tsq = int(bq.get("total_sell_qty") or 0)
                if sig == "BUY" and ((uc_lim > 0 and curr_p >= uc_lim * 0.99) or (tbq > 0 and tsq <= 0)):
                    continue
                if sig == "SELL" and ((lc_lim > 0 and curr_p <= lc_lim * 1.01) or (tsq > 0 and tbq <= 0)):
                    continue
                if open_p > 0 and curr_p > 0:
                    if sig == "BUY" and curr_p < open_p:
                        continue
                    if sig == "SELL" and curr_p > open_p:
                        continue
                if prev_c > 0 and curr_p > 0:
                    day_move = ((curr_p - prev_c) / prev_c) * 100.0
                    max_day_mv = 4.5 if relaxed_fallback else 3.5
                    if (sig == "BUY" and (day_move < 0 or day_move > max_day_mv)) or (sig == "SELL" and (day_move > 0 or day_move < -max_day_mv)):
                        continue
                    if not relaxed_fallback:
                        rel_s = (day_move - n_chg_live) if sig == "BUY" else (n_chg_live - day_move)
                        if rel_s < 0.5:
                            continue
                if open_p > 0 and curr_p > 0:
                    open_move = ((curr_p - open_p) / open_p) * 100.0
                    min_open_mv = 0.0 if relaxed_fallback else 0.3
                    max_open_mv = 3.0 if relaxed_fallback else 2.0
                    if (sig == "BUY" and (open_move < min_open_mv or open_move > max_open_mv)) or (sig == "SELL" and (open_move > -min_open_mv or open_move < -max_open_mv)):
                        continue
                if hi > lo and curr_p > 0:
                    dr = hi - lo
                    if (sig == "BUY" and (hi - curr_p) > 0.35 * dr) or (sig == "SELL" and (curr_p - lo) > 0.35 * dr):
                        continue
                try:
                    st15 = check_symbol_supertrend_flip(sym, interval="15m", range_str="5d")
                    if st15 and st15.get("signal") != sig:
                        continue
                    if not relaxed_fallback:
                        st5 = check_symbol_supertrend_flip(sym, interval="5m", range_str="1d")
                        if st5 and st5.get("signal") != sig:
                            continue
                except Exception:
                    pass
                is_buy = (sig == "BUY")
                seen.add(sym)
                added_swing += 1
                selected.append({
                    "symbol": sym,
                    "company_name": sym,
                    "headline": f"{interval_str.upper()} Swing ST Breakout (Score {sw_score}, ADX {sw.get('adx')}, Vol {sw.get('vol_ratio')}x)",
                    "source": f"Swing ST {interval_str.upper()} Scanner",
                    "announced_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
                    "pdf_url": "",
                    "is_fno": sym in NSE_FNO_SYMBOLS,
                    "is_digested": False,
                    "classification": {
                        "direction": "EXPLOSIVE_BULLISH" if is_buy else "SEVERE_BEARISH",
                        "severity": "CRITICAL_RALLY" if is_buy else "CRITICAL_SHOCK",
                        "is_catalyst": True,
                    },
                    "sentiment_analysis": {
                        "score": 8 if is_buy else -8,
                        "rating": f"{'BULLISH' if is_buy else 'BEARISH'} (Swing {sw_score}/100)",
                    },
                    "is_recent": 1,
                    "conviction_score": max(75, sw_score),
                    "criteria_tags": [
                        f"Swing ST {interval_str.upper()} ({sw_score}/100)",
                        f"Supertrend {sig}",
                        f"ADX {sw.get('adx')}",
                        f"Vol {sw.get('vol_ratio')}x",
                        "200 EMA Aligned",
                    ],
                    "rsi": float(sw.get("rsi") or 55.0),
                    "rsi_badge": "Momentum",
                    "ema20": 0.0,
                    "ema50": 0.0,
                    "ema200": float(sw.get("ema200") or 0.0),
                    "supertrend_signal": sig,
                    "vol_ratio": float(sw.get("vol_ratio") or 1.5),
                    "delivery_pct": 55.0,
                    "delivery_status": "Normal",
                    "support_1": float(sw.get("sl_price") or 0.0),
                    "resistance_1": float(sw.get("target_1") or 0.0),
                    "range_pct": 65.0,
                    "current_price": float(sw.get("current_price") or 0.0),
                    "news_ts": now_ist.timestamp(),
                })

        # Cap Swing ST to max 2 fresh-flip slots; if 0 picks exist on a no-flip day,
        # fall back to high-conviction (score >= 72, vol >= 1.8x/2.0x) live-aligned continuations.
        _append_swing_picks("1d", 2, uni, allow_continuation=False)
        if mode == "stock" and len(selected) == 0:
            _append_swing_picks("1d", 1, "all", allow_continuation=False)
        if len(selected) < 2:
            _append_swing_picks("1h", 1, uni, allow_continuation=False)
        if mode == "stock" and len(selected) == 0:
            _append_swing_picks("1h", 1, "all", allow_continuation=False)
        if len(selected) == 0:
            _append_swing_picks("1d", 2, uni, allow_continuation=True)
            if len(selected) < 2:
                _append_swing_picks("1h", 1, uni, allow_continuation=True)
            if mode == "stock" and len(selected) == 0:
                _append_swing_picks("1d", 1, "all", allow_continuation=True)
        if len(selected) == 0:
            _append_swing_picks("1d", 2, uni, relaxed_fallback=True)
            if len(selected) < 2:
                _append_swing_picks("1h", 1, uni, relaxed_fallback=True)
    except Exception as e:
        print(f"[Paper Trading] Swing ST scenario error: {e}")

    # If still < 3 and extra A+ News+Trend picks remain, fill up to 3
    if len(selected) < 3:
        for item in high_quality:
            if len(selected) >= 3:
                break
            sym = (item.get("symbol") or "").strip().upper()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            selected.append(item)

    return selected


def _compute_option_premium(
    spot_price: float,
    strike: float,
    opt_type: str,
    dte_days: Optional[int] = None,
    iv_sigma: float = 0.32,
) -> float:
    """Computes theoretical NSE option premium using Black-Scholes from real spot price."""
    if spot_price <= 0 or strike <= 0:
        return 0.0
    dte = max(1, int(dte_days if dte_days is not None else get_days_to_monthly_expiry()))
    t_years = dte / 365.0
    return round(max(0.05, _bs_option_price(spot_price, strike, t_years, iv_sigma, opt_type)), 2)


def _select_optimal_option_contract(
    symbol: str,
    spot_price: float,
    is_bearish: bool,
    item: Optional[Dict[str, Any]] = None,
    dte_days: Optional[int] = None,
    oc_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Fetches the REAL live NSE Option Chain for `symbol` and evaluates only actual
    listed strikes (1-ITM, ATM, 1-OTM, 2-OTM, 3-OTM) with real NSE LTP > 0.
    Uses real NSE Implied Volatility, Black-Scholes Greeks (Delta, Gamma, Theta),
    IV Percentile, and expected IV Crush % to pick the highest risk-adjusted ROI strike.
    Returns {"unavailable": True} if live NSE option chain has no valid tradable strikes.
    """
    opt_type = "PE" if is_bearish else "CE"
    oc = oc_data if oc_data is not None else fetch_live_nse_option_chain(symbol)
    strikes = oc.get("strikes") or []
    rows_by_strike = oc.get("rows_by_strike") or {}
    if not strikes or not rows_by_strike:
        return {"unavailable": True}

    live_spot = float(oc.get("underlying_value") or spot_price or 0.0)
    if live_spot <= 0:
        return {"unavailable": True}

    expiry_date = oc.get("expiry") or ""
    dte = max(1, int(dte_days if dte_days is not None else get_days_to_monthly_expiry()))
    if expiry_date:
        try:
            exp_dt = datetime.strptime(expiry_date, "%d-%b-%Y").date()
            dte = max(1, (exp_dt - get_ist_now().date()).days)
        except Exception:
            pass

    # Find actual closest ATM index in NSE's listed strikes
    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - live_spot))

    # Catalyst strength drives expected directional move %
    clf = (item or {}).get("classification", {})
    sev = clf.get("severity", "NORMAL")
    direction = clf.get("direction", "MODERATE_BULLISH")
    sent_score = abs(int((item or {}).get("sentiment_analysis", {}).get("score", 5) or 5))
    is_explosive = (
        sev in ("CRITICAL_SHOCK", "CRITICAL_RALLY")
        or direction in ("EXPLOSIVE_BULLISH", "SEVERE_BEARISH")
        or sent_score >= 8
    )

    base_move = 5.0 if is_explosive else 3.2
    iv_info = get_iv_analytics(symbol, live_spot, chosen_be=0.0, avg_abs=base_move)
    hv30_pct = float(iv_info.get("hv30_pct") or 25.0)
    ivp_pct = int(iv_info.get("ivp_pct") or 50)
    iv_status = iv_info.get("status", "MODERATE_IV")
    expected_move_pct = max(base_move, round(hv30_pct * (0.16 if is_explosive else 0.11), 1))
    hold_days = min(2, max(1, dte - 1))
    t_pre = dte / 365.0
    t_post = max(0.5, dte - hold_days) / 365.0
    target_spot = live_spot * (1.0 - expected_move_pct / 100.0) if is_bearish else live_spot * (1.0 + expected_move_pct / 100.0)

    # Offset in NSE strike list: for CE +1 is OTM, -1 is ITM; for PE -1 is OTM, +1 is ITM
    # Backtest-proven tiers only: 1-ITM, ATM, 1-OTM (avoid 2-OTM / 3-OTM low-WR lottery tickets)
    # Slow-volume news (vol_ratio < 1.8x) sticks to 1-ITM / ATM to avoid 1-OTM theta bleed
    sign = -1 if is_bearish else 1
    item_vol_ratio = float((item or {}).get("vol_ratio") or 1.0)
    tier_offsets = [
        ("1-ITM", -sign),
        ("ATM", 0),
    ]
    if item_vol_ratio >= 1.8:
        tier_offsets.append(("1-OTM", sign))

    evaluated = []
    for tier, offset in tier_offsets:
        idx = atm_idx + offset
        if idx < 0 or idx >= len(strikes):
            continue
        k_float = strikes[idx]
        row = rows_by_strike.get(k_float) or {}
        leg = row.get(opt_type) or {}
        real_ltp = float(leg.get("lastPrice") or 0.0)
        if real_ltp <= 0:
            # Skip illiquid/untraded strikes with 0 LTP
            continue
        leg_oi = int(leg.get("openInterest") or 0)
        if leg_oi <= 0:
            continue
        if "totalTradedVolume" in leg and leg.get("totalTradedVolume") is not None and int(leg.get("totalTradedVolume") or 0) <= 0:
            # Only reject 0 volume if the feed actually reported volume on other legs or OI is tiny
            if leg_oi < 50:
                continue
        bid_qty = int(leg.get("bidQty") or 0)
        ask_qty = int(leg.get("askQty") or 0)
        if bid_qty > 0 and ask_qty <= 0:
            # Order-book depth is present and there are buyers with zero sellers
            continue
        ask_px = float(leg.get("askPrice") or 0.0)
        bid_px = float(leg.get("bidprice") or 0.0)
        if ask_px > 0 and bid_px > 0 and ((ask_px - bid_px) / real_ltp) > 0.25:
            # Skip illiquid wide-spread contracts (>25% bid-ask spread)
            continue

        k_disp = int(k_float) if float(k_float).is_integer() else k_float
        nse_iv_pct = float(leg.get("impliedVolatility") or 0.0)
        iv_pct = round(nse_iv_pct if nse_iv_pct > 5.0 else float(iv_info.get("iv_pct") or 32.0), 1)
        pre_iv = max(0.12, iv_pct / 100.0)
        hv30 = max(0.12, hv30_pct / 100.0)
        if ivp_pct >= 70 or iv_status == "EXPENSIVE_IV":
            post_iv = max(hv30, pre_iv * 0.72)
        elif ivp_pct <= 45 or iv_status == "CHEAP_IV":
            post_iv = max(hv30, pre_iv * 0.92)
        else:
            post_iv = max(hv30, pre_iv * 0.82)
        iv_crush_pct = round(max(0.0, (1.0 - post_iv / pre_iv) * 100.0), 1)

        greeks = _bs_option_greeks(live_spot, k_float, t_pre, pre_iv, opt_type)
        abs_delta = abs(greeks["delta"])
        # Skip cheap far-OTM lottery tickets (scale min premium by spot price so ₹50-₹250 F&O stocks aren't blocked)
        min_prem = 2.0 if live_spot < 250.0 else (5.0 if live_spot < 500.0 else 10.0)
        if real_ltp < min_prem or abs_delta < 0.30:
            continue
        theta_pct_day = round((abs(greeks["theta_daily"]) / real_ltp) * 100.0, 2)
        exit_prem = max(0.05, round(_bs_option_price(target_spot, k_float, t_post, post_iv, opt_type), 2))
        expected_roi_pct = round(((exit_prem - real_ltp) / real_ltp) * 100.0, 1)

        delta_penalty = 0.0 if abs_delta >= 0.35 else (0.35 - abs_delta) * 120.0
        crush_penalty = (iv_crush_pct * 0.15) if tier in ("1-OTM", "2-OTM", "3-OTM") and ivp_pct >= 75 and expected_roi_pct < 35 else 0.0
        high_roi_bonus = 15.0 if expected_roi_pct >= 45.0 else (8.0 if expected_roi_pct >= 30.0 else 0.0)

        # Institutional Option-Chain OI Wall & Writer-Unwinding Check
        ce_leg_oi = row.get("CE") or {}
        pe_leg_oi = row.get("PE") or {}
        ce_oi = int(ce_leg_oi.get("openInterest") or 0)
        pe_oi = int(pe_leg_oi.get("openInterest") or 0)
        ce_chg_oi = int(ce_leg_oi.get("changeinOpenInterest") or 0)
        pe_chg_oi = int(pe_leg_oi.get("changeinOpenInterest") or 0)
        oi_adj = 0.0
        oi_wall = False
        if not is_bearish:
            if ce_oi > 0 and pe_oi > 0 and ce_oi > 2.0 * pe_oi and ce_chg_oi >= 0:
                oi_adj -= 25.0  # Institutional Call Wall overhead
                if tier == "1-OTM":
                    oi_wall = True
            elif ce_chg_oi < 0 and pe_chg_oi > 0:
                oi_adj += 10.0  # Call short-covering + Put writing support
        else:
            if pe_oi > 0 and ce_oi > 0 and pe_oi > 2.0 * ce_oi and pe_chg_oi >= 0:
                oi_adj -= 25.0  # Institutional Put Wall support
                if tier == "1-OTM":
                    oi_wall = True
            elif pe_chg_oi < 0 and ce_chg_oi > 0:
                oi_adj += 10.0  # Put short-covering + Call writing pressure

        score = expected_roi_pct + high_roi_bonus + oi_adj - (theta_pct_day * 0.8) - delta_penalty - crush_penalty

        evaluated.append({
            "tier": tier,
            "strike": k_disp,
            "strike_float": k_float,
            "opt_type": opt_type,
            "entry_prem": round(real_ltp, 2),
            "iv_pct": iv_pct,
            "iv_sigma": round(pre_iv, 4),
            "iv_crush_pct": iv_crush_pct,
            "greeks": greeks,
            "theta_pct_day": theta_pct_day,
            "expected_roi_pct": expected_roi_pct,
            "oi": int(leg.get("openInterest") or 0),
            "oi_wall": oi_wall,
            "score": round(score, 2),
        })

    if not evaluated:
        return {"unavailable": True}

    # Never enter an option with negative/zero expected ROI or extreme distorted IV (> 120%)
    valid_ev = [e for e in evaluated if e["expected_roi_pct"] > 0 and e["iv_pct"] <= 120.0]
    if not valid_ev:
        return {"unavailable": True}

    pool = [e for e in valid_ev if not e.get("oi_wall") and e["expected_roi_pct"] >= 15.0]
    if not pool:
        pool = [e for e in valid_ev if not e.get("oi_wall")] or valid_ev
    best = max(pool, key=lambda x: x["score"])
    g = best["greeks"]
    reason = (
        f"NSE Live {best['tier']} ({best['strike']} {opt_type} @ ₹{best['entry_prem']}) | "
        f"Δ {g['delta']}, Γ {g['gamma']}, Θ ₹{g['theta_daily']}/d ({best['theta_pct_day']}%/d) | "
        f"NSE IV {best['iv_pct']}% (IVP {ivp_pct}%, Crush -{best['iv_crush_pct']}%) | {dte} DTE | Est ROI +{best['expected_roi_pct']}%"
    )
    return {
        "unavailable": False,
        "option_type": opt_type,
        "strike": best["strike"],
        "strike_tier": best["tier"],
        "expiry_date": expiry_date,
        "expiry_dte": dte,
        "spot_live": round(live_spot, 2),
        "iv_sigma": best["iv_sigma"],
        "iv_pct": best["iv_pct"],
        "hv30_pct": hv30_pct,
        "ivp_pct": ivp_pct,
        "iv_status": iv_status,
        "iv_crush_pct": best["iv_crush_pct"],
        "entry_prem": best["entry_prem"],
        "delta": g["delta"],
        "gamma": g["gamma"],
        "theta_daily": g["theta_daily"],
        "vega_1pct": g["vega_1pct"],
        "theta_pct_day": best["theta_pct_day"],
        "expected_roi_pct": best["expected_roi_pct"],
        "strike_reason": reason,
    }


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

    # Real-price execution rule (09:30 AM Confirmation):
    # - During 09:15-09:30 opening window: stay PENDING_OPEN until first 15m candle settles
    # - After 09:30 AM: enter OPEN only if price confirms vs 09:15 open (LONG >= open, SHORT <= open);
    #   otherwise stay PENDING_OPEN until confirmed
    # - When market is closed: queue as PENDING_OPEN until 09:30 AM confirmation
    direction = item.get("classification", {}).get("direction", "MODERATE_BULLISH")
    is_bearish = "BEARISH" in direction
    confirmed_dir = (
        (current_price <= open_price * 1.001) if is_bearish else (current_price >= open_price * 0.999)
    ) if open_price > 0 else True

    if market.get("is_open") and not market.get("is_opening_window") and confirmed_dir:
        exec_price = current_price
        status = "OPEN"
        exec_label = f"09:30+ Confirmed @ Live ₹{current_price}"
    elif market.get("is_open"):
        exec_price = current_price
        status = "PENDING_OPEN"
        exec_label = "Waiting for 09:30 AM Confirmation" if market.get("is_opening_window") else f"Waiting Confirmation (LTP ₹{current_price} vs Open ₹{open_price})"
    else:
        exec_price = current_price
        status = "PENDING_OPEN"
        exec_label = "Queued for 09:30 AM Confirmation"

    side = "SHORT" if is_bearish else "LONG"

    extra_fields: Dict[str, Any] = {}
    if mode == "options":
        instrument = "OPTIONS"
        side = "LONG"  # Option Buyer: always BUY CE (bullish) or BUY PE (bearish)
        opt_sel = _select_optimal_option_contract(sym, exec_price, is_bearish, item=item)
        if opt_sel.get("unavailable"):
            return None
        opt_type = opt_sel["option_type"]
        strike = opt_sel["strike"]
        dte = opt_sel["expiry_dte"]
        iv_sigma = opt_sel["iv_sigma"]
        entry_premium = opt_sel["entry_prem"]
        curr_premium = entry_premium
        spot_live = opt_sel.get("spot_live") or exec_price

        lot_size = get_fno_lot_size(sym, spot_live)
        if lot_size <= 0:
            lot_size = max(1, int(round(50000 / spot_live)))
        lots = 1
        quantity = lot_size * lots
        notional_value = round(entry_premium * quantity, 2)
        est_margin = notional_value  # Option buyer pays 100% of premium upfront
        entry_note = f"Bought {strike} {opt_type} ({opt_sel['strike_tier']}) @ NSE LTP ₹{entry_premium}"
        extra_fields = {
            "option_type": opt_type,
            "strike": strike,
            "strike_tier": opt_sel["strike_tier"],
            "expiry_date": opt_sel.get("expiry_date", ""),
            "expiry_dte": dte,
            "price_source": "NSE_LIVE_OC",
            "iv_sigma": iv_sigma,
            "iv_pct": opt_sel["iv_pct"],
            "hv30_pct": opt_sel["hv30_pct"],
            "ivp_pct": opt_sel["ivp_pct"],
            "iv_status": opt_sel["iv_status"],
            "iv_crush_pct": opt_sel["iv_crush_pct"],
            "delta": opt_sel["delta"],
            "gamma": opt_sel["gamma"],
            "theta_daily": opt_sel["theta_daily"],
            "theta_pct_day": opt_sel["theta_pct_day"],
            "vega_1pct": opt_sel["vega_1pct"],
            "expected_roi_pct": opt_sel["expected_roi_pct"],
            "strike_reason": opt_sel["strike_reason"],
            "spot_entry": round(spot_live, 2),
            "spot_current": round(spot_live, 2),
        }
        entry_price_val = entry_premium
        current_price_val = curr_premium
    elif mode == "fno":
        instrument = "FUTURES"
        lot_size = get_fno_lot_size(sym, exec_price)
        if lot_size <= 0:
            lot_size = max(1, int(round(50000 / exec_price)))
        lots = 1
        quantity = lot_size * lots
        notional_value = round(exec_price * quantity, 2)
        est_margin = round(notional_value * 0.20, 2)
        entry_note = f"{'Bought' if side == 'LONG' else 'Shorted'} Futures {exec_label}"
        entry_price_val = round(exec_price, 2)
        current_price_val = round(current_price, 2)
    else:
        instrument = "EQUITY"
        lot_size = 1
        lots = 0
        # Default ₹50,000 allocation per stock (user can freely adjust multiple qty)
        quantity = max(1, int(round(50000 / exec_price)))
        notional_value = round(exec_price * quantity, 2)
        est_margin = notional_value
        entry_note = f"{'Bought' if side == 'LONG' else 'Shorted'} Stock {exec_label}"
        entry_price_val = round(exec_price, 2)
        current_price_val = round(current_price, 2)

    trade_obj = {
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
        "entry_price": entry_price_val,
        "entry_note": entry_note,
        "current_price": current_price_val,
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
        "opened_at": get_ist_now().strftime("%d-%m-%Y %I:%M %p IST") if status == "OPEN" else "",
    }
    trade_obj.update(extra_fields)
    return trade_obj


def _lookup_live_option_leg(oc_data: Dict[str, Any], strike: float, opt_type: str) -> Dict[str, Any]:
    """Looks up the exact live NSE Option Chain leg for (strike, opt_type)."""
    rows = oc_data.get("rows_by_strike") or {}
    row = rows.get(float(strike))
    if row is None:
        for k, v in rows.items():
            if abs(float(k) - float(strike)) < 0.01:
                row = v
                break
    if not row:
        return {}
    return row.get(opt_type) or {}


def _enrich_live_pnl(
    trade: Dict[str, Any],
    live_price_map: Dict[str, Dict[str, float]],
    live_oc_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    t = dict(trade)
    sym = t.get("symbol", "")
    entry = float(t.get("entry_price") or 0.0)
    qty = int(t.get("quantity") or 0)
    side = t.get("side", "LONG")
    margin = float(t.get("est_margin") or 0.0)
    status = t.get("status", "OPEN")

    is_options = t.get("instrument") == "OPTIONS" or t.get("mode") == "options"
    oc_data = (live_oc_map or {}).get(sym) or {}

    if status == "PENDING_OPEN":
        pinfo = live_price_map.get(sym, {})
        if pinfo.get("chart_closes"):
            t["chart_closes"] = pinfo["chart_closes"]
        if is_options:
            leg = _lookup_live_option_leg(oc_data, float(t.get("strike") or 0.0), t.get("option_type", "CE"))
            real_ltp = float(leg.get("lastPrice") or 0.0)
            spot_cmp = float(oc_data.get("underlying_value") or pinfo.get("current_price") or t.get("spot_current") or t.get("spot_entry") or 0.0)
            if spot_cmp > 0:
                t["spot_current"] = round(spot_cmp, 2)
            cmp = round(real_ltp, 2) if real_ltp > 0 else float(t.get("current_price") or entry)
        else:
            cmp = float(pinfo.get("current_price") or t.get("current_price") or entry)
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
        if pinfo.get("chart_closes"):
            t["chart_closes"] = pinfo["chart_closes"]
        if is_options:
            leg = _lookup_live_option_leg(oc_data, float(t.get("strike") or 0.0), t.get("option_type", "CE"))
            real_ltp = float(leg.get("lastPrice") or 0.0)
            spot_cmp = float(oc_data.get("underlying_value") or pinfo.get("current_price") or t.get("spot_current") or t.get("spot_entry") or 0.0)
            if spot_cmp > 0:
                t["spot_current"] = round(spot_cmp, 2)
            # Use ONLY real NSE Option Chain LTP; never overwrite with a guessed BS price
            cmp = round(real_ltp, 2) if real_ltp > 0 else float(t.get("current_price") or entry)
            nse_iv = float(leg.get("impliedVolatility") or 0.0)
            iv_sig = (nse_iv / 100.0) if nse_iv > 5.0 else float(t.get("iv_sigma") or 0.32)
            live_dte = get_days_to_monthly_expiry()
            strike_val = float(t.get("strike") or 0.0)
            opt_t = t.get("option_type", "CE")
            if spot_cmp > 0 and strike_val > 0:
                live_g = _bs_option_greeks(spot_cmp, strike_val, max(1, live_dte) / 365.0, iv_sig, opt_t)
                t["delta"] = live_g["delta"]
                t["gamma"] = live_g["gamma"]
                t["theta_daily"] = live_g["theta_daily"]
                t["vega_1pct"] = live_g["vega_1pct"]
                if nse_iv > 5.0:
                    t["iv_pct"] = round(nse_iv, 1)
        else:
            cmp = float(pinfo.get("current_price") or t.get("current_price") or entry)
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
    Picks top 5 stocks from yesterday & today's news and opens paper trades.
    Once a stock is picked for the current display session (until 08:45 AM IST next
    trading morning), it is strictly LOCKED and NEVER overwritten—if fewer than 5
    stocks were picked initially, new qualifying picks are only appended.
    """
    mode = _normalize_mode(mode)
    now_ist = get_ist_now()
    session_date = _get_display_session_date(now_ist)
    market = get_market_status(now_ist)

    with _PAPER_STORE_LOCK:
        store = _load_paper_store()
        existing_bucket = store.get(mode) or _empty_bucket()
        existing_today: List[Dict[str, Any]] = [
            t for t in existing_bucket.get("trades", [])
            if t.get("trade_date") == session_date
        ]
        if len(existing_today) >= 3:
            return get_paper_portfolio(mode=mode, auto_create=False)

    picks = select_top5_news_stocks(mode=mode, force_refresh=force_refresh)

    # Re-read store inside lock so concurrent threads/modes never overwrite each other
    with _PAPER_STORE_LOCK:
        store = _load_paper_store()
        existing_bucket = store.get(mode) or _empty_bucket()
        existing_today = [
            t for t in existing_bucket.get("trades", [])
            if t.get("trade_date") == session_date
        ]
        if len(existing_today) >= 3:
            return get_paper_portfolio(mode=mode, auto_create=False)

        if not picks and not existing_today:
            store[mode]["trade_date"] = session_date
            store[mode]["trades"] = []
            _save_paper_store(store)
            return {
                "status": "NO_NEWS",
                "mode": mode,
                "market_status": market,
                "message": "No high-conviction catalysts found for yesterday or today.",
                "summary": {},
                "trades": [],
                "closed_trades": existing_bucket.get("closed_trades", []),
            }

        existing_syms = {t.get("symbol") for t in existing_today}
        existing_syms.update(
            t.get("symbol") for t in existing_bucket.get("closed_trades", [])
            if t.get("trade_date") == session_date
        )
        closed_today_count = sum(
            1 for t in existing_bucket.get("closed_trades", [])
            if t.get("trade_date") == session_date
        )
        filtered_picks = [p for p in picks if (p.get("symbol") or "").strip().upper() not in existing_syms]
        slots_needed = max(0, 3 - len(existing_today) - closed_today_count)

        if not filtered_picks or slots_needed <= 0:
            return get_paper_portfolio(mode=mode, auto_create=False)

    symbols = [(p.get("symbol") or "").strip().upper() for p in filtered_picks[:slots_needed]]
    price_map: Dict[str, Dict[str, float]] = {}
    if symbols:
        with ThreadPoolExecutor(max_workers=5) as ex:
            results = list(ex.map(get_open_and_live_price, symbols))
            for sym, info in zip(symbols, results):
                price_map[sym] = info

    with _PAPER_STORE_LOCK:
        store = _load_paper_store()
        existing_bucket = store.get(mode) or _empty_bucket()
        existing_today = [
            t for t in existing_bucket.get("trades", [])
            if t.get("trade_date") == session_date
        ]
        existing_syms = {t.get("symbol") for t in existing_today}
        existing_syms.update(
            t.get("symbol") for t in existing_bucket.get("closed_trades", [])
            if t.get("trade_date") == session_date
        )
        closed_today_count = sum(
            1 for t in existing_bucket.get("closed_trades", [])
            if t.get("trade_date") == session_date
        )
        new_trades: List[Dict[str, Any]] = list(existing_today)
        for item in filtered_picks:
            if len(new_trades) + closed_today_count >= 3:
                break
            sym = (item.get("symbol") or "").strip().upper()
            if not sym or sym in existing_syms:
                continue
            built = _build_trade_from_catalyst(item, price_map.get(sym, {}), session_date, mode=mode, market=market)
            if built:
                new_trades.append(built)
                existing_syms.add(sym)

        store[mode]["trade_date"] = session_date
        store[mode]["trades"] = new_trades
        _save_paper_store(store)

    return get_paper_portfolio(mode=mode, auto_create=False)


def get_paper_portfolio(
    mode: str = "fno",
    auto_create: bool = True,
    refresh_live: bool = True,
    today_only: bool = True,
) -> Dict[str, Any]:
    """Returns the paper trading portfolio with live MTM P&L for the requested mode ('fno', 'options', or 'stock')."""
    mode = _normalize_mode(mode)
    now_ist = get_ist_now()
    session_date = _get_display_session_date(now_ist)
    market = get_market_status(now_ist)
    store = _load_paper_store()
    bucket = store.get(mode) or _empty_bucket()

    before_1445 = (now_ist.hour * 60 + now_ist.minute) <= (14 * 60 + 45)
    has_today_closed = any(t.get("trade_date") == session_date for t in bucket.get("closed_trades", []))
    if auto_create and (
        bucket.get("trade_date") != session_date
        or (not bucket.get("trades") and before_1445 and not has_today_closed)
    ):
        return auto_pick_and_buy_top5(mode=mode, force_refresh=False)

    trades = bucket.get("trades", [])
    closed_trades = bucket.get("closed_trades", [])

    active_symbols = list({t["symbol"] for t in trades if t.get("status") in ("OPEN", "PENDING_OPEN")})
    live_map: Dict[str, Dict[str, float]] = {}
    live_oc_map: Dict[str, Dict[str, Any]] = {}

    if refresh_live and active_symbols:
        # Pre-warm price cache with a single Upstox batch call during market hours
        if market.get("is_open"):
            try:
                from upstox_client import get_access_token, get_batch_quotes
                if get_access_token():
                    u_batch = get_batch_quotes(active_symbols)
                    now_warm = time.time()
                    with _CACHE_LOCK:
                        for sym, uq in u_batch.items():
                            if float(uq.get("current_price") or 0.0) > 0:
                                _PRICE_CACHE[sym] = (now_warm, {
                                    "open_price": uq["open_price"],
                                    "current_price": uq["current_price"],
                                    "prev_close": uq["prev_close"],
                                    "chart_closes": [],
                                })
            except Exception:
                pass
        with ThreadPoolExecutor(max_workers=5) as ex:
            results = list(ex.map(get_open_and_live_price, active_symbols))
            for sym, info in zip(active_symbols, results):
                live_map[sym] = info
        if mode == "options":
            with ThreadPoolExecutor(max_workers=5) as ex:
                oc_results = list(ex.map(_get_cached_option_chain, active_symbols))
                for sym, oc_info in zip(active_symbols, oc_results):
                    live_oc_map[sym] = oc_info

    # After 09:30 AM IST (once 15-min opening range settles), activate PENDING_OPEN trades
    # ONLY if price confirms vs 09:15 open (LONG/CE >= open, SHORT/PE <= open).
    if refresh_live and market.get("is_open") and not market.get("is_opening_window"):
        with _PAPER_STORE_LOCK:
            store = _load_paper_store()
            bucket = store.get(mode) or _empty_bucket()
            trades = bucket.get("trades", [])
            closed_trades = bucket.get("closed_trades", [])
            activated = False
            for t in trades:
                if t.get("status") == "PENDING_OPEN":
                    pinfo = live_map.get(t["symbol"], {})
                    real_open = pinfo.get("open_price") or pinfo.get("current_price") or t.get("spot_entry") or t.get("entry_price") or 0.0
                    real_live = pinfo.get("current_price") or real_open
                    is_bear = (t.get("option_type") == "PE") if mode == "options" else (t.get("side") == "SHORT")
                    chase_tol = 0.020 if mode == "options" else 0.010
                    if real_open > 0:
                        if is_bear:
                            in_dir = real_live <= real_open * 1.001
                            not_chased = real_live >= real_open * (1.0 - chase_tol)
                        else:
                            in_dir = real_live >= real_open * 0.999
                            not_chased = real_live <= real_open * (1.0 + chase_tol)
                        confirmed = in_dir and not_chased
                    else:
                        in_dir, not_chased, confirmed = True, True, True
                    if not confirmed:
                        if not not_chased:
                            t["entry_note"] = f"Waiting Pullback — Extended (LTP ₹{real_live} vs Open ₹{real_open})"
                        else:
                            t["entry_note"] = f"Waiting Confirmation (LTP ₹{real_live} vs Open ₹{real_open})"
                        continue
                    exec_spot = real_live
                    if exec_spot > 0:
                        if mode == "options":
                            oc_info = live_oc_map.get(t["symbol"]) or _get_cached_option_chain(t["symbol"])
                            opt_sel = _select_optimal_option_contract(t["symbol"], exec_spot, is_bear, oc_data=oc_info)
                            if opt_sel.get("unavailable"):
                                continue
                            opt_type = opt_sel["option_type"]
                            strike = opt_sel["strike"]
                            dte = opt_sel["expiry_dte"]
                            iv_sigma = opt_sel["iv_sigma"]
                            entry_prem = opt_sel["entry_prem"]
                            t["strike"] = strike
                            t["strike_tier"] = opt_sel["strike_tier"]
                            t["expiry_date"] = opt_sel.get("expiry_date", "")
                            t["expiry_dte"] = dte
                            t["price_source"] = "NSE_LIVE_OC"
                            t["iv_sigma"] = iv_sigma
                            t["iv_pct"] = opt_sel["iv_pct"]
                            t["ivp_pct"] = opt_sel["ivp_pct"]
                            t["iv_crush_pct"] = opt_sel["iv_crush_pct"]
                            t["delta"] = opt_sel["delta"]
                            t["gamma"] = opt_sel["gamma"]
                            t["theta_daily"] = opt_sel["theta_daily"]
                            t["theta_pct_day"] = opt_sel["theta_pct_day"]
                            t["expected_roi_pct"] = opt_sel["expected_roi_pct"]
                            t["strike_reason"] = opt_sel["strike_reason"]
                            t["spot_entry"] = round(float(opt_sel.get("spot_live") or exec_spot), 2)
                            t["spot_current"] = round(float(opt_sel.get("spot_live") or real_live), 2)
                            t["entry_price"] = entry_prem
                            t["current_price"] = entry_prem
                            t["entry_note"] = f"09:30+ Confirmed: {strike} {opt_type} ({opt_sel['strike_tier']}) @ NSE LTP ₹{entry_prem}"
                        else:
                            t["entry_price"] = round(float(exec_spot), 2)
                            t["current_price"] = round(float(real_live), 2)
                            t["entry_note"] = f"09:30+ Confirmed @ ₹{round(float(exec_spot), 2)} (Open ₹{round(float(real_open), 2)})"
                        t["trade_date"] = session_date
                        t["status"] = "OPEN"
                        t["opened_at"] = now_ist.strftime("%d-%m-%Y %I:%M %p IST")
                        t["notional_value"] = round(t["entry_price"] * int(t.get("quantity") or 0), 2)
                        t["est_margin"] = round(t["notional_value"] * (0.20 if mode == "fno" else 1.0), 2)
                        activated = True
            if activated:
                store[mode]["trade_date"] = session_date
                store[mode]["trades"] = trades
                _save_paper_store(store)

        # Expire unconfirmed morning PENDING_OPEN picks after 11:30 AM IST so they don't trigger late-day traps
        if now_ist.hour > 11 or (now_ist.hour == 11 and now_ist.minute >= 30):
            still_pending = [t for t in trades if t.get("status") == "PENDING_OPEN"]
            if still_pending:
                with _PAPER_STORE_LOCK:
                    latest_store = _load_paper_store()
                    latest_bucket = latest_store.get(mode) or _empty_bucket()
                    if latest_bucket.get("trade_date") == session_date:
                        kept = [t for t in latest_bucket.get("trades", []) if t.get("status") != "PENDING_OPEN"]
                        latest_bucket["trades"] = kept
                        latest_store[mode] = latest_bucket
                        _save_paper_store(latest_store)
                        trades = kept

    enriched_trades = [_enrich_live_pnl(t, live_map, live_oc_map=live_oc_map) for t in trades]

    # Auto Stop-Loss, Trailing Profit Lock, Wrong-Direction Trend Exit, Target & EOD Square-Off
    if refresh_live and market.get("is_open"):
        if mode == "options":
            sl_pct, tgt_pct = -18.0, 40.0
        elif mode == "fno":
            sl_pct, tgt_pct = -0.8, 2.5
        else:
            sl_pct, tgt_pct = -2.0, 3.5
        is_eod_squareoff_window = (mode in ("fno", "options", "stock") and now_ist.hour == 15 and now_ist.minute >= 20)
        nifty_live = get_open_and_live_price("^NSEI") if (mode in ("fno", "options") and active_symbols) else {}
        nifty_open = float(nifty_live.get("open_price") or 0.0)
        nifty_cmp = float(nifty_live.get("current_price") or 0.0)
        nifty_open_chg = ((nifty_cmp - nifty_open) / nifty_open * 100.0) if (nifty_open > 0 and nifty_cmp > 0) else 0.0
        auto_closed_any = False
        peak_updated_any = False
        price_updated_any = False

        # Pre-fetch 5m Supertrend in parallel for OPEN trades that qualify for direction-change or profit-reversal exit
        st5_map: Dict[str, Any] = {}
        st5_needed = []
        if now_ist.hour > 9 or (now_ist.hour == 9 and now_ist.minute >= 30):
            for idx, et in enumerate(enriched_trades):
                if et.get("status") != "OPEN":
                    continue
                p_pct_chk = float(et.get("pnl_pct") or 0.0)
                red_chk = -5.0 if mode == "options" else (-0.35 if mode == "fno" else -0.5)
                prof_chk = 5.0 if mode == "options" else 0.30
                if p_pct_chk <= red_chk or p_pct_chk >= prof_chk:
                    s_chk = trades[idx].get("symbol", "")
                    if s_chk and s_chk not in st5_needed:
                        st5_needed.append(s_chk)
        if st5_needed:
            try:
                from supertrend_scanner import check_symbol_supertrend_flip
                with ThreadPoolExecutor(max_workers=min(5, len(st5_needed))) as ex:
                    for s_k, st_v in zip(st5_needed, ex.map(lambda x: check_symbol_supertrend_flip(x, interval="5m", range_str="1d"), st5_needed)):
                        st5_map[s_k] = st_v
            except Exception:
                pass

        for idx, et in enumerate(enriched_trades):
            if et.get("status") != "OPEN":
                continue
            orig = trades[idx]
            live_px = float(et.get("current_price") or 0.0)
            if live_px > 0 and round(live_px, 2) != round(float(orig.get("current_price") or 0.0), 2):
                orig["current_price"] = round(live_px, 2)
                if et.get("spot_current"):
                    orig["spot_current"] = et["spot_current"]
                price_updated_any = True
            p_pct = float(et.get("pnl_pct") or 0.0)
            prev_peak = float(orig.get("peak_pnl_pct") or p_pct)
            peak_pct = max(prev_peak, p_pct)
            if peak_pct > float(orig.get("peak_pnl_pct") or -999.0):
                orig["peak_pnl_pct"] = round(peak_pct, 2)
                et["peak_pnl_pct"] = orig["peak_pnl_pct"]
                peak_updated_any = True

            # Mode-specific standalone trailing profit lock (with breakeven + 50% giveback protection)
            eff_sl = sl_pct
            exit_tag = "AUTO_SL"
            if mode == "options":
                if peak_pct >= 30.0:
                    eff_sl = peak_pct - 6.0
                    exit_tag = "AUTO_TRAIL_STOP"
                elif peak_pct >= 15.0:
                    eff_sl = max(10.0, peak_pct * 0.5)
                    exit_tag = "AUTO_TRAIL_STOP"
                elif peak_pct >= 10.0:
                    eff_sl = 1.0
                    exit_tag = "AUTO_TRAIL_STOP"
            elif mode == "fno":
                if peak_pct >= 1.2:
                    eff_sl = max(peak_pct * 0.5, peak_pct - 0.4)
                    exit_tag = "AUTO_TRAIL_STOP"
                elif peak_pct >= 0.8:
                    eff_sl = peak_pct * 0.5
                    exit_tag = "AUTO_TRAIL_STOP"
                elif peak_pct >= 0.5:
                    eff_sl = 0.05
                    exit_tag = "AUTO_TRAIL_STOP"
            else:
                if peak_pct >= 2.0:
                    eff_sl = max(peak_pct * 0.5, peak_pct - 0.7)
                    exit_tag = "AUTO_TRAIL_STOP"
                elif peak_pct >= 1.2:
                    eff_sl = max(0.4, peak_pct * 0.5)
                    exit_tag = "AUTO_TRAIL_STOP"
                elif peak_pct >= 0.7:
                    eff_sl = 0.05
                    exit_tag = "AUTO_TRAIL_STOP"

            spot_sl_hit = False
            trend_exit_hit = False
            if mode == "options":
                se = float(orig.get("spot_entry") or 0.0)
                sc = float(et.get("spot_current") or 0.0)
                if se > 0 and sc > 0:
                    smove = ((sc - se) / se) * 100.0
                    is_pe = (orig.get("option_type") == "PE")
                    if (not is_pe and smove <= -2.0) or (is_pe and smove >= 2.0):
                        spot_sl_hit = True
            # Early wrong-direction exit for F&O/Options: if trade is red and broke open against NIFTY trend
            if mode in ("fno", "options") and not (now_ist.hour == 9 and now_ist.minute < 45):
                sym_p = live_map.get(orig.get("symbol", ""), {})
                s_open = float(sym_p.get("open_price") or 0.0)
                s_cmp = float(sym_p.get("current_price") or 0.0)
                is_bear_trade = (orig.get("option_type") == "PE") if mode == "options" else (orig.get("side") == "SHORT")
                if s_open > 0 and s_cmp > 0 and p_pct <= (-0.8 if mode == "fno" else -10.0):
                    if (not is_bear_trade and s_cmp < s_open * 0.996 and nifty_open_chg <= -0.20) or (
                        is_bear_trade and s_cmp > s_open * 1.004 and nifty_open_chg >= 0.20
                    ):
                        trend_exit_hit = True

            # Red-trade 5m Supertrend direction-change guard (after 09:30 AM): cut losing trades immediately on 5m reversal
            red_thresh = -5.0 if mode == "options" else (-0.35 if mode == "fno" else -0.5)
            if not trend_exit_hit and p_pct <= red_thresh and (now_ist.hour > 9 or (now_ist.hour == 9 and now_ist.minute >= 30)):
                st5_red = st5_map.get(orig.get("symbol", ""))
                if st5_red:
                    sig5_red = st5_red.get("signal", "")
                    is_bear_trade = (orig.get("option_type") == "PE") if mode == "options" else (orig.get("side") == "SHORT")
                    if (not is_bear_trade and sig5_red == "SELL") or (is_bear_trade and sig5_red == "BUY"):
                        trend_exit_hit = True

            # Profit-Reversal Exit: ride strength while 5m trend holds; as soon as 5m Supertrend turns against
            # a profitable trade, exit immediately and lock profit instead of waiting for 3:20 PM.
            profit_reversal_hit = False
            is_in_profit = (p_pct >= 5.0) if mode == "options" else (p_pct >= 0.30)
            if is_in_profit and (now_ist.hour > 9 or (now_ist.hour == 9 and now_ist.minute >= 30)):
                st5 = st5_map.get(orig.get("symbol", ""))
                if st5:
                    sig5 = st5.get("signal", "")
                    is_bear_trade = (orig.get("option_type") == "PE") if mode == "options" else (orig.get("side") == "SHORT")
                    if (not is_bear_trade and sig5 == "SELL") or (is_bear_trade and sig5 == "BUY"):
                        profit_reversal_hit = True

            # 60-minute Stale-Trade Time-Stop: if a momentum trade fails to reach +0.4% (+5.0% for options)
            # within 60 minutes of entry, exit early instead of holding dead chop until SL or EOD.
            time_stop_hit = False
            created_str = str(orig.get("opened_at") or orig.get("created_at") or "").replace(" IST", "").strip()
            if created_str:
                try:
                    entry_dt = datetime.strptime(created_str, "%d-%m-%Y %I:%M %p")
                    held_mins = (now_ist.replace(tzinfo=None) - entry_dt).total_seconds() / 60.0
                    min_peak_req = 5.0 if mode == "options" else 0.4
                    if held_mins >= 60.0 and peak_pct < min_peak_req:
                        time_stop_hit = True
                except Exception:
                    pass

            # Square off all intraday positions at 15:20 IST so no F&O/Options/Stock trades are left open overnight
            eod_close_needed = is_eod_squareoff_window

            if eod_close_needed or p_pct <= eff_sl or p_pct >= tgt_pct or spot_sl_hit or trend_exit_hit or profit_reversal_hit or time_stop_hit:
                exit_px = float(et.get("current_price") or orig.get("entry_price") or 0.0)
                orig["status"] = "CLOSED"
                orig["exit_price"] = round(exit_px, 2)
                orig["current_price"] = round(exit_px, 2)
                orig["realized_pnl"] = float(et.get("pnl") or 0.0)
                if p_pct >= tgt_pct:
                    orig["exit_reason"] = "AUTO_TARGET"
                elif profit_reversal_hit:
                    orig["exit_reason"] = "AUTO_PROFIT_REVERSAL"
                elif p_pct <= eff_sl:
                    orig["exit_reason"] = exit_tag
                elif spot_sl_hit:
                    orig["exit_reason"] = "AUTO_SPOT_SL"
                elif trend_exit_hit:
                    orig["exit_reason"] = "AUTO_TREND_EXIT"
                elif time_stop_hit:
                    orig["exit_reason"] = "AUTO_TIME_STOP"
                else:
                    orig["exit_reason"] = "AUTO_EOD_SQUAREOFF"
                orig["closed_at"] = now_ist.strftime("%d-%m-%Y %I:%M %p IST")
                closed_trades.append(dict(orig))
                et.update(orig)
                et["pnl"] = orig["realized_pnl"]
                auto_closed_any = True
        if auto_closed_any or peak_updated_any or price_updated_any:
            with _PAPER_STORE_LOCK:
                latest_store = _load_paper_store()
                latest_store[mode]["trades"] = trades
                latest_store[mode]["closed_trades"] = closed_trades
                _save_paper_store(latest_store)
    elif refresh_live and enriched_trades:
        # After market close (or past 15:20 IST / prior session), persist closing prices AND square off any leftover OPEN intraday trades
        price_updated_any = False
        auto_closed_any = False
        today_cal_str = now_ist.strftime("%Y-%m-%d")
        past_eod_cutoff = (now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 20))
        for idx, et in enumerate(enriched_trades):
            if et.get("status") != "OPEN":
                continue
            orig = trades[idx]
            live_px = float(et.get("current_price") or 0.0)
            if live_px > 0 and round(live_px, 2) != round(float(orig.get("current_price") or 0.0), 2):
                orig["current_price"] = round(live_px, 2)
                if et.get("spot_current"):
                    orig["spot_current"] = et["spot_current"]
                price_updated_any = True
            t_date = str(orig.get("trade_date") or "")
            if past_eod_cutoff or (t_date and t_date < today_cal_str):
                exit_px = float(et.get("current_price") or orig.get("current_price") or orig.get("entry_price") or 0.0)
                orig["status"] = "CLOSED"
                orig["exit_price"] = round(exit_px, 2)
                orig["current_price"] = round(exit_px, 2)
                orig["realized_pnl"] = float(et.get("pnl") or 0.0)
                orig["exit_reason"] = "AUTO_EOD_SQUAREOFF"
                orig["closed_at"] = now_ist.strftime("%d-%m-%Y %I:%M %p IST")
                closed_trades.append(dict(orig))
                et.update(orig)
                et["pnl"] = orig["realized_pnl"]
                auto_closed_any = True
        if price_updated_any or auto_closed_any:
            with _PAPER_STORE_LOCK:
                latest_store = _load_paper_store()
                latest_store[mode]["trades"] = trades
                latest_store[mode]["closed_trades"] = closed_trades
                _save_paper_store(latest_store)

    # Deduplicate closed_trades by id and compute Realized/Total P&L strictly for today's session_date
    seen_closed_ids = set()
    deduped_closed = []
    for t in closed_trades:
        tid = t.get("id")
        if tid and tid in seen_closed_ids:
            continue
        if tid:
            seen_closed_ids.add(tid)
        deduped_closed.append(t)

    # Default to Today's trades for clean Today Profit & Loss visibility
    view_trades = [t for t in enriched_trades if t.get("trade_date") == session_date] if today_only else enriched_trades
    enriched_closed = [_enrich_live_pnl(t, {}) for t in deduped_closed]
    today_closed = [t for t in enriched_closed if t.get("trade_date") == session_date]

    unrealized_pnl = round(sum(t["pnl"] for t in view_trades if t.get("status") == "OPEN"), 2)
    realized_pnl = round(sum(t["pnl"] for t in today_closed), 2)
    total_pnl = round(unrealized_pnl + realized_pnl, 2)
    total_margin = round(sum(t.get("est_margin", 0.0) for t in view_trades if t.get("status") in ("OPEN", "PENDING_OPEN")), 2)
    total_notional = round(sum(t.get("notional_value", 0.0) for t in view_trades if t.get("status") in ("OPEN", "PENDING_OPEN")), 2)
    # Include closed margin from today if all today's trades are closed so ROI% stays meaningful
    today_closed_margin = round(sum(t.get("est_margin", 0.0) for t in today_closed), 2)
    roi_denom = total_margin if total_margin > 0 else today_closed_margin
    margin_roi_pct = round((total_pnl / roi_denom) * 100, 2) if roi_denom > 0 else 0.0

    wins = sum(1 for t in view_trades if t.get("status") != "PENDING_OPEN" and t["pnl"] > 0)
    losses = sum(1 for t in view_trades if t.get("status") != "PENDING_OPEN" and t["pnl"] < 0)

    if refresh_live:
        _sync_history_if_needed(mode, enriched_trades + enriched_closed, force=False)

    return {
        "status": "OK",
        "mode": mode,
        "market_status": market,
        "trade_date": session_date,
        "updated_at": now_ist.strftime("%d-%m-%Y %I:%M:%S %p IST"),
        "summary": {
            "active_count": sum(1 for t in view_trades if t.get("status") == "OPEN"),
            "pending_count": sum(1 for t in view_trades if t.get("status") == "PENDING_OPEN"),
            "total_count": len(view_trades),
            "unrealized_pnl": unrealized_pnl,
            "realized_pnl": realized_pnl,
            "total_pnl": total_pnl,
            "total_margin": total_margin,
            "total_notional": total_notional,
            "margin_roi_pct": margin_roi_pct,
            "wins": wins,
            "losses": losses,
        },
        "trades": view_trades,
        "closed_trades": today_closed[::-1],
    }


def update_paper_trade_qty(
    trade_id: str,
    mode: str = "fno",
    lots: Optional[int] = None,
    quantity: Optional[int] = None,
) -> Dict[str, Any]:
    mode = _normalize_mode(mode)
    with _PAPER_STORE_LOCK:
        store = _load_paper_store()
        bucket = store.get(mode) or _empty_bucket()
        updated = False

        for t in bucket.get("trades", []):
            if t.get("id") == trade_id and t.get("status") in ("OPEN", "PENDING_OPEN"):
                if mode in ("fno", "options"):
                    new_lots = max(1, min(50, int(lots if lots is not None else t.get("lots", 1))))
                    t["lots"] = new_lots
                    t["quantity"] = int(t.get("lot_size", 1)) * new_lots
                    t["notional_value"] = round(float(t.get("entry_price", 0.0)) * t["quantity"], 2)
                    t["est_margin"] = round(t["notional_value"] * (0.20 if mode == "fno" else 1.0), 2)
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
            _sync_history_if_needed(mode, bucket.get("trades", []), force=True)
    return get_paper_portfolio(mode=mode, auto_create=False)


def close_paper_trade(trade_id: str, mode: str = "fno") -> Dict[str, Any]:
    mode = _normalize_mode(mode)
    with _PAPER_STORE_LOCK:
        store = _load_paper_store()
        bucket = store.get(mode) or _empty_bucket()

        for idx, t in enumerate(bucket.get("trades", [])):
            if t.get("id") == trade_id and t.get("status") in ("OPEN", "PENDING_OPEN"):
                if t.get("status") == "PENDING_OPEN":
                    bucket["trades"].pop(idx)
                    break
                if mode == "options" or t.get("instrument") == "OPTIONS":
                    oc_info = _get_cached_option_chain(t["symbol"], expiry=t.get("expiry_date") or None)
                    leg = _lookup_live_option_leg(oc_info, float(t.get("strike") or 0.0), t.get("option_type", "CE"))
                    real_ltp = float(leg.get("lastPrice") or 0.0)
                    if oc_info.get("underlying_value"):
                        t["spot_current"] = round(float(oc_info["underlying_value"]), 2)
                    exit_price = round(real_ltp, 2) if real_ltp > 0 else float(t.get("current_price") or t.get("entry_price") or 0.0)
                else:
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
        _sync_history_if_needed(mode, bucket.get("trades", []) + bucket.get("closed_trades", []), force=True)
    return get_paper_portfolio(mode=mode, auto_create=False)


def reset_paper_portfolio(mode: str = "fno") -> Dict[str, Any]:
    mode = _normalize_mode(mode)
    with _PAPER_STORE_LOCK:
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
    session_date = _get_display_session_date(now_ist)
    store = _load_paper_store()
    for m in ("fno", "options", "stock"):
        bucket = store.get(m) or _empty_bucket()
        if bucket.get("trade_date") != session_date:
            try:
                auto_pick_and_buy_top5(mode=m, force_refresh=True)
                print(f"[Paper Trading] Pre-market rescan queued Top 5 {m.upper()} picks for {session_date} 09:15 AM open.")
            except Exception as e:
                print(f"[Paper Trading] Pre-market rescan error for {m}: {e}")


_LAST_EMPTY_ATTEMPT_TS: Dict[str, float] = {}


def ensure_opening_paper_trades_for_today() -> None:
    """
    Called by background_worker from 09:15 AM IST onwards on market days.
    Activates any PENDING_OPEN trades or opens today's Top 5 F&O and Top 5 Stock
    paper trades at real market open/live prices.
    """
    now_ist = get_ist_now()
    market = get_market_status(now_ist)
    mins = now_ist.hour * 60 + now_ist.minute
    if not market.get("is_open") or mins > (14 * 60 + 45):
        return
    session_date = _get_display_session_date(now_ist)
    store = _load_paper_store()
    now_ts = time.time()
    for m in ("fno", "options", "stock"):
        bucket = store.get(m) or _empty_bucket()
        today_open = [t for t in bucket.get("trades", []) if t.get("trade_date") == session_date]
        today_closed = [t for t in bucket.get("closed_trades", []) if t.get("trade_date") == session_date]
        has_pending_today = any(t.get("status") == "PENDING_OPEN" for t in today_open)
        total_today = len(today_open) + len(today_closed)
        if has_pending_today:
            get_paper_portfolio(mode=m, auto_create=False)
        elif bucket.get("trade_date") != session_date or (not today_open and total_today < 3):
            if now_ts - float(_LAST_EMPTY_ATTEMPT_TS.get(m, 0.0)) < 300:
                continue
            try:
                res = auto_pick_and_buy_top5(mode=m, force_refresh=False)
                if not res.get("trades"):
                    _LAST_EMPTY_ATTEMPT_TS[m] = now_ts
                print(f"[Paper Trading] Auto-entered Top 3 {m.upper()} trades ({session_date}).")
            except Exception as e:
                _LAST_EMPTY_ATTEMPT_TS[m] = now_ts
                print(f"[Paper Trading] Auto-entry error for {m}: {e}")


_LAST_INTRADAY_SCAN_TS = 0.0


def scan_intraday_breaking_paper_trades(max_extra_per_day: int = 3) -> None:
    """
    Runs during live market hours (09:20 AM - 15:15 PM IST) every ~5 minutes.
    If very bullish (EXPLOSIVE_BULLISH / score >= 8) or very bearish (SEVERE_BEARISH / score <= -8)
    breaking news arrives mid-day, appends up to `max_extra_per_day` (2-3) extra stocks at real live LTP
    WITHOUT ever overwriting the initial 5 trades.
    """
    global _LAST_INTRADAY_SCAN_TS
    now_ts = time.time()
    if now_ts - _LAST_INTRADAY_SCAN_TS < 60:
        return

    now_ist = get_ist_now()
    market = get_market_status(now_ist)
    if not market.get("is_open") or market.get("is_opening_window"):
        return
    # Stop adding new intraday positions in the last 15 mins (after 15:15 PM)
    if now_ist.hour == 15 and now_ist.minute > 15:
        return

    _LAST_INTRADAY_SCAN_TS = now_ts
    session_date = _get_display_session_date(now_ist)
    today_open_dt = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    store = _load_paper_store()

    for m in ("fno", "options", "stock"):
        bucket = store.get(m) or _empty_bucket()
        if bucket.get("trade_date") != session_date:
            continue

        existing_trades = bucket.get("trades", [])
        intraday_open = sum(1 for t in existing_trades if t.get("is_intraday_add") and t.get("status") == "OPEN")
        intraday_total = sum(1 for t in existing_trades if t.get("is_intraday_add")) + sum(
            1 for t in bucket.get("closed_trades", [])
            if t.get("trade_date") == session_date and t.get("is_intraday_add")
        )
        remaining_slots = min(max_extra_per_day - intraday_open, 6 - intraday_total)
        if remaining_slots <= 0:
            continue

        existing_syms = {t.get("symbol") for t in existing_trades}
        existing_syms.update(
            t.get("symbol") for t in bucket.get("closed_trades", [])
            if t.get("trade_date") == session_date
        )
        if m in ("fno", "options"):
            raw_pool = get_high_impact_news_catalysts(force_refresh=False, include_case_studies=False)
            pool = [
                c for c in raw_pool
                if c.get("is_fno")
                and not c.get("is_case_study")
                and (c.get("symbol") or "").strip().upper() in NSE_FNO_SYMBOLS
            ]
        else:
            raw_eq = _scan_all_equity_news_candidates()
            pool = [c for c in raw_eq if (c.get("symbol") or "").strip().upper() not in NSE_FNO_SYMBOLS]

        nifty_regime = _get_nifty_regime()
        yesterday_start = (now_ist - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        strong_candidates: List[Dict[str, Any]] = []
        for c in pool:
            sym = (c.get("symbol") or "").strip().upper()
            if not sym or sym in existing_syms:
                continue
            if _is_non_catalyst_headline(c.get("headline") or ""):
                continue
            clf = c.get("classification", {})
            sev = clf.get("severity", "NORMAL")
            direction = clf.get("direction", "NEUTRAL")
            is_bearish = "BEARISH" in direction
            if m == "stock" and is_bearish:
                continue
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
            src_upper = (c.get("source") or "").upper()
            is_official = ("NSE" in src_upper or "BSE" in src_upper)
            if nifty_regime == "BULLISH" and is_bearish and not (is_official and sev == "CRITICAL_SHOCK"):
                continue
            if nifty_regime == "BEARISH" and (not is_bearish) and not (is_official and sev == "CRITICAL_RALLY"):
                continue
            strong_candidates.append(c)

        chosen: List[Dict[str, Any]] = []
        price_map: Dict[str, Dict[str, float]] = {}
        if strong_candidates:
            strong_candidates.sort(
                key=lambda x: abs(int(x.get("sentiment_analysis", {}).get("score", 0) or 0)),
                reverse=True,
            )
            # Validate top candidates against chart technicals + chasing guard before entering
            for cand in strong_candidates[:6]:
                if len(chosen) >= remaining_slots:
                    break
                sym = (cand.get("symbol") or "").strip().upper()
                tech = get_stock_technicals(sym)
                meta_sc = _score_stock_with_chart(cand, tech, yesterday_start, nifty_regime=nifty_regime)
                tags = meta_sc.get("criteria_tags") or []
                if meta_sc.get("conviction_score", 0) < 72:
                    continue
                if "Below 50/200 EMA ⚠️" in tags or "Above 50/200 EMA ⚠️" in tags:
                    continue
                if not any(t.startswith("Supertrend ") or t.startswith("EMA 20/50/200") for t in tags):
                    continue
                pinfo = get_open_and_live_price(sym)
                prev_c = float(pinfo.get("prev_close") or 0.0)
                curr_p = float(pinfo.get("current_price") or 0.0)
                if m == "stock" and float(curr_p or meta_sc.get("current_price") or 0.0) < 25.0:
                    continue
                is_bear = "BEARISH" in (cand.get("classification") or {}).get("direction", "")
                if prev_c > 0 and curr_p > 0:
                    day_move = ((curr_p - prev_c) / prev_c) * 100.0
                    if (not is_bear and day_move > 4.0) or (is_bear and day_move < -4.0):
                        continue
                enriched_cand = dict(cand)
                enriched_cand.update(meta_sc)
                chosen.append(enriched_cand)
                price_map[sym] = pinfo

        if not chosen and m in ("fno", "options", "stock"):
            # Primary Real-Time Shockwave (when Upstox is connected): scans ALL F&O or Cash stocks in 1-4 batch calls
            try:
                from upstox_client import get_access_token, get_all_nse_eq_symbols, get_batch_quotes
                if get_access_token():
                    if m == "stock":
                        scan_syms = [s for s in get_all_nse_eq_symbols() if s not in NSE_FNO_SYMBOLS and s not in existing_syms]
                    else:
                        scan_syms = [s for s in NSE_FNO_SYMBOLS if s not in existing_syms]
                    quotes = get_batch_quotes(scan_syms)
                    movers = []
                    for sym, q in quotes.items():
                        chg = float(q.get("day_chg_pct") or 0.0)
                        cp = float(q.get("current_price") or 0.0)
                        op = float(q.get("open_price") or 0.0)
                        hi = float(q.get("high") or 0.0)
                        lo = float(q.get("low") or 0.0)
                        if cp <= 0 or (m == "stock" and cp < 50.0):
                            continue
                        # Skip circuit-locked / zero-liquidity stocks (UC with 0 sellers or LC with 0 buyers)
                        if hi > 0 and lo > 0 and hi == lo and cp == hi:
                            continue
                        uc_lim = float(q.get("upper_circuit") or 0.0)
                        lc_lim = float(q.get("lower_circuit") or 0.0)
                        tbq = int(q.get("total_buy_qty") or 0)
                        tsq = int(q.get("total_sell_qty") or 0)
                        if chg > 0 and ((uc_lim > 0 and cp >= uc_lim) or (tbq > 0 and tsq <= 0)):
                            continue
                        if chg < 0 and ((lc_lim > 0 and cp <= lc_lim) or (tsq > 0 and tbq <= 0)):
                            continue
                        min_mv = 2.0 if m in ("fno", "options") else 2.5
                        max_mv = 5.5
                        open_mv = ((cp - op) / op) * 100.0 if op > 0 else chg
                        if nifty_regime == "BULLISH" and chg < 0 and open_mv > -2.5:
                            continue
                        if nifty_regime == "BEARISH" and chg > 0 and open_mv < 2.5:
                            continue
                        if m == "stock":
                            if not (min_mv <= chg <= max_mv and open_mv >= 1.5):
                                continue
                        else:
                            if not (min_mv <= abs(chg) <= max_mv):
                                continue
                            if (chg > 0 and open_mv < 1.5) or (chg < 0 and open_mv > -1.5):
                                continue
                        # Range-extreme guard: avoid shorting an intraday bounce or buying a fading spike
                        if hi > lo:
                            day_range = hi - lo
                            if chg < 0 and (cp - lo) > 0.30 * day_range:
                                continue
                            if chg > 0 and (hi - cp) > 0.30 * day_range:
                                continue
                        movers.append((sym, q, chg, open_mv))
                    movers.sort(key=lambda x: abs(x[3]), reverse=True)
                    for sym, q, chg, _open_mv in movers[:10]:
                        if len(chosen) >= remaining_slots:
                            break
                        tech = get_stock_technicals(sym) or {}
                        vol_r = float(tech.get("vol_ratio") or 0.0)
                        if abs(chg) > 5.2 and vol_r < 2.5:
                            continue
                        min_vol = 2.0 if abs(chg) >= 3.0 else 1.3
                        if vol_r < min_vol:
                            continue
                        is_bear = (chg < 0)
                        # 5m + 15m Supertrend alignment guard: require both timeframes to actively confirm direction
                        try:
                            from supertrend_scanner import check_symbol_supertrend_flip
                            expected_sig = "SELL" if is_bear else "BUY"
                            st5 = check_symbol_supertrend_flip(sym, interval="5m", range_str="1d")
                            if not st5 or st5.get("signal", "") != expected_sig:
                                continue
                            st15 = check_symbol_supertrend_flip(sym, interval="15m", range_str="5d")
                            if not st15 or st15.get("signal", "") != expected_sig:
                                continue
                        except Exception:
                            continue
                        seg_label = "Cash/Micro" if m == "stock" else "F&O"
                        chosen.append({
                            "symbol": sym,
                            "company_name": sym,
                            "headline": f"Upstox Live {seg_label} Shockwave ({chg}% | Vol {vol_r}x)",
                            "source": f"Upstox Live {seg_label} Scanner",
                            "announced_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
                            "pdf_url": "",
                            "is_fno": sym in NSE_FNO_SYMBOLS,
                            "is_digested": False,
                            "classification": {
                                "direction": "SEVERE_BEARISH" if is_bear else "EXPLOSIVE_BULLISH",
                                "severity": "CRITICAL_SHOCK" if is_bear else "CRITICAL_RALLY",
                                "is_catalyst": True,
                            },
                            "sentiment_analysis": {
                                "score": -9 if is_bear else 9,
                                "rating": f"{'BEARISH' if is_bear else 'BULLISH'} (Upstox {round(abs(chg), 1)}%)",
                            },
                            "conviction_score": min(95, 78 + int(min(15, vol_r * 3))),
                            "criteria_tags": [f"Upstox {chg}%", f"Vol {vol_r}x"],
                            "current_price": q["current_price"],
                            "vol_ratio": vol_r,
                        })
                        price_map[sym] = {
                            "open_price": q["open_price"],
                            "current_price": q["current_price"],
                            "prev_close": q["prev_close"],
                        }
            except Exception as e:
                print(f"[Paper Trading] Upstox shockwave scan error: {e}")

        if not chosen and m in ("fno", "options", "stock"):
            # Fallback: Intraday Price+Volume Shockwave via cached 1H Scanner
            # F&O/Options -> NSE F&O shockwaves (both LONG/SHORT); Stock -> Cash Mid/Smallcap bullish shockwaves
            try:
                from supertrend_scanner import scan_swing_supertrend_218
                target_uni = "cash" if m == "stock" else "fno"
                sw_1h = scan_swing_supertrend_218(interval="1h", force_refresh=False, universe=target_uni)
                shock_cands = [
                    x for x in sw_1h.get("items", [])
                    if x.get("symbol") not in existing_syms
                    and (m == "stock" or x.get("symbol") in NSE_FNO_SYMBOLS)
                    and (m != "stock" or (x.get("symbol") not in NSE_FNO_SYMBOLS and x.get("signal") == "BUY"))
                    and (x.get("all_ticks") or x.get("is_a_plus"))
                    and float(x.get("adx") or 0.0) >= 24.0
                ]
                for sw in shock_cands[:12]:
                    if len(chosen) >= remaining_slots:
                        break
                    sym = (sw.get("symbol") or "").strip().upper()
                    sig = sw.get("signal", "BUY")
                    is_bear = (sig == "SELL")
                    if (nifty_regime == "BULLISH" and is_bear) or (nifty_regime == "BEARISH" and not is_bear):
                        continue
                    pinfo = get_open_and_live_price(sym)
                    prev_c = float(pinfo.get("prev_close") or 0.0)
                    open_p = float(pinfo.get("open_price") or 0.0)
                    curr_p = float(pinfo.get("current_price") or sw.get("cmp") or 0.0)
                    if prev_c <= 0 or curr_p <= 0 or (m == "stock" and curr_p < 50.0):
                        continue
                    day_chg = ((curr_p - prev_c) / prev_c) * 100.0
                    # Must be a genuine 2.5%–5.5% intraday shockwave aligned with 1H + 5m Supertrend & live candle
                    # (catch the wave early; skip >5.5% moves that are already overextended and prone to mean-reversion)
                    if (is_bear and (day_chg > -2.5 or day_chg < -5.5)) or ((not is_bear) and (day_chg < 2.5 or day_chg > 5.5)):
                        continue
                    if open_p > 0 and ((is_bear and curr_p > open_p) or ((not is_bear) and curr_p < open_p)):
                        continue
                    try:
                        from supertrend_scanner import check_symbol_supertrend_flip
                        expected_sig = "SELL" if is_bear else "BUY"
                        st5 = check_symbol_supertrend_flip(sym, interval="5m", range_str="1d")
                        if not st5 or st5.get("signal", "") != expected_sig:
                            continue
                    except Exception:
                        continue
                    tech = get_stock_technicals(sym) or {}
                    vol_r = float(tech.get("vol_ratio") or sw.get("vol_ratio") or 0.0)
                    if vol_r < 2.0:
                        continue
                    seg_label = "Cash Mid/Smallcap" if m == "stock" else "F&O"
                    chosen.append({
                        "symbol": sym,
                        "company_name": sym,
                        "headline": f"Intraday {seg_label} Shockwave ({round(day_chg, 2)}% | Vol {vol_r}x | ADX {sw.get('adx')})",
                        "source": f"{seg_label} Intraday Shockwave Scanner",
                        "announced_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
                        "pdf_url": "",
                        "is_fno": sym in NSE_FNO_SYMBOLS,
                        "is_digested": False,
                        "classification": {
                            "direction": "SEVERE_BEARISH" if is_bear else "EXPLOSIVE_BULLISH",
                            "severity": "CRITICAL_SHOCK" if is_bear else "CRITICAL_RALLY",
                            "is_catalyst": True,
                        },
                        "sentiment_analysis": {
                            "score": -9 if is_bear else 9,
                            "rating": f"{'BEARISH' if is_bear else 'BULLISH'} (Shockwave {round(abs(day_chg), 1)}%)",
                        },
                        "conviction_score": min(95, max(76, int(sw.get("swing_score") or 76) + 20)),
                        "criteria_tags": [f"Shockwave {round(day_chg, 1)}%", f"Vol {vol_r}x", f"ADX {sw.get('adx')}"],
                        "current_price": curr_p,
                    })
                    price_map[sym] = pinfo
            except Exception as e:
                print(f"[Paper Trading] Intraday shockwave fallback error: {e}")

        if not chosen:
            continue

        added_any = False
        for item in chosen:
            sym = (item.get("symbol") or "").strip().upper()
            built = _build_trade_from_catalyst(item, price_map.get(sym, {}), session_date, mode=m, market=market)
            if built:
                built["is_intraday_add"] = True
                built["entry_note"] = "Intraday Breaking News Add (Live LTP)"
                existing_trades.append(built)
                added_any = True
                print(f"[Paper Trading] Added intraday breaking-news {m.upper()} stock: {sym} @ ₹{built['entry_price']}")

        if added_any:
            with _PAPER_STORE_LOCK:
                latest_store = _load_paper_store()
                latest_bucket = latest_store.get(m) or _empty_bucket()
                if latest_bucket.get("trade_date") == session_date:
                    latest_syms = {t.get("symbol") for t in latest_bucket.get("trades", [])}
                    for nt in existing_trades:
                        if nt.get("is_intraday_add") and nt.get("symbol") not in latest_syms:
                            latest_bucket.setdefault("trades", []).append(nt)
                            latest_syms.add(nt.get("symbol"))
                    latest_store[m] = latest_bucket
                    _save_paper_store(latest_store)


def monitor_active_paper_trades() -> None:
    """
    Called periodically by server.py background_worker during live market hours (09:15-15:30 IST).
    Evaluates live MTM, Stop-Loss, Trailing Profit Lock, Target, and 15:20 IST EOD Square-Off
    for each standalone mode ('fno', 'options', 'stock') even when no UI client is polling.
    """
    now_ist = get_ist_now()
    market = get_market_status(now_ist)
    if not market.get("is_open"):
        return
    for m in ("fno", "options", "stock"):
        try:
            get_paper_portfolio(mode=m, auto_create=False)
        except Exception as e:
            print(f"[Paper Trading] Monitor error for {m}: {e}")


_TOP1_SENT_DATE = ""
_TOP1_DAILY_CACHE: Dict[str, Any] = {}


def get_daily_top1_stock_pick(refresh: bool = False) -> Dict[str, Any]:
    """
    Scans ALL NSE stocks (Large, Mid, Small, Micro >= ₹50) using Upstox batch quotes
    and scores top movers on Volume Pace (>= 1.5x), Relative Strength vs NIFTY (>= 1.0%),
    3-Day Range Breakout, Tight Consolidation, and 5m+15m Supertrend alignment.
    Persists today's #1 pick so it stays displayed all day once found.
    """
    global _TOP1_DAILY_CACHE
    now_ist = get_ist_now()
    today_str = now_ist.strftime("%Y-%m-%d")

    if not refresh:
        if _TOP1_DAILY_CACHE.get("date") == today_str:
            if _TOP1_DAILY_CACHE.get("pick"):
                return _TOP1_DAILY_CACHE
            # Short 5-min TTL when no pick was found so /api/daily-top1 doesn't re-scan 2000+ stocks on every request
            if (time.time() - float(_TOP1_DAILY_CACHE.get("_ts") or 0.0)) < 300:
                return _TOP1_DAILY_CACHE
        try:
            saved = load_kv_state("daily_top1_pick")
            if isinstance(saved, dict) and saved.get("date") == today_str and saved.get("pick"):
                _TOP1_DAILY_CACHE = saved
                return saved
        except Exception:
            pass
    try:
        from upstox_client import get_access_token, get_all_nse_eq_symbols, get_batch_quotes, get_upstox_candles
        from supertrend_scanner import check_symbol_supertrend_flip
        if not get_access_token():
            return {"status": "NO_TOKEN", "message": "Upstox token not connected", "pick": None}

        all_syms = get_all_nse_eq_symbols()
        quotes = get_batch_quotes(all_syms)
        nifty_q = get_open_and_live_price("^NSEI")
        n_pc = float(nifty_q.get("prev_close") or 0.0)
        n_cp = float(nifty_q.get("current_price") or 0.0)
        n_chg = ((n_cp - n_pc) / n_pc * 100.0) if (n_pc > 0 and n_cp > 0) else 0.0

        pre_cands = []
        for sym, q in quotes.items():
            cp = float(q.get("current_price") or 0.0)
            op = float(q.get("open_price") or 0.0)
            hi = float(q.get("high") or 0.0)
            lo = float(q.get("low") or 0.0)
            chg = float(q.get("day_chg_pct") or 0.0)
            if cp < 50.0 or not (1.5 <= abs(chg) <= 5.0):
                continue
            is_fno_sym = sym in NSE_FNO_SYMBOLS
            # Cash (non-F&O) stocks cannot be shorted reliably and 5% circuit-band stocks lock at ~4.9-5%
            if chg < 0 and not is_fno_sym:
                continue
            if not is_fno_sym and abs(chg) >= 4.5:
                continue
            if hi > 0 and lo > 0 and hi == lo and cp == hi:
                continue
            uc_lim = float(q.get("upper_circuit") or 0.0)
            lc_lim = float(q.get("lower_circuit") or 0.0)
            tbq = int(q.get("total_buy_qty") or 0)
            tsq = int(q.get("total_sell_qty") or 0)
            if chg > 0 and ((uc_lim > 0 and cp >= uc_lim * 0.99) or (tbq > 0 and tsq <= 0)):
                continue
            if chg < 0 and ((lc_lim > 0 and cp <= lc_lim * 1.01) or (tsq > 0 and tbq <= 0)):
                continue
            open_mv = ((cp - op) / op * 100.0) if op > 0 else chg
            if (chg > 0 and not (1.0 <= open_mv <= 4.0)) or (chg < 0 and not (-4.0 <= open_mv <= -1.0)):
                continue
            if hi > lo:
                dr = hi - lo
                if (chg > 0 and (hi - cp) > 0.30 * dr) or (chg < 0 and (cp - lo) > 0.30 * dr):
                    continue
            rel_s = (chg - n_chg) if chg > 0 else (n_chg - chg)
            if rel_s < 1.0:
                continue
            pre_cands.append((rel_s + abs(open_mv), sym, q, chg, open_mv, rel_s))

        pre_cands.sort(key=lambda x: x[0], reverse=True)
        scored = []
        for _, sym, q, chg, open_mv, rel_s in pre_cands[:15]:
            tech = get_stock_technicals(sym) or {}
            vol_r = float(tech.get("vol_ratio") or 0.0)
            if vol_r < 1.5:
                continue
            is_bear = chg < 0
            exp_sig = "SELL" if is_bear else "BUY"
            st5 = check_symbol_supertrend_flip(sym, interval="5m", range_str="1d")
            st15 = check_symbol_supertrend_flip(sym, interval="15m", range_str="5d")
            if not st5 or st5.get("signal") != exp_sig or not st15 or st15.get("signal") != exp_sig:
                continue

            # 3-day range breakout & consolidation check
            broke_3d = False
            p3_range_pct = 99.0
            try:
                d_bars = get_upstox_candles(sym, interval="1d", days=7)
                prior = [b for b in d_bars if b["dt"].date() < now_ist.date()][-3:]
                if len(prior) >= 2:
                    p3_hi = max(b["h"] for b in prior)
                    p3_lo = min(b["l"] for b in prior)
                    prev_c = float(q.get("prev_close") or prior[-1]["c"])
                    p3_range_pct = round(((p3_hi - p3_lo) / prev_c * 100.0), 2) if prev_c > 0 else 99.0
                    cp = float(q.get("current_price") or 0.0)
                    broke_3d = (cp < p3_lo) if is_bear else (cp > p3_hi)
            except Exception:
                pass

            score = round(
                (vol_r * 15.0)
                + (rel_s * 10.0)
                + (15.0 if broke_3d else 0.0)
                + (10.0 if p3_range_pct <= 5.0 else 0.0),
                1,
            )
            scored.append({
                "symbol": sym,
                "side": "SHORT" if is_bear else "LONG",
                "is_fno": sym in NSE_FNO_SYMBOLS,
                "cmp": q["current_price"],
                "open_price": q["open_price"],
                "day_chg_pct": chg,
                "open_move_pct": round(open_mv, 2),
                "rel_strength_vs_nifty": round(rel_s, 2),
                "vol_ratio": vol_r,
                "rsi": tech.get("rsi", 50.0),
                "broke_3d_range": broke_3d,
                "prior_3d_range_pct": p3_range_pct,
                "score": score,
                "sl_pct": -0.8 if sym in NSE_FNO_SYMBOLS else -1.5,
                "target_pct": 2.5 if sym in NSE_FNO_SYMBOLS else 3.5,
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        out = {
            "status": "OK",
            "date": today_str,
            "scanned_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
            "nifty_chg_pct": round(n_chg, 2),
            "universe_scanned": len(quotes),
            "pick": scored[0] if scored else None,
            "runners_up": scored[1:4],
            "_ts": time.time(),
        }
        _TOP1_DAILY_CACHE = out
        if out["pick"]:
            try:
                save_kv_state("daily_top1_pick", out)
            except Exception:
                pass
        return out
    except Exception as e:
        return {"status": "ERROR", "message": str(e), "pick": None}


def broadcast_daily_top1_pick(force: bool = False) -> Dict[str, Any]:
    """Sends the #1 highest-conviction NSE stock of the day to Telegram at 09:35 AM IST."""
    global _TOP1_SENT_DATE
    now_ist = get_ist_now()
    today_str = now_ist.strftime("%Y-%m-%d")
    if not force and _TOP1_SENT_DATE == today_str:
        return {"status": "SKIPPED", "message": "Already sent today"}
    res = get_daily_top1_stock_pick()
    pick = res.get("pick")
    if not pick:
        return {"status": "NO_PICK", "message": "No stock met all conviction criteria"}
    from telegram_client import send_telegram_alert
    seg = "F&O" if pick["is_fno"] else "CASH"
    brk = "3D Breakout ✅" if pick["broke_3d_range"] else f"3D Range {pick['prior_3d_range_pct']}%"
    msg = (
        f"🏆 *DAILY #1 TOP PICK ({now_ist.strftime('%d-%b')})*\n"
        f"🎯 *{pick['symbol']}* ({seg} | *{pick['side']}*) | CMP *₹{pick['cmp']}*\n"
        f"   ├ 📊 Move: *{pick['day_chg_pct']:+.2f}%* (Open *{pick['open_move_pct']:+.2f}%*) | RS vs NIFTY: *+{pick['rel_strength_vs_nifty']}%*\n"
        f"   ├ 🔥 Vol: *{pick['vol_ratio']}x* | RSI: *{pick['rsi']}* | {brk} | Score: *{pick['score']}*\n"
        f"   └ 🛡️ SL: *{pick['sl_pct']}%* | Target: *+{pick['target_pct']}%* | Time-Stop: *60m*"
    )
    if send_telegram_alert(msg):
        _TOP1_SENT_DATE = today_str
        return {"status": "SUCCESS", "pick": pick}
    return {"status": "FAILED", "pick": pick}
