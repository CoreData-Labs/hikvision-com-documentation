"""Hikvision resource-center PDF scraper (Playwright + SQLite).  # Module docstring describing the scraper's purpose.
  # Blank line separating summary from usage block.
Usage:  # Section header for CLI usage examples.
    python main.py            # products, then solutions  # Run both targets sequentially.
    python main.py products  # Run only the paginated products target.
    python main.py solutions  # Run only the infinite-scroll solutions target.
  # Blank line separating usage from mode notes.
Modes:  # Section header explaining target behaviors.
- 'products': Next-button pagination.  # Products uses page-by-page Next clicks.
- 'solutions': Scrape visible .pdf cards (a.marketing-item), click each card  # Solutions clicks cards to trigger presigned download URLs.
  to get the download/redirect URL, save to PDFs/, scroll to the bottom, wait  # Saves downloaded files to PDFs/ and scrolls for lazy batches.
  up to 30s for new content, and repeat until nothing new loads.  # Loops until two idle scroll rounds occur.
"""  # End of module docstring.

# Blank line before standard-library imports.
import asyncio  # Async event loop, timers, and semaphores.
import hashlib  # SHA-1 hashing for collision-free filenames and fallback keys.
import html  # HTML entity unescaping for raw frame source matching.
import logging  # Structured console logging for crawl progress and errors.
import re  # Regular expressions for filename sanitization and URL scanning.
import sqlite3  # Local SQLite database tracking downloaded and failed items.
import sys  # Command-line argument parsing and process exit codes.
from datetime import datetime, timezone  # UTC timestamps for database records.
from pathlib import Path  # Filesystem paths for PDFs/ output and SQLite DB.
from urllib.parse import (
    parse_qs,
    unquote,
    urljoin,
    urlparse,
)  # URL parsing and query extraction.

# Blank line separating stdlib imports from third-party imports.
from playwright.async_api import (  # Import Playwright async browser automation classes.
    BrowserContext,  # Isolated browser session holding cookies and download handlers.
    Download,  # Type representing a browser file download triggered by a click.
    Page,  # Single browser tab within a context.
    TimeoutError as PlaywrightTimeoutError,  # Playwright timeout exception aliased to avoid shadowing built-in TimeoutError.
    async_playwright,  # Context manager entry point that launches Playwright.
)  # End of Playwright imports.

# Blank line before configuration constants.
# --------------------------------------------------------------------------- #  # Visual divider for configuration section.
# Configuration  # Section title for tunable constants.
# --------------------------------------------------------------------------- #  # Visual divider for configuration section.
BASE = (  # Base URL of the Hikvision Saudi Arabia resource center listing page.
    "https://www.hikvision.com/sa/support/download/resource-center/"  # Base path prefix.
    "resource-center-list-page/"  # Listing page endpoint.
)  # End of BASE URL definition.
TARGETS = {  # Mapping of CLI target names to full listing URLs.
    "products": f"{BASE}?type=products",  # URL for product documentation.
    "solutions": f"{BASE}?type=solutions",  # URL for solution documentation.
}  # End of TARGETS dictionary.
TARGET_MODE = {  # Mapping of each target to its navigation strategy.
    "products": "paginate",  # Products uses Next-button pagination.
    "solutions": "scroll",  # Solutions uses infinite scroll and card clicks.
}  # End of TARGET_MODE dictionary.
DB_PATH = Path(
    "hikvision_v2.db"
)  # SQLite database file tracking download state and metadata.
PDF_DIR = Path("PDFs")  # Directory on disk where downloaded PDF files are saved.
# Blank line separating path settings from timeout settings.
BROWSER_TIMEOUT = 60_000  # Default Playwright operation timeout in milliseconds (60s).
ENTRIES_WAIT_SECONDS = 45  # Max seconds to wait for initial listing items to render.
PAGE_CHANGE_WAIT_SECONDS = 20  # Max seconds to wait for new items after clicking Next.
PAGE_CHANGE_ATTEMPTS = 3  # Number of Next-click attempts before assuming last page.
EMPTY_RENDER_RETRIES = 3  # Number of page reload retries if initial render is empty.
DOWNLOAD_CONCURRENCY = 4  # Max simultaneous direct HTTP downloads in products mode.
PAGE_SIZE = "60"  # Desired items-per-page value in pagination mode.
# Blank line separating pagination settings from infinite-scroll settings.
SCROLL_WAIT_SECONDS = 30  # Seconds to wait at bottom of page for new solutions batches.
SCROLL_POLL_SECONDS = 3  # Interval in seconds between checks for newly loaded cards.
SCROLL_IDLE_ROUNDS = 2  # Consecutive empty 30s wait rounds before ending scroll crawl.
SCROLL_PAUSE_BETWEEN_SWEEPS = 1.0  # Brief pause in seconds between idle scroll rounds.
CLICK_DOWNLOAD_TIMEOUT_MS = (
    30_000  # Max milliseconds to wait for download/tab after clicking a card.
)
# Blank line separating timing settings from browser/selector settings.
HEADLESS = False  # Run Chromium headlessly without a visible GUI window.
# Blank line before CSS/regex selectors.
NEXT_SELECTOR = ".pagination-section.show li span.next"  # CSS selector for the active Next pagination button.
MARKETING_ITEM_SELECTOR = (
    "a.marketing-item"  # CSS selector for resource cards on the solutions page.
)
PDF_IN_SOURCE = re.compile(  # Regex matching direct .pdf URLs inside HTML or embedded JSON.
    r"""https?:(?:\\?/){2}[^\s"'<>\\]+?\.pdf(?:\?[^\s"'<>\\]*)?""",  # Pattern matching http(s)://.../*.pdf with optional query.
    re.I,  # Case-insensitive matching for .PDF/.pdf.
)  # End of PDF_IN_SOURCE regex compilation.
# Blank line before logging setup.
logging.basicConfig(  # Initialize root logger configuration once at startup.
    level=logging.INFO,  # Emit INFO, WARNING, and ERROR messages.
    format="%(asctime)s | %(levelname)s | %(message)s",  # Timestamped log line format.
)  # End of logging.basicConfig call.
log = logging.getLogger("hikvision")  # Named logger instance used across all functions.


