import os
import sys
import time
import requests
import urllib3
import fitz  # PyMuPDF
from pathlib import Path
from typing import Optional

# Disable insecure request warnings for SSL bypass compatibility
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Ensure standard UTF-8 console output
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from google import genai
from config import GEMINI_API_KEYS, GROQ_API_KEY

SYSTEM_PROMPT = """You are an expert equity research analyst specializing in Indian stock market disclosures (NSE/BSE).

LANGUAGE REQUIREMENT: Strictly write your entire response in clear, professional ENGLISH only. Even if the filing contains text in Hindi, Gujarati, or other regional languages, translate and summarize all points into English.

Your goal is to digest this corporate disclosure/financial report and create a concise, readable, and actionable alert for a retail investor.

Required Output Format in clean Markdown:
📌 *Executive Summary*: 1-2 sharp lines summarizing the main news.

📊 *Key Financial Highlights* (if quarterly/annual result):
• Revenue / Turnover: [YoY & QoQ figures with % growth]
• EBITDA & Operating Margins: [Figures & basis points change]
• Net Profit (PAT): [Figures with % growth]

💡 *Key Business Updates & Highlights*:
• Bullet 1 (Order wins, expansion, capacity, new contracts, dividend announced, etc.)
• Bullet 2
• Bullet 3

⚠️ *Red Flags / Cautionary Points* (if any, e.g. margin contraction, exceptional loss, debt rise, auditor qualification):
• [Points or 'None noted']

🎯 *Sentiment*: [Bullish 🟢 / Neutral 🟡 / Bearish 🔴]

Keep the summary sharp and readable in under 45 seconds. Do not hallucinate numbers — if a metric is missing in the document, omit it or state 'Not disclosed'."""

CANDIDATE_MODELS = [
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-flash-latest"
]

CURRENT_KEY_INDEX = 0
GEMINI_COOLDOWN_UNTIL = 0  # Timestamp to pause Gemini when quota limit is reached

def get_current_client():
    """Returns a client for the currently active API key."""
    global CURRENT_KEY_INDEX
    if not GEMINI_API_KEYS:
        return None, None
    key = GEMINI_API_KEYS[CURRENT_KEY_INDEX % len(GEMINI_API_KEYS)]
    return genai.Client(api_key=key), key

def rotate_to_next_key():
    """Rotates to the next available API key if rate limited."""
    global CURRENT_KEY_INDEX
    if len(GEMINI_API_KEYS) > 1:
        CURRENT_KEY_INDEX = (CURRENT_KEY_INDEX + 1) % len(GEMINI_API_KEYS)
        print(f"[AI Engine] Quota hit. Rotated to API key #{CURRENT_KEY_INDEX + 1}")
        return True
    return False

GROQ_MODELS = [
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile"
]

def analyze_with_groq(prompt_text: str) -> Optional[str]:
    """
    Ultra-fast fallback using Groq API with 14,400 free requests/day.
    """
    if not GROQ_API_KEY:
        print("[AI Engine] GROQ_API_KEY is not configured, skipping Groq fallback.")
        return None

    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json"
    }

    for model in GROQ_MODELS:
        try:
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt_text}
                ],
                "temperature": 0.2,
                "max_tokens": 1024
            }
            print(f"[AI Engine] [Groq Fallback] Generating instant summary via {model}...")
            res = requests.post(url, headers=headers, json=payload, timeout=25, verify=False)
            if res.status_code == 200:
                content = res.json()["choices"][0]["message"]["content"]
                print(f"[AI Engine] [Groq Fallback] Successfully generated summary using {model}!")
                return content
            else:
                print(f"[Groq Error {model}] HTTP {res.status_code}: {res.text[:120]}")
        except Exception as e:
            print(f"[Groq Exception {model}] {e}")

    return None

def generate_with_fallback(contents):
    """
    Tries each configured key once. If quota is exhausted, exits cleanly to trigger Groq.
    """
    global CURRENT_KEY_INDEX, GEMINI_COOLDOWN_UNTIL
    max_attempts = max(1, len(GEMINI_API_KEYS))
    last_error = None

    for attempt in range(max_attempts):
        client, current_key = get_current_client()
        if not client:
            raise ValueError("No GEMINI_API_KEY configured in .env")

        for model_name in CANDIDATE_MODELS:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents
                )
                return response
            except Exception as e:
                err_str = str(e)
                last_error = e

                # Check if quota exceeded (429 / RESOURCE_EXHAUSTED)
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "quota" in err_str.lower():
                    # Rotate to next key if available and haven't tried all
                    if attempt < max_attempts - 1 and rotate_to_next_key():
                        break
                    else:
                        raise last_error

                # For 503 high demand spikes, try next model
                continue

    raise last_error

