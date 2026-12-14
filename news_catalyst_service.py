import time
import hashlib
import requests
import json
import re
import urllib3
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional
from pathlib import Path
from email.utils import parsedate_to_datetime
from technicals import get_stock_technicals
from telegram_client import send_telegram_alert
from fno_service import NSE_FNO_SYMBOLS, get_fno_lot_size, get_strike_step

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = Path(__file__).resolve().parent
NEWS_CACHE_FILE = BASE_DIR / "high_impact_news.json"
NEWS_BROADCAST_LOG = BASE_DIR / "news_broadcasts.json"
REALTIME_NEWS_LOG = BASE_DIR / "realtime_news_sent.json"

NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/"
}

# Mapping common company names and media aliases to official NSE F&O symbols
COMPANY_ALIASES = {
    # Telecom & Key Movers
    "VODAFONE": "IDEA", "VODAFONE IDEA": "IDEA", "VI ": "IDEA", "IDEA": "IDEA",
    "INDUS TOWERS": "INDUSTOWER", "BHARTI AIRTEL": "BHARTIARTL", "AIRTEL": "BHARTIARTL",
    "TATA TELE": "TTML",
    # Large Cap & F&O Leaders
    "RELIANCE": "RELIANCE", "TATA MOTORS": "TATAMOTORS", "TATA STEEL": "TATASTEEL", "TCS": "TCS",
    "TATA CONSULTANCY": "TCS", "INFOSYS": "INFY", "HDFC BANK": "HDFCBANK", "ICICI BANK": "ICICIBANK",
    "STATE BANK OF INDIA": "SBIN", "SBI ": "SBIN",
    "LARSEN & TOUBRO": "LT", "LARSEN": "LT", "L&T": "LT", "ITC ": "ITC", "AXIS BANK": "AXISBANK",
    "KOTAK": "KOTAKBANK", "MARUTI": "MARUTI", "BAJAJ FINANCE": "BAJFINANCE", "ASIAN PAINTS": "ASIANPAINT",
    "HCL TECH": "HCLTECH", "SUN PHARMA": "SUNPHARMA", "TITAN": "TITAN",
    "ADANI ENTERPRISES": "ADANIENT", "ADANI PORTS": "ADANIPORTS", "ADANI POWER": "ADANIPOWER", "ADANI GREEN": "ADANIGREEN", "APL APOLLO": "APLAPOLLO",
    "ZEE ": "ZEEL", "VEDANTA": "VEDL", "WIPRO": "WIPRO", "NTPC": "NTPC", "POWER GRID": "POWERGRID",
    "COAL INDIA": "COALINDIA", "TATA POWER": "TATAPOWER", "BHEL": "BHEL", "SAIL": "SAIL",
    "JINDAL STEEL": "JINDALSTEL", "JSW STEEL": "JSWSTEEL", "HINDALCO": "HINDALCO", "DLF": "DLF",
    "INDUSIND": "INDUSINDBK", "PNB": "PNB", "PUNJAB NATIONAL BANK": "PNB", "BANK OF BARODA": "BANKBARODA",
    "CANARA BANK": "CANBK", "LUPIN": "LUPIN", "DR REDDY": "DRREDDY", "CIPLA": "CIPLA",
    "AUROBINDO": "AUROPHARMA", "BIOCON": "BIOCON", "DIVIS": "DIVISLAB", "PERSISTENT": "PERSISTENT",
    "COFORGE": "COFORGE", "MPHASIS": "MPHASIS", "TECH MAHINDRA": "TECHM", "ZOMATO": "ZOMATO",
    "DIXON": "DIXON", "POLYCAB": "POLYCAB", "VOLTAS": "VOLTAS", "HAVELLS": "HAVELLS", "HAL ": "HAL",
    "BEL ": "BEL", "MAZAGON": "MAZDOCK", "IRCTC": "IRCTC", "RVNL": "RVNL", "IRFC": "IRFC",
    "PAYTM": "PAYTM", "SWIGGY": "SWIGGY", "GRASIM": "GRASIM", "HEROMOTOCO": "HEROMOTOCO",
    "EICHER": "EICHERMOT", "BAJAJ AUTO": "BAJAJ-AUTO", "MUTHOOT": "MUTHOOTFIN", "CHOLAFIN": "CHOLAFIN",
    # Auto, Industrials, Pharma & Consumer F&O Aliases
    "BOSCH": "BOSCHLTD", "BOSCH INDIA": "BOSCHLTD", "SIEMENS": "SIEMENS", "CUMMINS": "CUMMINSIND",
    "ABBOTT": "ABBOTINDIA", "ABB": "ABB", "HINDUSTAN UNILEVER": "HINDUNILVR", "HUL": "HINDUNILVR",
    "GODREJ CONSUMER": "GODREJCP", "GODREJ PROPERTIES": "GODREJPROP", "MAHINDRA & MAHINDRA": "M&M",
    "MAHINDRA": "M&M", "ASHOK LEYLAND": "ASHOKLEY", "BHARAT FORGE": "BHARATFORG", "TVS MOTOR": "TVSMOTOR",
    "SONA BLW": "SONACOMS", "MOTHERSON": "MOTHERSON", "ULTRATECH": "ULTRACEMCO", "AMBUJA": "AMBUJACEM",
    "SHREE CEMENT": "SHREECEM", "PIDILITE": "PIDILITIND", "PAGE INDUSTRIES": "PAGEIND",
    "TATA CONSUMER": "TATACONSUM", "TATA CHEMICALS": "TATACHEM", "TATA ELXSI": "TATAELXSI",
    "TATA COMMUNICATIONS": "TATACOMM", "BAJAJ FINSERV": "BAJAJFINSV", "SHRIRAM FINANCE": "SHRIRAMFIN",
    "APOLLO HOSPITALS": "APOLLOHOSP", "MAX HEALTHCARE": "MAXHEALTH", "TORRENT PHARMA": "TORNTPHARM",
    "TORRENT POWER": "TORNTPOWER", "BHARAT PETROLEUM": "BPCL", "HINDUSTAN PETROLEUM": "HINDPETRO",
    "INDIAN OIL": "IOC", "INTERGLOBE": "INDIGO", "INDIGO": "INDIGO", "TRENT": "TRENT",
    "INFO EDGE": "NAUKRI", "NESTLE": "NESTLEIND", "LTIMINDTREE": "LTIM", "L&T TECH": "LTTS",
    "VARUN BEVERAGES": "VBL", "KALYAN JEWELLERS": "KALYANKJIL", "PB FINTECH": "POLICYBZR",
    "POLICYBAZAAR": "POLICYBZR", "OBEROI REALTY": "OBEROIRLTY", "PRESTIGE": "PRESTIGE",
    "JUBILANT": "JUBLFOOD", "UNITED SPIRITS": "MCDOWELL-N", "DELHIVERY": "DELHIVERY",
    # Remaining NSE F&O Companies
    "AARTI INDUSTRIES": "AARTIIND", "ABBOTT INDIA": "ABBOTINDIA",
    "ADITYA BIRLA CAPITAL": "ABCAPITAL", "ADITYA BIRLA FASHION": "ABFRL",
    "ALKEM LABS": "ALKEM", "ALKEM LABORATORIES": "ALKEM",
    "APOLLO TYRES": "APOLLOTYRE", "AU SMALL FINANCE": "AUBANK", "AU BANK": "AUBANK",
    "BALKRISHNA INDUSTRIES": "BALKRISIND", "BALRAMPUR CHINI": "BALRAMCHIN",
    "BANDHAN BANK": "BANDHANBNK", "BATA INDIA": "BATAINDIA", "BATA": "BATAINDIA",
    "BERGER PAINTS": "BERGEPAINT", "BIRLASOFT": "BSOFT", "CAN FIN HOMES": "CANFINHOME",
    "CHAMBAL FERTILISERS": "CHAMBLFERT", "CHAMBAL FERTILIZERS": "CHAMBLFERT",
    "CHOLAMANDALAM": "CHOLAFIN", "COLGATE": "COLPAL", "COLGATE PALMOLIVE": "COLPAL",
    "CONTAINER CORP": "CONCOR", "COROMANDEL INTERNATIONAL": "COROMANDEL",
    "CROMPTON GREAVES": "CROMPTON", "DALMIA BHARAT": "DALBHARAT",
    "ESCORTS KUBOTA": "ESCORTS",
    "EXIDE INDUSTRIES": "EXIDEIND", "EXIDE": "EXIDEIND", "FEDERAL BANK": "FEDERALBNK",
    "GMR AIRPORTS": "GMRINFRA", "GMR INFRA": "GMRINFRA", "GUJARAT GAS": "GUJGASLTD",
    "HDFC AMC": "HDFCAMC", "HDFC LIFE": "HDFCLIFE", "HINDUSTAN COPPER": "HINDCOPPER",
    "ICICI LOMBARD": "ICICIGI", "ICICI PRUDENTIAL": "ICICIPRULI",
    "IDFC FIRST BANK": "IDFCFIRSTB", "IDFC FIRST": "IDFCFIRSTB",
    "INDIAN HOTELS": "INDHOTEL", "TAJ HOTELS": "INDHOTEL", "INDIA CEMENTS": "INDIACEM",
    "INDIAN BANK": "INDIANB", "IPCA LABS": "IPCALAB", "IPCA LABORATORIES": "IPCALAB",
    "JIO FINANCIAL": "JIOFIN", "JK CEMENT": "JKCEMENT", "JSW ENERGY": "JSWENERGY",
    "DR LAL PATHLABS": "LALPATHLAB", "LAL PATHLABS": "LALPATHLAB",
    "LAURUS LABS": "LAURUSLABS", "LIC HOUSING": "LICHSGFIN",
    "LIFE INSURANCE CORP": "LICI", "LIC": "LICI",
    "MAHINDRA FINANCE": "M&MFIN", "MANAPPURAM FINANCE": "MANAPPURAM",
    "METROPOLIS HEALTHCARE": "METROPOLIS", "MAX FINANCIAL": "MFSL",
    "MAHANAGAR GAS": "MGL", "NALCO": "NATIONALUM", "NAVIN FLUORINE": "NAVINFLUOR",
    "ORACLE FINANCIAL": "OFSS", "PETRONET LNG": "PETRONET", "POWER FINANCE": "PFC",
    "PHOENIX MILLS": "PHOENIXLTD", "PI INDUSTRIES": "PIIND",
    "POONAWALLA FINCORP": "POONAWALLA", "RAMCO CEMENTS": "RAMCOCEM",
    "RBL BANK": "RBLBANK", "REC LTD": "RECLTD", "REC LIMITED": "RECLTD",
    "SBI CARDS": "SBICARD", "SBI CARD": "SBICARD", "SBI LIFE": "SBILIFE",
    "SOLAR INDUSTRIES": "SOLARINDS", "SUN TV": "SUNTV",
    "SUPREME INDUSTRIES": "SUPREMEIND", "SYNGENE INTERNATIONAL": "SYNGENE",
    "TUBE INVESTMENTS": "TIINDIA", "UNITED BREWERIES": "UBL",
    "UNION BANK": "UNIONBANK", "YES BANK": "YESBANK",
    "ZYDUS LIFESCIENCES": "ZYDUSLIFE", "ZYDUS": "ZYDUSLIFE"
}

