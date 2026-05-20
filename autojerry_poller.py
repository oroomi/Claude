"""
AutoJerry Poller — Motoex Oy Workshop Quote Pipeline
Polls AutoJerry for new repair requests and forwards them to n8n.
Run via Windows Task Scheduler every 15 minutes, or trigger manually
via the /trigger endpoint exposed through ngrok.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import requests
import schedule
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
    format="%(asctime)s [POLLER] %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

AUTOJERRY_USERNAME = os.getenv("AUTOJERRY_USERNAME")
AUTOJERRY_PASSWORD = os.getenv("AUTOJERRY_PASSWORD")
N8N_WEBHOOK_URL = os.getenv("N8N_WEBHOOK_URL")
FLASK_PORT = int(os.getenv("FLASK_PORT", "5000"))

AUTOJERRY_BASE_URL = "https://app.autojerry.fi"
SEEN_FILE = Path("seen_requests.json")

app = Flask(__name__)
_poll_lock = threading.Lock()  # prevent overlapping poll runs


# ---------------------------------------------------------------------------
# Seen-request persistence
# ---------------------------------------------------------------------------

def load_seen_ids() -> set:
    if SEEN_FILE.exists():
        try:
            data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
            return set(data.get("seen_ids", []))
        except (json.JSONDecodeError, KeyError):
            log.warning("seen_requests.json is malformed — starting fresh")
    return set()


def save_seen_ids(ids: set) -> None:
    SEEN_FILE.write_text(
        json.dumps({"seen_ids": sorted(ids), "last_updated": datetime.utcnow().isoformat()},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# AutoJerry browser automation
# ---------------------------------------------------------------------------

def _login(page) -> None:
    """Log into AutoJerry workshop portal."""
    log.info("Navigating to AutoJerry login…")
    page.goto(f"{AUTOJERRY_BASE_URL}/login", wait_until="networkidle")

    page.fill('input[name="email"], input[type="email"], #email', AUTOJERRY_USERNAME)
    page.fill('input[name="password"], input[type="password"], #password', AUTOJERRY_PASSWORD)
    page.click('button[type="submit"], .login-btn, button:has-text("Kirjaudu")')

    page.wait_for_url(f"{AUTOJERRY_BASE_URL}/**", timeout=15_000)
    log.info("Login successful")


def _extract_requests(page) -> list[dict]:
    """Navigate to the open requests list and scrape all visible requests."""
    log.info("Navigating to open requests list…")
    page.goto(f"{AUTOJERRY_BASE_URL}/workshop/requests", wait_until="networkidle")

    # Wait for request cards/rows to appear
    try:
        page.wait_for_selector(
            '.request-card, .request-row, [data-testid="request-item"], tr.request',
            timeout=10_000,
        )
    except PlaywrightTimeout:
        log.warning("No request items found on page — list may be empty")
        return []

    items = page.query_selector_all(
        '.request-card, .request-row, [data-testid="request-item"], tr.request'
    )
    log.info(f"Found {len(items)} request item(s) on page")

    requests_data = []
    for item in items:
        try:
            req = _parse_request_item(page, item)
            if req:
                requests_data.append(req)
        except Exception as exc:
            log.error(f"Failed to parse a request item: {exc}")

    return requests_data


def _safe_text(element, selector: str, default: str = "") -> str:
    """Query a child selector and return its trimmed text, or default."""
    try:
        el = element.query_selector(selector)
        return el.inner_text().strip() if el else default
    except Exception:
        return default


def _parse_request_item(page, item) -> dict | None:
    """Extract all fields from a single request card/row."""
    request_id = (
        item.get_attribute("data-id")
        or item.get_attribute("data-request-id")
        or item.get_attribute("id")
        or ""
    )
    if not request_id:
        # Try to find an ID in a child element or link
        link = item.query_selector("a[href*='/request/'], a[href*='/requests/']")
        if link:
            href = link.get_attribute("href") or ""
            parts = href.rstrip("/").split("/")
            request_id = parts[-1] if parts else ""

    if not request_id:
        log.warning("Could not determine request ID — skipping item")
        return None

    # Click to open detail view for full data extraction
    try:
        item.click()
        page.wait_for_selector(".request-detail, .request-view, [data-testid='request-detail']",
                               timeout=8_000)
        detail = page.query_selector(".request-detail, .request-view, [data-testid='request-detail']")
    except PlaywrightTimeout:
        log.warning(f"Detail view did not open for request {request_id}")
        page.go_back(wait_until="networkidle")
        return None

    data = {
        "request_id": request_id,
        "car_make": _safe_text(detail, ".car-make, [data-field='make'], .vehicle-make"),
        "car_model": _safe_text(detail, ".car-model, [data-field='model'], .vehicle-model"),
        "registration_number": _safe_text(detail,
            ".reg-number, [data-field='registration'], .license-plate"),
        "year": _safe_text(detail, ".car-year, [data-field='year'], .vehicle-year"),
        "mileage": _safe_text(detail, ".mileage, [data-field='mileage']"),
        "transmission": _safe_text(detail, ".transmission, [data-field='transmission']"),
        "service_category": _safe_text(detail,
            ".service-category, [data-field='category'], .category"),
        "customer_name": _safe_text(detail,
            ".customer-name, [data-field='customer'], .customer"),
        "customer_description": _safe_text(detail,
            ".description, [data-field='description'], .customer-description, textarea"),
        "deadline": _safe_text(detail, ".deadline, [data-field='deadline'], .due-date"),
        "scraped_at": datetime.utcnow().isoformat(),
    }

    log.info(f"Parsed request {request_id}: {data['car_make']} {data['car_model']} "
             f"({data['registration_number']})")

    page.go_back(wait_until="networkidle")
    return data


# ---------------------------------------------------------------------------
# n8n forwarding
# ---------------------------------------------------------------------------

def _post_to_n8n(request_data: dict) -> bool:
    """POST a new request payload to the n8n webhook."""
    try:
        resp = requests.post(N8N_WEBHOOK_URL, json=request_data, timeout=30)
        resp.raise_for_status()
        log.info(f"Forwarded request {request_data['request_id']} to n8n — "
                 f"HTTP {resp.status_code}")
        return True
    except requests.RequestException as exc:
        log.error(f"Failed to forward request {request_data['request_id']} to n8n: {exc}")
        return False


# ---------------------------------------------------------------------------
# Main polling logic
# ---------------------------------------------------------------------------

def run_poll() -> dict:
    """
    Full poll cycle: login → scrape → diff against seen IDs → forward new ones.
    Returns a summary dict.
    """
    if not _poll_lock.acquire(blocking=False):
        log.warning("Poll already in progress — skipping this run")
        return {"status": "skipped", "reason": "already_running"}

    summary = {"new": 0, "forwarded": 0, "errors": 0, "total_seen": 0}
    try:
        log.info("=== Poll cycle started ===")
        seen_ids = load_seen_ids()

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
                all_requests = _extract_requests(page)
            except Exception as exc:
                log.error(f"Browser automation failed: {exc}", exc_info=True)
                summary["errors"] += 1
                return summary
            finally:
                browser.close()

        new_requests = [r for r in all_requests if r["request_id"] not in seen_ids]
        log.info(f"Total on page: {len(all_requests)} | New: {len(new_requests)}")

        for req in new_requests:
            summary["new"] += 1
            if _post_to_n8n(req):
                seen_ids.add(req["request_id"])
                summary["forwarded"] += 1
            else:
                summary["errors"] += 1

        save_seen_ids(seen_ids)
        summary["total_seen"] = len(seen_ids)
        log.info(f"=== Poll cycle done: {summary} ===")

    finally:
        _poll_lock.release()

    return summary


# ---------------------------------------------------------------------------
# Flask endpoints (for n8n to reach locally via ngrok)
# ---------------------------------------------------------------------------

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "autojerry_poller", "time": datetime.utcnow().isoformat()})


@app.route("/trigger", methods=["POST"])
def trigger_poll():
    """Manually trigger a poll — useful from n8n or for testing."""
    log.info("Manual poll triggered via HTTP")
    result = run_poll()
    return jsonify(result)


@app.route("/reset-seen", methods=["POST"])
def reset_seen():
    """Clear seen_requests.json — use with caution."""
    data = request.get_json(silent=True) or {}
    if not data.get("confirm"):
        return jsonify({"error": "Send {\"confirm\": true} to reset"}), 400
    save_seen_ids(set())
    log.warning("seen_requests.json reset via HTTP")
    return jsonify({"status": "reset"})


# ---------------------------------------------------------------------------
# Scheduler (runs poll every 15 minutes in background thread)
# ---------------------------------------------------------------------------

def _start_scheduler():
    schedule.every(60).seconds.do(run_poll)
    log.info("Scheduler started — polling every 60 seconds")
    while True:
        schedule.run_pending()
        time.sleep(10)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    missing = [v for v in ("AUTOJERRY_USERNAME", "AUTOJERRY_PASSWORD", "N8N_WEBHOOK_URL")
               if not os.getenv(v)]
    if missing:
        log.error(f"Missing required environment variables: {missing}")
        raise SystemExit(1)

    # Run an immediate poll at startup
    threading.Thread(target=run_poll, daemon=True, name="initial-poll").start()

    # Background scheduler thread
    threading.Thread(target=_start_scheduler, daemon=True, name="scheduler").start()

    log.info(f"AutoJerry Poller Flask server starting on port {FLASK_PORT}")
    app.run(host="0.0.0.0", port=FLASK_PORT, debug=False, use_reloader=False)