# Blank line before database section.
# Second blank line for PEP 8 top-level separation.
# --------------------------------------------------------------------------- #  # Visual divider for database helpers.
# Database  # Section title for SQLite persistence helpers.
# --------------------------------------------------------------------------- #  # Visual divider for database helpers.
def open_db(
    db_path: Path = DB_PATH,
) -> sqlite3.Connection:  # Open SQLite connection and initialize schema.
    conn = sqlite3.connect(db_path)  # Connect to or create the SQLite database file.
    conn.execute(
        "PRAGMA journal_mode=WAL;"
    )  # Enable Write-Ahead Logging for faster, safer writes.
    conn.execute(
        "PRAGMA synchronous=NORMAL;"
    )  # Balance durability with reduced fsync overhead.
    conn.execute(  # Create the pdfs tracking table if it does not already exist.
        """
        CREATE TABLE IF NOT EXISTS pdfs (  -- Table storing one row per unique document key.
            item_key      TEXT PRIMARY KEY,  -- Stable unique ID (contentId or URL) across runs.
            url           TEXT NOT NULL,  -- Resolved download or redirect URL.
            target        TEXT NOT NULL,  -- Target category: 'products' or 'solutions'.
            filename      TEXT NOT NULL,  -- Saved filename inside PDFs/.
            status        TEXT NOT NULL,  -- Download outcome: 'stored' or 'failed'.
            error         TEXT,  -- Error message if status is 'failed', otherwise NULL.
            updated_at    TEXT NOT NULL  -- ISO-8601 UTC timestamp of last update.
        )
        """  # End of CREATE TABLE SQL statement.
    )  # Execute schema creation statement.
    conn.commit()  # Commit table creation to disk.
    return conn  # Return the active SQLite connection.


# Blank line between functions.
# Second blank line for PEP 8 function separation.
def is_stored(
    conn: sqlite3.Connection, item_key: str
) -> bool:  # Check if an item was already saved.
    row = conn.execute(  # Query status and filename for the given item_key.
        "SELECT status, filename FROM pdfs WHERE item_key = ?",  # Parameterized lookup query.
        (item_key,),  # Single-element tuple binding item_key safely.
    ).fetchone()  # Fetch the matching row or None.
    if not row or row[0] != "stored":  # Return False if missing or previously failed.
        return False  # Indicate item still needs to be downloaded.
    return (
        PDF_DIR / row[1]
    ).exists()  # Verify the saved PDF still exists on disk in PDFs/.


# Blank line between functions.
# Second blank line for PEP 8 function separation.
def record(  # Insert or update a download attempt record in SQLite.
    conn: sqlite3.Connection,  # Active SQLite database connection.
    item_key: str,  # Stable unique key for deduplication.
    url: str,  # Resolved URL associated with the download.
    target: str,  # Target name ('products' or 'solutions').
    filename: str,  # Sanitized PDF filename in PDFs/.
    status: str,  # Status string ('stored' or 'failed').
    error: str | None = None,  # Optional error summary for failed attempts.
    *,  # Enforce keyword-only arguments after error.
    commit: bool = True,  # Whether to commit immediately or defer to batch commit.
) -> None:  # Function returns None.
    conn.execute(  # Execute atomic UPSERT into the pdfs table.
        """
        INSERT INTO pdfs (item_key, url, target, filename, status, error, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(item_key) DO UPDATE SET
            url = excluded.url,
            target = excluded.target,
            filename = excluded.filename,
            status = excluded.status,
            error = excluded.error,
            updated_at = excluded.updated_at
        """,  # End of UPSERT SQL template.
        (  # Tuple of bound parameter values.
            item_key,  # Primary key value.
            url,  # Download or redirect URL.
            target,  # Target name.
            filename,  # Local filename.
            status,  # Outcome status.
            error,  # Error text or None.
            datetime.now(timezone.utc).isoformat(),  # Current UTC timestamp string.
        ),  # End of parameter tuple.
    )  # End of conn.execute call.
    if commit:  # Commit immediately unless caller is batching writes.
        conn.commit()  # Flush transaction to SQLite.


# Blank line between functions.
# Second blank line for PEP 8 function separation.
def failed_items(
    conn: sqlite3.Connection, target: str
) -> list[tuple[str, str]]:  # Fetch failed (item_key, url) rows for retry.
    rows = conn.execute(  # Query all rows marked 'failed' for the specified target.
        "SELECT item_key, url FROM pdfs WHERE status = 'failed' AND target = ?",  # Parameterized SELECT query.
        (target,),  # Bind target parameter.
    ).fetchall()  # Retrieve all matching rows as a list of tuples.
    return [(r[0], r[1]) for r in rows]  # Return list of (item_key, url) pairs.


# Blank line before helpers section.
# Second blank line for PEP 8 separation.
# --------------------------------------------------------------------------- #  # Visual divider for general helpers.
# Helpers  # Section title for URL, filename, and diagnostic utilities.
# --------------------------------------------------------------------------- #  # Visual divider for general helpers.
def sanitize_pdf_filename(
    raw_name: str, unique_seed: str
) -> str:  # Build a safe, unique .pdf filename.
    stem = (
        Path(unquote(raw_name)).stem or "document"
    )  # Strip directory and .pdf extension, defaulting if blank.
    stem = (
        re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_")[:120] or "document"
    )  # Replace unsafe characters and cap length.
    digest = hashlib.sha1(unique_seed.encode("utf-8")).hexdigest()[
        :10
    ]  # Compute 10-char SHA-1 suffix to prevent overwrites.
    return f"{stem}_{digest}.pdf"  # Return final sanitized filename ending in .pdf.


# Blank line between functions.
# Second blank line for PEP 8 separation.
def stable_key_for_href(
    href: str, title: str = ""
) -> str:  # Derive a signature-independent key for presigned links.
    parsed = urlparse(href)  # Parse URL into path and query components.
    qs = parse_qs(parsed.query)  # Parse query parameters into a dictionary of lists.
    content_id = qs.get("contentId", [None])[
        0
    ]  # Extract persistent contentId if present.
    file_id = qs.get("id", [None])[0]  # Extract persistent file id if present.
    if (
        content_id or file_id
    ):  # Check if Hikvision ContentHub IDs exist in the query string.
        return f"contenthub:{content_id or ''}:{file_id or ''}:{title.strip()}"  # Build key ignoring rotating signature/expiresAt.
    return href  # Fall back to full URL when no presigned ContentHub IDs exist.


# Blank line between functions.
# Second blank line for PEP 8 separation.
def looks_like_pdf_url(
    url: str,
) -> bool:  # Check whether a URL path points directly to a .pdf file.
    return (
        urlparse(url).path.lower().endswith(".pdf")
    )  # Ignore query string and verify .pdf suffix.


