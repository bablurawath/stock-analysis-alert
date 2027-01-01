import gzip
import json
import os
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

from database import load_kv_state, save_kv_state

_HTTP_SESSION = requests.Session()
_HTTP_ADAPTER = HTTPAdapter(pool_connections=32, pool_maxsize=32)
_HTTP_SESSION.mount("https://", _HTTP_ADAPTER)
_HTTP_SESSION.mount("http://", _HTTP_ADAPTER)

IST = timezone(timedelta(hours=5, minutes=30))
UPSTOX_AUTH_URL = "https://api.upstox.com/v2/login/authorization/dialog"
UPSTOX_TOKEN_URL = "https://api.upstox.com/v2/login/authorization/token"
UPSTOX_QUOTES_URL = "https://api.upstox.com/v2/market-quote/quotes"
UPSTOX_OC_URL = "https://api.upstox.com/v2/option/chain"
UPSTOX_OPTION_CONTRACTS_URL = "https://api.upstox.com/v2/option/contract"
UPSTOX_NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"

_LOCK = threading.RLock()
_INSTRUMENTS_LOAD_LOCK = threading.Lock()
_TOKEN_CACHE: Dict[str, Any] = {}
_INSTRUMENTS_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "eq_map": {},          # trading_symbol -> instrument_key (NSE_EQ)
    "eq_by_key": {},       # instrument_key -> trading_symbol
    "all_eq_symbols": [],  # all NSE EQ trading symbols
}


def _ist_now() -> datetime:
    return datetime.now(IST)


def _upstox_session_date(now_ist: Optional[datetime] = None) -> str:
    """Upstox tokens expire around 03:30 AM IST daily."""
    d = now_ist or _ist_now()
    if d.hour < 3 or (d.hour == 3 and d.minute < 35):
        d = d - timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _get_creds() -> Dict[str, str]:
    default_redirect = "https://stock-analysis-alert.onrender.com/callback"
    return {
        "api_key": os.getenv("UPSTOX_API_KEY", "").strip(),
        "api_secret": os.getenv("UPSTOX_API_SECRET", "").strip(),
        "redirect_uri": os.getenv("UPSTOX_REDIRECT_URI", default_redirect).strip() or default_redirect,
    }


def is_configured() -> bool:
    c = _get_creds()
    return bool(c["api_key"] and c["api_secret"])


def get_login_url(state: str = "stock_ai_notifier") -> str:
    c = _get_creds()
    if not c["api_key"]:
        return ""
    params = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": c["api_key"],
        "redirect_uri": c["redirect_uri"],
        "state": state,
    })
    return f"{UPSTOX_AUTH_URL}?{params}"


def exchange_code_for_token(code: str) -> Dict[str, Any]:
    c = _get_creds()
    if not c["api_key"] or not c["api_secret"]:
        return {"ok": False, "error": "UPSTOX_API_KEY or UPSTOX_API_SECRET not configured."}

    resp = requests.post(
        UPSTOX_TOKEN_URL,
        headers={
            "accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "code": code,
            "client_id": c["api_key"],
            "client_secret": c["api_secret"],
            "redirect_uri": c["redirect_uri"],
            "grant_type": "authorization_code",
        },
        timeout=15,
    )
    data = resp.json() if resp.content else {}
    token = data.get("access_token", "")
    if not resp.ok or not token:
        return {"ok": False, "error": data.get("errors") or data.get("message") or resp.text}

    now_ist = _ist_now()
    record = {
        "access_token": token,
        "session_date": _upstox_session_date(now_ist),
        "user_name": data.get("user_name") or data.get("user_id") or "Upstox User",
        "updated_at": now_ist.strftime("%d-%m-%Y %I:%M %p IST"),
    }
    with _LOCK:
        _TOKEN_CACHE.clear()
        _TOKEN_CACHE.update(record)
    save_kv_state("upstox_auth", record)
    return {"ok": True, **record}


def get_access_token() -> str:
    env_tok = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
    if env_tok:
        return env_tok

    today_sess = _upstox_session_date()
    with _LOCK:
        if _TOKEN_CACHE.get("access_token") and _TOKEN_CACHE.get("session_date") == today_sess:
            return _TOKEN_CACHE["access_token"]

    stored = load_kv_state("upstox_auth") or {}
    if stored.get("access_token") and stored.get("session_date") == today_sess:
        with _LOCK:
            _TOKEN_CACHE.clear()
            _TOKEN_CACHE.update(stored)
        return stored["access_token"]
    return ""


