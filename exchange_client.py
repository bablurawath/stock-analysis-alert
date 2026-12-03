import re
import requests
import urllib3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from pathlib import Path
from config import TEMP_DIR

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

NSE_ANNOUNCEMENTS_URL = "https://www.nseindia.com/api/corporate-announcements?index=equities"
BSE_ANNOUNCEMENTS_URL = "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"
BSE_XML_URL = "https://www.bseindia.com/data/xml/announcements.xml"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/"
}


def _fetch_bse_announcements_fallback() -> list:
    """Fallback to official BSE India announcements API when NSE blocks cloud IPs (403)."""
    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist)
    to_d = now_ist.strftime("%Y%m%d")
    params = {
        "pageno": 1,
        "strCat": -1,
        "strPrevDate": to_d,
        "strScrip": "",
        "strSearch": "P",
        "strToDate": to_d,
        "strType": "C",
        "subcategory": -1,
    }
    try:
        res = requests.get(
            BSE_ANNOUNCEMENTS_URL,
            params=params,
            headers={
                "User-Agent": HEADERS["User-Agent"],
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://www.bseindia.com",
                "Referer": "https://www.bseindia.com/",
            },
            timeout=15,
            verify=False,
        )
        res.raise_for_status()
        rows = (res.json() or {}).get("Table") or []
        standardized = []
        for row in rows:
            nsurl = (row.get("NSURL") or "").strip().rstrip("/")
            parts = nsurl.split("/")
            sym = parts[-2].upper() if len(parts) >= 2 and parts[-1].isdigit() else (row.get("SCRIP_CD") or "")
            att = (row.get("ATTACHMENTNAME") or "").strip()
            pdf_url = f"https://www.bseindia.com/xml-data/corpfiling/AttachLive/{att}" if att else ""
            standardized.append({
                "id": str(row.get("NEWSID") or row.get("DT_TM") or ""),
                "symbol": str(sym).strip().upper(),
                "company_name": (row.get("SLONGNAME") or "").strip(),
                "subject": (row.get("NEWSSUB") or "").strip(),
                "details": (row.get("HEADLINE") or row.get("NEWSSUB") or "").strip(),
                "pdf_url": pdf_url,
                "timestamp": (row.get("NEWS_DT") or row.get("DT_TM") or "").strip(),
            })
        return standardized
    except Exception as e:
        print(f"[Exchange Client] BSE JSON fallback unavailable ({e}), trying BSE XML feed...")
        return _fetch_bse_xml_fallback()


def _fetch_bse_xml_fallback(limit: int = 40) -> list:
    """Static XML RSS fallback (works even when NSE/BSE JSON APIs block cloud datacenter IPs)."""
    try:
        res = requests.get(
            BSE_XML_URL,
            headers={"User-Agent": HEADERS["User-Agent"]},
            timeout=15,
            verify=False,
        )
        res.raise_for_status()
        root = ET.fromstring(res.content)
        standardized = []
        for it in root.findall(".//item")[:limit]:
            title = (it.findtext("title") or "").strip()
            comp_name = re.sub(r"\s*\(\d+\)\s*$", "", title).strip() or title
            scrip = (it.findtext("scripcode") or "").strip()
            desc = (it.findtext("description") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub_dt = (it.findtext("pubDate") or "").strip()
            uid = link.split("/")[-1].replace(".pdf", "") if link else f"bse_{scrip}_{pub_dt}"
            # Derive clean symbol from company name / scrip
            sym = re.sub(r"[^A-Z0-9]", "", comp_name.upper().split()[0]) if comp_name else scrip
            standardized.append({
                "id": uid,
                "symbol": sym or scrip,
                "company_name": comp_name,
                "subject": desc,
                "details": desc,
                "pdf_url": link,
                "timestamp": pub_dt,
            })
        return standardized
    except Exception as e:
        print(f"[Exchange Client] BSE XML fallback error: {e}")
        return []


def fetch_latest_announcements():
    """
    Fetches the latest corporate announcements from NSE India (with cookie priming),
    automatically falling back to BSE India if NSE returns 403 on cloud hosting.
    """
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        # Prime NSE session cookies first to prevent 403 Forbidden
        try:
            session.get("https://www.nseindia.com", timeout=8, verify=False)
        except Exception:
            pass
        res = session.get(NSE_ANNOUNCEMENTS_URL, timeout=15, verify=False)
        if res.status_code == 403:
            # Retry once with companies-listing cookie page
            try:
                session.get("https://www.nseindia.com/companies-listing/corporate-filings-announcements", timeout=8, verify=False)
                res = session.get(NSE_ANNOUNCEMENTS_URL, timeout=15, verify=False)
            except Exception:
                pass
        res.raise_for_status()
        raw_items = res.json()

        standardized = []
        for item in raw_items:
            standardized.append({
                "id": str(item.get("seq_id") or item.get("dt")),
                "symbol": item.get("symbol", "").strip().upper(),
                "company_name": item.get("sm_name", "").strip(),
                "subject": item.get("desc", "").strip(),
                "details": item.get("attchmntText", "").strip(),
                "pdf_url": item.get("attchmntFile", "").strip(),
                "timestamp": item.get("an_dt", "").strip()
            })
        return standardized

    except Exception as e:
        print(f"[Exchange Client] NSE unavailable ({e}), using BSE fallback...")
        return _fetch_bse_announcements_fallback()

def is_in_watchlist(symbol: str, company_name: str, watchlist: list) -> bool:
    """
    Checks if a stock symbol or company name matches the user's watchlist.
    """
    if "*" in watchlist:
        return True

    symbol_upper = (symbol or "").upper()
    comp_upper = (company_name or "").upper()

    for item in watchlist:
        item_upper = str(item).upper().strip()
        # Direct symbol match (e.g. TCS == TCS)
        if item_upper == symbol_upper:
            return True
        # Keyword match in company name (e.g. "TATA" in "TATA CONSULTANCY SERVICES")
        if item_upper in comp_upper:
            return True

    return False

def download_attachment(pdf_url: str, filename_hint: str = "filing.pdf") -> Path:
    """
    Downloads the PDF attachment from NSE archives.
    Returns local Path if successful, None otherwise.
    """
    if not pdf_url or not pdf_url.lower().endswith(".pdf"):
        return None

    session = requests.Session()
    session.headers.update(HEADERS)

    # Extract filename from url
    clean_name = pdf_url.split("/")[-1].split("?")[0]
    if not clean_name.endswith(".pdf"):
        clean_name = filename_hint
    local_path = TEMP_DIR / clean_name

    try:
        res = session.get(pdf_url, timeout=30, verify=False)
        res.raise_for_status()
        with open(local_path, "wb") as f:
            f.write(res.content)
        return local_path
    except Exception as e:
        print(f"[Exchange Client] Failed to download PDF {pdf_url}: {e}")
        return None

