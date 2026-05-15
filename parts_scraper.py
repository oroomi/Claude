"""
Parts Scraper — Motoex Oy Workshop Quote Pipeline
Receives part lookup requests from n8n, scrapes varaosamaailma.fi,
and returns the top 3 results per part with pricing.
Runs as a Flask server exposed via ngrok.
"""

import logging
import os
import time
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
    format="%(asctime)s [PARTS] %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

VARAOSAMAAILMA_USERNAME = os.getenv("VARAOSAMAAILMA_USERNAME")
VARAOSAMAAILMA_PASSWORD = os.getenv("VARAOSAMAAILMA_PASSWORD")
FLASK_PORT = int(os.getenv("PARTS_SCRAPER_PORT", os.getenv("FLASK_PORT", "5001")))

BASE_URL = "https://www.varaosamaailma.fi"

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Browser session (shared across parts within one request to avoid re-login)
# ---------------------------------------------------------------------------

class _Session:
    """Holds a Playwright browser + logged-in page for the duration of a scrape job."""

    def __init__(self, pw):
        self.browser = pw.chromium.launch(headless=True)
        self.context = self.browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0 Safari/537.36"
            )
        )
        self.page = self.context.new_page()

    def close(self):
        self.browser.close()


def _login(session: _Session) -> None:
    """Log into varaosamaailma.fi."""
    log.info("Logging into varaosamaailma.fi…")
    session.page.goto(f"{BASE_URL}/customer/account/login/", wait_until="networkidle")

    session.page.fill(
        'input[name="login[username]"], input[id="email"], input[type="email"]',
        VARAOSAMAAILMA_USERNAME,
    )
    session.page.fill(
        'input[name="login[password]"], input[id="pass"], input[type="password"]',
        VARAOSAMAAILMA_PASSWORD,
    )
    session.page.click(
        'button[type="submit"], .action.login, button:has-text("Kirjaudu")'
    )

    try:
        session.page.wait_for_url(f"{BASE_URL}/customer/account/**", timeout=15_000)
        log.info("Login successful")
    except PlaywrightTimeout:
        # Some sites redirect to the homepage on success
        if "/login" not in session.page.url:
            log.info("Login appears successful (redirected away from login page)")
        else:
            raise RuntimeError("Login failed — still on login page after submit")


# ---------------------------------------------------------------------------
# Search logic
# ---------------------------------------------------------------------------

def _set_vehicle_by_registration(page, registration_number: str) -> bool:
    """
    Apply vehicle filter by registration plate.
    Returns True if vehicle was matched, False otherwise.
    """
    try:
        # Look for a registration number search field (common in Finnish auto parts sites)
        reg_input = page.query_selector(
            'input[placeholder*="rekisteri"], input[name*="reg"], '
            'input[id*="registration"], .vehicle-search input, #plate-search'
        )
        if reg_input:
            reg_input.fill(registration_number)
            page.keyboard.press("Enter")
            page.wait_for_load_state("networkidle", timeout=8_000)
            log.info(f"Applied registration filter: {registration_number}")
            return True

        # Fallback: use URL-based vehicle selection if the site supports it
        page.goto(
            f"{BASE_URL}/catalog/product/list/?q={registration_number}",
            wait_until="networkidle",
        )
        return True

    except Exception as exc:
        log.warning(f"Could not set vehicle filter for {registration_number}: {exc}")
        return False


def _search_part(page, registration_number: str, part_name: str) -> list[dict]:
    """
    Search for a single part on varaosamaailma.fi.
    Returns top 3 results or empty list.
    """
    log.info(f"Searching: '{part_name}' for vehicle {registration_number}")

    # Use the main search box
    try:
        page.goto(BASE_URL, wait_until="networkidle")

        search_box = page.query_selector(
            'input[name="q"], input[id="search"], .search-input, '
            'input[placeholder*="Hae"], input[type="search"]'
        )
        if not search_box:
            log.error("Could not find search box on varaosamaailma.fi")
            return _flag_no_results(part_name, "search_box_not_found")

        # Combine registration + part name for better results
        query = f"{registration_number} {part_name}"
        search_box.fill(query)
        page.keyboard.press("Enter")
        page.wait_for_load_state("networkidle", timeout=10_000)

    except Exception as exc:
        log.error(f"Navigation error searching '{part_name}': {exc}")
        return _flag_no_results(part_name, str(exc))

    return _extract_results(page, part_name)