# Blank line between functions.
# Second blank line for PEP 8 separation.
def save_pdf_bytes(
    filename: str, body: bytes
) -> Path:  # Validate PDF magic bytes and write to PDFs/.
    if not body.startswith(
        b"%PDF"
    ):  # Verify response starts with standard PDF header bytes.
        raise RuntimeError(
            "downloaded content is not a valid PDF (%PDF header missing)"
        )  # Reject HTML error or login pages.
    PDF_DIR.mkdir(
        parents=True, exist_ok=True
    )  # Ensure the PDFs/ folder exists before writing.
    dest = PDF_DIR / filename  # Construct target file path inside PDFs/.
    dest.write_bytes(body)  # Write raw PDF bytes to disk atomically.
    return dest  # Return the written file Path.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def log_page_state(
    page: Page, label: str
) -> None:  # Log lightweight page diagnostics on empty renders.
    try:  # Guard against closed tabs or mid-navigation errors.
        title = await page.title()  # Read current HTML <title>.
        text = await page.evaluate(
            "() => (document.body ? document.body.innerText : '')"
        )  # Extract visible page text.
        text = " ".join(text.split())  # Normalize whitespace onto a single log line.
        log.warning(  # Emit diagnostic warning with URL, title, and snippet of text.
            "[%s] url=%s | title=%r | visible text (%d chars): %.300s",  # Log format string.
            label,  # Diagnostic stage label.
            page.url,  # Current browser URL.
            title,  # Page title.
            len(text),  # Character count of visible text.
            text,  # First 300 characters of visible text.
        )  # End of log.warning call.
        log.warning(  # Emit element counts for frames, pagination buttons, and marketing cards.
            "[%s] frames=%d | next-control=%d | marketing-items=%d",  # Log format string.
            label,  # Diagnostic stage label.
            len(page.frames),  # Number of frames in tab.
            await page.locator(
                NEXT_SELECTOR
            ).count(),  # Count of Next pagination controls.
            await page.locator(
                MARKETING_ITEM_SELECTOR
            ).count(),  # Count of solutions marketing cards.
        )  # End of log.warning call.
    except Exception as exc:  # Catch any Playwright evaluation error.
        log.warning(
            "Could not read page state: %s", exc
        )  # Log error without aborting crawl.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def collect_product_pdf_urls(
    page: Page,
) -> list[str]:  # Extract direct .pdf URLs for paginated products pages.
    found: dict[str, None] = (
        {}
    )  # Ordered dictionary used as an insertion-ordered deduplicating set.
    for frame in page.frames:  # Iterate over main frame and any embedded iframes.
        try:  # Guard each frame against detachment during navigation.
            hrefs = await frame.eval_on_selector_all(  # Query all anchor href attributes in the frame.
                "a[href]",
                "els => els.map(e => e.getAttribute('href'))",  # JS snippet returning href strings.
            )  # End of eval_on_selector_all call.
            for href in hrefs:  # Inspect every collected href attribute.
                if href:  # Ignore empty or None href values.
                    url = urljoin(
                        frame.url, href.strip()
                    )  # Resolve relative URLs against the frame URL.
                    if looks_like_pdf_url(
                        url
                    ):  # Keep only URLs whose path ends in .pdf.
                        found.setdefault(
                            url, None
                        )  # Record unique URL preserving discovery order.
            source = await frame.content()  # Read raw HTML source of the frame.
            for match in PDF_IN_SOURCE.findall(
                html.unescape(source)
            ):  # Search unescaped source for embedded .pdf URLs.
                url = match.replace(
                    "\\/", "/"
                )  # Normalize JSON-escaped forward slashes.
                if looks_like_pdf_url(url):  # Confirm normalized URL path ends in .pdf.
                    found.setdefault(
                        url, None
                    )  # Record unique URL preserving discovery order.
        except Exception:  # Ignore frames that detach mid-inspection.
            continue  # Move on to the next frame.
    return list(found.keys())  # Return deduplicated list of product PDF URLs.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def collect_solution_cards(
    page: Page,
) -> list[dict[str, str]]:  # Scrape visible .pdf a.marketing-item cards on solutions.
    raw_cards = await page.eval_on_selector_all(  # Extract metadata from every a.marketing-item anchor in DOM order.
        MARKETING_ITEM_SELECTOR,  # Target selector matching solution resource cards.
        """els => els.map((el, domIdx) => {
            const titleEl = el.querySelector('.item-title');
            const title = titleEl ? titleEl.innerText.trim() : '';
            const atModule = el.getAttribute('data-at-module') || '';
            const href = el.getAttribute('href') || '';
            return { domIdx, title, atModule, href };
        })""",  # JS mapper returning index, title, tracking attribute, and href.
    )  # End of eval_on_selector_all call.
    cards: list[dict[str, str]] = []  # List of filtered PDF solution card descriptors.
    for item in raw_cards:  # Inspect each scraped marketing-item card.
        title = item[
            "title"
        ]  # Visible filename text inside .item-title (e.g., '..._20250305.pdf').
        at_module = item[
            "atModule"
        ]  # Tracking attribute also embedding the .pdf filename.
        href = urljoin(
            page.url, item["href"].strip()
        )  # Absolute presigned redirect href URL.
        if not href:  # Skip cards missing an href target.
            continue  # Continue to next card.
        is_pdf_card = (  # Determine whether this card represents a .pdf asset.
            title.lower().endswith(".pdf")  # True when visible title ends with .pdf.
            or at_module.lower().endswith(
                ".pdf"
            )  # True when data-at-module ends with .pdf.
            or looks_like_pdf_url(href)  # True when href path itself ends with .pdf.
        )  # End of is_pdf_card check.
        if not is_pdf_card:  # Skip non-PDF cards such as videos or images.
            continue  # Continue to next card.
        pdf_label = (
            title
            if title.lower().endswith(".pdf")
            else Path(urlparse(href).path).name or "solution.pdf"
        )  # Choose best human-readable PDF name.
        item_key = stable_key_for_href(
            href, pdf_label
        )  # Compute stable deduplication key across sessions.
        cards.append(  # Append structured card record for click-downloading.
            {  # Dictionary describing one clickable solution PDF card.
                "dom_idx": str(
                    item["domIdx"]
                ),  # Zero-based DOM index among a.marketing-item elements.
                "item_key": item_key,  # Stable unique key for SQLite tracking.
                "title": pdf_label,  # Original PDF title from the card.
                "href": href,  # Presigned redirect href attribute.
            }  # End of card dictionary.
        )  # End of cards.append call.
    return cards  # Return all discovered PDF cards on the solutions page.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def wait_for_initial_entries(
    page: Page, mode: str, seconds: int
) -> list:  # Poll until initial items appear or timeout expires.
    deadline = (
        asyncio.get_event_loop().time() + seconds
    )  # Compute monotonic deadline timestamp.
    while asyncio.get_event_loop().time() < deadline:  # Loop until deadline is reached.
        entries = (  # Query either solution cards or product PDF URLs depending on mode.
            await collect_solution_cards(
                page
            )  # Scrape a.marketing-item PDF cards for solutions.
            if mode == "scroll"  # Check if current target uses infinite scroll.
            else await collect_product_pdf_urls(
                page
            )  # Scrape direct .pdf links for products.
        )  # End of conditional scrape.
        if entries:  # Return immediately once at least one item renders.
            return entries  # Hand back discovered items.
        await asyncio.sleep(1.5)  # Wait 1.5s before polling the DOM again.
    return []  # Return empty list if nothing rendered before deadline.