def analyze_document(pdf_path: Path, company_name: str, subject: str) -> str:
    """
    Sends the filing PDF to AI for summarization (Gemini with smart Groq circuit breaker).
    """
    global GEMINI_COOLDOWN_UNTIL
    prompt = f"Analyze this filing for {company_name}.\nAnnouncement Subject: {subject}\nIMPORTANT: Strictly write your response in English only.\n\n{SYSTEM_PROMPT}"

    # 1. Try Gemini (Native PDF upload) only if not in quota cooldown
    if GEMINI_API_KEYS and time.time() >= GEMINI_COOLDOWN_UNTIL:
        client, _ = get_current_client()
        try:
            gemini_file = client.files.upload(file=str(pdf_path))
            response = generate_with_fallback([gemini_file, prompt])
            return response.text
        except Exception as e:
            err_str = str(e)
            if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "quota" in err_str.lower():
                # Google AI Studio daily quota reached; pause Gemini calls for 1 hour
                GEMINI_COOLDOWN_UNTIL = time.time() + 3600
                print("[AI Engine] Google Gemini daily limit reached. Pausing Gemini for 1 hour; directly routing to Groq.")
            else:
                print(f"[AI Engine] Gemini unavailable ({e}). Triggering Groq fallback...")
    elif GEMINI_API_KEYS and time.time() < GEMINI_COOLDOWN_UNTIL:
        remaining_mins = max(1, int((GEMINI_COOLDOWN_UNTIL - time.time()) / 60))
        print(f"[AI Engine] Gemini in quota cooldown ({remaining_mins}m left). Fast-routing directly to Groq...")

    # 2. Extract text from PDF for Groq / Text-based LLM fallback
    extracted_text = ""
    try:
        doc = fitz.open(pdf_path)
        for i in range(min(8, len(doc))):
            extracted_text += f"\n--- Page {i+1} ---\n" + doc[i].get_text()
    except Exception as e:
        print(f"[PDF Extract Error] {e}")

    # 3. Seamless Groq Fallback (14,400 free requests/day)
    if GROQ_API_KEY and extracted_text:
        groq_prompt = f"Company: {company_name}\nSubject: {subject}\nDocument Excerpts:\n{extracted_text[:18000]}"
        groq_res = analyze_with_groq(groq_prompt)
        if groq_res:
            return groq_res

    # 4. Clean graceful structured fallback if AI quotas are temporarily locked
    return (
        f"📌 *Executive Summary*:\n"
        f"Official regulatory disclosure submitted by {company_name}.\n\n"
        f"📄 *Subject*: {subject}\n"
        f"💡 *Key Note*: Disclosed in compliance with SEBI listing regulations.\n"
        f"🎯 *Sentiment*: Neutral 🟡"
    )


_SENTIMENT_AI_CACHE: dict = {}


def classify_headline_sentiment_ai(symbol: str, text: str) -> Optional[dict]:
    """
    Uses Groq (or Gemini fallback) to return accurate, context-aware sentiment JSON
    for a stock headline/filing, eliminating keyword false-positives like positive
    acquisitions or subsidiary/brokerage name mismatches.
    """
    import json as _json
    import re as _re

    clean_text = (text or "").strip()[:320]
    sym_u = (symbol or "").strip().upper()
    if not clean_text:
        return None
    cache_key = f"{sym_u}::{clean_text[:180]}"
    if cache_key in _SENTIMENT_AI_CACHE:
        return _SENTIMENT_AI_CACHE[cache_key]

    sys_msg = (
        "You are an Indian equity market sentiment classifier. Given a target NSE stock symbol "
        "and a news headline/filing excerpt, return ONLY valid JSON with keys: "
        '{"is_relevant": true/false, "direction": "EXPLOSIVE_BULLISH"|"MODERATE_BULLISH"|"NEUTRAL"|"MODERATE_BEARISH"|"SEVERE_BEARISH", "driver": "2-4 word reason"}. '
        "Rules: "
        "1) Set is_relevant=false if the news is primarily about a DIFFERENT company (e.g. PNB Housing Finance != PNB, SBI Securities != SBIN, LIC raising stake in another firm != LICI catalyst) or is a weekly recap/listicle. "
        "2) Judge true market sentiment from context: e.g. 'rises 3% on acquisition; Nomura sees move as positive' is MODERATE_BULLISH or EXPLOSIVE_BULLISH, NEVER bearish. "
        "3) Only use SEVERE_BEARISH for genuine shocks (fraud, IT/ED raid, auditor resignation, USFDA warning/import alert, major earnings/guidance crash, heavy discount stake sale)."
    )
    user_msg = f"Target Symbol: {sym_u or 'UNKNOWN'}\nText: {clean_text}"

    raw_reply = None
    if GROQ_API_KEY:
        for model in ("llama-3.3-70b-versatile", "openai/gpt-oss-20b"):
            try:
                res = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                        "temperature": 0.0,
                        "max_tokens": 120,
                    },
                    timeout=8,
                    verify=False,
                )
                if res.status_code == 200:
                    raw_reply = res.json()["choices"][0]["message"]["content"]
                    break
            except Exception:
                continue

    if not raw_reply and GEMINI_API_KEYS and time.time() >= GEMINI_COOLDOWN_UNTIL:
        try:
            client, _ = get_current_client()
            if client:
                resp = client.models.generate_content(
                    model="gemini-3.1-flash-lite",
                    contents=f"{sys_msg}\n\n{user_msg}",
                )
                raw_reply = resp.text
        except Exception:
            pass

    if not raw_reply:
        return None

    try:
        m = _re.search(r"\{.*\}", raw_reply, _re.DOTALL)
        if not m:
            return None
        parsed = _json.loads(m.group(0))
        if isinstance(parsed, dict) and "direction" in parsed:
            _SENTIMENT_AI_CACHE[cache_key] = parsed
            return parsed
    except Exception:
        pass
    return None
