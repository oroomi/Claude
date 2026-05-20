"""
Parts Scraper — Motoex Oy Workshop Quote Pipeline
Searches multiple supplier sites for each part, compares prices across all
sources, and returns the cheapest in-stock option per part.

Sources:
  All parts  → broman.group + partslink24.com  (compare, pick cheapest)
  Wheels     → koivunen b2b + vanetukku.fi     (compare, pick cheapest)
  Fallback   → ovoko.fi (2nd-hand, only when primary fails + !wants_premium)
"""

import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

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

BROMAN_USERNAME    = os.getenv("BROMAN_USERNAME", "")
BROMAN_PASSWORD    = os.getenv("BROMAN_PASSWORD", "")
PARTSLINK_USERNAME = os.getenv("PARTSLINK_USERNAME", "")
PARTSLINK_PASSWORD = os.getenv("PARTSLINK_PASSWORD", "")
KOIVUNEN_USERNAME  = os.getenv("KOIVUNEN_USERNAME", "")
KOIVUNEN_PASSWORD  = os.getenv("KOIVUNEN_PASSWORD", "")
VANETUKKU_USERNAME = os.getenv("VANETUKKU_USERNAME", "")
VANETUKKU_PASSWORD = os.getenv("VANETUKKU_PASSWORD", "")
OVOKO_USERNAME     = os.getenv("OVOKO_USERNAME", "")
OVOKO_PASSWORD     = os.getenv("OVOKO_PASSWORD", "")

FLASK_PORT = int(os.getenv("PARTS_SCRAPER_PORT", os.getenv("FLASK_PORT", "5001")))

WHEEL_KEYWORDS = {
    "rengas", "renkaat", "vanne", "vannes", "tire", "tyre", "rim", "wheel",
    "kesärengas", "talvirengas", "all-season", "kesä", "talvi", "nasta",
    "nastarengas", "kitkarengas", "allweather",
}

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_wheel_part(part_name: str) -> bool:
    lower = part_name.lower()
    return any(kw in lower for kw in WHEEL_KEYWORDS)


def _parse_price_float(price_str: str) -> float:
    """Convert a price string like '34,90 €' to a float. Returns inf on failure."""
    if not price_str:
        return float("inf")
    # Strip currency symbols and whitespace, normalise decimal separator
    cleaned = re.sub(r"[^\d,\.]", "", str(price_str)).replace(",", ".")
    # Collapse multiple dots (e.g. "1.234.56" → keep last segment)
    parts = cleaned.split(".")
    if len(parts) > 2:
        cleaned = "".join(parts[:-1]) + "." + parts[-1]
    try:
        return float(cleaned)
    except ValueError:
        return float("inf")


def _cheapest(candidates: list[dict]) -> dict | None:
    """Return the cheapest in-stock result, or cheapest overall if none in stock."""
    if not candidates:
        return None
    in_stock = [r for r in candidates if r.get("in_stock")]
    pool = in_stock if in_stock else candidates
    return min(pool, key=lambda r: _parse_price_float(r.get("price", "")))


def _safe_text(element, selector: str, default: str = "") -> str:
    try:
        el = element.query_selector(selector)
        return el.inner_text().strip() if el else default
    except Exception:
        return default


def _is_in_stock(item) -> bool:
    try:
        el = item.query_selector(
            ".stock, .availability, [data-stock], .in-stock, .out-of-stock, .stock-status"
        )
        if not el:
            return True
        text = el.inner_text().lower()
        return not any(w in text for w in ["out", "ei", "loppu", "not available", "0 kpl"])
    except Exception:
        return True


def _extract_items(page, part_name: str, source: str, limit: int = 5) -> list[dict]:
    """Generic result-page parser. Works across sites with common product-grid markup."""
    items = []
    for item_sel in [
        ".product-item", ".product-card", ".article-item",
        ".item.product", ".result-item", "tr.product-row", "li.product",
    ]:
        els = page.query_selector_all(item_sel)
        if not els:
            continue
        for el in els[:limit]:
            try:
                name       = _safe_text(el, ".product-item-name,.product-name,.article-name,.name,h3,h2")
                price_raw  = _safe_text(el, ".price,.product-price,.article-price,[data-price],.price-box .price")
                part_num   = _safe_text(el, ".part-number,.article-number,.sku,[data-sku],[data-article-id]")
                brand      = _safe_text(el, ".brand,.brand-name,.manufacturer,.supplier,[data-brand]")
                in_stock   = _is_in_stock(el)
                oem_kw     = {"original", "oem", "genuine", "alkuperäinen", "bosch oe"}
                label      = "OEM" if any(kw in brand.lower() for kw in oem_kw) else "Aftermarket"
                price      = price_raw.replace("\xa0", " ").replace(",", ".").strip()
                if name:
                    items.append({
                        "part_searched": part_name,
                        "name": name,
                        "part_number": part_num,
                        "price": price,
                        "brand": brand,
                        "label": label,
                        "in_stock": in_stock,
                        "source": source,
                    })
            except Exception as exc:
                log.debug(f"[{source}] item parse error: {exc}")
        break  # stop at first selector that returned results
    return items