# Blank line before navigation section.
# Second blank line for PEP 8 separation.
# --------------------------------------------------------------------------- #  # Visual divider for navigation & scrolling.
# Navigation & Scrolling  # Section title for page opening, pagination, and scrolling.
# --------------------------------------------------------------------------- #  # Visual divider for navigation & scrolling.
async def set_page_size(
    page: Page,
) -> None:  # Best-effort helper to increase items per page in pagination mode.
    log.info(
        "Changing page size to %s.", PAGE_SIZE
    )  # Log page-size adjustment attempt.
    try:  # Guard against missing or custom dropdown controls.
        select = page.locator("select").filter(
            has=page.locator(f"option[value='{PAGE_SIZE}']")
        )  # Locate native <select> containing target option.
        if await select.count() > 0:  # Check if native dropdown exists.
            await select.first.select_option(
                PAGE_SIZE, timeout=10_000
            )  # Select the larger page size.
            await asyncio.sleep(3)  # Allow listing table to refresh.
            return  # Exit helper after successful selection.
        trigger = page.locator(
            ".pagination-section.show .page-size, .page-size-select"
        ).first  # Locate custom dropdown trigger fallback.
        await trigger.click(timeout=10_000)  # Open custom page-size menu.
        await page.get_by_text(PAGE_SIZE, exact=True).first.click(
            timeout=10_000
        )  # Click desired page-size item.
        await asyncio.sleep(3)  # Allow listing table to refresh.
    except Exception as exc:  # Ignore failures when control is absent or renamed.
        log.warning(
            "Page-size control unavailable (%s); using default size.",
            type(exc).__name__,
        )  # Log fallback to default page size.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def open_listing(
    context: BrowserContext, target: str, mode: str
) -> tuple[Page, list]:  # Open target page and wait for items.
    page = await context.new_page()  # Open a fresh tab in the isolated browser context.
    page.set_default_timeout(
        BROWSER_TIMEOUT
    )  # Apply default 60s timeout to tab operations.
    for attempt in range(
        1, EMPTY_RENDER_RETRIES + 1
    ):  # Retry navigation if page renders empty.
        log.info(  # Log navigation target and attempt counter.
            "Navigating to %s (%s) [attempt %d/%d]",  # Log format string.
            target,  # Target name ('products' or 'solutions').
            TARGETS[target],  # Full target URL.
            attempt,  # Current attempt number.
            EMPTY_RENDER_RETRIES,  # Max retry attempts.
        )  # End of log.info call.
        response = await page.goto(
            TARGETS[target], wait_until="domcontentloaded"
        )  # Navigate until DOMContentLoaded fires.
        log.info(
            "Navigation HTTP status: %s", response.status if response else "n/a"
        )  # Log HTTP status code.
        entries = await wait_for_initial_entries(
            page, mode, ENTRIES_WAIT_SECONDS
        )  # Wait for initial PDF cards or links.
        if entries:  # Check if items rendered successfully.
            if (
                mode == "paginate"
            ):  # Only products mode has a pagination page-size selector.
                await set_page_size(page)  # Attempt to switch to 60 items per page.
                entries = (
                    await wait_for_initial_entries(page, mode, 15) or entries
                )  # Re-scrape after page-size change.
            return page, entries  # Return active page and initial entries.
        log.warning(
            "No resource entries rendered for '%s'.", target
        )  # Log empty render warning.
        await log_page_state(
            page, f"{target}_empty_attempt{attempt}"
        )  # Log diagnostic state without writing files.
        await asyncio.sleep(5 * attempt)  # Exponential-ish backoff before reloading.
    raise RuntimeError(  # Raise error if every attempt rendered zero items.
        f"'{target}' listing rendered 0 PDF entries after {EMPTY_RENDER_RETRIES} attempts. "  # Primary error message.
        "See WARNING lines above for page diagnostics."  # Direct user to diagnostic warnings.
    )  # End of RuntimeError raise.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def next_is_available(
    page: Page,
) -> bool:  # Check whether the Next pagination button is visible and enabled.
    button = page.locator(
        NEXT_SELECTOR
    ).last  # Locate the last matching Next button element.
    try:  # Guard attribute reads against transient DOM updates.
        if (
            await button.count() == 0 or not await button.is_visible()
        ):  # Check existence and visibility.
            return False  # Button is absent or hidden.
        own = (
            await button.get_attribute("class") or ""
        ).lower()  # Read button's own CSS classes.
        parent = (
            await button.locator("xpath=..").get_attribute("class") or ""
        ).lower()  # Read parent <li> CSS classes.
        aria = (
            await button.get_attribute("aria-disabled") or ""
        ).lower()  # Read ARIA disabled attribute.
    except (
        PlaywrightTimeoutError
    ):  # Treat timeout during page transition as unavailable.
        return False  # Return False on timeout.
    return not (
        "disabled" in own or "disabled" in parent or aria == "true"
    )  # Return True only if not disabled.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def go_to_next_page(
    page: Page, previous_urls: list[str]
) -> tuple[bool, list[str]]:  # Advance pagination and return new URLs.
    prev_set = set(
        previous_urls
    )  # Convert previous page URLs to a set for order-independent comparison.
    try:  # Wait briefly for Next control to attach to DOM.
        await page.locator(NEXT_SELECTOR).last.wait_for(
            state="attached", timeout=5_000
        )  # 5s attachment check.
    except PlaywrightTimeoutError:  # Control never appeared on page.
        log.info(
            "Next control not present; reached the last page."
        )  # Log end of pagination.
        return False, []  # Signal pagination completion.
    if not await next_is_available(
        page
    ):  # Check if Next control is hidden or disabled.
        log.info(
            "Next control hidden or disabled; reached the last page."
        )  # Log end of pagination.
        return False, []  # Signal pagination completion.
    # Blank line before click retry loop.
    for attempt in range(
        1, PAGE_CHANGE_ATTEMPTS + 1
    ):  # Try clicking Next up to PAGE_CHANGE_ATTEMPTS times.
        try:  # Guard click against timeouts if element detaches.
            await page.locator(NEXT_SELECTOR).last.click(
                timeout=15_000
            )  # Click Next control.
        except PlaywrightTimeoutError:  # Handle click timeout.
            if not await next_is_available(
                page
            ):  # Check if Next disappeared during click.
                log.info(
                    "Next control vanished during click; reached the last page."
                )  # Log end of pagination.
                return False, []  # Signal pagination completion.
            log.warning(
                "Next click timed out (attempt %d/%d).", attempt, PAGE_CHANGE_ATTEMPTS
            )  # Log click retry warning.
            continue  # Retry Next click.
        # Blank line before polling for new page content.
        deadline = (
            asyncio.get_event_loop().time() + PAGE_CHANGE_WAIT_SECONDS
        )  # Set deadline for new page URLs to load.
        while (
            asyncio.get_event_loop().time() < deadline
        ):  # Poll every second until page URLs change.
            await asyncio.sleep(1)  # Wait 1s between DOM checks.
            current = await collect_product_pdf_urls(
                page
            )  # Collect PDF URLs currently visible on page.
            if (
                current and set(current) != prev_set
            ):  # Verify the set of PDF URLs changed.
                return (
                    True,
                    current,
                )  # Return success flag together with the newly collected URLs.
        log.warning(
            "Page content did not change (attempt %d/%d).",
            attempt,
            PAGE_CHANGE_ATTEMPTS,
        )  # Log unchanged content warning.
    # Blank line before giving up on pagination.
    log.warning(
        "Content never changed after %d clicks; treating as last page.",
        PAGE_CHANGE_ATTEMPTS,
    )  # Log terminal pagination fallback.
    return False, []  # Signal pagination completion.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def scroll_to_bottom(
    page: Page,
) -> dict[str, int]:  # Scroll window and any scrollable containers to the bottom.
    return await page.evaluate(  # Execute browser-side JavaScript to scroll to the very bottom.
        """() => {
            const doc = document.documentElement;
            const prevDocHeight = doc.scrollHeight;
            window.scrollTo(0, doc.scrollHeight);
            doc.scrollTop = doc.scrollHeight;
            if (document.body) {
                document.body.scrollTop = document.body.scrollHeight;
            }
            let maxContainerDelta = 0;
            for (const el of document.querySelectorAll('*')) {
                const style = getComputedStyle(el);
                if (
                    (style.overflowY === 'auto' || style.overflowY === 'scroll' || style.overflowY === 'overlay') &&
                    el.scrollHeight > el.clientHeight + 8
                ) {
                    const before = el.scrollTop;
                    el.scrollTop = el.scrollHeight;
                    const delta = el.scrollHeight - before;
                    if (delta > maxContainerDelta) {
                        maxContainerDelta = delta;
                    }
                }
            }
            return { docHeight: doc.scrollHeight, prevDocHeight, maxContainerDelta };
        }"""  # JS scrolling both document root and nested overflow containers.
    )  # Return scroll height metrics to Python caller.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def scroll_for_more_solutions(
    page: Page, seen: set[str]
) -> list[dict[str, str]]:  # Scroll down and wait 30s for new solution cards.
    for round_number in range(
        1, SCROLL_IDLE_ROUNDS + 1
    ):  # Allow multiple 30s wait rounds before declaring end of feed.
        log.info(  # Log start of scroll-and-wait round.
            "Solutions scroll: going all the way to bottom and waiting up to %ds for new content (round %d/%d).",  # Log format string.
            SCROLL_WAIT_SECONDS,  # 30-second wait duration.
            round_number,  # Current round index.
            SCROLL_IDLE_ROUNDS,  # Total idle rounds allowed.
        )  # End of log.info call.
        deadline = (
            asyncio.get_event_loop().time() + SCROLL_WAIT_SECONDS
        )  # Compute 30s deadline from now.
        last_log_time = 0.0  # Track last progress log timestamp to avoid log spam.
        while (
            asyncio.get_event_loop().time() < deadline
        ):  # Keep scrolling and polling until 30s elapses.
            now = asyncio.get_event_loop().time()  # Read current monotonic timestamp.
            try:  # Guard scrolling against transient DOM mutations.
                metrics = await scroll_to_bottom(
                    page
                )  # Scroll all the way to the bottom of the page.
                await page.keyboard.press(
                    "End"
                )  # Send End key to trigger key-based lazy loaders.
                if (
                    now - last_log_time >= 10
                ):  # Log scroll status every 10 seconds during the 30s wait.
                    remaining = max(
                        0.0, deadline - now
                    )  # Compute remaining wait seconds.
                    log.info(  # Emit progress log while waiting at bottom.
                        "Waiting at bottom (docHeight=%d, containerDelta=%d, %.1fs left).",  # Log format string.
                        metrics.get("docHeight", 0),  # Current document scrollHeight.
                        metrics.get(
                            "maxContainerDelta", 0
                        ),  # Largest nested container scroll delta.
                        remaining,  # Remaining seconds in this 30s round.
                    )  # End of log.info call.
                    last_log_time = now  # Update last progress log timestamp.
            except Exception:  # Ignore transient scroll errors while page updates.
                pass  # Continue polling loop.
            # Blank line before polling for new cards.
            await asyncio.sleep(
                SCROLL_POLL_SECONDS
            )  # Wait 3 seconds for lazy-loaded cards to render.
            current_cards = await collect_solution_cards(
                page
            )  # Re-scrape all a.marketing-item PDF cards.
            new_cards = [
                c for c in current_cards if c["item_key"] not in seen
            ]  # Filter to cards not yet seen.
            if new_cards:  # Return immediately as soon as new cards appear.
                log.info(
                    "Loaded %d new solution PDF card(s) after scrolling.",
                    len(new_cards),
                )  # Log count of newly loaded cards.
                return new_cards  # Hand new cards back to crawl loop.
        # Blank line after inner 30s polling loop expires.
        log.info(
            "No new solution content after %ds in round %d.",
            SCROLL_WAIT_SECONDS,
            round_number,
        )  # Log empty 30s wait round.
        if (
            round_number < SCROLL_IDLE_ROUNDS
        ):  # Pause briefly before starting another 30s wait round.
            await asyncio.sleep(SCROLL_PAUSE_BETWEEN_SWEEPS)  # Sleep between sweeps.
    return []  # Return empty list once all idle rounds finish with no new items.