# High-impact catalyst trigger keywords
BEARISH_SHOCK_KEYWORDS = [
    # M&A, Dilution & Stake Selloffs
    "acquisition", "stake sale", "dilution", "offer for sale", "ofs at discount",
    "promoter selling", "block deal discount", "business transfer", "merger ratio",
    # Regulatory & Law Enforcement
    "it raid", "income tax raid", "ed search", "enforcement directorate", "cbi",
    "investigation", "fraud", "sfio", "show cause notice", "summons", "penalty",
    "sebi order", "debarred", "forensic audit", "auditor resigned", "resignation of statutory auditor",
    # Pharma & Industrial
    "warning letter", "import alert", "form 483", "oai", "official action indicated",
    "data integrity", "plant shut", "fire incident", "suspension of operations",
    # Debt & Defaults
    "default", "insolvency", "nclt", "rating downgraded", "downgrade to d",
    "contract cancelled", "termination of contract", "loss of order", "profit drops", "loss"
]

BULLISH_RUNNER_KEYWORDS = [
    # Legal, Court & Regulatory Relief (e.g. Vodafone Idea HC quashing demand)
    "quash", "quashes", "demand quashed", "penalty quashed", "relief", "tax relief",
    "court relief", "dot demand", "agr", "stay", "favour", "wins case", "arbitration win",
    "acquitted", "clean chit",
    # Massive Wins & Commercials
    "mega order", "bags order", "new order", "order win", "wins order", "order book",
    "export order", "ev order", "contract award", "awarded contract", "l1 bidder",
    "commercial production", "capacity expansion", "expansion", "new plant", "commissioning",
    "joint venture", "strategic alliance", "partnership", "collaboration", "tie-up", "mou",
    "launches", "raises", "funding", "equity infusion",
    # Earnings, Guidance & Momentum
    "profit jumps", "profit surges", "net profit rises", "revenue jumps", "beats estimates",
    "margin expansion", "strong growth", "guidance raised", "raises guidance", "target raised",
    "outperform", "record high", "record profit", "record revenue",
    # Corporate Actions & Buybacks
    "buyback at premium", "bonus issue", "special dividend", "dividend", "stock split", "demerger value unlocking",
    # Regulatory Clearances
    "usfda eir", "clean clearance", "zero 483", "vld", "inspection closed", "regulatory approval",
    "pli scheme", "patent grant", "anti-dumping duty", "environmental clearance",
    # Ownership & Rating Upgrades
    "global giant acquiring", "open offer at premium", "rating upgraded", "upgrade", "debt free", "jumps", "surges"
]

def get_ist_now() -> datetime:
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist)

def parse_news_datetime(time_str: str) -> datetime:
    """Parses various RSS and announcement date formats into an IST-aware datetime."""
    ist = timezone(timedelta(hours=5, minutes=30))
    if not time_str or time_str in ["Today", "Morning Breaking", "Benchmark Case Study"]:
        return datetime.now(ist)
    try:
        dt = parsedate_to_datetime(time_str)
        return dt.astimezone(ist)
    except Exception:
        pass

    for fmt in ["%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d", "%d-%b-%Y"]:
        try:
            naive = datetime.strptime(time_str.split(".")[0], fmt)
            return naive.replace(tzinfo=ist)
        except Exception:
            continue

    return datetime.now(ist)