def _do_search(page, query: str, timeout: int = 10_000) -> bool:
    """Fill the search box and press Enter. Returns True if search box was found."""
    for sel in [
        "input[type='search']", "input[name='q']", "input[name='query']",
        "input[placeholder*='Hae']", "input[placeholder*='Search']",
        "input[placeholder*='hae']", ".search-input", "#search",
    ]:
        try:
            if page.locator(sel).count() > 0:
                page.fill(sel, query)
                page.keyboard.press("Enter")
                page.wait_for_load_state("networkidle", timeout=timeout)
                return True
        except Exception:
            continue
    return False


def _login_to(page, url: str, username: str, password: str) -> None:
    """Generic login helper for B2B portals."""
    page.goto(url, wait_until="networkidle", timeout=30_000)
    for sel in [
        "input[name='username']", "input[name='login[username]']",
        "input[type='email']", "input[type='text']", "#username", "#email",
    ]:
        if page.locator(sel).count() > 0:
            page.fill(sel, username)
            break
    for sel in [
        "input[name='password']", "input[name='login[password]']",
        "input[type='password']", "#password", "#pass",
    ]:
        if page.locator(sel).count() > 0:
            page.fill(sel, password)
            break
    for sel in [
        "button[type='submit']", "input[type='submit']",
        "button:has-text('Kirjaudu')", "button:has-text('Login')",
        "button:has-text('Einloggen')", ".action.login",
    ]:
        if page.locator(sel).count() > 0:
            page.click(sel)
            break
    page.wait_for_load_state("networkidle", timeout=30_000)


# ---------------------------------------------------------------------------
# Per-source search functions
# ---------------------------------------------------------------------------

def _search_broman(page, part_name: str, reg_number: str) -> list[dict]:
    try:
        page.goto("https://tuoteluettelo.broman.group", wait_until="networkidle", timeout=30_000)
        query = f"{reg_number} {part_name}".strip() if reg_number else part_name
        if not _do_search(page, query):
            log.warning("[broman] search box not found")
            return []
        return _extract_items(page, part_name, "broman")
    except Exception as exc:
        log.error(f"[broman] search failed: {exc}")
        return []


def _search_partslink(page, part_name: str, reg_number: str) -> list[dict]:
    try:
        page.goto("https://www.partslink24.com", wait_until="networkidle", timeout=30_000)
        query = f"{reg_number} {part_name}".strip() if reg_number else part_name
        if not _do_search(page, query):
            log.warning("[partslink24] search box not found")
            return []
        return _extract_items(page, part_name, "partslink24")
    except Exception as exc:
        log.error(f"[partslink24] search failed: {exc}")
        return []


def _search_koivunen(page, part_name: str) -> list[dict]:
    try:
        page.goto("https://vanteet.koivunen.fi/b2b", wait_until="networkidle", timeout=30_000)
        if not _do_search(page, part_name):
            log.warning("[koivunen] search box not found")
            return []
        return _extract_items(page, part_name, "koivunen")
    except Exception as exc:
        log.error(f"[koivunen] search failed: {exc}")
        return []


def _search_vanetukku(page, part_name: str) -> list[dict]:
    # Placeholder — returns empty until credentials are provided
    if not VANETUKKU_USERNAME or not VANETUKKU_PASSWORD:
        return []
    try:
        page.goto("https://www.vanetukku.fi", wait_until="networkidle", timeout=30_000)
        if not _do_search(page, part_name):
            log.warning("[vanetukku] search box not found")
            return []
        results = _extract_items(page, part_name, "vanetukku")
        return results
    except Exception as exc:
        log.error(f"[vanetukku] search failed: {exc}")
        return []