def get_upstox_status() -> Dict[str, Any]:
    creds = _get_creds()
    env_tok = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
    tok = get_access_token()
    with _LOCK:
        meta = dict(_TOKEN_CACHE)
    if not meta and tok and not env_tok:
        meta = load_kv_state("upstox_auth") or {}
    return {
        "configured": bool(tok or (creds["api_key"] and creds["api_secret"])),
        "connected": bool(tok),
        "auth_mode": "ANALYTICS_TOKEN" if env_tok else "OAUTH_DAILY",
        "session_date": _upstox_session_date(),
        "user_name": "Analytics Token (Read-Only)" if env_tok else meta.get("user_name", ""),
        "updated_at": meta.get("updated_at", ""),
        "redirect_uri": creds["redirect_uri"],
        "login_url": "" if env_tok else get_login_url(),
    }


def _auth_headers() -> Dict[str, str]:
    tok = get_access_token()
    if not tok:
        return {}
    return {
        "accept": "application/json",
        "Authorization": f"Bearer {tok}",
    }


def _load_nse_instruments(force: bool = False) -> Dict[str, str]:
    """Downloads & caches NSE_EQ symbol -> instrument_key map once per 12h."""
    now_ts = time.time()
    with _LOCK:
        if not force and _INSTRUMENTS_CACHE["eq_map"] and (now_ts - _INSTRUMENTS_CACHE["ts"] < 43200):
            return _INSTRUMENTS_CACHE["eq_map"]

    with _INSTRUMENTS_LOAD_LOCK:
        now_ts = time.time()
        with _LOCK:
            if not force and _INSTRUMENTS_CACHE["eq_map"] and (now_ts - _INSTRUMENTS_CACHE["ts"] < 43200):
                return _INSTRUMENTS_CACHE["eq_map"]
        try:
            try:
                resp = requests.get(UPSTOX_NSE_INSTRUMENTS_URL, timeout=25)
            except requests.exceptions.SSLError:
                resp = requests.get(UPSTOX_NSE_INSTRUMENTS_URL, timeout=25, verify=False)
            if not resp.ok:
                return _INSTRUMENTS_CACHE["eq_map"]
            raw = gzip.decompress(resp.content).decode("utf-8")
            items = json.loads(raw)
            eq_map: Dict[str, str] = {"^NSEI": "NSE_INDEX|Nifty 50", "^NSEBANK": "NSE_INDEX|Nifty Bank"}
            eq_by_key: Dict[str, str] = {"NSE_INDEX|Nifty 50": "^NSEI", "NSE_INDEX|Nifty Bank": "^NSEBANK"}
            all_eq: List[str] = []
            for it in items:
                if it.get("segment") == "NSE_EQ" and it.get("instrument_type") == "EQ":
                    sym = (it.get("trading_symbol") or "").strip().upper()
                    ikey = (it.get("instrument_key") or "").strip()
                    if sym and ikey and sym not in eq_map:
                        eq_map[sym] = ikey
                        eq_by_key[ikey] = sym
                        all_eq.append(sym)
            with _LOCK:
                _INSTRUMENTS_CACHE["ts"] = now_ts
                _INSTRUMENTS_CACHE["eq_map"] = eq_map
                _INSTRUMENTS_CACHE["eq_by_key"] = eq_by_key
                _INSTRUMENTS_CACHE["all_eq_symbols"] = sorted(all_eq)
            return eq_map
        except Exception as e:
            print(f"[Upstox] Instrument master load error: {e}")
            return _INSTRUMENTS_CACHE["eq_map"]


_INDEX_KEYS = {
    "NIFTY 50": "NSE_INDEX|Nifty 50",
    "NIFTY": "NSE_INDEX|Nifty 50",
    "^NSEI": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
    "NIFTY BANK": "NSE_INDEX|Nifty Bank",
    "^NSEBANK": "NSE_INDEX|Nifty Bank",
    "INDIA VIX": "NSE_INDEX|India VIX",
    "^INDIAVIX": "NSE_INDEX|India VIX",
}


