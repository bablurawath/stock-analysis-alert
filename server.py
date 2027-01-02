import hashlib
import hmac
import math
import os
import secrets
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

from config import (
    POLL_INTERVAL,
    DEFAULT_WATCHLIST,
    APP_TITLE,
    ADMIN_SECRET
)
from main import load_seen_ids, process_cycle
from database import get_recent_announcements, save_announcement, save_kv_state
from upstox_client import (
    exchange_code_for_token,
    get_login_url,
    get_upstox_status,
)
from sector_service import broadcast_sector_pulse, get_sector_pulse
from technicals import get_stock_technicals
from exchange_client import fetch_latest_announcements
from fno_service import (
    fetch_today_fno_results,
    get_historical_earnings_moves,
    broadcast_today_fno_results,
    broadcast_last_quarter_fno_report,
    generate_all_fno_csv,
    get_fno_last_quarter_leaderboard_data,
    get_fno_5pct_movers_data,
    scan_fno_shockwaves,
    broadcast_shockwave_alerts,
    broadcast_closing_shockwave_report,
    fetch_tomorrow_fno_results,
    broadcast_tomorrow_fno_results,
    fetch_upcoming_3day_fno_results,
    broadcast_upcoming_3day_iv_radar
)
from news_catalyst_service import (
    get_high_impact_news_catalysts,
    broadcast_morning_high_impact_news,
    broadcast_realtime_high_impact_news
)
from paper_trading_service import (
    get_paper_portfolio,
    get_paper_history_report,
    auto_pick_and_buy_top5,
    update_paper_trade_qty,
    close_paper_trade,
    reset_paper_portfolio,
    prepare_premarket_paper_trades_for_today,
    ensure_opening_paper_trades_for_today,
    scan_intraday_breaking_paper_trades,
    monitor_active_paper_trades,
    get_daily_top1_stock_pick,
    broadcast_daily_top1_pick,
)
from supertrend_scanner import (
    scan_nifty50_supertrend_breakouts,
    broadcast_nifty50_supertrend_alerts,
    scan_index_1m_supertrend_breakouts,
    broadcast_index_1m_supertrend_alerts,
    broadcast_index_5m_supertrend_alerts,
    broadcast_index_15m_supertrend_alerts,
    broadcast_index_1h_supertrend_alerts,
    broadcast_cash_supertrend_alerts,
    scan_swing_supertrend_218,
    broadcast_swing_supertrend_alerts,
    broadcast_rvnl_watch_alerts,
    scan_20d_breakout_swing,
    broadcast_20d_breakout_swing,
)
from vol_straddle_service import (
    auto_enter_vol_straddles,
    close_vol_straddle_leg,
    ensure_opening_vol_straddles_for_today,
    get_vol_straddle_portfolio,
    refresh_and_monitor_vol_straddles,
    reset_vol_straddles,
    scan_top5_volume_5pct_movers,
    set_vol_straddle_target,
)
from result_straddle_service import (
    auto_enter_result_straddles,
    close_result_straddle_leg,
    ensure_result_straddles_for_today,
    get_result_straddle_portfolio,
    refresh_and_monitor_result_straddles,
    reset_result_straddles,
    set_result_straddle_target,
)
from st_flip_paper_service import (
    close_st_flip_trade,
    get_st_flip_20_portfolio,
    reroll_5_random_fno_and_reset,
    scan_and_process_st_flip_20,
    set_st_flip_interval,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_FILE = BASE_DIR / "templates" / "index.html"
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title=APP_TITLE, docs_url=None, redoc_url=None, openapi_url=None)

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict = defaultdict(list)
_ADMIN_SESSION_TTL_SEC = 4 * 3600  # 4 hours