def _search_ovoko(page, part_name: str, reg_number: str) -> list[dict]:
    # Placeholder — returns empty until credentials are provided
    if not OVOKO_USERNAME or not OVOKO_PASSWORD:
        return []
    try:
        _login_to(page, "https://www.ovoko.fi", OVOKO_USERNAME, OVOKO_PASSWORD)
        query = f"{reg_number} {part_name}".strip() if reg_number else part_name
        if not _do_search(page, query):
            log.warning("[ovoko] search box not found")
            return []
        results = _extract_items(page, part_name, "ovoko")
        for r in results:
            r["label"] = "Käytetty"
        return results
    except Exception as exc:
        log.error(f"[ovoko] search failed: {exc}")
        return []


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def scrape_all_parts(registration_number: str, parts: list[str], wants_premium: bool) -> dict:
    results: dict[str, dict] = {}
    not_found_parts: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )

        # Login once per source; create pages regardless (login guards handle missing creds)
        broman_page = ctx.new_page()
        _login_to(broman_page, "https://tuoteluettelo.broman.group",
                  BROMAN_USERNAME, BROMAN_PASSWORD)

        partslink_page = ctx.new_page()
        _login_to(partslink_page, "https://www.partslink24.com",
                  PARTSLINK_USERNAME, PARTSLINK_PASSWORD)

        koivunen_page = ctx.new_page()
        _login_to(koivunen_page, "https://vanteet.koivunen.fi/b2b",
                  KOIVUNEN_USERNAME, KOIVUNEN_PASSWORD)

        vanetukku_page = ctx.new_page()
        if VANETUKKU_USERNAME and VANETUKKU_PASSWORD:
            _login_to(vanetukku_page, "https://www.vanetukku.fi",
                      VANETUKKU_USERNAME, VANETUKKU_PASSWORD)

        ovoko_page = ctx.new_page()

        for part_name in parts:
            part_name = part_name.strip()
            if not part_name:
                continue

            candidates: list[dict] = []

            if is_wheel_part(part_name):
                log.info(f"[wheel] {part_name} → searching koivunen + vanetukku")
                candidates += _search_koivunen(koivunen_page, part_name)
                candidates += _search_vanetukku(vanetukku_page, part_name)
                sources_label = "koivunen,vanetukku"
            else:
                log.info(f"[parts] {part_name} → searching broman + partslink24")
                candidates += _search_broman(broman_page, part_name, registration_number)
                candidates += _search_partslink(partslink_page, part_name, registration_number)
                sources_label = "broman,partslink24"

            # 2nd-hand fallback: only when primary sources found nothing and customer isn't premium
            if not candidates and not wants_premium:
                log.info(f"[fallback] {part_name} → trying ovoko (2nd hand)")
                candidates += _search_ovoko(ovoko_page, part_name, registration_number)
                sources_label += ",ovoko"

            best = _cheapest(candidates)

            if best:
                log.info(
                    f"  ✓ cheapest for '{part_name}': {best.get('price')} "
                    f"from {best.get('source')} ({best.get('brand', '-')})"
                )
                results[part_name] = best
            else:
                log.warning(f"  ✗ not found: '{part_name}' (checked: {sources_label})")
                not_found_parts.append(part_name)
                results[part_name] = {
                    "part_searched": part_name,
                    "name": "Varaosaa ei löydetty",
                    "part_number": "",
                    "price": "",
                    "brand": "",
                    "label": "N/A",
                    "in_stock": False,
                    "not_found": True,
                    "sources_checked": sources_label,
                }

        browser.close()

    return {
        "registration_number": registration_number,
        "scraped_at": datetime.utcnow().isoformat(),
        "results": results,
        "not_found_parts": not_found_parts,
        "summary": {
            "total_parts": len(parts),
            "found": len(parts) - len(not_found_parts),
            "not_found": len(not_found_parts),
        },
    }


# ---------------------------------------------------------------------------
# Flask
# ---------------------------------------------------------------------------

@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "parts-scraper-v2",
        "time": datetime.utcnow().isoformat(),
    })


@app.route("/scrape-parts", methods=["POST"])
def scrape_parts():
    body = request.get_json(silent=True)
    if not body:
        return jsonify({"error": "JSON body required"}), 400

    registration_number = body.get("registration_number", "").strip()
    parts = [p for p in body.get("parts", []) if p and p.strip()]
    wants_premium = bool(body.get("wants_premium", False))

    if not parts:
        return jsonify({"error": "parts list is required"}), 400

    log.info(f"Scrape request: reg={registration_number} parts={parts} premium={wants_premium}")

    try:
        result = scrape_all_parts(registration_number, parts, wants_premium)
        return jsonify(result)
    except Exception as exc:
        log.error(f"Fatal scrape error: {exc}", exc_info=True)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    missing = [v for v in ("BROMAN_USERNAME", "BROMAN_PASSWORD",
                           "PARTSLINK_USERNAME", "PARTSLINK_PASSWORD",
                           "KOIVUNEN_USERNAME", "KOIVUNEN_PASSWORD")
               if not os.getenv(v)]
    if missing:
        log.error(f"Missing required environment variables: {missing}")
        raise SystemExit(1)

    log.info(f"Parts Scraper starting on port {FLASK_PORT}")
    app.run(host="0.0.0.0", port=FLASK_PORT, debug=False, use_reloader=False)