def get_instrument_key(symbol: str) -> str:
    sym = (symbol or "").strip().upper()
    if not sym:
        return ""
    if sym in _INDEX_KEYS:
        return _INDEX_KEYS[sym]
    eq_map = _load_nse_instruments()
    return eq_map.get(sym, "")


def get_all_nse_eq_symbols() -> List[str]:
    _load_nse_instruments()
    with _LOCK:
        return list(_INSTRUMENTS_CACHE["all_eq_symbols"])


def get_batch_quotes(symbols: List[str]) -> Dict[str, Dict[str, float]]:
    """
    Fetches live OHLC + LTP + prev_close + volume for up to hundreds of symbols
    using Upstox's /v2/market-quote/quotes endpoint (400 keys per call).
    """
    headers = _auth_headers()
    if not headers or not symbols:
        return {}

    eq_map = _load_nse_instruments()
    key_to_sym: Dict[str, str] = {}
    keys: List[str] = []
    for s in symbols:
        su = (s or "").strip().upper()
        ik = eq_map.get(su)
        if ik and ik not in key_to_sym:
            key_to_sym[ik] = su
            keys.append(ik)

    out: Dict[str, Dict[str, float]] = {}
    for idx in range(0, len(keys), 400):
        chunk = keys[idx : idx + 400]
        try:
            resp = requests.get(
                UPSTOX_QUOTES_URL,
                headers=headers,
                params={"instrument_key": ",".join(chunk)},
                timeout=12,
            )
            if resp.status_code == 401:
                with _LOCK:
                    _TOKEN_CACHE.clear()
                return out
            if not resp.ok:
                continue
            payload = resp.json().get("data") or {}
            for resp_key, q in payload.items():
                ik = (q.get("instrument_token") or "").strip()
                sym = key_to_sym.get(ik)
                if not sym:
                    # Upstox keys in response can look like 'NSE_EQ:RELIANCE'
                    tail = resp_key.split(":", 1)[-1].strip().upper()
                    sym = tail if tail in [s.upper() for s in symbols] else ""
                if not sym:
                    continue
                ohlc = q.get("ohlc") or {}
                ltp = float(q.get("last_price") or ohlc.get("close") or 0.0)
                open_p = float(ohlc.get("open") or ltp)
                raw_net_chg = q.get("net_change")
                prev_c = (ltp - float(raw_net_chg)) if (raw_net_chg is not None and ltp > 0) else float(ohlc.get("close") or ltp)
                high_p = float(ohlc.get("high") or ltp)
                low_p = float(ohlc.get("low") or ltp)
                vol = float(q.get("volume") or 0.0)
                day_chg_pct = round(((ltp - prev_c) / prev_c) * 100.0, 2) if (ltp > 0 and prev_c > 0) else 0.0
                out[sym] = {
                    "open_price": round(open_p, 2),
                    "current_price": round(ltp, 2),
                    "prev_close": round(prev_c, 2),
                    "high": round(high_p, 2),
                    "low": round(low_p, 2),
                    "volume": vol,
                    "day_chg_pct": day_chg_pct,
                    "total_buy_qty": int(q.get("total_buy_quantity") or 0),
                    "total_sell_qty": int(q.get("total_sell_quantity") or 0),
                    "upper_circuit": float(q.get("upper_circuit_limit") or 0.0),
                    "lower_circuit": float(q.get("lower_circuit_limit") or 0.0),
                }
        except Exception as e:
            print(f"[Upstox] Batch quote error: {e}")
    return out