# Blank line before downloading section.
# Second blank line for PEP 8 separation.
# --------------------------------------------------------------------------- #  # Visual divider for download handlers.
# Downloading (Products: Direct HTTP | Solutions: Click Card -> Download URL)  # Section title explaining both download paths.
# --------------------------------------------------------------------------- #  # Visual divider for download handlers.
async def download_product_one(  # Download a single direct-link PDF in products mode.
    context: BrowserContext,  # Browser context providing authenticated request client.
    conn: sqlite3.Connection,  # Active SQLite database connection.
    sem: asyncio.Semaphore,  # Concurrency limiter semaphore.
    url: str,  # Direct .pdf URL to fetch.
    totals: dict[str, int],  # Mutable run counters dictionary.
) -> None:  # Function returns None.
    filename = sanitize_pdf_filename(
        urlparse(url).path, url
    )  # Build unique local filename inside PDFs/.
    if is_stored(conn, url):  # Skip URL if already recorded and present in PDFs/.
        totals["skipped"] += 1  # Increment skipped counter.
        return  # Exit early without re-downloading.
    async with sem:  # Acquire concurrency slot before issuing HTTP GET.
        try:  # Catch network, HTTP status, or validation errors.
            response = await context.request.get(
                url, timeout=BROWSER_TIMEOUT
            )  # Fetch PDF bytes using browser session cookies.
            if response.status != 200:  # Check for HTTP 200 OK status.
                raise RuntimeError(
                    f"HTTP {response.status}"
                )  # Raise error on non-200 HTTP response.
            body = await response.body()  # Read raw response payload bytes.
            save_pdf_bytes(
                filename, body
            )  # Validate %PDF header and write file to PDFs/.
            record(
                conn, url, url, "products", filename, "stored", commit=False
            )  # Record success in SQLite (batched commit).
            totals["downloaded"] += 1  # Increment downloaded counter.
            log.info("[products] Saved PDFs/%s", filename)  # Log saved file path.
        except Exception as exc:  # Handle any download or file-write error.
            record(
                conn,
                url,
                url,
                "products",
                filename,
                "failed",
                str(exc)[:300],
                commit=False,
            )  # Record failure reason in SQLite.
            totals["failed"] += 1  # Increment failed counter.
            log.warning("[products] Failed %s (%s)", url, exc)  # Log failure warning.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def download_product_batch(  # Download a batch of product PDF URLs concurrently.
    context: BrowserContext,  # Browser context for HTTP requests.
    conn: sqlite3.Connection,  # Active SQLite database connection.
    urls: list[str],  # List of product PDF URLs to download.
    totals: dict[str, int],  # Mutable run counters dictionary.
) -> None:  # Function returns None.
    if not urls:  # Return immediately if batch is empty.
        return  # Nothing to download.
    sem = asyncio.Semaphore(
        DOWNLOAD_CONCURRENCY
    )  # Create semaphore capping simultaneous downloads.
    await asyncio.gather(  # Run all product downloads in this batch concurrently.
        *(
            download_product_one(context, conn, sem, u, totals) for u in urls
        )  # Generator of download coroutines.
    )  # Wait for all tasks in the batch to complete.
    conn.commit()  # Commit all buffered SQLite updates for this batch in one transaction.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def fetch_from_download_event(
    download: Download,
) -> tuple[str, bytes]:  # Read URL and bytes from a Playwright Download.
    resolved_url = download.url  # Capture the resolved presigned download URL.
    tmp_path = (
        await download.path()
    )  # Wait for Playwright to finish downloading to temporary storage.
    if not tmp_path:  # Verify temporary download path was created.
        failure = (
            await download.failure()
        )  # Query Playwright download failure reason if path is None.
        raise RuntimeError(
            f"browser download failed: {failure or 'unknown error'}"
        )  # Raise descriptive error.
    body = Path(tmp_path).read_bytes()  # Read downloaded PDF bytes from temporary file.
    return resolved_url, body  # Return resolved URL and raw PDF bytes.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def click_and_download_solution_card(  # Click a solution a.marketing-item card to obtain and save its PDF.
    context: BrowserContext,  # Browser context managing pages and popups.
    page: Page,  # Active solutions listing page.
    conn: sqlite3.Connection,  # Active SQLite database connection.
    card: dict[str, str],  # Card metadata dict (dom_idx, item_key, title, href).
    totals: dict[str, int],  # Mutable run counters dictionary.
) -> None:  # Function returns None.
    item_key = card[
        "item_key"
    ]  # Stable deduplication key derived from contentId/id + title.
    title = card["title"]  # Human-readable PDF title from .item-title.
    href = card["href"]  # Initial presigned redirect href on the anchor element.
    filename = sanitize_pdf_filename(
        title, item_key
    )  # Deterministic safe filename inside PDFs/.
    # Blank line before skip check.
    if is_stored(
        conn, item_key
    ):  # Skip if already stored in SQLite and present in PDFs/.
        totals["skipped"] += 1  # Increment skipped counter.
        return  # Exit without clicking already-downloaded card.
    # Blank line before locate-and-click block.
    locator = page.locator(MARKETING_ITEM_SELECTOR).nth(
        int(card["dom_idx"])
    )  # Locate the exact card element by DOM index.
    try:  # Guard scroll, click, and download/redirect resolution.
        await locator.scroll_into_view_if_needed(
            timeout=10_000
        )  # Scroll card into viewport before clicking.
        download_task = (
            asyncio.create_task(  # Start listening for a direct browser download event.
                page.wait_for_event(
                    "download", timeout=CLICK_DOWNLOAD_TIMEOUT_MS
                )  # Wait up to 30s for download event.
            )
        )  # End of download_task creation.
        popup_task = asyncio.create_task(  # Also listen in case clicking opens a new tab/popup for the PDF.
            context.wait_for_event(
                "page", timeout=CLICK_DOWNLOAD_TIMEOUT_MS
            )  # Wait up to 30s for popup tab event.
        )  # End of popup_task creation.
        # Blank line before clicking card.
        await locator.click(
            timeout=15_000
        )  # Click the .pdf marketing-item card to trigger presigned redirect/download.
        done, pending = (
            await asyncio.wait(  # Race download event against popup tab creation.
                {download_task, popup_task},  # Set of concurrent event tasks.
                return_when=asyncio.FIRST_COMPLETED,  # Wake up as soon as either event fires.
            )
        )  # End of asyncio.wait call.
        for task in pending:  # Cancel whichever listener did not fire first.
            task.cancel()  # Cancel pending event waiter.
            await asyncio.gather(
                task, return_exceptions=True
            )  # Suppress CancelledError cleanly.
        # Blank line before processing whichever event won.
        winner = next(iter(done))  # Retrieve the completed task.
        event_obj = (
            winner.result()
        )  # Extract either a Download object or a popup Page object (or raise if timed out).
        # Blank line before handling Download vs popup Page.
        if isinstance(
            event_obj, Download
        ):  # Case 1: Clicking triggered a file download directly.
            resolved_url, body = await fetch_from_download_event(
                event_obj
            )  # Extract resolved URL and PDF bytes.
        else:  # Case 2: Clicking opened a new tab/popup pointing to the presigned PDF URL.
            popup_page: Page = event_obj  # Type-narrow event_obj to Page.
            try:  # Ensure popup tab is always closed afterward.
                await popup_page.wait_for_load_state(
                    "domcontentloaded", timeout=CLICK_DOWNLOAD_TIMEOUT_MS
                )  # Wait for redirect URL to resolve.
                resolved_url = (
                    popup_page.url
                )  # Capture final resolved PDF URL after redirect.
                resp = await context.request.get(
                    resolved_url, timeout=BROWSER_TIMEOUT
                )  # Fetch PDF bytes from resolved URL.
                if resp.status != 200:  # Check HTTP status on resolved URL.
                    raise RuntimeError(
                        f"HTTP {resp.status} from {resolved_url}"
                    )  # Raise error on non-200 response.
                body = await resp.body()  # Read PDF bytes from HTTP response.
            finally:  # Always clean up the popup tab.
                await popup_page.close()  # Close popup tab so tabs do not accumulate.
        # Blank line before saving PDF and recording status.
        save_pdf_bytes(filename, body)  # Validate %PDF header and write file to PDFs/.
        record(
            conn, item_key, resolved_url, "solutions", filename, "stored", commit=True
        )  # Persist success in SQLite immediately.
        totals["downloaded"] += 1  # Increment downloaded counter.
        log.info(
            "[solutions] Clicked & saved PDFs/%s (%s)", filename, resolved_url
        )  # Log saved file and resolved URL.
    except (
        Exception
    ) as exc:  # Fallback: if click timed out, try following href redirect via context.request.
        try:  # Attempt direct HTTP request to the card's presigned redirect href as fallback.
            resp = await context.request.get(
                href, timeout=BROWSER_TIMEOUT
            )  # Follow presigned redirect URL with browser cookies.
            if resp.status != 200:  # Check HTTP status of fallback request.
                raise RuntimeError(
                    f"click error: {exc}; fallback HTTP {resp.status}"
                )  # Combine click and fallback errors.
            body = await resp.body()  # Read response payload bytes.
            save_pdf_bytes(filename, body)  # Validate %PDF header and save to PDFs/.
            record(
                conn, item_key, resp.url, "solutions", filename, "stored", commit=True
            )  # Persist success in SQLite.
            totals["downloaded"] += 1  # Increment downloaded counter.
            log.info(
                "[solutions] Saved via redirect fallback PDFs/%s", filename
            )  # Log fallback success.
        except Exception as fallback_exc:  # Both click and redirect fallback failed.
            record(
                conn,
                item_key,
                href,
                "solutions",
                filename,
                "failed",
                str(fallback_exc)[:300],
                commit=True,
            )  # Store failure in SQLite.
            totals["failed"] += 1  # Increment failed counter.
            log.warning(
                "[solutions] Failed '%s': %s", title, fallback_exc
            )  # Log failure warning.