def evaluate_market_digestion(news_time_str: str, now_ist: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Evaluates whether this news has already been digested by the stock market.
    
    Rule requested by user:
    - If news appears before or when market is not open yet:
      -> is_digested = False, status = 'UN_DIGESTED', actionable_badge = '⏳ ACTIONABLE: MARKET NOT OPEN YET'
    - Once market opens (09:15 AM) and trades through morning (digest period):
      -> is_digested = True, status = 'DIGESTED', actionable_badge = '✅ DIGESTED BY MARKET'
    """
    if now_ist is None:
        now_ist = get_ist_now()

    news_dt = parse_news_datetime(news_time_str)

    # Today's market open (09:15) & close (15:30) boundaries
    m_open = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    m_close = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)

    is_weekend = now_ist.weekday() >= 5
    is_trading_hours = (not is_weekend) and (m_open <= now_ist <= m_close)

    # Previous trading day's close (15:30) to distinguish fresh overnight news from old news
    prev_day = now_ist - timedelta(days=1)
    while prev_day.weekday() >= 5:
        prev_day -= timedelta(days=1)
    prev_m_close = prev_day.replace(hour=15, minute=30, second=0, microsecond=0)

    # Case 1: News published today after market close (>= 15:30) or fresh weekend news (after Friday close)
    if news_dt >= m_close or (is_weekend and news_dt >= prev_m_close):
        return {
            "is_digested": False,
            "digestion_status": "UN_DIGESTED",
            "market_phase": "AWAITING_NEXT_OPEN",
            "digestion_badge": "⏳ AWAITING NEXT OPEN (UN-DIGESTED)",
            "digestion_note": "News broke after market hours / holiday. Price has NOT reacted yet; reaction expected at 09:15 AM next open."
        }

    # Older news from before the previous trading day's close is already digested
    if news_dt < prev_m_close:
        return {
            "is_digested": True,
            "digestion_status": "DIGESTED",
            "market_phase": "DIGESTED",
            "digestion_badge": "✅ DIGESTED BY MARKET",
            "digestion_note": "Older news from a previous trading session; already priced in by the market."
        }

    # Case 2: Fresh overnight/pre-market news (between prev_m_close and today's 09:15 AM)
    if news_dt < m_open:
        if now_ist < m_open:
            return {
                "is_digested": False,
                "digestion_status": "UN_DIGESTED",
                "market_phase": "PRE_MARKET_ACTIONABLE",
                "digestion_badge": "🚨 ACTIONABLE: MARKET NOT OPEN YET",
                "digestion_note": "Market opens at 09:15 AM. Pre-market reaction pending; prime asymmetric options window."
            }
        elif now_ist <= m_open + timedelta(minutes=45):
            return {
                "is_digested": False,
                "digestion_status": "DIGESTING",
                "market_phase": "OPENING_REACTION",
                "digestion_badge": "⚡ OPENING REACTION IN PROGRESS (09:15–10:00 AM)",
                "digestion_note": "Market opened recently; initial volatility and price discovery underway."
            }
        else:
            return {
                "is_digested": True,
                "digestion_status": "DIGESTED",
                "market_phase": "DIGESTED",
                "digestion_badge": "✅ DIGESTED BY MARKET",
                "digestion_note": "Market has already traded for >1 hr; price has adjusted to the news. Pre-market edge completed."
            }

    # Case 3: News published during trading hours today (09:15 to 15:30)
    if m_open <= news_dt <= m_close:
        age_mins = (now_ist - news_dt).total_seconds() / 60.0
        if age_mins <= 45 and is_trading_hours:
            return {
                "is_digested": False,
                "digestion_status": "UN_DIGESTED",
                "market_phase": "INTRADAY_FRESH",
                "digestion_badge": "🔥 FRESH INTRADAY BREAKING (<45 mins)",
                "digestion_note": f"Broke {int(age_mins)} mins ago during live market. Price action currently in motion."
            }
        else:
            return {
                "is_digested": True,
                "digestion_status": "DIGESTED",
                "market_phase": "DIGESTED",
                "digestion_badge": "✅ DIGESTED BY MARKET",
                "digestion_note": "Intraday news has been fully absorbed by market liquidity and price is adjusted."
            }

    return {
        "is_digested": True,
        "digestion_status": "DIGESTED",
        "market_phase": "DIGESTED",
        "digestion_badge": "✅ DIGESTED BY MARKET",
        "digestion_note": "Market has digested this event."
    }

def classify_catalyst(text: str, symbol: str = "", use_ai: bool = True) -> Dict[str, Any]:
    """
    Classifies corporate announcement or news text using context-aware AI (Groq/Gemini)
    with heuristic fallback so positive M&A/order news is never mislabeled as bearish.
    """
    t_lower = text.lower()

    # If headline/text has explicit positive market reaction or analyst praise, don't let neutral M&A words
    # like "acquisition" trigger a false CRITICAL_SHOCK bearish alert.
    has_explicit_bull_cue = any(w in t_lower for w in [
        "rises ", "rose ", "surges", "jumps", "gains ", "rallies", "positive", "accretive", "upgrade"
    ])
    hard_bear_words = {
        "it raid", "ed search", "warning letter", "import alert", "auditor resigned",
        "forensic audit", "insolvency", "nclt", "cbi", "fraud", "default", "penalty",
        "slumps", "crashes", "plunges", "falls ", "drops ", "tumbles", "stake sale",
    }
    has_hard_bear = any(hb in t_lower for hb in hard_bear_words)

    matched_bearish = [
        kw for kw in BEARISH_SHOCK_KEYWORDS
        if kw in t_lower and not (kw in ("acquisition", "acquire") and has_explicit_bull_cue and not has_hard_bear)
    ]
    matched_bullish = [kw for kw in BULLISH_RUNNER_KEYWORDS if kw in t_lower]

    # Use AI sentiment verification whenever a headline matches catalyst keywords or explicit bull/bear cues
    if use_ai and (matched_bearish or matched_bullish or has_explicit_bull_cue or has_hard_bear):
        try:
            from ai_engine import classify_headline_sentiment_ai
            ai_res = classify_headline_sentiment_ai(symbol, text)
            if ai_res:
                is_rel = ai_res.get("is_relevant", True)
                ai_dir = str(ai_res.get("direction") or "NEUTRAL").upper()
                drv = str(ai_res.get("driver") or "AI CATALYST").upper()[:36]
                if not is_rel or ai_dir == "NEUTRAL":
                    return {
                        "is_catalyst": False,
                        "direction": "NEUTRAL",
                        "direction_label": "Routine / Non-Catalyst",
                        "severity": "NORMAL",
                        "severity_badge": "Routine",
                        "expected_move": "Within daily ATR (±1.5%)",
                        "trigger_keyword": drv,
                        "option_focus": "None",
                        "sentiment_color": "gray",
                    }
                if ai_dir in ("SEVERE_BEARISH", "MODERATE_BEARISH"):
                    is_crit = (ai_dir == "SEVERE_BEARISH")
                    return {
                        "is_catalyst": True,
                        "direction": ai_dir,
                        "direction_label": "🔻 SEVERE BEARISH SHOCK (PUT SURGE RISK)" if is_crit else "⚠️ MODERATE BEARISH SLUMP",
                        "severity": "CRITICAL_SHOCK" if is_crit else "HIGH_IMPACT",
                        "severity_badge": "🚨 CRITICAL RISK" if is_crit else "⚠️ BEARISH IMPACT",
                        "expected_move": "15% to 25%+ Downside Crash" if is_crit else "5% to 10% Gap-Down",
                        "trigger_keyword": drv,
                        "option_focus": "PUT (PE) Spikes",
                        "sentiment_color": "rose",
                    }
                if ai_dir in ("EXPLOSIVE_BULLISH", "MODERATE_BULLISH"):
                    is_crit = (ai_dir == "EXPLOSIVE_BULLISH")
                    return {
                        "is_catalyst": True,
                        "direction": ai_dir,
                        "direction_label": "🚀 EXPLOSIVE BULLISH (CALL RUNNER)" if is_crit else "⚡ BULLISH MOMENTUM",
                        "severity": "CRITICAL_RALLY" if is_crit else "HIGH_IMPACT",
                        "severity_badge": "🔥 EXPLOSIVE RALLY" if is_crit else "⚡ BULLISH IMPACT",
                        "expected_move": "10% to 20%+ Upside Rally" if is_crit else "4% to 8% Gap-Up",
                        "trigger_keyword": drv,
                        "option_focus": "CALL (CE) Runners",
                        "sentiment_color": "emerald",
                    }
        except Exception:
            pass

    # Heuristic fallback if AI is unavailable
    if matched_bearish:
        kw = matched_bearish[0]
        is_critical = any(k in t_lower for k in [
            "stake sale", "it raid", "ed search", "warning letter",
            "import alert", "auditor resigned", "forensic audit", "insolvency", "nclt", "cbi"
        ]) or (kw == "acquisition" and has_hard_bear)
        severity = "CRITICAL_SHOCK" if is_critical else "HIGH_IMPACT"
        expected_move = "15% to 25%+ Downside Crash" if is_critical else "5% to 10% Gap-Down"

        return {
            "is_catalyst": True,
            "direction": "SEVERE_BEARISH" if is_critical else "MODERATE_BEARISH",
            "direction_label": "🔻 SEVERE BEARISH SHOCK (PUT SURGE RISK)" if is_critical else "⚠️ MODERATE BEARISH SLUMP",
            "severity": severity,
            "severity_badge": "🚨 CRITICAL RISK" if is_critical else "⚠️ BEARISH IMPACT",
            "expected_move": expected_move,
            "trigger_keyword": kw.upper(),
            "option_focus": "PUT (PE) Spikes",
            "sentiment_color": "rose"
        }

    # Check Bullish Runners (or explicit bullish reaction when AI unavailable)
    if not matched_bullish and has_explicit_bull_cue and not has_hard_bear:
        matched_bullish = ["POSITIVE REACTION"]
    if matched_bullish:
        kw = matched_bullish[0]
        is_critical = any(k in t_lower for k in [
            "quash", "quashes", "relief", "court relief", "buyback at premium",
            "usfda eir", "clean clearance", "global giant", "demerger", "mega order"
        ])
        severity = "CRITICAL_RALLY" if is_critical else "HIGH_IMPACT"
        expected_move = "10% to 20%+ Upside Rally" if is_critical else "4% to 8% Gap-Up"

        return {
            "is_catalyst": True,
            "direction": "EXPLOSIVE_BULLISH" if is_critical else "MODERATE_BULLISH",
            "direction_label": "🚀 EXPLOSIVE BULLISH (CALL RUNNER)" if is_critical else "⚡ BULLISH MOMENTUM",
            "severity": severity,
            "severity_badge": "🔥 EXPLOSIVE RALLY" if is_critical else "⚡ BULLISH IMPACT",
            "expected_move": expected_move,
            "trigger_keyword": kw.upper(),
            "option_focus": "CALL (CE) Runners",
            "sentiment_color": "emerald"
        }

    return {
        "is_catalyst": False,
        "direction": "NEUTRAL",
        "direction_label": "Routine Corporate Update",
        "severity": "NORMAL",
        "severity_badge": "Routine",
        "expected_move": "Within daily ATR (±1.5%)",
        "trigger_keyword": "GENERAL UPDATE",
        "option_focus": "None",
        "sentiment_color": "gray"
    }

def analyze_catalyst_deep(
    symbol: str,
    company_name: str,
    headline: str,
    details: str,
    source: str,
    announced_at: str,
    url: str,
    cmp: float,
    pivots: Dict[str, float],
    rsi: float,
    delivery_pct: float,
    clf: Dict[str, Any],
    is_case_study: bool = False
) -> Dict[str, Any]:
    """
    Synthesizes:
    1. News Summary (Summary-Wise: Key Event, Financial Scope, Strategic Context)
    2. Detailed Sentiment Analysis (Score -10 to +10, Rating, Driver, Institutional Rationale)
    3. How It Can Affect Price (Direction, Projected Target Range, Mechanism, Session Dynamics, Derivatives/Options Impact)
    4. Actionable Options Strike Setup (Primary & Deep OTM strikes, lot size, capital, warnings)
    5. Market Digestion Engine: Evaluates if news is UN-DIGESTED (pre-market awaiting open) or DIGESTED
    """
    direction = clf.get("direction", "NEUTRAL")
    kw = clf.get("trigger_keyword", "NEWS")
    s1 = pivots.get("s1", round(cmp * 0.95, 1)) if cmp > 0 else 0.0
    r1 = pivots.get("r1", round(cmp * 1.05, 1)) if cmp > 0 else 0.0

    # Digestion state
    if is_case_study:
        digestion = {
            "is_digested": True,
            "digestion_status": "CASE_STUDY",
            "market_phase": "HISTORICAL_BLUEPRINT",
            "digestion_badge": "🏛️ BENCHMARK BLUEPRINT",
            "digestion_note": "Historical case study benchmark for asymmetric options moves."
        }
    else:
        digestion = evaluate_market_digestion(announced_at, get_ist_now())

    # 1. News Summary
    amounts = re.findall(r'(?:₹|\$|Rs\.?|USD)?\s?\d+(?:,\d+)*(?:\.\d+)?\s?(?:crore|cr|million|mn|billion|bn|%)', headline + " " + details, re.IGNORECASE)
    fin_scope = ", ".join(amounts[:2]) if amounts else "Detailed in official corporate disclosure"

    clean_headline = headline.replace("Share Price Highlights:", "").replace("Share Price Live Updates:", "").strip()

    if direction in ["SEVERE_BEARISH", "MODERATE_BEARISH"]:
        summary_points = {
            "key_event": f"Adverse catalyst reported: {clean_headline[:140]}.",
            "financial_quantum": f"Financial scope / quantum involved: {fin_scope}.",
            "strategic_context": f"Potential risk to operating cash flows, corporate governance overhang, or earnings re-rating."
        }
    elif direction in ["EXPLOSIVE_BULLISH", "MODERATE_BULLISH"]:
        summary_points = {
            "key_event": f"Positive market trigger: {clean_headline[:140]}.",
            "financial_quantum": f"Commercial value / liability relief / capital addition: {fin_scope}.",
            "strategic_context": f"Statutory relief, order pipeline accretion, balance sheet de-leveraging, or institutional accumulation catalyst."
        }
    else:
        summary_points = {
            "key_event": f"Corporate announcement: {clean_headline[:140]}.",
            "financial_quantum": f"Quantum: {fin_scope}.",
            "strategic_context": "Routine exchange disclosure within standard operating parameters."
        }

    # 2. Detailed Sentiment Analysis
    if direction == "SEVERE_BEARISH":
        score = -9
        rating = "🔻 SEVERELY BEARISH (-9/10)"
        driver = f"Regulatory / Dilution Shock ({kw})"
        rationale = (
            "Institutional risk models trigger automatic derating on regulatory enforcement, forensic audits, "
            "or large equity dilutions at discounts. Massive supply overhang expected from institutional desks, "
            "triggering margin unwinding and panic liquidation."
        )
        color = "rose"
    elif direction == "MODERATE_BEARISH":
        score = -5
        rating = "⚠️ BEARISH DRAG (-5/10)"
        driver = f"Operational / Margin Headwind ({kw})"
        rationale = (
            "Near-term margin compression or temporary operational disruption. Short-term sentiment turns cautious, "
            "favoring protective Put hedging and capping immediate upside rallies."
        )
        color = "orange"
    elif direction == "EXPLOSIVE_BULLISH":
        score = +8
        rating = "🚀 EXPLOSIVELY BULLISH (+8/10)"
        driver = f"Statutory Relief / Mega Inflow ({kw})"
        rationale = (
            "Major legal relief (e.g. demand quashed) or large revenue accretion removes existential solvency overhang. "
            "Aggressive short-covering combined with fresh institutional long accumulation triggers sharp upward re-rating."
        )
        color = "emerald"
    elif direction == "MODERATE_BULLISH":
        score = +5
        rating = "⚡ BULLISH MOMENTUM (+5/10)"
        driver = f"Commercial Expansion / Demand Growth ({kw})"
        rationale = (
            "Healthy operational progress and positive order inflow. Market participants likely to accumulate on dips, "
            "providing strong base support above S1."
        )
        color = "teal"
    else:
        score = 0
        rating = "⚖️ NEUTRAL (0/10)"
        driver = "Routine Business Update"
        rationale = "Announcement does not alter medium-term discounted cash flows or earnings consensus estimates."
        color = "gray"

    sentiment_analysis = {
        "score": score,
        "rating": rating,
        "driver": driver,
        "rationale": rationale,
        "color": color
    }

    # 3. How It Can Affect Price (Price Impact Analysis)
    is_fno = (symbol or "").strip().upper() in NSE_FNO_SYMBOLS
    step = get_strike_step(cmp) if cmp > 0 else 50
    atm = int(round(cmp / step) * step) if (cmp > 0 and step >= 1) else round(cmp / step) * step
    lot_sz = get_fno_lot_size(symbol, cmp) if (is_fno and cmp > 0) else 0

    if direction == "SEVERE_BEARISH":
        move_pct = "-15% to -22% Downside Collapse"
        target_low = round(cmp * 0.78, 1) if cmp > 0 else 0.0
        target_high = round(cmp * 0.85, 1) if cmp > 0 else 0.0
        target_range = f"₹{target_low:,.1f} – ₹{target_high:,.1f} (Deep breach below S1: ₹{s1:,.1f})"
        mechanism = (
            "Immediate gap-down driven by opening block sales and margin call liquidations. "
            "Spot price penetrates key support S1 rapidly. Arbitrageurs selling spot shares against derivative hedges "
            "create sustained selling waves across the morning session."
        )
        session_behavior = (
            "09:15–09:25 AM: Extreme volatility with wide bid-ask spreads. Do NOT chase at 09:15 open! "
            "09:25–09:35 AM: If price holds below VWAP with >2x 15-min volume, downside trend confirms."
        )
        derivatives_impact = (
            "Put (PE) options experience explosive Implied Volatility (IV) surges (+50% to +100%+). "
            "Deep OTM Puts (3-4 strikes away) benefit from violent delta acceleration, turning from pennies into deep ITM runners."
        )
        pe_primary = int(atm - step) if step >= 1 else round(atm - step, 2)
        pe_deep = int(atm - (step * 3)) if step >= 1 else round(atm - (step * 3), 2)
        est_prem = round(cmp * 0.012, 2) if cmp > 0 else 1.0
        est_cap = int(round((est_prem * lot_sz) / 100.0) * 100) if lot_sz > 0 else 0

        option_setup = {
            "recommended_action": "WATCH PUTS (PE) FOR ASYMMETRIC SURGE",
            "primary_strike": f"{pe_primary} PE (1-Strike OTM)",
            "extreme_strike": f"{pe_deep} PE (Deep OTM Shocker)",
            "atm_strike": f"{atm} PE",
            "strikes_display": f"{pe_primary} PE & {pe_deep} PE",
            "lot_size": lot_sz,
            "est_premium": est_prem,
            "est_capital_required": est_cap,
            "execution_warning": (
                "⚠️ TIMING DISCIPLINE: Bid-ask spreads widen drastically at 09:15 AM. "
                "Wait for 09:25–09:35 AM once opening 15-min volume stabilizes below VWAP."
            )
        }
    elif direction == "MODERATE_BEARISH":
        move_pct = "-4% to -8% Pullback"
        target_low = round(cmp * 0.92, 1) if cmp > 0 else 0.0
        target_high = round(cmp * 0.96, 1) if cmp > 0 else 0.0
        target_range = f"₹{target_low:,.1f} – ₹{target_high:,.1f} (Testing S1: ₹{s1:,.1f})"
        mechanism = "Intraday profit booking and selective short buildup. S1 is tested as key support."
        session_behavior = "Gap down likely to face dip-buying near S1 if broader Nifty index is positive."
        derivatives_impact = "Mild IV uptick; Bear Put spreads or ATM Put scalps offer defined risk."
        pe_primary = int(atm - step) if step >= 1 else round(atm - step, 2)
        est_prem = round(cmp * 0.010, 2) if cmp > 0 else 1.0
        est_cap = int(round((est_prem * lot_sz) / 100.0) * 100) if lot_sz > 0 else 0

        option_setup = {
            "recommended_action": "WATCH S1 SUPPORT / BEAR SPREADS",
            "primary_strike": f"{pe_primary} PE",
            "extreme_strike": f"{pe_primary} PE",
            "atm_strike": f"{atm} PE",
            "strikes_display": f"{pe_primary} PE",
            "lot_size": lot_sz,
            "est_premium": est_prem,
            "est_capital_required": est_cap,
            "execution_warning": "Watch for reversal wick near S1 before entering fresh short positions."
        }
    elif direction == "EXPLOSIVE_BULLISH":
        move_pct = "+10% to +18%+ Breakout Rally"
        target_low = round(cmp * 1.10, 1) if cmp > 0 else 0.0
        target_high = round(cmp * 1.18, 1) if cmp > 0 else 0.0
        target_range = f"₹{target_low:,.1f} – ₹{target_high:,.1f} (Decisive breakout above R1: ₹{r1:,.1f})"
        mechanism = (
            "Aggressive institutional pre-market bidding forces gap-up open. Trapped short sellers face forced margin square-offs, "
            "triggering cascading buy-market orders and volume breakout above resistance R1."
        )
        session_behavior = (
            "09:15–09:20 AM: Opening surge tests R1. "
            "09:25–09:35 AM: If 15-min candle closes firmly above R1 with volume > 2x average, momentum continuation is confirmed."
        )
        derivatives_impact = (
            "Call (CE) option premiums surge rapidly as Call writers scramble to cover short positions. "
            "1-2 strike OTM Calls offer high-velocity percentage gains."
        )
        ce_primary = int(atm + step) if step >= 1 else round(atm + step, 2)
        ce_runner = int(atm + (step * 2)) if step >= 1 else round(atm + (step * 2), 2)
        est_prem = round(cmp * 0.014, 2) if cmp > 0 else 1.0
        est_cap = int(round((est_prem * lot_sz) / 100.0) * 100) if lot_sz > 0 else 0

        option_setup = {
            "recommended_action": "WATCH CALLS (CE) FOR MOMENTUM BREAKOUT",
            "primary_strike": f"{ce_primary} CE (1-Strike OTM)",
            "extreme_strike": f"{ce_runner} CE (Runner)",
            "atm_strike": f"{atm} CE",
            "strikes_display": f"{ce_primary} CE & {ce_runner} CE",
            "lot_size": lot_sz,
            "est_premium": est_prem,
            "est_capital_required": est_cap,
            "execution_warning": (
                "⚡ MOMENTUM RULE: Enter only on 15-min candle confirmation above R1 with VWAP support. "
                "Trail stop-loss aggressively."
            )
        }
    elif direction == "MODERATE_BULLISH":
        move_pct = "+4% to +8% Bullish Push"
        target_low = round(cmp * 1.04, 1) if cmp > 0 else 0.0
        target_high = round(cmp * 1.08, 1) if cmp > 0 else 0.0
        target_range = f"₹{target_low:,.1f} – ₹{target_high:,.1f} (Testing Ceiling R1: ₹{r1:,.1f})"
        mechanism = "Positive news sentiment attracts steady retail and DII demand. Controlled accumulation above VWAP."
        session_behavior = "Watch for continuation above yesterday's high with sustained buy volume."
        derivatives_impact = "ATM Call options or Bull Call spreads offer attractive reward:risk."
        ce_primary = int(atm + step) if step >= 1 else round(atm + step, 2)
        est_prem = round(cmp * 0.012, 2) if cmp > 0 else 1.0
        est_cap = int(round((est_prem * lot_sz) / 100.0) * 100) if lot_sz > 0 else 0

        option_setup = {
            "recommended_action": "WATCH CALLS (CE) ON DIPS",
            "primary_strike": f"{ce_primary} CE",
            "extreme_strike": f"{ce_primary} CE",
            "atm_strike": f"{atm} CE",
            "strikes_display": f"{ce_primary} CE",
            "lot_size": lot_sz,
            "est_premium": est_prem,
            "est_capital_required": est_cap,
            "execution_warning": "Avoid chasing morning gap-up; wait for pullback to 5-min VWAP."
        }
    else:
        move_pct = "±1% to ±2% Routine Range"
        target_range = f"₹{round(s1, 1)} – ₹{round(r1, 1)}"
        mechanism = "Price remains within normal daily liquidity and ATR bands."
        session_behavior = "Standard range-bound trading."
        derivatives_impact = "Options volatility crush (theta decay) favors option sellers or neutral strategies."
        option_setup = {
            "recommended_action": "NO DERIVATIVES PLAY",
            "strikes_display": "Routine Disclosure",
            "execution_warning": "No extraordinary price volatility expected."
        }

    if not is_fno:
        derivatives_impact = "Not applicable — Cash/Equity segment only (not an NSE F&O stock)."
        option_setup = {
            "recommended_action": "NON-F&O STOCK (NO OPTIONS)",
            "strikes_display": "Cash / Equity Only (Non-F&O)",
            "lot_size": 0,
            "est_premium": 0.0,
            "est_capital_required": 0,
            "execution_warning": "This stock is not in the NSE F&O segment; no options or lot size apply."
        }

    price_impact = {
        "direction": direction,
        "expected_move_pct": move_pct,
        "target_range": target_range,
        "mechanism": mechanism,
        "session_behavior": session_behavior,
        "derivatives_impact": derivatives_impact
    }

    stable_hash = hashlib.md5(clean_headline.encode("utf-8")).hexdigest()[:10]
    return {
        "id": f"catalyst_{symbol}_{stable_hash}",
        "symbol": symbol,
        "company_name": company_name,
        "is_case_study": is_case_study,
        "source": source,
        "headline": clean_headline,
        "details": details[:350],
        "pdf_url": url,
        "announced_at": announced_at,
        "is_fno": symbol in NSE_FNO_SYMBOLS,
        "current_price": cmp,
        "rsi": rsi,
        "support_1": s1,
        "resistance_1": r1,
        "delivery_pct": delivery_pct,
        "classification": clf,
        "news_summary": summary_points,
        "sentiment_analysis": sentiment_analysis,
        "price_impact": price_impact,
        "option_setup": option_setup,
        # Digestion state
        "is_digested": digestion["is_digested"],
        "digestion_status": digestion["digestion_status"],
        "market_phase": digestion["market_phase"],
        "digestion_badge": digestion["digestion_badge"],
        "digestion_note": digestion["digestion_note"],
        "timestamp": int(time.time())
    }

# ====================================================================
# HISTORICAL REFERENCE BLUEPRINTS & CASE STUDIES
# ====================================================================
HISTORICAL_BLUEPRINTS: List[Dict[str, Any]] = [
    {
        "id": "blueprint_aplapollo_tata_steel",
        "symbol": "APLAPOLLO",
        "company_name": "APL Apollo Tubes Limited",
        "is_case_study": True,
        "case_study_title": "🏛️ Benchmark Case Study: Tata Steel 26.6% Stake Dilution (-20% Crash / 1800 PE +72,400% Surge)",
        "source": "NSE Corporate Disclosure & Historical Case Study",
        "headline": "Strategic agreement with Tata Steel for 26.6% stake acquisition and tubes business transfer",
        "details": "Tata Steel acquired 26.6% promoter stake for ₹15,510 Cr @ ₹2,100 per share with transfer of pipes business. Market feared severe minority shareholder dilution and loss of premium valuation, triggering a 20% crash to ₹1,655; 1800 PE surged +72,400% from ₹0.20 to ₹145.",
        "pdf_url": "https://www.nseindia.com",
        "announced_at": "Benchmark Case Study",
        "is_fno": True,
        "current_price": 1680.0,
        "rsi": 28.5,
        "support_1": 1610.0,
        "resistance_1": 1820.0,
        "delivery_pct": 68.4,
        "is_digested": True,
        "digestion_status": "CASE_STUDY",
        "market_phase": "HISTORICAL_BLUEPRINT",
        "digestion_badge": "🏛️ BENCHMARK BLUEPRINT",
        "digestion_note": "Historical reference blueprint for asymmetric deep OTM Put multi-baggers.",
        "classification": {
            "is_catalyst": True,
            "direction": "SEVERE_BEARISH",
            "direction_label": "🔻 SEVERE BEARISH SHOCK (PUT SURGE BLUEPRINT)",
            "severity": "CRITICAL_SHOCK",
            "severity_badge": "🚨 70,000% PE SURGE BLUEPRINT",
            "expected_move": "19% to 22% Downside Collapse",
            "trigger_keyword": "STAKE ACQUISITION & DILUTION",
            "option_focus": "PUT (PE) 70,000% Surge",
            "sentiment_color": "rose"
        },
        "news_summary": {
            "key_event": "Tata Steel acquired 26.6% promoter stake in APL Apollo Tubes with corporate restructuring of tubes business.",
            "financial_quantum": "₹15,510 crore at ₹2,100 per share; 26.6% equity dilution for existing shareholders.",
            "strategic_context": "Market perceived loss of standalone agility, minority shareholder dilution, and valuation de-rating."
        },
        "sentiment_analysis": {
            "score": -9,
            "rating": "🔻 SEVERELY BEARISH (-9/10)",
            "driver": "Equity Dilution & Promoter Stake Sale",
            "rationale": "High-growth premium multiple collapsed as market repriced APL Apollo from an agile consumer brand to a conglomerate subsidiary with dilution overhang.",
            "color": "rose"
        },
        "price_impact": {
            "direction": "CRASH (-20.5% in 2 Sessions)",
            "expected_move_pct": "-20% Single-Session Fall",
            "target_range": "Collapsed from ₹2,120 to ₹1,655",
            "mechanism": "Institutional block selling and retail panic liquidation completely overwhelmed buy orders, breaking all support levels.",
            "session_behavior": "Stock opened gap-down and was offered down through the day without finding support until ₹1,655.",
            "derivatives_impact": "1800 PE traded at ₹0.20–₹0.60 before news; surged to ₹145+ when spot touched ₹1,655 (+72,400% gain, ₹70,000+ profit per ₹100 invested)."
        },
        "option_setup": {
            "recommended_action": "WATCH 3-4 STRIKES DEEP OTM PUTS",
            "primary_strike": "1800 PE (Penny Option Shock)",
            "extreme_strike": "1700 PE (Deep Crash Run)",
            "atm_strike": "2100 PE",
            "strikes_display": "1800 PE (+72,400%) & 1700 PE",
            "lot_size": 350,
            "est_premium": 0.40,
            "est_capital_required": 140,
            "execution_warning": "Historical Blueprint: 3-4 strikes deep OTM puts cost negligible capital (₹140/lot) but yield life-changing 700x returns when black-swan events unfold."
        },
        "timestamp": int(time.time())
    },
    {
        "id": "blueprint_zeel_sony_merger",
        "symbol": "ZEEL",
        "company_name": "Zee Entertainment Enterprises Limited",
        "is_case_study": True,
        "case_study_title": "🏛️ Benchmark Case Study: Sony Merger Termination (-33% Single-Day Crash / 160 PE +1,850% Surge)",
        "source": "NSE Corporate Disclosure & Historical Case Study",
        "headline": "Sony officially calls off $10 Billion merger with Zee Entertainment",
        "details": "Sony Group issued termination letter for the $10 billion mega-merger citing non-fulfillment of closing conditions and initiated arbitration seeking $90M termination fee. ZEEL stock crashed 33% in a single session from ₹245 to ₹152; 160 PE surged from ₹2.50 to ₹48.80 (+1,852%).",
        "pdf_url": "https://www.nseindia.com",
        "announced_at": "Benchmark Case Study",
        "is_fno": True,
        "current_price": 125.0,
        "rsi": 32.0,
        "support_1": 115.0,
        "resistance_1": 135.0,
        "delivery_pct": 52.0,
        "is_digested": True,
        "digestion_status": "CASE_STUDY",
        "market_phase": "HISTORICAL_BLUEPRINT",
        "digestion_badge": "🏛️ BENCHMARK BLUEPRINT",
        "digestion_note": "Historical reference blueprint for merger termination crash setups.",
        "classification": {
            "is_catalyst": True,
            "direction": "SEVERE_BEARISH",
            "direction_label": "🔻 SEVERE BEARISH SHOCK (DEAL CANCELLATION)",
            "severity": "CRITICAL_SHOCK",
            "severity_badge": "🚨 33% CRASH CASE STUDY",
            "expected_move": "30% to 35% Downside Collapse",
            "trigger_keyword": "MERGER TERMINATION & ARBITRATION",
            "option_focus": "PUT (PE) 1,850% Surge",
            "sentiment_color": "rose"
        },
        "news_summary": {
            "key_event": "Sony cancelled the 2-year-long $10B merger deal with Zee and demanded $90M in arbitration damages.",
            "financial_quantum": "$10 Billion merger cancelled; $90M termination damages claimed by Sony.",
            "strategic_context": "Loss of global distribution scale, leaving Zee vulnerable to intense domestic OTT streaming competition."
        },
        "sentiment_analysis": {
            "score": -10,
            "rating": "🔻 CRITICALLY BEARISH (-10/10)",
            "driver": "Merger Cancellation & Litigation Shock",
            "rationale": "Entire 2-year institutional investment thesis was predicated on Sony taking management control; termination triggered complete institutional exit.",
            "color": "rose"
        },
        "price_impact": {
            "direction": "CRASH (-33% Single Session)",
            "expected_move_pct": "-33% Downside Collapse",
            "target_range": "Crashed from ₹245 to ₹152",
            "mechanism": "Foreign portfolio investors and domestic mutual funds dumped shares unconditionally from the 09:00 AM pre-open session.",
            "session_behavior": "Severe lower circuit halts throughout the day; bids disappeared across cash and futures.",
            "derivatives_impact": "160 PE spiked from ₹2.50 to ₹48.80 (+1,850%), delivering nearly 20x return on Put buyer capital."
        },
        "option_setup": {
            "recommended_action": "WATCH DEEP OTM PUTS ON DEAL CANCELLATION",
            "primary_strike": "160 PE (Crash Runner)",
            "extreme_strike": "150 PE",
            "atm_strike": "240 PE",
            "strikes_display": "160 PE (+1,850%) & 150 PE",
            "lot_size": 3000,
            "est_premium": 2.50,
            "est_capital_required": 7500,
            "execution_warning": "When mega M&A deals collapse over weekend/pre-market, OTM Puts 3-4 strikes below spot explode exponentially."
        },
        "timestamp": int(time.time())
    }
]

def fetch_exchange_announcements_raw() -> List[Dict[str, Any]]:
    """
    Fetches real-time corporate announcements from NSE India, falling back to
    BSE Official XML Feed when NSE blocks cloud IPs (403).
    """
    session = requests.Session()
    session.headers.update(NSE_HEADERS)
    try:
        session.get("https://www.nseindia.com", verify=False, timeout=8)
    except Exception:
        pass

    try:
        url = "https://www.nseindia.com/api/corporate-announcements?index=equities"
        res = session.get(url, verify=False, timeout=12)
        if res.status_code == 200:
            data = res.json()
            if isinstance(data, list) and data:
                return data
    except Exception as e:
        print(f"[News Service] Error fetching NSE announcements: {e}")

    # Fallback to BSE Official XML Feed (works on Render cloud IPs)
    try:
        from exchange_client import _fetch_bse_xml_fallback
        bse_items = _fetch_bse_xml_fallback(limit=80)
        mapped = []
        for b in bse_items:
            comp = (b.get("company_name") or "").upper()
            sym = (b.get("symbol") or "").strip().upper()
            for alias, nse_sym in COMPANY_ALIASES.items():
                if alias.strip() in comp:
                    sym = nse_sym
                    break
            mapped.append({
                "symbol": sym,
                "sm_name": b.get("company_name") or sym,
                "desc": b.get("subject") or "",
                "attchmntText": b.get("details") or "",
                "attchmntFile": b.get("pdf_url") or "",
                "an_dt": b.get("timestamp") or "Today",
            })
        if mapped:
            return mapped
    except Exception as e:
        print(f"[News Service] BSE XML fallback error: {e}")
    return []

def fetch_financial_news_rss() -> List[Dict[str, Any]]:
    """
    Fetches breaking financial news from multi-source institutional RSS feeds:
    1. Economic Times Stock News
    2. LiveMint Markets
    3. Google News India Financial search (with recency when:1d)
    4. Google News Telecom & High-Impact (Vodafone Idea, Court orders, DoT demands)
    """
    sources = [
        ("Economic Times", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
        ("LiveMint Markets", "https://www.livemint.com/rss/markets"),
        ("Google Financial News", "https://news.google.com/rss/search?q=NSE+stocks+OR+shares+OR+results+OR+order+OR+SEBI+OR+acquisition+OR+quash+when:1d&hl=en-IN&gl=IN&ceid=IN:en"),
        ("Google High-Impact Radar", "https://news.google.com/rss/search?q=Vodafone+Idea+OR+DoT+demand+OR+Nifty+stocks+news+OR+court+quashes+when:2d&hl=en-IN&gl=IN&ceid=IN:en")
    ]

    news_items = []
    seen_titles = set()

    for sname, url in sources:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                xml_data = resp.read()
            root = ET.fromstring(xml_data)

            for item in root.findall(".//item")[:50]:
                title = (item.find("title").text or "").strip()
                desc = (item.find("description").text or "").strip()
                link = (item.find("link").text or "").strip()
                pub_date = (item.find("pubDate").text or "").strip()

                if not title or title in seen_titles:
                    continue

                # Skip generic multi-stock roundup / market wrap / auto-screener articles
                title_lower = title.lower()
                if (
                    title.count(",") >= 2
                    or ("among " in title_lower and "stock" in title_lower)
                    or "other stocks" in title_lower
                    or any(rw in title_lower for rw in [
                        "stocks to watch", "top stocks", "stocks in news", "stocks in focus",
                        "stocks to buy", "buzzing stocks", "gainers and losers", "share market live",
                        "market wrap", "closing bell", "opening bell", "mid-cap stocks", "small-cap stocks",
                        "penny stocks", "multibagger", "brokerage calls", "buy or sell",
                    ])
                ):
                    continue

                # Strip trailing " - Publisher" (e.g., "- Kotak Neo", "- Business Today") before ticker matching
                headline_body = title.rsplit(" - ", 1)[0] if " - " in title else title
                # Mask subsidiary/brokerage names so e.g. "PNB Housing" never matches PNB, "SBI Securities" never matches SBIN
                masked_body = headline_body.upper()
                for sub_phrase in (
                    "PNB HOUSING", "PNB GILTS", "SBI SECURITIES", "SBI CARDS", "SBI CARD", "SBI LIFE", "SBI MUTUAL",
                    "KOTAK SECURITIES", "KOTAK NEO", "KOTAK AMC", "KOTAK MAHINDRA AMC",
                    "HDFC SECURITIES", "HDFC AMC", "HDFC LIFE", "HDFC ERGO",
                    "ICICI SECURITIES", "ICICI DIRECT", "ICICI LOMBARD", "ICICI PRU", "ICICI PRUDENTIAL",
                    "AXIS CAPITAL", "AXIS SECURITIES", "AXIS MUTUAL", "BAJAJ HOUSING", "TATA CAPITAL",
                    "LIC HOUSING", "ADITYA BIRLA SUN LIFE", "MOTILAL OSWAL",
                ):
                    masked_body = masked_body.replace(sub_phrase, " ")
                title_upper = masked_body
                matched_syms = set()

                for alias, sym in sorted(COMPANY_ALIASES.items(), key=lambda kv: len(kv[0]), reverse=True):
                    clean_alias = alias.strip()
                    if clean_alias and re.search(rf'(?<![A-Z0-9]){re.escape(clean_alias)}(?![A-Z0-9])', title_upper):
                        matched_syms.add(sym)

                for sym in NSE_FNO_SYMBOLS:
                    # Match exact ticker in original case (e.g. 'BEL', 'HAL') or >=4-char uppercase symbol with word boundaries
                    if len(sym) >= 4 and re.search(rf'(?<![A-Z0-9]){re.escape(sym)}(?![A-Z0-9])', title_upper):
                        matched_syms.add(sym)
                    elif len(sym) <= 3 and re.search(rf'(?<![A-Za-z0-9]){re.escape(sym)}(?![A-Za-z0-9])', headline_body):
                        matched_syms.add(sym)

                # Only accept if headline clearly targets ONE single F&O stock (never multi-stock roundups)
                if len(matched_syms) != 1:
                    continue
                matched_sym = next(iter(matched_syms))

                if matched_sym in NSE_FNO_SYMBOLS:
                    seen_titles.add(title)
                    clean_desc = re.sub(r'<[^>]+>', ' ', desc or '').strip()
                    news_items.append({
                        "source": f"{sname} (Breaking)",
                        "symbol": matched_sym,
                        "title": title,
                        "desc": clean_desc,
                        "url": link,
                        "time_str": pub_date
                    })
        except Exception as e:
            print(f"[News Service] Error reading {sname}: {e}")

    return news_items

def get_high_impact_news_catalysts(force_refresh: bool = False, include_case_studies: bool = True) -> List[Dict[str, Any]]:
    """
    Scans real-time exchange announcements and breaking financial media for high-impact catalysts.
    Enriches with:
    1. News in Summary-Wise (Key Event, Financial Scope, Strategic Context)
    2. Detailed Sentiment Analysis (Score -10 to +10, Rating, Driver, Institutional Rationale)
    3. How It Can Affect Price (Direction, Projected Target Range, Mechanism, Session Dynamics, Derivatives/Options Impact)
    4. Actionable Options Setup (Strikes, Lot size, Capital)
    5. Market Digestion Engine: Accurately tags is_digested (True/False) based on whether market has opened & digested!
    """
    global NEWS_CACHE_FILE
    now_ts = time.time()

    # Use disk cache if fresh (< 2 minutes)
    if not force_refresh and NEWS_CACHE_FILE.exists():
        try:
            mtime = NEWS_CACHE_FILE.stat().st_mtime
            if now_ts - mtime < 120:
                with open(NEWS_CACHE_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass

    live_catalysts: List[Dict[str, Any]] = []
    seen_symbols = set()

    # 1. Scan NSE Corporate Announcements (strictly F&O stocks only)
    raw_nse = fetch_exchange_announcements_raw()
    for item in raw_nse:
        sym = (item.get("symbol") or "").strip().upper()
        if not sym or sym not in NSE_FNO_SYMBOLS:
            continue
        comp = item.get("sm_name") or sym
        desc = (item.get("desc") or "") + " " + (item.get("attchmntText") or "")
        pdf = item.get("attchmntFile") or ""
        t_str = item.get("an_dt") or item.get("dt") or "Today"

        if not desc:
            continue

        clf = classify_catalyst(desc, symbol=sym)
        if clf["is_catalyst"] and sym not in seen_symbols:
            seen_symbols.add(sym)
            tech = get_stock_technicals(sym)
            cmp = tech.get("current_price", 0.0) if tech else 0.0
            rsi = tech.get("rsi", 50.0) if tech else 50.0
            pivots = tech.get("pivots", {}) if tech else {}
            del_pct = tech.get("delivery_pct", 50.0) if tech else 50.0

            card = analyze_catalyst_deep(
                symbol=sym,
                company_name=comp,
                headline=item.get("desc", ""),
                details=item.get("attchmntText", "")[:350],
                source="NSE Corporate Filing (Official)",
                announced_at=t_str,
                url=pdf or "https://www.nseindia.com",
                cmp=cmp,
                pivots=pivots,
                rsi=rsi,
                delivery_pct=del_pct,
                clf=clf,
                is_case_study=False
            )
            live_catalysts.append(card)

    # 2. Scan Breaking Financial Media RSS (strictly F&O stocks only)
    rss_items = fetch_financial_news_rss()
    for it in rss_items:
        sym = (it.get("symbol") or "").strip().upper()
        if not sym or sym not in NSE_FNO_SYMBOLS:
            continue
        title = it["title"]
        desc = it["desc"]

        clf = classify_catalyst(title + " " + desc, symbol=sym)
        if clf["is_catalyst"] and sym not in seen_symbols:
            seen_symbols.add(sym)
            tech = get_stock_technicals(sym)
            cmp = tech.get("current_price", 0.0) if tech else 0.0
            rsi = tech.get("rsi", 50.0) if tech else 50.0
            pivots = tech.get("pivots", {}) if tech else {}
            del_pct = tech.get("delivery_pct", 50.0) if tech else 50.0

            card = analyze_catalyst_deep(
                symbol=sym,
                company_name=tech.get("company_name", sym) if tech else sym,
                headline=title,
                details=desc or f"Breaking market report on {sym}.",
                source=it["source"],
                announced_at=it["time_str"] or "Today Breaking",
                url=it["url"],
                cmp=cmp,
                pivots=pivots,
                rsi=rsi,
                delivery_pct=del_pct,
                clf=clf,
                is_case_study=False
            )
            live_catalysts.append(card)

    # 3. Combine live catalysts + historical blueprints
    all_catalysts = []
    all_catalysts.extend(live_catalysts)

    if include_case_studies:
        all_catalysts.extend(HISTORICAL_BLUEPRINTS)

    # Cache to disk
    try:
        with open(NEWS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(all_catalysts, f, indent=2)
    except Exception as e:
        print(f"[News Service] Error saving cache: {e}")

    return all_catalysts

def broadcast_morning_high_impact_news(force: bool = False) -> Dict[str, Any]:
    """
    Broadcasts the Morning Pre-Market High-Impact News Radar to Telegram:
    - Scans live news before market opens (08:30 - 09:15 AM)
    - STRICT LIFECYCLE RULE: Only broadcasts UN-DIGESTED news (news that broke when market was closed)!
    - Once market has opened and digested the news, it is excluded so user is never spammed with stale news.
    """
    now_ist = get_ist_now()
    today_str = now_ist.strftime("%d-%m-%Y")

    if not force and NEWS_BROADCAST_LOG.exists():
        try:
            with open(NEWS_BROADCAST_LOG, "r") as f:
                log_data = json.load(f)
                if log_data.get(today_str):
                    return {"status": "SKIPPED", "message": f"Morning news radar already broadcasted for {today_str}"}
        except Exception:
            pass

    catalysts = get_high_impact_news_catalysts(force_refresh=True)
    # Filter for actionable un-digested F&O news (market has not opened yet to absorb them)
    actionable_pre_market = [
        c for c in catalysts
        if c.get("is_fno") and (not c.get("is_digested") and not c.get("is_case_study"))
    ]

    if not actionable_pre_market:
        return {
            "status": "NO_ACTIONABLE_DATA",
            "message": "All earlier news items have already been fully digested by the market. No un-digested pre-market shockers pending open."
        }

    lines = [
        f"🚨 *MORNING PRE-MARKET ACTIONABLE CATALYST RADAR ({today_str})*",
        f"━━━━━━━━━━━━━━━━━━━━━━━━━",
        f"⏳ *Status: AWAITING MARKET REACTION (Market Not Open Yet)*",
        f"⏱️ _Scanned: Real-Time Corporate Filings & High-Impact News Waiting for 09:15 AM Open_\n"
    ]

    for item in actionable_pre_market[:6]:
        sym = item["symbol"]
        comp = item["company_name"]
        clf = item.get("classification", {})
        setup = item.get("option_setup", {})
        summary = item.get("news_summary", {})
        sentiment = item.get("sentiment_analysis", {})
        impact = item.get("price_impact", {})

        cmp = item.get("current_price", 0.0)
        s1 = item.get("support_1", 0.0)
        r1 = item.get("resistance_1", 0.0)
        del_pct = item.get("delivery_pct", 50.0)
        strikes = setup.get("strikes_display", "N/A")
        lot_sz = setup.get("lot_size", 0)

        is_bearish = "BEARISH" in clf.get("direction", "")
        dir_icon = "💥" if is_bearish else "🚀"

        lines.append(f"{dir_icon} *{sym}* ({comp[:24]}) — *[AWAITING 09:15 AM OPEN]*")
        lines.append(f"   ├ 📋 *Summary*: _{summary.get('key_event', item['headline'])[:100]}_")
        lines.append(f"   ├ 🧠 *Sentiment*: *{sentiment.get('rating', 'Active')}* | Driver: _{sentiment.get('driver', 'Corporate Action')}_")
        lines.append(f"   ├ 🎯 *Price Impact*: *{impact.get('expected_move_pct', 'High Volatility')}* ➔ Target: *{impact.get('target_range', 'S1/R1')}*")
        lines.append(f"   ├ 📊 *Current Levels*: CMP *₹{cmp:,.1f}* | S1 ₹{s1:,.1f} | R1 ₹{r1:,.1f} (Del {del_pct}%)")
        if item.get("is_fno") and lot_sz > 0:
            lines.append(f"   ├ ⚡ *Options Setup*: *{strikes}* (Lot: {lot_sz})")
        lines.append(f"   └ 🛡️ *Timing & Caution*: _{setup.get('execution_warning', '')[:100]}..._\n")

    lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━")
    lines.append("🎯 *Live Web Dashboard & 360° Catalyst Tracker:*")
    lines.append("👉 https://stock-analysis-alert.onrender.com\n")
    lines.append("⚠️ _Disclaimer: For institutional market intelligence and derivatives research only. Not investment advice._")

    msg = "\n".join(lines)
    sent = send_telegram_alert(msg)

    if sent:
        log_data = {}
        if NEWS_BROADCAST_LOG.exists():
            try:
                with open(NEWS_BROADCAST_LOG, "r") as f:
                    log_data = json.load(f)
            except Exception:
                pass
        log_data[today_str] = {"timestamp": now_ist.isoformat(), "count": len(actionable_pre_market)}
        try:
            with open(NEWS_BROADCAST_LOG, "w") as f:
                json.dump(log_data, f, indent=2)
        except Exception:
            pass
        sent_keys = []
        for c in actionable_pre_market[:6]:
            if c.get("id"):
                sent_keys.append(c["id"])
            sent_keys.append(_catalyst_daily_key(c, now_ist.strftime("%Y-%m-%d")))
        _mark_realtime_news_sent(sent_keys)
        return {"status": "SUCCESS", "message": f"Successfully broadcasted {len(actionable_pre_market)} actionable pre-market catalysts to Telegram"}
    else:
        return {"status": "FAILED", "message": "Failed to send Telegram alert"}


def _catalyst_daily_key(item: Dict[str, Any], today_iso: str) -> str:
    """Returns a per-day symbol+direction key so the same stock isn't re-notified all day."""
    sym = (item.get("symbol") or "").strip().upper()
    direction = (item.get("classification") or {}).get("direction", "")
    polarity = "BEARISH" if "BEARISH" in direction else "BULLISH"
    return f"DAY_{today_iso}_{sym}_{polarity}"


def _is_high_severity_catalyst(item: Dict[str, Any]) -> bool:
    """Strict severity gate: filters out routine/general news so only high-impact catalysts notify."""
    clf = item.get("classification") or {}
    sev = clf.get("severity", "NORMAL")
    direction = clf.get("direction", "NEUTRAL")
    score = abs(int((item.get("sentiment_analysis") or {}).get("score", 0) or 0))
    return (
        sev in ("CRITICAL_SHOCK", "CRITICAL_RALLY")
        or direction in ("EXPLOSIVE_BULLISH", "SEVERE_BEARISH")
        or score >= 7
    )


def _load_realtime_news_sent() -> set:
    if REALTIME_NEWS_LOG.exists():
        try:
            with open(REALTIME_NEWS_LOG, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return set(data)
        except Exception:
            pass
    return set()


def _mark_realtime_news_sent(ids: List[str]) -> None:
    if not ids:
        return
    existing = list(_load_realtime_news_sent())
    seen_set = set(existing)
    for item_id in ids:
        if item_id and item_id not in seen_set:
            existing.append(item_id)
            seen_set.add(item_id)
    try:
        with open(REALTIME_NEWS_LOG, "w", encoding="utf-8") as f:
            json.dump(existing[-500:], f, indent=2)
    except Exception:
        pass


def broadcast_realtime_high_impact_news(force: bool = False) -> Dict[str, Any]:
    """
    Continuously broadcasts newly detected un-digested high-impact news catalysts
    (both pre-market and live intraday breaking news) to Telegram with:
    - Per-day symbol + direction deduplication (max 1 alert per stock+direction per day)
    - Strict severity gate (CRITICAL / EXPLOSIVE / score >= 7 only, no general noise)
    - Freshness gate (last 24 hours only, no stale news)
    """
    now_ist = get_ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    cutoff_dt = now_ist - timedelta(hours=24)

    catalysts = get_high_impact_news_catalysts(force_refresh=force, include_case_studies=False)
    sent_ids = _load_realtime_news_sent()

    fresh_items = []
    seen_batch_keys = set()
    for c in catalysts:
        if c.get("is_case_study") or c.get("is_digested"):
            continue
        if not _is_high_severity_catalyst(c):
            continue
        # Smart liquidity & quality floor for non-F&O / Micro-cap alerts (skip < ₹25 penny traps & vague filings)
        if not c.get("is_fno"):
            if float(c.get("current_price") or 0.0) < 25.0:
                continue
            if (c.get("headline") or "").strip().lower() in ("general updates", "updates"):
                continue
        if parse_news_datetime(c.get("announced_at", "")) < cutoff_dt:
            continue
        cid = c.get("id")
        dkey = _catalyst_daily_key(c, today_iso)
        if not cid or cid in sent_ids or dkey in sent_ids or dkey in seen_batch_keys:
            continue
        seen_batch_keys.add(dkey)
        fresh_items.append(c)

    if not fresh_items:
        return {"status": "NO_NEW_DATA", "message": "No new high-severity un-notified catalysts to broadcast."}

    sent_count = 0
    newly_sent_ids: List[str] = []

    for item in fresh_items[:5]:
        sym = item["symbol"]
        comp = item["company_name"]
        clf = item.get("classification", {})
        setup = item.get("option_setup", {})
        summary = item.get("news_summary", {})
        sentiment = item.get("sentiment_analysis", {})
        impact = item.get("price_impact", {})

        cmp = item.get("current_price", 0.0)
        s1 = item.get("support_1", 0.0)
        r1 = item.get("resistance_1", 0.0)
        del_pct = item.get("delivery_pct", 50.0)
        strikes = setup.get("strikes_display", "N/A")
        lot_sz = setup.get("lot_size", 0)
        phase_badge = item.get("digestion_badge", "🔥 BREAKING CATALYST")
        source = item.get("source", "Market News")
        url = item.get("pdf_url", "")

        is_bearish = "BEARISH" in clf.get("direction", "")
        dir_icon = "💥" if is_bearish else "🚀"
        seg_tag = "F&O" if item.get("is_fno") else "CASH / MICRO-CAP"

        lines = [
            f"{dir_icon} *BREAKING NEWS CATALYST [{seg_tag}]: {sym}* ({comp[:28]})",
            f"🏷️ _{phase_badge}_ | 📰 _{source}_",
            f"📋 *Headline*: {item.get('headline', '')}",
            f"🧠 *Sentiment*: *{sentiment.get('rating', 'Active')}* | Trigger: _{clf.get('trigger_keyword', 'NEWS')}_",
            f"🎯 *Price Impact*: *{impact.get('expected_move_pct', 'High Volatility')}* ➔ {impact.get('target_range', 'S1/R1')}",
            f"📊 *Levels*: CMP *₹{cmp:,.1f}* | S1 ₹{s1:,.1f} | R1 ₹{r1:,.1f} (Del {del_pct}%)",
            *(
                [f"⚡ *Options Setup*: *{strikes}* (Lot: {lot_sz})"]
                if (item.get("is_fno") and lot_sz > 0)
                else []
            ),
            f"💡 *Summary*: _{summary.get('key_event', '')[:140]}_",
        ]
        if url:
            lines.append(f"🔗 [Read Full Disclosure / News]({url})")

        if send_telegram_alert("\n".join(lines)):
            sent_count += 1
            newly_sent_ids.append(item["id"])
            newly_sent_ids.append(_catalyst_daily_key(item, today_iso))

    _mark_realtime_news_sent(newly_sent_ids)

    if sent_count > 0:
        return {"status": "SUCCESS", "message": f"Broadcasted {sent_count} breaking high-impact news catalyst(s) to Telegram."}
    return {"status": "FAILED", "message": "Failed to send breaking news Telegram alert(s)."}