def _extract_results(page, part_name: str) -> list[dict]:
    """Parse search results page and return top 3."""
    try:
        page.wait_for_selector(
            ".product-item, .item.product, [data-product-id], .product-card",
            timeout=8_000,
        )
    except PlaywrightTimeout:
        log.warning(f"No results found for '{part_name}'")
        return _flag_no_results(part_name, "no_results")

    items = page.query_selector_all(
        ".product-item, .item.product, [data-product-id], .product-card"
    )
    results = []

    for item in items[:3]:
        try:
            name = _safe_text(item,
                ".product-item-name, .product-name, h2.name, .title")
            part_number = _safe_text(item,
                ".part-number, [data-sku], .sku, .article-number")
            price_raw = _safe_text(item,
                ".price, .product-price, [data-price], .price-box .price")
            brand = _safe_text(item,
                ".brand, .manufacturer, .product-brand, [data-brand]")

            # Determine OEM vs aftermarket
            brand_lower = brand.lower()
            is_oem = any(kw in brand_lower for kw in [
                "original", "oem", "genuine", "alkuperäinen", "bosch oe",
            ])
            label = "OEM" if is_oem else "Aftermarket"

            # Clean price string
            price = price_raw.replace("\xa0", " ").replace(",", ".").strip()

            results.append({
                "part_searched": part_name,
                "name": name or part_name,
                "part_number": part_number,
                "price": price,
                "brand": brand,
                "label": label,
                "in_stock": _is_in_stock(item),
            })
        except Exception as exc:
            log.warning(f"Failed to parse a result item: {exc}")

    if not results:
        return _flag_no_results(part_name, "parse_failed")

    log.info(f"Found {len(results)} result(s) for '{part_name}'")
    return results


def _is_in_stock(item) -> bool:
    """Check stock availability from the item element."""
    try:
        stock_el = item.query_selector(
            ".stock, .availability, [data-stock], .in-stock, .out-of-stock"
        )
        if not stock_el:
            return True  # assume in stock if no indicator
        text = stock_el.inner_text().lower()
        return "out" not in text and "ei" not in text and "loppu" not in text
    except Exception:
        return True


def _flag_no_results(part_name: str, reason: str) -> list[dict]:
    """Return a structured 'not found' placeholder for a part."""
    return [{
        "part_searched": part_name,
        "name": "Varaosaa ei löydetty",
        "part_number": "",
        "price": "",
        "brand": "",
        "label": "N/A",
        "in_stock": False,
        "not_found": True,
        "reason": reason,
    }]


def _safe_text(element, selector: str, default: str = "") -> str:
    try:
        el = element.query_selector(selector)
        return el.inner_text().strip() if el else default
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Flask endpoint
# ---------------------------------------------------------------------------

@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "parts_scraper",
        "time": datetime.utcnow().isoformat(),
    })


@app.route("/scrape-parts", methods=["POST"])
def scrape_parts():
    """
    Expected JSON body:
    {
        "registration_number": "ABC-123",
        "engine_code": "N47D20C",
        "parts": ["öljynsuodatin", "ilmansuodatin", "jarrupalat edessä"]
    }
    """
    body = request.get_json(silent=True)
    if not body:
        return jsonify({"error": "JSON body required"}), 400

    registration_number = body.get("registration_number", "").strip()
    parts = body.get("parts", [])

    if not registration_number:
        return jsonify({"error": "registration_number is required"}), 400
    if not parts:
        return jsonify({"error": "parts list is required"}), 400

    log.info(f"Parts scrape request: {registration_number}, parts={parts}")

    results_by_part = {}
    errors = []

    try:
        with sync_playwright() as pw:
            session = _Session(pw)
            try:
                _login(session)
                for part_name in parts:
                    part_name = part_name.strip()
                    if not part_name:
                        continue
                    try:
                        results = _search_part(
                            session.page, registration_number, part_name
                        )
                        results_by_part[part_name] = results
                        # Brief pause between searches to be polite
                        time.sleep(1.5)
                    except Exception as exc:
                        log.error(f"Error searching '{part_name}': {exc}", exc_info=True)
                        errors.append({"part": part_name, "error": str(exc)})
                        results_by_part[part_name] = _flag_no_results(part_name, str(exc))
            finally:
                session.close()

    except Exception as exc:
        log.error(f"Fatal error in parts scraper: {exc}", exc_info=True)
        return jsonify({
            "error": str(exc),
            "registration_number": registration_number,
            "parts_requested": parts,
        }), 500

    not_found_parts = [
        p for p, res in results_by_part.items()
        if res and res[0].get("not_found")
    ]

    return jsonify({
        "registration_number": registration_number,
        "engine_code": body.get("engine_code", ""),
        "scraped_at": datetime.utcnow().isoformat(),
        "results": results_by_part,
        "not_found_parts": not_found_parts,
        "errors": errors,
        "summary": {
            "total_parts": len(parts),
            "found": len(parts) - len(not_found_parts),
            "not_found": len(not_found_parts),
        },
    })


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    missing = [v for v in ("VARAOSAMAAILMA_USERNAME", "VARAOSAMAAILMA_PASSWORD")
               if not os.getenv(v)]
    if missing:
        log.error(f"Missing required environment variables: {missing}")
        raise SystemExit(1)

    log.info(f"Parts Scraper Flask server starting on port {FLASK_PORT}")
    app.run(host="0.0.0.0", port=FLASK_PORT, debug=False, use_reloader=False)