# Blank line before crawl orchestration section.
# Second blank line for PEP 8 separation.
# --------------------------------------------------------------------------- #  # Visual divider for crawl orchestrator.
# Crawl  # Section title for main target crawl loops.
# --------------------------------------------------------------------------- #  # Visual divider for crawl orchestrator.
async def crawl_target(
    browser, conn: sqlite3.Connection, target: str
) -> dict:  # Crawl all pages or scroll batches for one target.
    totals = {
        "downloaded": 0,
        "skipped": 0,
        "failed": 0,
        "pages": 0,
        "pdf_urls": 0,
    }  # Initialize per-target counters.
    seen: set[str] = (
        set()
    )  # Track unique URLs (products) or item_keys (solutions) processed in this run.
    context = await browser.new_context(
        accept_downloads=True
    )  # Create isolated browser context with downloads enabled.
    try:  # Guarantee browser context closure on exit or exception.
        mode = TARGET_MODE[
            target
        ]  # Look up 'paginate' for products or 'scroll' for solutions.
        page, entries = await open_listing(
            context, target, mode
        )  # Open target URL and wait for initial entries.
        step_number = (
            1  # Track current page number (products) or batch number (solutions).
        )
        step_label = (
            "batch" if mode == "scroll" else "page"
        )  # Human-readable label for log banners.
        # Blank line before main crawl loop.
        while (
            True
        ):  # Repeat until pagination ends or infinite scroll yields no new items.
            log.info(
                "========== Processing %s %s %d ==========",
                target,
                step_label,
                step_number,
            )  # Log step banner.
            if (
                mode == "scroll"
            ):  # Solutions mode: click each new a.marketing-item PDF card, then scroll and wait 30s.
                new_cards = [
                    c for c in entries if c["item_key"] not in seen
                ]  # Keep only newly discovered cards.
                seen.update(
                    c["item_key"] for c in new_cards
                )  # Mark new card keys as seen.
                log.info(
                    "Found %d solution PDF card(s) (%d new).",
                    len(entries),
                    len(new_cards),
                )  # Log card counts.
                for (
                    card
                ) in (
                    new_cards
                ):  # Click and download each new solution card sequentially on the active page.
                    await click_and_download_solution_card(
                        context, page, conn, card, totals
                    )  # Click card and save PDF to PDFs/.
                totals["pages"] = step_number  # Record completed batch count.
                totals["pdf_urls"] = len(
                    seen
                )  # Record total unique solution PDFs seen.
                log.info(
                    "Finished batch %d. Totals: %s", step_number, totals
                )  # Log running totals.
                # Blank line before scrolling to bottom and waiting 30s.
                entries = await scroll_for_more_solutions(
                    page, seen
                )  # Scroll to bottom and wait up to 30s for new cards.
                if not entries:  # Stop if no new cards loaded after waiting.
                    log.info(
                        "Scrolling complete for '%s' after %d batches.",
                        target,
                        step_number,
                    )  # Log scroll completion.
                    break  # Exit crawl loop.
                step_number += 1  # Increment batch counter for the next round.
                continue  # Process newly loaded batch of solution cards.
            # Blank line separating scroll branch from pagination branch.
            new_urls = [
                u for u in entries if u not in seen
            ]  # Products mode: filter to unseen direct .pdf URLs.
            seen.update(new_urls)  # Mark new product PDF URLs as seen.
            log.info(
                "Found %d product PDF URL(s) (%d new).", len(entries), len(new_urls)
            )  # Log URL counts.
            await download_product_batch(
                context, conn, new_urls, totals
            )  # Download batch of product PDFs into PDFs/.
            totals["pages"] = step_number  # Record completed page count.
            totals["pdf_urls"] = len(seen)  # Record total unique product PDFs seen.
            log.info(
                "Finished page %d. Totals: %s", step_number, totals
            )  # Log running totals.
            # Blank line before advancing pagination.
            moved, next_urls = await go_to_next_page(
                page, entries
            )  # Click Next and reuse fetched URLs on page change.
            if (
                not moved
            ):  # Stop if Next is absent, disabled, or content stops changing.
                log.info(
                    "Pagination complete for '%s' after %d pages.", target, step_number
                )  # Log pagination completion.
                break  # Exit crawl loop.
            step_number += 1  # Increment page counter.
            entries = next_urls  # Assign URLs collected from the newly loaded page.
        # Blank line before end-of-target retry pass.
        retry = failed_items(
            conn, target
        )  # Query any items marked 'failed' for this target in SQLite.
        if retry:  # Run retry pass only if failures exist.
            log.info(
                "[%s] Retrying %d failed downloads.", target, len(retry)
            )  # Log retry pass count.
            retry_totals = {
                "downloaded": 0,
                "skipped": 0,
                "failed": 0,
            }  # Initialize separate counters for retry pass.
            if mode == "paginate":  # Retry failed product URLs via direct HTTP batch.
                await download_product_batch(
                    context, conn, [u for _, u in retry], retry_totals
                )  # Retry product URLs.
            else:  # Retry failed solution items via their recorded redirect URLs.
                for (
                    item_key,
                    url,
                ) in retry:  # Iterate over failed solution (item_key, url) rows.
                    filename = sanitize_pdf_filename(
                        urlparse(url).path, item_key
                    )  # Recompute local PDFs/ filename.
                    try:  # Attempt direct fetch on the stored URL.
                        resp = await context.request.get(
                            url, timeout=BROWSER_TIMEOUT
                        )  # Fetch URL using context cookies.
                        if resp.status != 200:  # Check HTTP status code.
                            raise RuntimeError(
                                f"HTTP {resp.status}"
                            )  # Raise on non-200 response.
                        save_pdf_bytes(
                            filename, await resp.body()
                        )  # Validate and save PDF to PDFs/.
                        record(
                            conn,
                            item_key,
                            resp.url,
                            "solutions",
                            filename,
                            "stored",
                            commit=True,
                        )  # Update DB to stored.
                        retry_totals["downloaded"] += 1  # Count retry success.
                    except (
                        Exception
                    ) as exc:  # Record persistent failure if retry still fails.
                        record(
                            conn,
                            item_key,
                            url,
                            "solutions",
                            filename,
                            "failed",
                            str(exc)[:300],
                            commit=True,
                        )  # Update error text.
                        retry_totals["failed"] += 1  # Count retry failure.
            totals["downloaded"] += retry_totals[
                "downloaded"
            ]  # Add retry successes to overall downloaded count.
            totals["skipped"] += retry_totals[
                "skipped"
            ]  # Add retry skips to overall skipped count.
            totals["failed"] = len(
                failed_items(conn, target)
            )  # Set remaining failed count from SQLite.
            log.info(
                "[%s] Retry done: %s", target, retry_totals
            )  # Log retry pass summary.
    finally:  # Always execute cleanup regardless of errors.
        await context.close()  # Close isolated browser context.
    return totals  # Return final summary dictionary for this target.