def fetch_upstox_option_chain(symbol: str, expiry_date: Optional[str] = None) -> Dict[str, Any]:
    """
    Fetches live Option Chain from Upstox v2 and normalizes it to match
    fno_service.fetch_live_nse_option_chain() schema.
    """
    headers = _auth_headers()
    if not headers:
        return {}
    ikey = get_instrument_key(symbol)
    if not ikey:
        return {}

    try:
        exp_iso = expiry_date
        if not exp_iso:
            c_resp = requests.get(
                UPSTOX_OPTION_CONTRACTS_URL,
                headers=headers,
                params={"instrument_key": ikey},
                timeout=10,
            )
            if not c_resp.ok:
                return {}
            contracts = c_resp.json().get("data") or []
            today_iso = _ist_now().strftime("%Y-%m-%d")
            expiries = sorted({
                str(c.get("expiry"))
                for c in contracts
                if c.get("expiry") and str(c.get("expiry")) >= today_iso
            })
            if not expiries:
                return {}
            # Pick nearest monthly expiry (usually last expiry of current month or first available)
            exp_iso = expiries[0]

        oc_resp = requests.get(
            UPSTOX_OC_URL,
            headers=headers,
            params={"instrument_key": ikey, "expiry_date": exp_iso},
            timeout=10,
        )
        if not oc_resp.ok:
            return {}
        rows = oc_resp.json().get("data") or []
        if not rows:
            return {}

        rows_by_strike: Dict[float, Dict[str, Any]] = {}
        strikes: List[float] = []
        underlying = 0.0
        for row in rows:
            k = float(row.get("strike_price") or 0.0)
            if k <= 0:
                continue
            if underlying <= 0:
                underlying = float(row.get("underlying_spot_price") or 0.0)
            ce_raw = row.get("call_options") or {}
            pe_raw = row.get("put_options") or {}
            ce_md = ce_raw.get("market_data") or {}
            pe_md = pe_raw.get("market_data") or {}
            ce_g = ce_raw.get("option_greeks") or {}
            pe_g = pe_raw.get("option_greeks") or {}
            rows_by_strike[k] = {
                "CE": {
                    "lastPrice": float(ce_md.get("ltp") or 0.0),
                    "impliedVolatility": float(ce_g.get("iv") or 0.0),
                    "openInterest": int(ce_md.get("oi") or 0),
                    "changeinOpenInterest": int(ce_md.get("oi") or 0) - int(ce_md.get("prev_oi") or ce_md.get("oi") or 0),
                    "totalTradedVolume": int(ce_md.get("volume") or 0),
                    "bidprice": float(ce_md.get("bid_price") or 0.0),
                    "bidQty": int(ce_md.get("bid_qty") or 0),
                    "askPrice": float(ce_md.get("ask_price") or 0.0),
                    "askQty": int(ce_md.get("ask_qty") or 0),
                },
                "PE": {
                    "lastPrice": float(pe_md.get("ltp") or 0.0),
                    "impliedVolatility": float(pe_g.get("iv") or 0.0),
                    "openInterest": int(pe_md.get("oi") or 0),
                    "changeinOpenInterest": int(pe_md.get("oi") or 0) - int(pe_md.get("prev_oi") or pe_md.get("oi") or 0),
                    "totalTradedVolume": int(pe_md.get("volume") or 0),
                    "bidprice": float(pe_md.get("bid_price") or 0.0),
                    "bidQty": int(pe_md.get("bid_qty") or 0),
                    "askPrice": float(pe_md.get("ask_price") or 0.0),
                    "askQty": int(pe_md.get("ask_qty") or 0),
                },
            }
            strikes.append(k)

        strikes.sort()
        exp_disp = datetime.strptime(exp_iso, "%Y-%m-%d").strftime("%d-%b-%Y")
        return {
            "underlying_value": round(underlying, 2),
            "expiry": exp_disp,
            "strikes": strikes,
            "rows_by_strike": rows_by_strike,
            "source": "UPSTOX_V2",
        }
    except Exception as e:
        print(f"[Upstox] Option chain error for {symbol}: {e}")
        return {}


_CANDLE_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_CANDLE_CACHE_LOCK = threading.Lock()


def _parse_upstox_candles(raw_candles: List[List[Any]]) -> List[Dict[str, Any]]:
    ist = timezone(timedelta(hours=5, minutes=30))
    parsed = {}
    for row in raw_candles or []:
        if not row or len(row) < 6:
            continue
        try:
            dt = datetime.fromisoformat(str(row[0])).astimezone(ist)
            ts = int(dt.timestamp())
            parsed[ts] = {
                "dt": dt,
                "ts": ts,
                "o": float(row[1]),
                "h": float(row[2]),
                "l": float(row[3]),
                "c": float(row[4]),
                "v": float(row[5] or 0.0),
            }
        except Exception:
            continue
    return [parsed[k] for k in sorted(parsed.keys())]