@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path != "/health":
        # Protect Result-Day Straddle (GET+POST) and all write/broadcast endpoints with 4h Admin Session
        is_protected_admin_route = (
            path.startswith("/api/result-straddle")
            or path.startswith("/api/fno-results/upcoming-3day")
            or path.startswith("/api/broadcast/")
            or (
                request.method == "POST"
                and (
                    path.startswith("/api/paper-trading/")
                    or path.startswith("/api/vol-straddle/")
                    or path.startswith("/api/st-flip-20/")
                )
            )
        )
        if is_protected_admin_route:
            if not ADMIN_SECRET:
                return JSONResponse(status_code=503, content={"detail": "Admin access disabled (ADMIN_SECRET not set)"})
            hdr_tok = request.headers.get("x-admin-token")
            hdr_key = request.headers.get("x-admin-key")
            ok = _verify_admin_token(hdr_tok) or (bool(hdr_key) and secrets.compare_digest(hdr_key.strip(), ADMIN_SECRET))
            if not ok:
                return JSONResponse(status_code=401, content={"detail": "Admin login required (valid 4h)"})

        fwd = request.headers.get("x-forwarded-for", "")
        client_ip = (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown"))
        is_heavy = (
            request.method == "POST"
            or "refresh=true" in str(request.url.query).lower()
            or path.endswith("/scan")
        )
        limit = 10 if is_heavy else 60
        bucket_key = f"{client_ip}:{'heavy' if is_heavy else 'std'}"
        now_ts = time.time()
        with _RATE_LOCK:
            recent = [t for t in _RATE_BUCKETS[bucket_key] if now_ts - t < 60.0]
            if len(recent) >= limit:
                return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded. Please wait a minute."})
            recent.append(now_ts)
            _RATE_BUCKETS[bucket_key] = recent

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    return response

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

def _sync_announcements_to_pg():
    """Persists the latest 50 announcements to Postgres so Render restarts don't wipe the feed."""
    try:
        rows = get_recent_announcements(limit=50)
        if rows:
            save_kv_state("announcements_cache", {"announcements": rows})
    except Exception as e:
        print(f"[Announcements PG Sync Error] {e}")

def seed_initial_data_if_empty():
    """Seeds recent exchange announcements so the website is instantly populated on first launch."""
    existing = get_recent_announcements(limit=1)
    if existing:
        return

    print("⚡ Pre-seeding live market disclosures for instant website view...")
    try:
        items = fetch_latest_announcements()
        if not items:
            items = [
                {
                    "id": f"seed_{sym}_{datetime.now().strftime('%Y%m%d')}",
                    "symbol": sym,
                    "company_name": sym,
                    "subject": "Live NSE/BSE Watchlist Technical & Delivery Snapshot",
                    "details": "Auto-seeded when exchange announcement feed is temporarily unavailable.",
                    "pdf_url": "",
                    "timestamp": datetime.now().strftime("%d-%b-%Y %H:%M"),
                }
                for sym in DEFAULT_WATCHLIST[:10]
            ]
        for idx, item in enumerate(items[:10]):
            sym = item['symbol']
            comp = item['company_name']
            sub = item['subject']
            
            tech = get_stock_technicals(sym)
            price = tech.get('current_price', 0.0) if tech else 0.0
            rsi = tech.get('rsi', 50.0) if tech else 50.0
            pivots = tech.get('pivots', {}) if tech else {}
            delivery_pct = tech.get('delivery_pct', 52.0) if tech else 52.0
            whale_note = tech.get('whale_note', 'Stable institutional holdings') if tech else 'Stable institutional holdings'
            
            seed_sentiment = (
                'BEARISH' if (rsi >= 75 or 'profit booking' in whale_note.lower())
                else ('BULLISH' if (rsi <= 38 or 'inflow observed' in whale_note.lower()) else 'NEUTRAL')
            )
            save_announcement({
                'id': item['id'],
                'symbol': sym,
                'company_name': comp,
                'subject': sub,
                'details': item.get('details', ''),
                'pdf_url': item.get('pdf_url', ''),
                'announced_at': item.get('timestamp', 'Recently'),
                'ai_summary': f"• Announcement: {sub}\n• Exchange Disclosure: Regulatory filing.\n• Key Takeaway: Verified market update.\n• Language: English summary.\n• Sentiment: {seed_sentiment.title()}",
                'sentiment': seed_sentiment,
                'current_price': price,
                'rsi': rsi,
                'support_1': pivots.get('s1', 0.0),
                'resistance_1': pivots.get('r1', 0.0),
                'smart_money_note': 'Institutional FII/DII holdings monitored quarterly.',
                'delivery_pct': delivery_pct,
                'whale_note': whale_note
            })
        _sync_announcements_to_pg()
        print("✅ Pre-seeded live disclosures into website database.")
    except Exception as e:
        print(f"[Seed Error] {e}")

def background_worker():
    """Continuous poller for live exchange announcements."""
    print("=" * 60)
    print(f"🚀 [React Server] {APP_TITLE} Background Engine Online")
    print(f"📡 Watchlist: {', '.join(DEFAULT_WATCHLIST)}")
    print(f"⏱️ Polling Interval: {POLL_INTERVAL}s")
    print("=" * 60)

    # Seed data if empty
    seed_initial_data_if_empty()

    seen_ids = load_seen_ids()

    while True:
        try:
            # 1. Process regular watchlist filings
            process_cycle(seen_ids)
            _sync_announcements_to_pg()
            # 2. Real-time breaking high-impact news alerts (runs 24/7 with per-item deduplication)
            broadcast_realtime_high_impact_news(force=False)

            # 3. Check and broadcast Morning Pre-Market F&O Radar & High-Impact News (from 8:00 AM IST)
            ist = timezone(timedelta(hours=5, minutes=30))
            now_ist = datetime.now(ist)
            # Only run market-day scheduled Telegram broadcasts & heavy scans on weekdays (Mon=0 .. Fri=4)
            if now_ist.weekday() < 5:
                if now_ist.hour >= 8:
                    broadcast_today_fno_results(force=False)
                    broadcast_morning_high_impact_news(force=False)
                if (now_ist.hour == 8 and now_ist.minute >= 45) or (now_ist.hour == 9 and now_ist.minute < 15):
                    prepare_premarket_paper_trades_for_today()
                if (now_ist.hour == 9 and now_ist.minute >= 30) or now_ist.hour >= 10:
                    broadcast_upcoming_3day_iv_radar(force=False)
                if now_ist.hour == 14 and now_ist.minute >= 30:
                    broadcast_tomorrow_fno_results(force=False)
                if (now_ist.hour == 9 and now_ist.minute >= 35) or (now_ist.hour == 10 and now_ist.minute <= 15):
                    broadcast_daily_top1_pick(force=False)
                if 9 <= now_ist.hour <= 15:
                    broadcast_shockwave_alerts(force=False)
                    broadcast_nifty50_supertrend_alerts(force=False, interval="15m")
                    broadcast_cash_supertrend_alerts(force=False, interval="15m")
                    broadcast_swing_supertrend_alerts(force=False, interval="1h")
                if (now_ist.hour == 10 and 5 <= now_ist.minute <= 15) or (now_ist.hour == 13 and 30 <= now_ist.minute <= 40):
                    broadcast_sector_pulse(force=False)
                if now_ist.hour == 15 and now_ist.minute >= 18:
                    broadcast_swing_supertrend_alerts(force=False, interval="1d")
                    broadcast_20d_breakout_swing(force=False, universe="fno")
                if now_ist.hour == 15 and 18 <= now_ist.minute <= 40:
                    broadcast_closing_shockwave_report(force=False)
        except Exception as e:
            print(f"[Worker Error] {e}")

        time.sleep(POLL_INTERVAL)


def paper_monitor_worker():
    """Dedicated fast 30-second loop for Paper Trading, Vol Straddle, and ST Flip 20 so they never block behind 200-stock scans."""
    while True:
        try:
            now_ist = get_ist_now()
            if now_ist.weekday() < 5:
                tasks = []
                if (now_ist.hour == 9 and now_ist.minute >= 15) or now_ist.hour >= 10:
                    tasks.append(("ensure_opening_paper", ensure_opening_paper_trades_for_today))
                if 9 <= now_ist.hour <= 15:
                    tasks.extend([
                        ("intraday_paper_scan", lambda: scan_intraday_breaking_paper_trades(max_extra_per_day=3)),
                        ("monitor_paper", monitor_active_paper_trades),
                        ("rvnl_watch", broadcast_rvnl_watch_alerts),
                    ])
                for name, fn in tasks:
                    try:
                        fn()
                    except Exception as step_err:
                        print(f"[Paper Monitor:{name} Error] {step_err}")
        except Exception as e:
            print(f"[Paper Monitor Error] {e}")
        time.sleep(30)


def keepalive_worker():
    """Best-effort self-ping to /health every 8 minutes during market hours to reduce Render idle sleep."""
    import urllib.request
    base_url = os.environ.get("RENDER_EXTERNAL_URL", "https://stock-analysis-alert.onrender.com").rstrip("/")
    health_url = f"{base_url}/health"
    while True:
        try:
            now_ist = get_ist_now()
            if now_ist.weekday() < 5 and 9 <= now_ist.hour <= 15:
                req = urllib.request.Request(health_url, method="GET")
                with urllib.request.urlopen(req, timeout=8):
                    pass
        except Exception:
            pass
        time.sleep(480)


def index_supertrend_1m_worker():
    """Lightweight 30-second poller for NIFTY 50 & BANKNIFTY 1m, 5m, 15m & 1h Supertrend breakouts."""
    while True:
        try:
            broadcast_index_1m_supertrend_alerts(force=False)
            broadcast_index_5m_supertrend_alerts(force=False)
            broadcast_index_15m_supertrend_alerts(force=False)
            broadcast_index_1h_supertrend_alerts(force=False)
        except Exception as e:
            print(f"[Index 1m/5m/15m/1h Supertrend Error] {e}")
        time.sleep(30)


def vol_straddle_worker():
    """Dedicated worker for Vol Straddle so 200-stock paper/news scans never starve 09:20 AM straddle entry."""
    while True:
        try:
            now_ist = get_ist_now()
            if now_ist.weekday() < 5 and 9 <= now_ist.hour <= 15:
                try:
                    ensure_opening_vol_straddles_for_today()
                except Exception as e:
                    print(f"[VolStraddle Worker:ensure Error] {e}")
                try:
                    refresh_and_monitor_vol_straddles()
                except Exception as e:
                    print(f"[VolStraddle Worker:monitor Error] {e}")
                try:
                    ensure_result_straddles_for_today()
                except Exception as e:
                    print(f"[ResultStraddle Worker:ensure Error] {e}")
                try:
                    refresh_and_monitor_result_straddles()
                except Exception as e:
                    print(f"[ResultStraddle Worker:monitor Error] {e}")
        except Exception as e:
            print(f"[VolStraddle Worker Error] {e}")
        time.sleep(45)


def st_flip_20_worker():
    """Dedicated 30s worker for ST Flip so paper/news scans never starve intraday Supertrend flip entries."""
    while True:
        try:
            now_ist = get_ist_now()
            if now_ist.weekday() < 5 and 9 <= now_ist.hour <= 15:
                scan_and_process_st_flip_20()
        except Exception as e:
            print(f"[StFlip20 Worker Error] {e}")
        time.sleep(30)


@app.on_event("startup")
def on_startup():
    worker_thread = threading.Thread(target=background_worker, daemon=True)
    worker_thread.start()
    paper_thread = threading.Thread(target=paper_monitor_worker, daemon=True)
    paper_thread.start()
    vol_straddle_thread = threading.Thread(target=vol_straddle_worker, daemon=True)
    vol_straddle_thread.start()
    st_flip_thread = threading.Thread(target=st_flip_20_worker, daemon=True)
    st_flip_thread.start()
    index_1m_thread = threading.Thread(target=index_supertrend_1m_worker, daemon=True)
    index_1m_thread.start()
    keepalive_thread = threading.Thread(target=keepalive_worker, daemon=True)
    keepalive_thread.start()
    # Pre-warm Swing ST 1h & 1d cache in background so UI never blocks on cold boot
    threading.Thread(target=lambda: (scan_swing_supertrend_218("1h", False, "all"), scan_swing_supertrend_218("1d", False, "all")), daemon=True).start()

# API Endpoints for React Frontend
@app.get("/api/announcements")
def api_announcements(search: Optional[str] = "", limit: int = 50):
    data = get_recent_announcements(limit=limit, search=search)
    if not data and not search:
        seed_initial_data_if_empty()
        data = get_recent_announcements(limit=limit, search=search)
    return JSONResponse(content={"count": len(data), "announcements": data})

@app.get("/api/fno-results/today")
def api_fno_results_today():
    results = fetch_today_fno_results()
    return JSONResponse(content={"count": len(results), "results": results})

@app.get("/api/fno-results/tomorrow")
def api_fno_results_tomorrow(refresh: bool = False):
    data = fetch_tomorrow_fno_results(force_refresh=refresh)
    return JSONResponse(content=data)

@app.post("/api/broadcast/fno-tomorrow")
@app.get("/api/broadcast/fno-tomorrow")
def api_broadcast_fno_tomorrow(force: bool = False):
    res = broadcast_tomorrow_fno_results(force=force)
    return JSONResponse(content=res)

@app.post("/api/broadcast/fno-today-and-tomorrow")
@app.get("/api/broadcast/fno-today-and-tomorrow")
def api_broadcast_fno_today_and_tomorrow():
    today_res = broadcast_today_fno_results(force=True)
    tomorrow_res = broadcast_tomorrow_fno_results(force=True)
    return JSONResponse(content={
        "today": today_res,
        "tomorrow": tomorrow_res,
        "message": f"Today: {today_res.get('status')} ({today_res.get('message', '')}) | Tomorrow: {tomorrow_res.get('status')} ({tomorrow_res.get('message', str(tomorrow_res.get('count', 0)) + ' stocks')})"
    })

@app.get("/api/fno-results/upcoming-3day")
def api_fno_results_upcoming_3day(refresh: bool = False):
    data = fetch_upcoming_3day_fno_results(force_refresh=refresh)
    return JSONResponse(content=data)

@app.post("/api/broadcast/fno-3day-iv")
@app.get("/api/broadcast/fno-3day-iv")
def api_broadcast_fno_3day_iv(force: bool = False):
    res = broadcast_upcoming_3day_iv_radar(force=force)
    return JSONResponse(content=res)

@app.post("/api/broadcast/fno-today")
@app.get("/api/broadcast/fno-today")
def api_broadcast_fno_today(force: bool = False):
    res = broadcast_today_fno_results(force=force)
    return JSONResponse(content=res)

@app.post("/api/broadcast/fno-last-quarter")
@app.get("/api/broadcast/fno-last-quarter")
def api_broadcast_fno_last_quarter():
    res = broadcast_last_quarter_fno_report()
    return JSONResponse(content=res)

def _issue_admin_token() -> str:
    exp = int(time.time()) + _ADMIN_SESSION_TTL_SEC
    payload = str(exp).encode("utf-8")
    sig = hmac.new(ADMIN_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _verify_admin_token(token: Optional[str]) -> bool:
    if not ADMIN_SECRET or not token or "." not in token:
        return False
    try:
        exp_str, sig = token.strip().split(".", 1)
        if int(exp_str) < int(time.time()):
            return False
        expected = hmac.new(ADMIN_SECRET.encode("utf-8"), exp_str.encode("utf-8"), hashlib.sha256).hexdigest()
        return secrets.compare_digest(sig, expected)
    except Exception:
        return False


def _require_admin(
    x_admin_key: Optional[str] = None,
    x_admin_token: Optional[str] = None,
    key: Optional[str] = None,
):
    if not ADMIN_SECRET:
        raise HTTPException(status_code=503, detail="Admin access is disabled (ADMIN_SECRET env var not set)")
    if x_admin_token and _verify_admin_token(x_admin_token):
        return True
    provided = (x_admin_key or key or "").strip()
    if provided and secrets.compare_digest(provided, ADMIN_SECRET):
        return True
    raise HTTPException(status_code=401, detail="Unauthorized: Admin login required")


def _require_admin_dep(
    x_admin_key: Optional[str] = Header(default=None),
    x_admin_token: Optional[str] = Header(default=None),
):
    return _require_admin(x_admin_key=x_admin_key, x_admin_token=x_admin_token)


@app.post("/api/admin/login")
async def api_admin_login(request: Request, x_admin_key: Optional[str] = Header(default=None)):
    provided = (x_admin_key or "").strip()
    if not provided:
        try:
            body = await request.json()
            provided = str((body or {}).get("key") or "").strip()
        except Exception:
            pass
    _require_admin(x_admin_key=provided)
    return JSONResponse(content={
        "ok": True,
        "token": _issue_admin_token(),
        "expires_in_sec": _ADMIN_SESSION_TTL_SEC,
    })


@app.get("/api/admin/session")
def api_admin_session(
    x_admin_key: Optional[str] = Header(default=None),
    x_admin_token: Optional[str] = Header(default=None),
):
    ok = bool(ADMIN_SECRET) and (
        _verify_admin_token(x_admin_token)
        or (bool(x_admin_key) and secrets.compare_digest((x_admin_key or "").strip(), ADMIN_SECRET))
    )
    return JSONResponse(content={"authenticated": ok, "ttl_hours": 4})


@app.get("/api/admin/export-fno-csv")
def api_admin_export_fno_csv(
    force: bool = False,
    x_admin_key: Optional[str] = Header(default=None),
    key: Optional[str] = None
):
    _require_admin(x_admin_key=x_admin_key, key=key)
    csv_content = generate_all_fno_csv(force_refresh=force)
    return Response(
        content=csv_content,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=fno_last_quarter_all_184.csv"}
    )

@app.get("/api/fno/last-quarter-leaderboard")
def api_fno_last_quarter_leaderboard():
    data = get_fno_last_quarter_leaderboard_data()
    return JSONResponse(content={"count": len(data), "items": data})

@app.get("/api/fno/5pct-movers")
def api_fno_5pct_movers(refresh: bool = False):
    data = get_fno_5pct_movers_data(force_refresh=refresh)
    return JSONResponse(content=data)

@app.get("/api/fno/shockwaves")
def api_fno_shockwaves(refresh: bool = False):
    data = scan_fno_shockwaves(force_refresh=refresh)
    return JSONResponse(content=data)

@app.post("/api/broadcast/shockwaves")
@app.get("/api/broadcast/shockwaves")
def api_broadcast_shockwaves(force: bool = False):
    res = broadcast_shockwave_alerts(force=force)
    return JSONResponse(content=res)

@app.post("/api/broadcast/shockwaves-closing")
@app.get("/api/broadcast/shockwaves-closing")
def api_broadcast_shockwaves_closing(force: bool = False):
    res = broadcast_closing_shockwave_report(force=force)
    return JSONResponse(content=res)

@app.get("/api/earnings-volatility/{symbol}")
def api_earnings_volatility(symbol: str):
    vol = get_historical_earnings_moves(symbol)
    return JSONResponse(content=vol)

@app.get("/api/technicals/{symbol}")
def api_technicals(symbol: str):
    tech = get_stock_technicals(symbol)
    if not tech:
        return JSONResponse(status_code=404, content={"error": "Symbol not found or data unavailable"})
    return JSONResponse(content=tech)

@app.get("/api/high-impact-news")
def api_high_impact_news(refresh: bool = False):
    catalysts = get_high_impact_news_catalysts(force_refresh=refresh)
    return JSONResponse(content={"count": len(catalysts), "catalysts": catalysts})

@app.post("/api/broadcast/morning-news")
@app.get("/api/broadcast/morning-news")
def api_broadcast_morning_news(force: bool = False):
    res = broadcast_morning_high_impact_news(force=force)
    return JSONResponse(content=res)

@app.post("/api/broadcast/realtime-news")
@app.get("/api/broadcast/realtime-news")
def api_broadcast_realtime_news(force: bool = False):
    res = broadcast_realtime_high_impact_news(force=force)
    return JSONResponse(content=res)

@app.get("/api/supertrend/nifty50")
def api_supertrend_nifty50(interval: str = "15m"):
    range_str = "5d" if interval == "15m" else "3mo"
    data = scan_nifty50_supertrend_breakouts(interval=interval, range_str=range_str)
    return JSONResponse(content=data)

@app.get("/api/supertrend/index-1m")
def api_supertrend_index_1m():
    data = scan_index_1m_supertrend_breakouts()
    return JSONResponse(content=data)

@app.post("/api/broadcast/supertrend")
@app.get("/api/broadcast/supertrend")
def api_broadcast_supertrend(force: bool = False, interval: str = "15m"):
    res = broadcast_nifty50_supertrend_alerts(force=force, interval=interval)
    return JSONResponse(content=res)

def _sanitize_json(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else 0.0
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json(v) for v in obj]
    return obj


def _safe_json_response(fn, *args, **kwargs):
    try:
        return JSONResponse(content=_sanitize_json(fn(*args, **kwargs)))
    except Exception as e:
        print(f"[API Error] {fn.__name__}: {e}")
        return JSONResponse(status_code=500, content={"status": "ERROR", "message": str(e)})


@app.get("/api/supertrend/swing")
def api_supertrend_swing(interval: str = "1h", refresh: bool = False, universe: str = "all"):
    return _safe_json_response(scan_swing_supertrend_218, interval=interval, force_refresh=refresh, universe=universe)


@app.get("/api/breakout-20d")
def api_breakout_20d(refresh: bool = False, universe: str = "fno"):
    return _safe_json_response(scan_20d_breakout_swing, force_refresh=refresh, universe=universe)


@app.post("/api/broadcast/breakout-20d")
@app.get("/api/broadcast/breakout-20d")
def api_broadcast_breakout_20d(force: bool = True, universe: str = "fno"):
    return _safe_json_response(broadcast_20d_breakout_swing, force=force, universe=universe)

@app.post("/api/broadcast/supertrend-swing")
@app.get("/api/broadcast/supertrend-swing")
def api_broadcast_supertrend_swing(force: bool = False, interval: str = "1h", universe: str = "all"):
    res = broadcast_swing_supertrend_alerts(force=force, interval=interval, universe=universe)
    return JSONResponse(content=res)

@app.get("/api/paper-trading")
def api_paper_trading(mode: str = "fno", refresh: bool = False, all_days: bool = False):
    return _safe_json_response(get_paper_portfolio, mode=mode, auto_create=refresh, refresh_live=refresh, today_only=not all_days)

@app.post("/api/paper-trading/auto-pick")
def api_paper_trading_auto_pick(mode: str = "fno", force: bool = True):
    return _safe_json_response(auto_pick_and_buy_top5, mode=mode, force_refresh=force)

@app.post("/api/paper-trading/update-qty/{trade_id}")
@app.post("/api/paper-trading/update-lots/{trade_id}")
def api_paper_trading_update_qty(
    trade_id: str,
    mode: str = "fno",
    lots: Optional[int] = None,
    quantity: Optional[int] = None,
):
    data = update_paper_trade_qty(trade_id=trade_id, mode=mode, lots=lots, quantity=quantity)
    return JSONResponse(content=data)

@app.post("/api/paper-trading/close/{trade_id}")
def api_paper_trading_close(trade_id: str, mode: str = "fno"):
    data = close_paper_trade(trade_id=trade_id, mode=mode)
    return JSONResponse(content=data)

@app.post("/api/paper-trading/reset")
def api_paper_trading_reset(mode: str = "fno"):
    data = reset_paper_portfolio(mode=mode)
    return JSONResponse(content=data)

@app.get("/api/paper-trading/history")
def api_paper_trading_history(mode: Optional[str] = None, limit: int = 200):
    data = get_paper_history_report(mode=mode, limit=limit)
    return JSONResponse(content=data)


@app.get("/api/strategy-scorecard")
def api_strategy_scorecard():
    """Unified side-by-side scorecard across all 5 automated paper/live-sim strategies."""
    strategies = []
    for mode_key, label, desc in [
        ("stock", "Stock Paper Trading", "Cash Top 5 Momentum / Shockwave"),
        ("fno", "F&O Paper Trading", "F&O Futures Top 5"),
        ("options", "Options Buyer", "ATM / ITM Option Buyer"),
    ]:
        rep = get_paper_history_report(mode=mode_key, limit=500)
        tot = rep.get("totals") or {}
        trades = rep.get("trades") or []
        open_cnt = sum(1 for t in trades if t.get("status") in ("OPEN", "PENDING_OPEN"))
        closed_cnt = sum(1 for t in trades if t.get("status") == "CLOSED")
        wins = int(tot.get("wins") or 0)
        losses = int(tot.get("losses") or 0)
        decided = wins + losses
        win_rate = round((wins / decided) * 100.0, 1) if decided > 0 else 0.0
        net_pnl = round(float(tot.get("total_pnl") or 0.0), 2)
        amt = round(float(tot.get("amount_used") or 0.0), 2)
        roi = round((net_pnl / amt) * 100.0, 2) if amt > 0 else 0.0
        verdict = (
            "WINNING 🟢" if (closed_cnt > 0 and net_pnl > 0)
            else ("NEGATIVE 🔴" if (closed_cnt > 0 and net_pnl < 0)
            else ("OPEN POSITIONS 🟡" if open_cnt > 0 else "NO TRADES YET ⚪"))
        )
        strategies.append({
            "key": mode_key,
            "name": label,
            "description": desc,
            "trades_count": int(tot.get("trades_count") or len(trades)),
            "open_count": open_cnt,
            "closed_count": closed_cnt,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": win_rate,
            "amount_used": amt,
            "net_pnl": net_pnl,
            "roi_pct": roi,
            "verdict": verdict,
        })

    # ST Flip 20
    st20 = get_st_flip_20_portfolio(refresh_live=False)
    st_sum = st20.get("summary") or {}
    st_amt = round(float(st_sum.get("total_invested") or 0.0), 2)
    st_pnl = round(float(st_sum.get("total_pnl") or 0.0), 2)
    st_closed = int(st_sum.get("closed_count") or 0)
    st_open = int(st_sum.get("open_count") or 0)
    strategies.append({
        "key": "st_flip_20",
        "name": "ST Flip 20",
        "description": f"Supertrend Flip CE/PE ({st20.get('interval', '5m')})",
        "trades_count": int(st_sum.get("total_trades") or 0),
        "open_count": st_open,
        "closed_count": st_closed,
        "wins": int(st_sum.get("wins") or 0),
        "losses": int(st_sum.get("losses") or 0),
        "win_rate_pct": round(float(st_sum.get("win_rate") or 0.0), 1),
        "amount_used": st_amt,
        "net_pnl": st_pnl,
        "roi_pct": round((st_pnl / st_amt) * 100.0, 2) if st_amt > 0 else 0.0,
        "verdict": (
            "WINNING 🟢" if (st_closed > 0 and st_pnl > 0)
            else ("NEGATIVE 🔴" if (st_closed > 0 and st_pnl < 0)
            else ("OPEN POSITIONS 🟡" if st_open > 0 else "NO TRADES YET ⚪"))
        ),
    })

    # 5%+ Vol Straddle
    vs = get_vol_straddle_portfolio(refresh_live=False)
    vs_sum = vs.get("summary") or {}
    vs_amt = round(float(vs_sum.get("total_invested") or 0.0), 2)
    vs_pnl = round(float(vs_sum.get("total_pnl") or 0.0), 2)
    vs_closed = int(vs_sum.get("closed_count") or 0) + int(vs_sum.get("partial_count") or 0)
    vs_open = int(vs_sum.get("open_count") or 0)
    vs_total = int(vs_sum.get("total_straddles") or 0)
    vs_wr = round(float(vs_sum.get("win_rate") or 0.0), 1)
    vs_wins = round((vs_wr / 100.0) * vs_closed) if vs_closed > 0 else 0
    strategies.append({
        "key": "vol_straddle",
        "name": "5%+ Vol Straddle",
        "description": "9:20 ATM CE+PE Dual Straddle",
        "trades_count": vs_total,
        "open_count": vs_open,
        "closed_count": vs_closed,
        "wins": vs_wins,
        "losses": max(0, vs_closed - vs_wins),
        "win_rate_pct": vs_wr,
        "amount_used": vs_amt,
        "net_pnl": vs_pnl,
        "roi_pct": round(float(vs_sum.get("total_pnl_pct") or 0.0), 2),
        "verdict": (
            "WINNING 🟢" if (vs_closed > 0 and vs_pnl > 0)
            else ("NEGATIVE 🔴" if (vs_closed > 0 and vs_pnl < 0)
            else ("OPEN POSITIONS 🟡" if vs_open > 0 else "NO TRADES YET ⚪"))
        ),
    })

    strategies.sort(key=lambda s: (s["closed_count"] > 0, s["net_pnl"], s["win_rate_pct"]), reverse=True)
    winning = [s for s in strategies if s["closed_count"] > 0 and s["net_pnl"] > 0]
    best = winning[0] if winning else None

    overall_trades = sum(s["trades_count"] for s in strategies)
    overall_closed = sum(s["closed_count"] for s in strategies)
    overall_wins = sum(s["wins"] for s in strategies)
    overall_losses = sum(s["losses"] for s in strategies)
    overall_pnl = round(sum(s["net_pnl"] for s in strategies), 2)
    overall_amt = round(sum(s["amount_used"] for s in strategies), 2)

    return JSONResponse(content={
        "status": "OK",
        "best_strategy": best,
        "overall": {
            "trades_count": overall_trades,
            "closed_count": overall_closed,
            "wins": overall_wins,
            "losses": overall_losses,
            "win_rate_pct": round((overall_wins / (overall_wins + overall_losses)) * 100.0, 1) if (overall_wins + overall_losses) > 0 else 0.0,
            "amount_used": overall_amt,
            "net_pnl": overall_pnl,
            "roi_pct": round((overall_pnl / overall_amt) * 100.0, 2) if overall_amt > 0 else 0.0,
        },
        "strategies": strategies,
    })


@app.get("/api/vol-straddle")
def api_vol_straddle_portfolio(refresh: bool = False):
    return _safe_json_response(get_vol_straddle_portfolio, refresh_live=refresh)


@app.get("/api/vol-straddle/scan")
def api_vol_straddle_scan(min_move: float = 5.0):
    return _safe_json_response(scan_top5_volume_5pct_movers, min_move_pct=min_move)


@app.post("/api/vol-straddle/auto-enter")
def api_vol_straddle_auto_enter(target_pct: Optional[float] = None, min_move: float = 5.0):
    return _safe_json_response(auto_enter_vol_straddles, target_pct=target_pct, min_move_pct=min_move)


@app.post("/api/vol-straddle/target")
def api_vol_straddle_target(target_pct: float = 28.0):
    return _safe_json_response(set_vol_straddle_target, target_pct=target_pct)


@app.get("/api/result-straddle")
def api_result_straddle_portfolio(refresh: bool = False):
    return _safe_json_response(get_result_straddle_portfolio, refresh_live=refresh)


@app.post("/api/result-straddle/auto-enter")
def api_result_straddle_auto_enter(target_pct: Optional[float] = None):
    return _safe_json_response(auto_enter_result_straddles, target_pct=target_pct, respect_timing=False)


@app.post("/api/result-straddle/target")
def api_result_straddle_target(target_pct: float = 28.0):
    return _safe_json_response(set_result_straddle_target, target_pct=target_pct)


@app.post("/api/result-straddle/close/{straddle_id}")
def api_result_straddle_close(straddle_id: str, leg: str = "BOTH"):
    return _safe_json_response(close_result_straddle_leg, straddle_id=straddle_id, leg=leg)


@app.post("/api/result-straddle/reset")
def api_result_straddle_reset():
    return _safe_json_response(reset_result_straddles)


@app.post("/api/vol-straddle/close/{straddle_id}")
def api_vol_straddle_close(straddle_id: str, leg: str = "BOTH"):
    return _safe_json_response(close_vol_straddle_leg, straddle_id=straddle_id, leg=leg)


@app.post("/api/vol-straddle/reset")
def api_vol_straddle_reset():
    return _safe_json_response(reset_vol_straddles)


@app.get("/api/st-flip-20")
def api_st_flip_20_portfolio(refresh: bool = False):
    return _safe_json_response(get_st_flip_20_portfolio, refresh_live=refresh)


@app.post("/api/st-flip-20/reroll")
def api_st_flip_20_reroll(interval: Optional[str] = None):
    return _safe_json_response(reroll_5_random_fno_and_reset, interval=interval)


@app.post("/api/st-flip-20/interval")
def api_st_flip_20_interval(interval: str = "15m"):
    return _safe_json_response(set_st_flip_interval, interval=interval)


@app.post("/api/st-flip-20/close/{trade_id}")
def api_st_flip_20_close(trade_id: str):
    return _safe_json_response(close_st_flip_trade, trade_id=trade_id)


@app.get("/api/daily-top1")
def api_daily_top1(refresh: bool = False):
    return _safe_json_response(get_daily_top1_stock_pick, refresh=refresh)


@app.get("/api/sector-pulse")
def api_sector_pulse(refresh: bool = False):
    return JSONResponse(content=get_sector_pulse(force_refresh=refresh))


@app.get("/api/broadcast/sector-pulse")
def api_broadcast_sector_pulse(force: bool = True):
    return JSONResponse(content=broadcast_sector_pulse(force=force))


@app.get("/api/upstox/status")
def api_upstox_status(probe: bool = False):
    status = get_upstox_status()
    if probe and status.get("connected"):
        from upstox_client import fetch_upstox_option_chain, get_batch_quotes
        t0 = time.time()
        quotes = get_batch_quotes(["RELIANCE", "BEL", "^NSEI"])
        oc = fetch_upstox_option_chain("BEL")
        status["probe"] = {
            "latency_ms": round((time.time() - t0) * 1000),
            "quotes_ok": len(quotes) > 0,
            "quotes_sample": quotes,
            "option_chain_ok": bool(oc.get("strikes")),
            "option_chain_expiry": oc.get("expiry", ""),
            "option_chain_strikes": len(oc.get("strikes", [])),
        }
    return JSONResponse(content=status)


@app.get("/api/upstox/login")
def api_upstox_login():
    url = get_login_url()
    if not url:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "Set UPSTOX_API_KEY and UPSTOX_API_SECRET in Render Environment Variables first."},
        )
    return RedirectResponse(url=url)


