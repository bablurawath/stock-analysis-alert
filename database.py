import json
import os
import sqlite3
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Any, Optional

try:
    import psycopg2
except ImportError:
    psycopg2 = None

DB_PATH = Path(__file__).resolve().parent / "stock_alerts.db"


def _get_postgres_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url

def get_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    """Initializes the SQLite schema."""
    with get_connection() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS announcements (
            id TEXT PRIMARY KEY,
            symbol TEXT,
            company_name TEXT,
            subject TEXT,
            details TEXT,
            pdf_url TEXT,
            announced_at TEXT,
            ai_summary TEXT,
            sentiment TEXT,
            current_price REAL,
            rsi REAL,
            support_1 REAL,
            resistance_1 REAL,
            smart_money_note TEXT,
            delivery_pct REAL DEFAULT 50.0,
            whale_note TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)
        # Safe migration if columns don't exist
        try:
            conn.execute("ALTER TABLE announcements ADD COLUMN delivery_pct REAL DEFAULT 50.0")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE announcements ADD COLUMN whale_note TEXT DEFAULT ''")
        except Exception:
            pass

        # Dedicated Persistent Table for Quality Accumulation Stocks
        conn.execute("""
        CREATE TABLE IF NOT EXISTS accumulation_stocks (
            symbol TEXT PRIMARY KEY,
            category TEXT,
            exchange TEXT,
            name TEXT,
            sector TEXT,
            current_price REAL,
            high52 REAL,
            low52 REAL,
            discount_from_peak REAL,
            range_pct REAL,
            rsi REAL,
            rsi_badge TEXT,
            accumulation_score INTEGER,
            grade TEXT,
            verdict TEXT,
            delivery_pct REAL,
            pivots_json TEXT,
            tranches_json TEXT,
            upside_json TEXT,
            moat TEXT,
            sentiment_catalyst TEXT,
            promoter_status TEXT,
            institution_status TEXT,
            roce TEXT,
            debt_equity TEXT,
            sales_growth_yoy TEXT,
            pat_growth_yoy TEXT,
            recent_quarters_trend TEXT,
            divergence_note TEXT,
            promoter_integrity_note TEXT,
            whale_note TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS paper_trading_state (
            mode_key TEXT PRIMARY KEY,
            state_json TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS paper_trade_history (
            trade_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            status TEXT NOT NULL,
            quantity INTEGER DEFAULT 0,
            lots INTEGER DEFAULT 0,
            entry_price REAL DEFAULT 0,
            exit_price REAL DEFAULT 0,
            amount_used REAL DEFAULT 0,
            notional_value REAL DEFAULT 0,
            pnl REAL DEFAULT 0,
            pnl_pct REAL DEFAULT 0,
            exit_reason TEXT DEFAULT '',
            source TEXT DEFAULT '',
            headline TEXT DEFAULT '',
            conviction_score INTEGER DEFAULT 0,
            opened_at TEXT DEFAULT '',
            closed_at TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.commit()

    pg_url = _get_postgres_url()
    if pg_url and psycopg2 is not None:
        try:
            with psycopg2.connect(pg_url, connect_timeout=8) as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute("""
                    CREATE TABLE IF NOT EXISTS paper_trading_state (
                        mode_key TEXT PRIMARY KEY,
                        state_json TEXT NOT NULL,
                        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    )
                    """)
                    cur.execute("""
                    CREATE TABLE IF NOT EXISTS paper_trade_history (
                        trade_id TEXT PRIMARY KEY,
                        mode TEXT NOT NULL,
                        trade_date TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL,
                        status TEXT NOT NULL,
                        quantity INTEGER DEFAULT 0,
                        lots INTEGER DEFAULT 0,
                        entry_price REAL DEFAULT 0,
                        exit_price REAL DEFAULT 0,
                        amount_used REAL DEFAULT 0,
                        notional_value REAL DEFAULT 0,
                        pnl REAL DEFAULT 0,
                        pnl_pct REAL DEFAULT 0,
                        exit_reason TEXT DEFAULT '',
                        source TEXT DEFAULT '',
                        headline TEXT DEFAULT '',
                        conviction_score INTEGER DEFAULT 0,
                        opened_at TEXT DEFAULT '',
                        closed_at TEXT DEFAULT '',
                        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    )
                    """)
                pg_conn.commit()
        except Exception as e:
            print(f"[DB] Postgres init skipped/failed: {e}")

def save_accumulation_stock(stock: Dict[str, Any]):
    """Saves or updates an accumulation stock record on disk in SQLite."""
    import json
    with get_connection() as conn:
        conn.execute("""
        INSERT OR REPLACE INTO accumulation_stocks (
            symbol, category, exchange, name, sector, current_price,
            high52, low52, discount_from_peak, range_pct, rsi, rsi_badge,
            accumulation_score, grade, verdict, delivery_pct,
            pivots_json, tranches_json, upside_json, moat, sentiment_catalyst,
            promoter_status, institution_status, roce, debt_equity,
            sales_growth_yoy, pat_growth_yoy, recent_quarters_trend,
            divergence_note, promoter_integrity_note, whale_note, updated_at
        ) VALUES (
            :symbol, :category, :exchange, :name, :sector, :current_price,
            :high52, :low52, :discount_from_peak, :range_pct, :rsi, :rsi_badge,
            :accumulation_score, :grade, :verdict, :delivery_pct,
            :pivots_json, :tranches_json, :upside_json, :moat, :sentiment_catalyst,
            :promoter_status, :institution_status, :roce, :debt_equity,
            :sales_growth_yoy, :pat_growth_yoy, :recent_quarters_trend,
            :divergence_note, :promoter_integrity_note, :whale_note, CURRENT_TIMESTAMP
        )
        """, {
            "symbol": stock.get("symbol"),
            "category": stock.get("category"),
            "exchange": stock.get("exchange"),
            "name": stock.get("name"),
            "sector": stock.get("sector"),
            "current_price": stock.get("current_price"),
            "high52": stock.get("52w_high"),
            "low52": stock.get("52w_low"),
            "discount_from_peak": stock.get("discount_from_peak"),
            "range_pct": stock.get("range_pct"),
            "rsi": stock.get("rsi"),
            "rsi_badge": stock.get("rsi_badge"),
            "accumulation_score": stock.get("accumulation_score"),
            "grade": stock.get("grade"),
            "verdict": stock.get("verdict"),
            "delivery_pct": stock.get("delivery_pct"),
            "pivots_json": json.dumps(stock.get("pivots", {})),
            "tranches_json": json.dumps(stock.get("tranches", {})),
            "upside_json": json.dumps(stock.get("upside", {})),
            "moat": stock.get("moat", ""),
            "sentiment_catalyst": stock.get("sentiment_catalyst", ""),
            "promoter_status": stock.get("promoter_status", ""),
            "institution_status": stock.get("institution_status", ""),
            "roce": stock.get("roce", ""),
            "debt_equity": stock.get("debt_equity", ""),
            "sales_growth_yoy": stock.get("sales_growth_yoy", ""),
            "pat_growth_yoy": stock.get("pat_growth_yoy", ""),
            "recent_quarters_trend": stock.get("recent_quarters_trend", ""),
            "divergence_note": stock.get("divergence_note", ""),
            "promoter_integrity_note": stock.get("promoter_integrity_note", ""),
            "whale_note": stock.get("whale_note", "")
        })
        conn.execute("""
        CREATE TABLE IF NOT EXISTS paper_trading_state (
            mode_key TEXT PRIMARY KEY,
            state_json TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS paper_trade_history (
            trade_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            status TEXT NOT NULL,
            quantity INTEGER DEFAULT 0,
            lots INTEGER DEFAULT 0,
            entry_price REAL DEFAULT 0,
            exit_price REAL DEFAULT 0,
            amount_used REAL DEFAULT 0,
            notional_value REAL DEFAULT 0,
            pnl REAL DEFAULT 0,
            pnl_pct REAL DEFAULT 0,
            exit_reason TEXT DEFAULT '',
            source TEXT DEFAULT '',
            headline TEXT DEFAULT '',
            conviction_score INTEGER DEFAULT 0,
            opened_at TEXT DEFAULT '',
            closed_at TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.commit()

    pg_url = _get_postgres_url()
    if pg_url and psycopg2 is not None:
        try:
            with psycopg2.connect(pg_url, connect_timeout=8) as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute("""
                    CREATE TABLE IF NOT EXISTS paper_trading_state (
                        mode_key TEXT PRIMARY KEY,
                        state_json TEXT NOT NULL,
                        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    )
                    """)
                    cur.execute("""
                    CREATE TABLE IF NOT EXISTS paper_trade_history (
                        trade_id TEXT PRIMARY KEY,
                        mode TEXT NOT NULL,
                        trade_date TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL,
                        status TEXT NOT NULL,
                        quantity INTEGER DEFAULT 0,
                        lots INTEGER DEFAULT 0,
                        entry_price REAL DEFAULT 0,
                        exit_price REAL DEFAULT 0,
                        amount_used REAL DEFAULT 0,
                        notional_value REAL DEFAULT 0,
                        pnl REAL DEFAULT 0,
                        pnl_pct REAL DEFAULT 0,
                        exit_reason TEXT DEFAULT '',
                        source TEXT DEFAULT '',
                        headline TEXT DEFAULT '',
                        conviction_score INTEGER DEFAULT 0,
                        opened_at TEXT DEFAULT '',
                        closed_at TEXT DEFAULT '',
                        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    )
                    """)
                pg_conn.commit()
        except Exception as e:
            print(f"[DB] Postgres init skipped/failed: {e}")

def get_saved_accumulation_stocks(category: str = "ALL") -> List[Dict[str, Any]]:
    """Loads cached accumulation stocks from SQLite database on disk."""
    import json
    init_db()
    with get_connection() as conn:
        if category and category.upper() != "ALL":
            rows = conn.execute(
                "SELECT * FROM accumulation_stocks WHERE category = ? ORDER BY accumulation_score DESC",
                (category.upper(),)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM accumulation_stocks ORDER BY accumulation_score DESC"
            ).fetchall()

        results = []
        for r in rows:
            try:
                pivots = json.loads(r["pivots_json"]) if r["pivots_json"] else {}
                tranches = json.loads(r["tranches_json"]) if r["tranches_json"] else {}
                upside = json.loads(r["upside_json"]) if r["upside_json"] else {}
            except Exception:
                pivots, tranches, upside = {}, {}, {}

            results.append({
                "symbol": r["symbol"],
                "category": r["category"],
                "exchange": r["exchange"],
                "name": r["name"],
                "sector": r["sector"],
                "current_price": r["current_price"],
                "52w_high": r["high52"],
                "52w_low": r["low52"],
                "discount_from_peak": r["discount_from_peak"],
                "range_pct": r["range_pct"],
                "rsi": r["rsi"],
                "rsi_badge": r["rsi_badge"],
                "accumulation_score": r["accumulation_score"],
                "grade": r["grade"],
                "verdict": r["verdict"],
                "delivery_pct": r["delivery_pct"],
                "pivots": pivots,
                "tranches": tranches,
                "upside": upside,
                "moat": r["moat"],
                "sentiment_catalyst": r["sentiment_catalyst"],
                "promoter_status": r["promoter_status"],
                "institution_status": r["institution_status"],
                "roce": r["roce"],
                "debt_equity": r["debt_equity"],
                "sales_growth_yoy": r["sales_growth_yoy"],
                "pat_growth_yoy": r["pat_growth_yoy"],
                "recent_quarters_trend": r["recent_quarters_trend"],
                "divergence_note": r["divergence_note"],
                "promoter_integrity_note": r["promoter_integrity_note"],
                "whale_note": r["whale_note"],
                "updated_at": r["updated_at"]
            })
        return results

def save_announcement(data: Dict[str, Any]):
    """Saves or updates an announcement breakdown."""
    payload = {
        "id": data.get("id"),
        "symbol": data.get("symbol"),
        "company_name": data.get("company_name"),
        "subject": data.get("subject"),
        "details": data.get("details", ""),
        "pdf_url": data.get("pdf_url", ""),
        "announced_at": data.get("announced_at", "Recently"),
        "ai_summary": data.get("ai_summary", ""),
        "sentiment": data.get("sentiment", "NEUTRAL"),
        "current_price": data.get("current_price", 0.0),
        "rsi": data.get("rsi", 50.0),
        "support_1": data.get("support_1", 0.0),
        "resistance_1": data.get("resistance_1", 0.0),
        "smart_money_note": data.get("smart_money_note", ""),
        "delivery_pct": data.get("delivery_pct", 50.0),
        "whale_note": data.get("whale_note", "")
    }

    with get_connection() as conn:
        conn.execute("""
        INSERT OR REPLACE INTO announcements (
            id, symbol, company_name, subject, details, pdf_url,
            announced_at, ai_summary, sentiment, current_price,
            rsi, support_1, resistance_1, smart_money_note,
            delivery_pct, whale_note, created_at
        ) VALUES (
            :id, :symbol, :company_name, :subject, :details, :pdf_url,
            :announced_at, :ai_summary, :sentiment, :current_price,
            :rsi, :support_1, :resistance_1, :smart_money_note,
            :delivery_pct, :whale_note, CURRENT_TIMESTAMP
        )
        """, payload)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS paper_trading_state (
            mode_key TEXT PRIMARY KEY,
            state_json TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS paper_trade_history (
            trade_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            status TEXT NOT NULL,
            quantity INTEGER DEFAULT 0,
            lots INTEGER DEFAULT 0,
            entry_price REAL DEFAULT 0,
            exit_price REAL DEFAULT 0,
            amount_used REAL DEFAULT 0,
            notional_value REAL DEFAULT 0,
            pnl REAL DEFAULT 0,
            pnl_pct REAL DEFAULT 0,
            exit_reason TEXT DEFAULT '',
            source TEXT DEFAULT '',
            headline TEXT DEFAULT '',
            conviction_score INTEGER DEFAULT 0,
            opened_at TEXT DEFAULT '',
            closed_at TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.commit()

    pg_url = _get_postgres_url()
    if pg_url and psycopg2 is not None:
        try:
            with psycopg2.connect(pg_url, connect_timeout=8) as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute("""
                    CREATE TABLE IF NOT EXISTS paper_trading_state (
                        mode_key TEXT PRIMARY KEY,
                        state_json TEXT NOT NULL,
                        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    )
                    """)
                    cur.execute("""
                    CREATE TABLE IF NOT EXISTS paper_trade_history (
                        trade_id TEXT PRIMARY KEY,
                        mode TEXT NOT NULL,
                        trade_date TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL,
                        status TEXT NOT NULL,
                        quantity INTEGER DEFAULT 0,
                        lots INTEGER DEFAULT 0,
                        entry_price REAL DEFAULT 0,
                        exit_price REAL DEFAULT 0,
                        amount_used REAL DEFAULT 0,
                        notional_value REAL DEFAULT 0,
                        pnl REAL DEFAULT 0,
                        pnl_pct REAL DEFAULT 0,
                        exit_reason TEXT DEFAULT '',
                        source TEXT DEFAULT '',
                        headline TEXT DEFAULT '',
                        conviction_score INTEGER DEFAULT 0,
                        opened_at TEXT DEFAULT '',
                        closed_at TEXT DEFAULT '',
                        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    )
                    """)
                pg_conn.commit()
        except Exception as e:
            print(f"[DB] Postgres init skipped/failed: {e}")

def get_recent_announcements(limit: int = 50, search: str = "") -> List[Dict[str, Any]]:
    """Retrieves cached announcements for the website frontend (rehydrates from Postgres if SQLite is empty)."""
    with get_connection() as conn:
        if search:
            query = """
            SELECT * FROM announcements 
            WHERE symbol LIKE ? OR company_name LIKE ? OR subject LIKE ?
            ORDER BY created_at DESC LIMIT ?
            """
            pattern = f"%{search.strip().upper()}%"
            rows = conn.execute(query, (pattern, pattern, pattern, limit)).fetchall()
        else:
            query = "SELECT * FROM announcements ORDER BY created_at DESC LIMIT ?"
            rows = conn.execute(query, (limit,)).fetchall()

        if rows:
            return [dict(row) for row in rows]

    # Rehydrate ephemeral SQLite from Postgres cache on fresh Render deploy/restart
    if not search:
        cached = load_kv_state("announcements_cache")
        cached_items = (cached or {}).get("announcements") or []
        if cached_items:
            for item in cached_items:
                try:
                    save_announcement(item)
                except Exception:
                    pass
            return cached_items[:limit]
    return []

def load_kv_state(mode_key: str) -> Optional[Dict[str, Any]]:
    """Loads a JSON dict keyed by `mode_key` from Postgres (if DATABASE_URL is set) or SQLite."""
    pg_url = _get_postgres_url()
    if pg_url and psycopg2 is not None:
        try:
            with psycopg2.connect(pg_url, connect_timeout=8) as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute(
                        "SELECT state_json FROM paper_trading_state WHERE mode_key = %s",
                        (mode_key,),
                    )
                    row = cur.fetchone()
                    if row and row[0]:
                        data = json.loads(row[0])
                        if isinstance(data, dict):
                            return data
        except Exception as e:
            print(f"[DB] Postgres load_kv_state({mode_key}) error: {e}")

    try:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT state_json FROM paper_trading_state WHERE mode_key = ?",
                (mode_key,),
            ).fetchone()
            if row and row["state_json"]:
                data = json.loads(row["state_json"])
                if isinstance(data, dict):
                    return data
    except Exception as e:
        print(f"[DB] SQLite load_kv_state({mode_key}) error: {e}")
    return None


def save_kv_state(mode_key: str, state: Dict[str, Any]) -> bool:
    """Persists a JSON dict keyed by `mode_key` to Postgres (if DATABASE_URL is set) and SQLite."""
    payload = json.dumps(state)
    saved_remote = False
    pg_url = _get_postgres_url()
    if pg_url and psycopg2 is not None:
        try:
            with psycopg2.connect(pg_url, connect_timeout=8) as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO paper_trading_state (mode_key, state_json, updated_at)
                        VALUES (%s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (mode_key) DO UPDATE
                        SET state_json = EXCLUDED.state_json,
                            updated_at = CURRENT_TIMESTAMP
                        """,
                        (mode_key, payload),
                    )
                pg_conn.commit()
                saved_remote = True
        except Exception as e:
            print(f"[DB] Postgres save_kv_state({mode_key}) error: {e}")

    try:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO paper_trading_state (mode_key, state_json, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                """,
                (mode_key, payload),
            )
            conn.commit()
            return True
    except Exception as e:
        print(f"[DB] SQLite save_kv_state({mode_key}) error: {e}")
        return saved_remote


def load_paper_trading_state() -> Optional[Dict[str, Any]]:
    """Loads persisted paper trading state from Postgres (if DATABASE_URL is set) or SQLite."""
    return load_kv_state("all_modes")


def save_paper_trading_state(state: Dict[str, Any]) -> bool:
    """Persists paper trading state to Postgres (if DATABASE_URL is set) and SQLite."""
    return save_kv_state("all_modes", state)


def upsert_paper_trades_history(mode: str, trades: List[Dict[str, Any]]) -> None:
    """Upserts today's and closed paper trades into the persistent trade history table."""
    if not trades:
        return
    rows = []
    for t in trades:
        tid = str(t.get("id") or "").strip()
        sym = str(t.get("symbol") or "").strip().upper()
        t_date = str(t.get("trade_date") or "").strip()
        if not tid or not sym or not t_date:
            continue
        status = str(t.get("status") or "OPEN").upper()
        if status == "PENDING_OPEN":
            continue
        entry_px = float(t.get("entry_price") or 0.0)
        exit_px = float(t.get("exit_price") or t.get("current_price") or entry_px)
        qty = int(t.get("quantity") or 0)
        lots = int(t.get("lots") or 0)
        notional = float(t.get("notional_value") or (entry_px * qty))
        amount_used = float(t.get("est_margin") or notional)
        pnl_val = float(t.get("realized_pnl") if status == "CLOSED" and t.get("realized_pnl") is not None else (t.get("pnl") or 0.0))
        pnl_pct = float(t.get("pnl_pct") or 0.0)
        rows.append((
            tid,
            mode,
            t_date,
            sym,
            str(t.get("option_type") or t.get("side") or "LONG"),
            status,
            qty,
            lots,
            round(entry_px, 2),
            round(exit_px, 2),
            round(amount_used, 2),
            round(notional, 2),
            round(pnl_val, 2),
            round(pnl_pct, 2),
            str(t.get("exit_reason") or ""),
            str(t.get("news_source") or t.get("source") or ""),
            str(t.get("news_headline") or t.get("headline") or "")[:240],
            int(t.get("conviction_score") or 0),
            str(t.get("opened_at") or t.get("created_at") or ""),
            str(t.get("closed_at") or ""),
        ))

    if not rows:
        return

    pg_url = _get_postgres_url()
    if pg_url and psycopg2 is not None:
        try:
            with psycopg2.connect(pg_url, connect_timeout=8) as pg_conn:
                with pg_conn.cursor() as cur:
                    for r in rows:
                        cur.execute(
                            """
                            INSERT INTO paper_trade_history (
                                trade_id, mode, trade_date, symbol, side, status,
                                quantity, lots, entry_price, exit_price, amount_used,
                                notional_value, pnl, pnl_pct, exit_reason, source,
                                headline, conviction_score, opened_at, closed_at, updated_at
                            ) VALUES (
                                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP
                            )
                            ON CONFLICT (trade_id) DO UPDATE SET
                                status = EXCLUDED.status,
                                quantity = EXCLUDED.quantity,
                                lots = EXCLUDED.lots,
                                exit_price = EXCLUDED.exit_price,
                                amount_used = EXCLUDED.amount_used,
                                notional_value = EXCLUDED.notional_value,
                                pnl = EXCLUDED.pnl,
                                pnl_pct = EXCLUDED.pnl_pct,
                                exit_reason = EXCLUDED.exit_reason,
                                opened_at = CASE WHEN COALESCE(paper_trade_history.opened_at, '') = '' THEN EXCLUDED.opened_at ELSE paper_trade_history.opened_at END,
                                closed_at = EXCLUDED.closed_at,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE paper_trade_history.status <> 'CLOSED'
                            """,
                            r,
                        )
                pg_conn.commit()
        except Exception as e:
            print(f"[DB] Postgres upsert_paper_trades_history error: {e}")

    try:
        with get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO paper_trade_history (
                    trade_id, mode, trade_date, symbol, side, status,
                    quantity, lots, entry_price, exit_price, amount_used,
                    notional_value, pnl, pnl_pct, exit_reason, source,
                    headline, conviction_score, opened_at, closed_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(trade_id) DO UPDATE SET
                    status = excluded.status,
                    quantity = excluded.quantity,
                    lots = excluded.lots,
                    exit_price = excluded.exit_price,
                    amount_used = excluded.amount_used,
                    notional_value = excluded.notional_value,
                    pnl = excluded.pnl,
                    pnl_pct = excluded.pnl_pct,
                    exit_reason = excluded.exit_reason,
                    opened_at = CASE WHEN COALESCE(paper_trade_history.opened_at, '') = '' THEN excluded.opened_at ELSE paper_trade_history.opened_at END,
                    closed_at = excluded.closed_at,
                    updated_at = CURRENT_TIMESTAMP
                WHERE paper_trade_history.status <> 'CLOSED'
                """,
                rows,
            )
            conn.commit()
    except Exception as e:
        print(f"[DB] SQLite upsert_paper_trades_history error: {e}")


def get_paper_trade_history(mode: Optional[str] = None, limit: int = 200) -> Dict[str, Any]:
    """Returns persistent trade history rows and day-by-day capital & P&L summaries."""
    cols = (
        "trade_id, mode, trade_date, symbol, side, status, quantity, lots, "
        "entry_price, exit_price, amount_used, notional_value, pnl, pnl_pct, "
        "exit_reason, source, headline, conviction_score, opened_at, closed_at"
    )
    records: List[Dict[str, Any]] = []
    pg_url = _get_postgres_url()
    loaded_pg = False
    if pg_url and psycopg2 is not None:
        try:
            with psycopg2.connect(pg_url, connect_timeout=8) as pg_conn:
                with pg_conn.cursor() as cur:
                    if mode:
                        cur.execute(
                            f"SELECT {cols} FROM paper_trade_history WHERE mode = %s ORDER BY trade_date DESC, updated_at DESC LIMIT %s",
                            (mode, limit),
                        )
                    else:
                        cur.execute(
                            f"SELECT {cols} FROM paper_trade_history ORDER BY trade_date DESC, updated_at DESC LIMIT %s",
                            (limit,),
                        )
                    col_names = [c.strip() for c in cols.split(",")]
                    for row in cur.fetchall():
                        records.append(dict(zip(col_names, row)))
                    loaded_pg = True
        except Exception as e:
            print(f"[DB] Postgres get_paper_trade_history error: {e}")

    if not loaded_pg:
        try:
            with get_connection() as conn:
                if mode:
                    q_rows = conn.execute(
                        f"SELECT {cols} FROM paper_trade_history WHERE mode = ? ORDER BY trade_date DESC, updated_at DESC LIMIT ?",
                        (mode, limit),
                    ).fetchall()
                else:
                    q_rows = conn.execute(
                        f"SELECT {cols} FROM paper_trade_history ORDER BY trade_date DESC, updated_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                records = [dict(r) for r in q_rows]
        except Exception as e:
            print(f"[DB] SQLite get_paper_trade_history error: {e}")

    records = [r for r in records if str(r.get("status") or "").upper() != "PENDING_OPEN"]

    by_day: Dict[str, Dict[str, Any]] = {}
    total_amt = 0.0
    total_pnl = 0.0
    total_wins = 0
    total_losses = 0

    for rec in records:
        d = rec["trade_date"]
        amt = float(rec.get("amount_used") or 0.0)
        pnl = float(rec.get("pnl") or 0.0)
        st = rec.get("status")
        if st != "PENDING_OPEN":
            total_amt += amt
            total_pnl += pnl
            if pnl > 0:
                total_wins += 1
            elif pnl < 0:
                total_losses += 1
        day = by_day.setdefault(d, {
            "trade_date": d,
            "trades_count": 0,
            "open_count": 0,
            "closed_count": 0,
            "amount_used": 0.0,
            "total_pnl": 0.0,
            "wins": 0,
            "losses": 0,
            "roi_pct": 0.0,
        })
        day["trades_count"] += 1
        if st == "OPEN":
            day["open_count"] += 1
        elif st == "CLOSED":
            day["closed_count"] += 1
        if st != "PENDING_OPEN":
            day["amount_used"] += amt
            day["total_pnl"] += pnl
            if pnl > 0:
                day["wins"] += 1
            elif pnl < 0:
                day["losses"] += 1

    daily_summary = []
    for d in sorted(by_day.keys(), reverse=True):
        item = by_day[d]
        item["amount_used"] = round(item["amount_used"], 2)
        item["total_pnl"] = round(item["total_pnl"], 2)
        item["roi_pct"] = round((item["total_pnl"] / item["amount_used"]) * 100.0, 2) if item["amount_used"] > 0 else 0.0
        daily_summary.append(item)

    return {
        "status": "OK",
        "mode": mode or "all",
        "totals": {
            "trades_count": len(records),
            "amount_used": round(total_amt, 2),
            "total_pnl": round(total_pnl, 2),
            "wins": total_wins,
            "losses": total_losses,
            "roi_pct": round((total_pnl / total_amt) * 100.0, 2) if total_amt > 0 else 0.0,
        },
        "daily_summary": daily_summary,
        "trades": records,
    }


# Auto-initialize on import
init_db()