def _resample_nse_candles(bars: List[Dict[str, Any]], bucket_mins: int) -> List[Dict[str, Any]]:
    """Resamples 1m/30m Upstox bars into exact 09:15 IST-aligned 5m/15m/1h bars."""
    if not bars or bucket_mins <= 1:
        return bars
    buckets: Dict[Tuple[Any, int], Dict[str, Any]] = {}
    for b in bars:
        dt = b["dt"]
        mins_from_open = (dt.hour * 60 + dt.minute) - (9 * 60 + 15)
        if mins_from_open < 0:
            continue
        b_idx = mins_from_open // bucket_mins
        key = (dt.date(), b_idx)
        if key not in buckets:
            buckets[key] = dict(b)
        else:
            cur = buckets[key]
            cur["h"] = max(cur["h"], b["h"])
            cur["l"] = min(cur["l"], b["l"])
            cur["c"] = b["c"]
            cur["v"] += b["v"]
    return list(buckets.values())


def get_upstox_candles(symbol: str, interval: str = "5m", days: int = 10) -> List[Dict[str, Any]]:
    """
    Fetches official NSE historical + live intraday OHLCV candles from Upstox v2.
    Supports intervals: '1m', '5m', '15m', '30m', '1h', '1d'.
    Returns [] if Upstox token is not active or symbol key is missing.
    """
    headers = _auth_headers()
    if not headers:
        return []
    ikey = get_instrument_key(symbol)
    if not ikey:
        return []

    iv = (interval or "5m").strip().lower()
    ckey = f"{symbol.upper()}_{iv}_{days}"
    now_ts = time.time()
    ttl = 20.0 if iv in ("1m", "5m") else (300.0 if iv == "1d" else 45.0)
    with _CANDLE_CACHE_LOCK:
        cached = _CANDLE_CACHE.get(ckey)
        if cached and (now_ts - cached[0]) < ttl:
            return cached[1]

    up_iv = "day" if iv == "1d" else ("30minute" if iv in ("30m", "1h") else "1minute")
    now_ist = _ist_now()
    to_date = now_ist.strftime("%Y-%m-%d")
    from_date = (now_ist - timedelta(days=max(2, int(days)))).strftime("%Y-%m-%d")

    raw_all: List[List[Any]] = []
    try:
        from urllib.parse import quote
        enc_key = quote(ikey, safe="")
        hist_url = f"https://api.upstox.com/v2/historical-candle/{enc_key}/{up_iv}/{to_date}/{from_date}"
        r_hist = _HTTP_SESSION.get(hist_url, headers=headers, timeout=5 if iv == "1d" else 10)
        if r_hist.ok:
            raw_all.extend((r_hist.json().get("data") or {}).get("candles") or [])

        if iv != "1d":
            intra_url = f"https://api.upstox.com/v2/historical-candle/intraday/{enc_key}/{up_iv}"
            r_intra = _HTTP_SESSION.get(intra_url, headers=headers, timeout=8)
            if r_intra.ok:
                raw_all.extend((r_intra.json().get("data") or {}).get("candles") or [])
    except Exception as e:
        print(f"[Upstox] Candle fetch error for {symbol} ({iv}): {e}")
        return []

    bars = _parse_upstox_candles(raw_all)
    if not bars:
        return []

    if iv == "5m":
        bars = _resample_nse_candles(bars, 5)
    elif iv == "15m":
        bars = _resample_nse_candles(bars, 15)
    elif iv == "1h":
        bars = _resample_nse_candles(bars, 60)
    elif iv == "1d" and not ikey.startswith("NSE_INDEX|"):
        # Append today's live partial 1D candle during market hours if Upstox EOD day bar isn't finalized yet
        try:
            today_d = now_ist.date()
            if bars[-1]["dt"].date() < today_d and (now_ist.weekday() < 5) and (now_ist.hour * 60 + now_ist.minute >= 9 * 60 + 16):
                q_map = get_batch_quotes([symbol.upper()])
                q = q_map.get(symbol.upper()) or {}
                cp = float(q.get("current_price") or 0.0)
                if cp > 0:
                    bars.append({
                        "dt": now_ist,
                        "ts": int(now_ist.timestamp()),
                        "o": float(q.get("open_price") or cp),
                        "h": float(q.get("high") or cp),
                        "l": float(q.get("low") or cp),
                        "c": cp,
                        "v": float(q.get("volume") or 0.0),
                    })
        except Exception:
            pass

    with _CANDLE_CACHE_LOCK:
        _CANDLE_CACHE[ckey] = (now_ts, bars)
    return bars