# Blank line between functions.
# Second blank line for PEP 8 separation.
async def main(
    selected: list[str],
) -> int:  # Launch Playwright Chromium and run all selected targets.
    PDF_DIR.mkdir(
        parents=True, exist_ok=True
    )  # Ensure PDFs/ output directory exists before crawling.
    conn = open_db()  # Open SQLite tracking database.
    exit_code = 0  # Default exit status 0 (success).
    async with async_playwright() as pw:  # Start Playwright async driver.
        browser = await pw.chromium.launch(
            headless=HEADLESS
        )  # Launch headless Chromium instance.
        try:  # Ensure browser and DB close cleanly on exit.
            for (
                target
            ) in (
                selected
            ):  # Process each requested target ('products', 'solutions', or both).
                try:  # Isolate failures so one target failing does not abort the other.
                    totals = await crawl_target(
                        browser, conn, target
                    )  # Crawl target and collect summary totals.
                    log.info(
                        "DONE %s: %s", target, totals
                    )  # Log completion summary for target.
                except Exception:  # Catch unexpected errors during target execution.
                    log.exception(
                        "Target '%s' failed.", target
                    )  # Log full stack trace.
                    exit_code = (
                        1  # Set non-zero exit code to signal partial/total failure.
                    )
        finally:  # Always close browser and database resources.
            await browser.close()  # Shut down Chromium browser process.
            conn.close()  # Close SQLite database connection.
    return exit_code  # Return shell exit code.


# Blank line before CLI entry point.
# Second blank line for PEP 8 separation.
if __name__ == "__main__":  # Execute main only when script is invoked directly.
    arg = (
        sys.argv[1].lower() if len(sys.argv) > 1 else "all"
    )  # Read optional CLI target argument, defaulting to 'all'.
    if arg == "all":  # Check if user requested both targets.
        chosen = ["products", "solutions"]  # Run products first, then solutions.
    elif arg in TARGETS:  # Check if argument matches 'products' or 'solutions'.
        chosen = [arg]  # Run only the specified target.
    else:  # Reject invalid CLI target names.
        sys.exit(
            f"Unknown target '{arg}'. Use: products | solutions | all"
        )  # Print usage error and exit with status 1.
    sys.exit(
        asyncio.run(main(chosen))
    )  # Run async main event loop and exit with its return code.
