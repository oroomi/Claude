"""
AutoJerry Submitter — Motoex Oy Workshop Quote Pipeline
Receives an approved quote from n8n and submits it back to AutoJerry.
Runs as a Flask server exposed via ngrok.
"""

import logging
import os
from datetime import datetime

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------
load_dotenv()

LOG_FILE = "pipeline.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SUBMITTER] %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

AUTOJERRY_USERNAME = os.getenv("AUTOJERRY_USERNAME")
AUTOJERRY_PASSWORD = os.getenv("AUTOJERRY_PASSWORD")
FLASK_PORT = int(os.getenv("SUBMITTER_PORT", os.getenv("FLASK_PORT", "5002")))

AUTOJERRY_BASE_URL = "https://app.autojerry.fi"

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Browser automation
# ---------------------------------------------------------------------------

def _login(page) -> None:
    """Log into AutoJerry workshop portal."""
    log.info("Logging into AutoJerry…")
    page.goto(f"{AUTOJERRY_BASE_URL}/login", wait_until="networkidle")

    page.fill('input[name="email"], input[type="email"], #email', AUTOJERRY_USERNAME)
    page.fill('input[name="password"], input[type="password"], #password', AUTOJERRY_PASSWORD)
    page.click('button[type="submit"], .login-btn, button:has-text("Kirjaudu")')

    page.wait_for_url(f"{AUTOJERRY_BASE_URL}/**", timeout=15_000)
    log.info("Login successful")


def _navigate_to_request(page, request_id: str) -> None:
    """Navigate directly to a specific request by ID."""
    # Try direct URL first
    url = f"{AUTOJERRY_BASE_URL}/workshop/requests/{request_id}"
    log.info(f"Navigating to request {request_id}: {url}")
    page.goto(url, wait_until="networkidle")

    # Verify we landed on the right page
    try:
        page.wait_for_selector(
            ".request-detail, .request-view, [data-testid='request-detail'], "
            f"[data-request-id='{request_id}']",
            timeout=10_000,
        )
    except PlaywrightTimeout:
        # Fallback: search from the list page
        log.warning(f"Direct URL did not load detail view — trying search fallback")
        _find_request_via_list(page, request_id)


def _find_request_via_list(page, request_id: str) -> None:
    """Fallback: find the request by navigating the list and clicking it."""
    page.goto(f"{AUTOJERRY_BASE_URL}/workshop/requests", wait_until="networkidle")

    target = page.query_selector(
        f"[data-id='{request_id}'], [data-request-id='{request_id}'], "
        f"a[href*='{request_id}']"
    )
    if not target:
        raise RuntimeError(
            f"Request {request_id} not found in the request list"
        )

    target.click()
    page.wait_for_load_state("networkidle")
    log.info(f"Found and opened request {request_id} via list")


def _submit_quote(page, quote_text: str) -> None:
    """Find the quote input field, fill it, and submit."""
    log.info("Looking for quote input field…")

    # Try common selectors for a quote/offer text area
    textarea_selectors = [
        'textarea[name="quote"]',
        'textarea[name="offer"]',
        'textarea[name="tarjous"]',
        'textarea[placeholder*="tarjous"]',
        'textarea[placeholder*="quote"]',
        '.quote-input textarea',
        '.offer-input textarea',
        '[data-testid="quote-input"]',
        'textarea',  # last resort
    ]

    textarea = None
    for selector in textarea_selectors:
        el = page.query_selector(selector)
        if el and el.is_visible():
            textarea = el
            log.info(f"Found quote textarea with selector: {selector}")
            break

    if not textarea:
        raise RuntimeError("Could not find quote text input field on the request page")

    # Clear and fill the textarea
    textarea.triple_click()
    textarea.fill(quote_text)

    log.info(f"Filled quote text ({len(quote_text)} characters)")

    # Find and click the submit/send button
    submit_selectors = [
        'button[type="submit"]:has-text("Lähetä")',
        'button:has-text("Lähetä tarjous")',
        'button:has-text("Send quote")',
        'button:has-text("Tallenna")',
        '.submit-quote, .send-quote, [data-action="submit-quote"]',
        'button[type="submit"]',
    ]

    submitted = False
    for selector in submit_selectors:
        try:
            btn = page.query_selector(selector)
            if btn and btn.is_visible() and btn.is_enabled():
                btn.click()
                submitted = True
                log.info(f"Clicked submit button: {selector}")
                break
        except Exception:
            continue

    if not submitted:
        raise RuntimeError("Could not find or click the quote submit button")

    # Wait for confirmation
    try:
        page.wait_for_selector(
            ".success-message, .alert-success, [data-testid='success'], "
            ".toast-success, .notification-success",
            timeout=10_000,
        )
        log.info("Quote submitted successfully — success indicator found")
    except PlaywrightTimeout:
        # Check if URL changed (some apps redirect on success)
        if "/success" in page.url or "/requests" in page.url:
            log.info("Quote submitted — redirected away from form (success assumed)")
        else:
            log.warning("No explicit success indicator found — quote may or may not have been submitted")


def _run_submission(request_id: str, quote_text: str) -> dict:
    """Full submission flow. Returns result dict."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0 Safari/537.36"
            )
        )
        page = context.new_page()
        try:
            _login(page)
            _navigate_to_request(page, request_id)
            _submit_quote(page, quote_text)
            return {
                "success": True,
                "request_id": request_id,
                "submitted_at": datetime.utcnow().isoformat(),
                "quote_length": len(quote_text),
            }
        except Exception as exc:
            log.error(f"Submission failed for request {request_id}: {exc}", exc_info=True)
            return {
                "success": False,
                "request_id": request_id,
                "error": str(exc),
                "failed_at": datetime.utcnow().isoformat(),
            }
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# Flask endpoints
# ---------------------------------------------------------------------------

@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "autojerry_submitter",
        "time": datetime.utcnow().isoformat(),
    })


@app.route("/submit-quote", methods=["POST"])
def submit_quote():
    """
    Expected JSON body:
    {
        "request_id": "12345",
        "quote_text": "Hyvä asiakas…"
    }
    """
    body = request.get_json(silent=True)
    if not body:
        return jsonify({"error": "JSON body required"}), 400

    request_id = str(body.get("request_id", "")).strip()
    quote_text = str(body.get("quote_text", "")).strip()

    if not request_id:
        return jsonify({"error": "request_id is required"}), 400
    if not quote_text:
        return jsonify({"error": "quote_text is required"}), 400

    log.info(f"Submit request received: request_id={request_id}, "
             f"quote_length={len(quote_text)}")

    result = _run_submission(request_id, quote_text)

    status_code = 200 if result["success"] else 500
    return jsonify(result), status_code


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    missing = [v for v in ("AUTOJERRY_USERNAME", "AUTOJERRY_PASSWORD")
               if not os.getenv(v)]
    if missing:
        log.error(f"Missing required environment variables: {missing}")
        raise SystemExit(1)

    log.info(f"AutoJerry Submitter Flask server starting on port {FLASK_PORT}")
    app.run(host="0.0.0.0", port=FLASK_PORT, debug=False, use_reloader=False)