@app.get("/callback")
@app.get("/api/upstox/callback")
def api_upstox_callback(code: Optional[str] = None, error: Optional[str] = None):
    if error or not code:
        return HTMLResponse(
            content=f"<h2>Upstox Login Failed</h2><p>{error or 'Missing authorization code.'}</p><p><a href='/'>Back to Dashboard</a></p>",
            status_code=400,
        )
    res = exchange_code_for_token(code)
    if not res.get("ok"):
        return HTMLResponse(
            content=f"<h2>Upstox Token Exchange Error</h2><pre>{res.get('error')}</pre><p><a href='/api/upstox/login'>Retry Login</a></p>",
            status_code=400,
        )
    return HTMLResponse(
        content=(
            f"<h2>Upstox Connected for {res.get('session_date')}!</h2>"
            f"<p>User: <b>{res.get('user_name')}</b> | Updated: {res.get('updated_at')}</p>"
            "<p>Real-time batch quotes, option chain, and 1-min shockwave scanning are now active.</p>"
            "<p><a href='/'>Go to Dashboard</a></p>"
        )
    )

@app.api_route("/googlecfdf6c55ac54d220.html", methods=["GET", "HEAD"])
def google_site_verification_file():
    return Response(
        content="google-site-verification: googlecfdf6c55ac54d220.html",
        media_type="text/html; charset=utf-8"
    )


@app.api_route("/robots.txt", methods=["GET", "HEAD"])
def robots_txt():
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/admin/\n"
        "Sitemap: https://stock-analysis-alert.onrender.com/sitemap.xml\n"
    )
    return Response(content=content, media_type="text/plain; charset=utf-8")


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"])
def sitemap_xml():
    today_iso = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        '  <url>\n'
        '    <loc>https://stock-analysis-alert.onrender.com/</loc>\n'
        f'    <lastmod>{today_iso}</lastmod>\n'
        '    <changefreq>daily</changefreq>\n'
        '    <priority>1.0</priority>\n'
        '  </url>\n'
        '</urlset>\n'
    )
    return Response(content=xml, media_type="application/xml; charset=utf-8")


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok", "app": APP_TITLE, "timestamp": datetime.now().isoformat()}

# Serve React 18 SPA
@app.api_route("/", methods=["GET", "HEAD"])
def serve_react_app():
    return FileResponse(TEMPLATE_FILE)

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 10000))
    uvicorn.run("server:app", host="0.0.0.0", port=port)
