"""Hikvision resource-center PDF scraper (Playwright + SQLite).

Usage:
    python main.py            # products, then solutions
    python main.py products
    python main.py solutions

Fixes over the previous version:
  * End of pagination returns False instead of raising a 60s TimeoutError.
  * Page change is detected by comparing the set of PDF URLs, not a page number.
  * An empty first page is an ERROR (logged diagnostics only), never a clean finish.
  * Each target runs in a fresh browser context, with retries on empty render.
  * Failed downloads are stored in the DB and retried at the end of each target.

Storage: everything lives in ONE SQLite file (DB_PATH). PDFs are stored as BLOBs
in the `pdfs` table. No PNG, HTML, PDF or other files are written to disk.

NOTE: this is a standalone rewrite. It uses its own DB file (DB_PATH) so it
cannot clobber an existing hikvision.db. Point DB_PATH at the old file only
if its schema matches the `pdfs` table below.
"""

import asyncio  # Async runtime used by Playwright and for concurrent downloads.
import hashlib  # Used to build a short hash that makes filenames unique.
import html  # Used to unescape HTML entities in page source.
import logging  # Standard logging for progress and errors.
import re  # Regular expressions for filenames and PDF URL extraction.
import sqlite3  # Local database that remembers what was downloaded.
import sys  # Used for command-line arguments and exit codes.
from datetime import datetime, timezone  # Timestamps for DB rows and debug files.
from pathlib import Path  # Cleaner file and folder handling than raw strings.
from urllib.parse import unquote, urljoin, urlparse  # URL parsing helpers.

from playwright.async_api import (  # Import the Playwright pieces we need.
    BrowserContext,  # Type for an isolated browser session.
    Page,  # Type for a single browser tab.
    async_playwright,  # Entry point that starts Playwright.
    TimeoutError as PlaywrightTimeoutError,  # Renamed so it doesn't clash with the builtin.
)  # End of the Playwright import list.

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
BASE = "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/"  # Listing page URL without the query string.
TARGETS = {  # Map of target name to the URL that lists its documents.
    "products": f"{BASE}?type=products",  # Product documentation listing.
    "solutions": f"{BASE}?type=solutions",  # Solutions documentation listing.
}  # End of TARGETS.
DB_PATH = Path(
    "hikvision_v2.db"
)  # The ONLY file this script writes: PDFs (as BLOBs) and their status.

BROWSER_TIMEOUT = 60_000  # Default Playwright timeout in milliseconds.
ENTRIES_WAIT_SECONDS = 45  # How long to wait for the list to render after loading.
PAGE_CHANGE_WAIT_SECONDS = 20  # How long to wait for new content after clicking Next.
PAGE_CHANGE_ATTEMPTS = 3  # How many times to click Next if the content doesn't change.
EMPTY_RENDER_RETRIES = 3  # How many times to reload a listing that renders empty.
DOWNLOAD_CONCURRENCY = 4  # How many PDFs to download at the same time.
PAGE_SIZE = "60"  # Number of items per page we try to select.
HEADLESS = False  # Run the browser without a visible window.

NEXT_SELECTOR = ".pagination-section.show li span.next"  # CSS selector of the Next button (from your traceback).
PDF_IN_SOURCE = re.compile(
    r"""https?:(?:\\?/){2}[^\s"'<>\\]+?\.pdf(?:\?[^\s"'<>\\]*)?""", re.I
)  # Finds .pdf URLs inside raw page source, including JSON-escaped ones.

logging.basicConfig(  # Configure logging once for the whole program.
    level=logging.INFO,  # Show INFO and above.
    format="%(asctime)s | %(levelname)s | %(message)s",  # Same style as your existing logs.
)  # End of logging config.
log = logging.getLogger("hikvision")  # Logger used throughout this script.


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def open_db() -> (
    sqlite3.Connection
):  # Open the database and make sure the table exists.
    conn = sqlite3.connect(DB_PATH)  # Connect to (or create) the SQLite file.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pdfs (  -- One row per PDF URL.
            url           TEXT PRIMARY KEY,  -- The PDF URL, unique.
            target        TEXT NOT NULL,  -- 'products' or 'solutions'.
            filename      TEXT NOT NULL,  -- Logical filename for this PDF (not written to disk).
            status        TEXT NOT NULL,  -- 'stored' or 'failed'.
            error         TEXT,  -- Reason for the last failure, if any.
            content       BLOB,  -- The PDF bytes themselves.
            updated_at    TEXT NOT NULL  -- UTC timestamp of the last change.
        )
        """)  # Create the table if it isn't there yet.  # End of the CREATE TABLE call.
    columns = [
        r[1] for r in conn.execute("PRAGMA table_info(pdfs)")
    ]  # Column names already in the table.
    if (
        "content" not in columns
    ):  # An older DB from a previous version lacks the BLOB column.
        conn.execute(
            "ALTER TABLE pdfs ADD COLUMN content BLOB"
        )  # Add it so old DBs keep working.
    conn.commit()  # Save the table definition.
    return conn  # Hand the connection back to the caller.


def is_stored(
    conn: sqlite3.Connection, url: str
) -> bool:  # Check whether a URL was already downloaded.
    row = conn.execute(
        "SELECT status FROM pdfs WHERE url = ?", (url,)
    ).fetchone()  # Look the URL up.
    return (
        bool(row) and row[0] == "stored"
    )  # True only if a row exists and it succeeded.


def record(
    conn, url, target, filename, status, error=None, content=None
) -> None:  # Insert or update a download result.
    conn.execute(  # Upsert so reruns update existing rows.
        """
        INSERT INTO pdfs (url, target, filename, status, error, content, updated_at)  -- New row.
        VALUES (?, ?, ?, ?, ?, ?, ?)  -- Values are bound safely below.
        ON CONFLICT(url) DO UPDATE SET  -- If the URL exists already, update it.
            status = excluded.status,  -- Take the new status.
            error = excluded.error,  -- Take the new error (or clear it).
            content = excluded.content,  -- Take the new PDF bytes (NULL for failures).
            filename = excluded.filename,  -- Take the new filename.
            updated_at = excluded.updated_at  -- Take the new timestamp.
        """,
        (
            url,
            target,
            filename,
            status,
            error,
            content,
            datetime.now(timezone.utc).isoformat(),
        ),  # Bound parameter values.
    )  # End of the upsert.
    conn.commit()  # Persist immediately so a crash loses nothing.


def failed_urls(
    conn, target: str
) -> list[str]:  # Return URLs that failed for a given target.
    rows = conn.execute(  # Query failed rows.
        "SELECT url FROM pdfs WHERE status = 'failed' AND target = ?",
        (target,),  # Filter by status and target.
    ).fetchall()  # Fetch every matching row.
    return [r[0] for r in rows]  # Reduce the rows to a plain list of URLs.


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def filename_for(url: str) -> str:  # Build a safe, unique filename from a URL.
    """Readable name plus a short hash so different URLs never collide."""
    stem = (
        Path(unquote(urlparse(url).path)).stem or "document"
    )  # Take the file name without extension, defaulting if empty.
    stem = (
        re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_").lower()[:120] or "document"
    )  # Sanitise, trim and cap the length.
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[
        :10
    ]  # Short hash of the full URL for uniqueness.
    return f"{stem}_{digest}.pdf"  # Final filename.


def looks_like_pdf(url: str) -> bool:  # Quick check that a URL points to a PDF.
    return (
        urlparse(url).path.lower().endswith(".pdf")
    )  # Ignore the query string, check the path extension.


async def log_page_state(
    page: Page, label: str
) -> None:  # Log diagnostics about a page; writes NO files.
    try:  # Diagnostics must never crash the run.
        title = await page.title()  # The tab's <title>.
        text = await page.evaluate(
            "() => (document.body ? document.body.innerText : '')"
        )  # Visible text on the page.
        text = " ".join(text.split())  # Collapse whitespace so it logs on one line.
        log.warning(
            "[%s] url=%s | title=%r | visible text (%d chars): %.300s",
            label,
            page.url,
            title,
            len(text),
            text,
        )  # Log a short summary.
        log.warning(
            "[%s] frames=%d | next-control count=%d",
            label,
            len(page.frames),
            await page.locator(NEXT_SELECTOR).count(),
        )  # Log structure hints.
    except Exception as exc:  # Page may be closed or mid-navigation.
        log.warning("Could not read page state: %s", exc)  # Just log it.


async def collect_pdf_urls(
    page: Page,
) -> list[str]:  # Gather every PDF URL visible in the page and its frames.
    """PDF links from anchors and raw source of every frame, de-duplicated, in order."""
    found: dict[str, None] = {}  # A dict keeps insertion order and removes duplicates.
    for frame in page.frames:  # Check the main page and any iframes.
        try:  # Frames can detach mid-read, so guard each one.
            hrefs = await frame.eval_on_selector_all(  # Run JS in the frame to read all link hrefs.
                "a[href]",
                "els => els.map(e => e.getAttribute('href'))",  # Select anchors, return their href attributes.
            )  # End of the JS call.
            for href in hrefs:  # Walk through each href.
                if href:  # Skip empty values.
                    url = urljoin(
                        frame.url, href.strip()
                    )  # Turn relative links into absolute ones.
                    if looks_like_pdf(url):  # Keep only PDF links.
                        found.setdefault(url, None)  # Add it if not already present.
            source = await frame.content()  # Get the frame's raw HTML.
            for match in PDF_IN_SOURCE.findall(
                html.unescape(source)
            ):  # Find PDF URLs hidden in scripts or JSON.
                url = match.replace("\\/", "/")  # Un-escape JSON-style slashes.
                if looks_like_pdf(url):  # Keep only PDF links.
                    found.setdefault(url, None)  # Add it if not already present.
        except Exception:  # Frame detached or unreadable.
            continue  # Skip it and move on to the next frame.
    return list(found)  # Return the unique URLs in the order found.


async def wait_for_entries(
    page: Page, seconds: int
) -> list[str]:  # Wait until at least one PDF URL shows up.
    """Poll until at least one PDF URL appears or the time runs out."""
    deadline = (
        asyncio.get_event_loop().time() + seconds
    )  # Absolute time when we give up.
    while (
        asyncio.get_event_loop().time() < deadline
    ):  # Keep polling until the deadline.
        urls = await collect_pdf_urls(page)  # Look for PDF links right now.
        if urls:  # Found something.
            return urls  # Done: return what we found.
        await asyncio.sleep(1.5)  # Wait a moment before checking again.
    return []  # Timed out with nothing found.


# --------------------------------------------------------------------------- #
# Navigation
# --------------------------------------------------------------------------- #
async def set_page_size(page: Page) -> None:  # Try to switch to a bigger page size.
    """Best effort: failure to change the size is not fatal."""
    log.info("Changing page size to %s.", PAGE_SIZE)  # Log what we're attempting.
    try:  # Any failure here is non-fatal.
        select = page.locator("select").filter(
            has=page.locator(f"option[value='{PAGE_SIZE}']")
        )  # Find a <select> that offers our size.
        if await select.count() > 0:  # A native dropdown exists.
            await select.first.select_option(
                PAGE_SIZE, timeout=10_000
            )  # Choose the page size.
            await asyncio.sleep(3)  # Give the list time to reload.
            return  # Done.
        trigger = page.locator(
            ".pagination-section.show .page-size, .page-size-select"
        ).first  # Otherwise look for a custom dropdown trigger.
        await trigger.click(timeout=10_000)  # Open the custom dropdown.
        await page.get_by_text(PAGE_SIZE, exact=True).first.click(
            timeout=10_000
        )  # Click the matching option.
        await asyncio.sleep(3)  # Give the list time to reload.
    except Exception as exc:  # Dropdown missing, hidden or renamed.
        log.warning(
            "Page-size control unavailable (%s); using the default size.",
            type(exc).__name__,
        )  # Carry on with the default size.


async def open_listing(
    context: BrowserContext, target: str
) -> tuple[Page, list[str]]:  # Open a listing and wait for it to render.
    """Open the listing and wait for it to render, retrying on an empty render."""
    page = await context.new_page()  # Open a new tab.
    page.set_default_timeout(BROWSER_TIMEOUT)  # Apply the default timeout to this tab.
    for attempt in range(
        1, EMPTY_RENDER_RETRIES + 1
    ):  # Retry if the list comes back empty.
        log.info(
            "Navigating to: %s (attempt %d/%d)",
            TARGETS[target],
            attempt,
            EMPTY_RENDER_RETRIES,
        )  # Log the attempt.
        response = await page.goto(
            TARGETS[target], wait_until="domcontentloaded"
        )  # Load the page without waiting for every asset.
        log.info(
            "Navigation HTTP status: %s", response.status if response else "n/a"
        )  # Log the HTTP status.
        urls = await wait_for_entries(
            page, ENTRIES_WAIT_SECONDS
        )  # Wait for PDF links to appear.
        if urls:  # The list rendered.
            await set_page_size(page)  # Try to show more items per page.
            urls = (
                await wait_for_entries(page, 15) or urls
            )  # Re-read the list; fall back to the earlier result.
            return page, urls  # Success: hand back the tab and its URLs.
        log.warning(
            "No resource entries rendered for '%s'.", target
        )  # Nothing rendered this time.
        await log_page_state(
            page, f"{target}_empty_attempt{attempt}"
        )  # Log evidence for troubleshooting (no files).
        await asyncio.sleep(5 * attempt)  # Back off a little longer after each failure.
    raise RuntimeError(  # All retries failed: this is an error, not a clean finish.
        f"'{target}' listing rendered 0 PDF URLs after {EMPTY_RENDER_RETRIES} attempts. "  # First half of the message.
        "See the WARNING lines above for the page title and visible text."  # Point to the logged diagnostics.
    )  # End of the raise.


async def next_is_available(
    page: Page,
) -> bool:  # Is there a usable Next button right now?
    button = page.locator(NEXT_SELECTOR).last  # The last matching Next control.
    try:  # Reads can time out if the page is changing.
        if (
            await button.count() == 0 or not await button.is_visible()
        ):  # Missing or hidden.
            return False  # No usable button.
        own = (
            await button.get_attribute("class") or ""
        ).lower()  # CSS classes on the button itself.
        parent = (
            await button.locator("xpath=..").get_attribute("class") or ""
        ).lower()  # CSS classes on its parent <li>.
        aria = (
            await button.get_attribute("aria-disabled") or ""
        ).lower()  # Accessibility disabled flag.
    except PlaywrightTimeoutError:  # The page was busy or changing.
        return False  # Treat as not available.
    return not (
        "disabled" in own or "disabled" in parent or aria == "true"
    )  # Available unless marked disabled.


async def go_to_next_page(
    page: Page, previous_urls: list[str]
) -> bool:  # Click Next; False means there are no more pages.
    """Click Next. Returns False when there are no further pages."""
    try:  # Short wait for the control to exist.
        await page.locator(NEXT_SELECTOR).last.wait_for(
            state="attached", timeout=5_000
        )  # Only wait 5 seconds, not 60.
    except PlaywrightTimeoutError:  # Control never appeared.
        log.info(
            "Next control not present; this is the last page."
        )  # That means we're on the last page.
        return False  # Stop paginating.
    if not await next_is_available(page):  # Present but hidden or disabled.
        log.info(
            "Next control is hidden or disabled; this is the last page."
        )  # Also means the last page.
        return False  # Stop paginating.

    for attempt in range(1, PAGE_CHANGE_ATTEMPTS + 1):  # Try clicking a few times.
        try:  # The click itself can time out.
            await page.locator(NEXT_SELECTOR).last.click(
                timeout=15_000
            )  # Click Next with a short timeout.
        except PlaywrightTimeoutError:  # Click failed.
            if not await next_is_available(page):  # Did the button disappear meanwhile?
                log.info(
                    "Next control vanished during click; this is the last page."
                )  # Then we were on the last page.
                return False  # Stop paginating.
            log.warning(
                "Next click timed out (attempt %d/%d).", attempt, PAGE_CHANGE_ATTEMPTS
            )  # Button is there but unclickable.
            continue  # Try again.

        deadline = (
            asyncio.get_event_loop().time() + PAGE_CHANGE_WAIT_SECONDS
        )  # How long to wait for new content.
        while asyncio.get_event_loop().time() < deadline:  # Poll until time is up.
            await asyncio.sleep(1)  # Check once per second.
            current = await collect_pdf_urls(page)  # Read the PDF URLs now on the page.
            if (
                current and current != previous_urls
            ):  # Content changed, so the click worked.
                return True  # Report that we moved to a new page.
        log.warning(
            "Page content did not change (attempt %d/%d).",
            attempt,
            PAGE_CHANGE_ATTEMPTS,
        )  # Click had no visible effect.

    log.warning(
        "Content never changed after %d clicks; treating as the last page.",
        PAGE_CHANGE_ATTEMPTS,
    )  # Give up after all attempts.
    return False  # Stop paginating.


# --------------------------------------------------------------------------- #
# Downloading
# --------------------------------------------------------------------------- #
async def download_one(
    context, conn, sem, target, url, totals
) -> None:  # Download a single PDF.
    filename = filename_for(url)  # Compute the local filename.
    if is_stored(conn, url):  # Already stored in the database.
        totals["skipped"] += 1  # Count it as skipped.
        return  # Nothing more to do.
    async with sem:  # Limit how many downloads run at once.
        try:  # Any failure is recorded, not raised.
            response = await context.request.get(
                url, timeout=BROWSER_TIMEOUT
            )  # Fetch the file using the browser's cookies.
            if response.status != 200:  # Server returned an error.
                raise RuntimeError(f"HTTP {response.status}")  # Treat it as a failure.
            body = await response.body()  # Read the response bytes.
            if not body.startswith(b"%PDF"):  # Real PDFs start with this marker.
                raise RuntimeError(
                    "response is not a PDF"
                )  # Probably an HTML error page.
            record(
                conn, url, target, filename, "stored", content=body
            )  # Save the PDF bytes straight into the DB.
            totals["downloaded"] += 1  # Count the download.
            log.info("Downloaded: %s", filename)  # Log it.
        except (
            Exception
        ) as exc:  # Network error, bad status, bad content, database error...
            record(
                conn, url, target, filename, "failed", str(exc)[:300]
            )  # Store the failure and a short reason.
            totals["failed"] += 1  # Count the failure.
            log.warning("Failed: %s (%s)", url, exc)  # Log it.


async def download_batch(
    context, conn, target, urls, totals
) -> None:  # Download many PDFs concurrently.
    sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)  # Cap on simultaneous downloads.
    await asyncio.gather(
        *(download_one(context, conn, sem, target, u, totals) for u in urls)
    )  # Run them all and wait for completion.


# --------------------------------------------------------------------------- #
# Crawl
# --------------------------------------------------------------------------- #
async def crawl_target(
    browser, conn, target: str
) -> dict:  # Crawl every page of one target.
    totals = {
        "downloaded": 0,
        "skipped": 0,
        "failed": 0,
        "pages": 0,
        "pdf_urls": 0,
    }  # Running counters.
    seen: set[str] = set()  # URLs already handled in this run.
    # Fresh context per target: avoids state left over from the previous crawl.
    context = await browser.new_context(
        accept_downloads=True
    )  # New isolated browser session.
    try:  # Make sure the context is always closed.
        page, urls = await open_listing(
            context, target
        )  # Open the first page of the listing.
        page_number = 1  # We start on page 1.
        while True:  # Loop until pagination ends.
            log.info(
                "========== Processing %s page %d ==========", target, page_number
            )  # Banner for this page.
            new_urls = [
                u for u in urls if u not in seen
            ]  # Drop URLs we've already seen on earlier pages.
            seen.update(new_urls)  # Remember the new ones.
            log.info(
                "Found %d PDF URLs (%d new).", len(urls), len(new_urls)
            )  # Log the counts.
            await download_batch(
                context, conn, target, new_urls, totals
            )  # Download this page's PDFs.
            totals["pages"] = page_number  # Update the page counter.
            totals["pdf_urls"] = len(seen)  # Update the unique-URL counter.
            log.info(
                "Finished page %d. Totals: %s", page_number, totals
            )  # Log progress.

            if not await go_to_next_page(page, urls):  # Try to move on.
                log.info(
                    "Pagination complete for '%s' after %d pages.", target, page_number
                )  # No more pages.
                break  # Leave the loop.
            page_number += 1  # We're on the next page now.
            urls = await collect_pdf_urls(page)  # Read the new page's PDF URLs.

        # Retry pass for anything that failed earlier.
        retry = failed_urls(conn, target)  # All failures recorded for this target.
        if retry:  # Only if there is something to retry.
            log.info("Retrying %d failed downloads.", len(retry))  # Log how many.
            retry_totals = {
                "downloaded": 0,
                "skipped": 0,
                "failed": 0,
            }  # Separate counters for the retry pass.
            await download_batch(
                context, conn, target, retry, retry_totals
            )  # Try them again.
            totals["downloaded"] += retry_totals[
                "downloaded"
            ]  # Add retry successes to the total.
            totals["failed"] = len(
                failed_urls(conn, target)
            )  # Failures still outstanding after the retry.
            log.info("Retry done: %s", retry_totals)  # Log the retry result.
    finally:  # Runs on success and on error.
        await context.close()  # Always release the browser context.
    return totals  # Give the summary back to the caller.


async def main(
    selected: list[str],
) -> int:  # Run the chosen targets and return an exit code.
    conn = open_db()  # Open the database.
    exit_code = 0  # Assume success.
    async with async_playwright() as pw:  # Start Playwright.
        browser = await pw.chromium.launch(headless=HEADLESS)  # Launch Chromium.
        try:  # Make sure the browser is always closed.
            for target in selected:  # Process each requested target in turn.
                try:  # One target failing shouldn't stop the others.
                    totals = await crawl_target(browser, conn, target)  # Crawl it.
                    log.info("DONE %s: %s", target, totals)  # Log the final totals.
                except (
                    Exception
                ):  # Anything unexpected, including the empty-listing error.
                    log.exception(
                        "Target '%s' failed.", target
                    )  # Log with the full traceback.
                    exit_code = 1  # Remember that something failed.
        finally:  # Cleanup.
            await browser.close()  # Close Chromium.
            conn.close()  # Close the database.
    return exit_code  # 0 if everything worked, 1 otherwise.


if __name__ == "__main__":  # Only run when executed directly.
    arg = (
        sys.argv[1].lower() if len(sys.argv) > 1 else "all"
    )  # First CLI argument, defaulting to "all".
    if arg == "all":  # Run everything.
        chosen = ["products", "solutions"]  # Both targets, in order.
    elif arg in TARGETS:  # A single valid target.
        chosen = [arg]  # Just that one.
    else:  # Unknown argument.
        sys.exit(
            f"Unknown target '{arg}'. Use: products | solutions | all"
        )  # Print usage and quit.
    sys.exit(
        asyncio.run(main(chosen))
    )  # Run the async main and pass its exit code to the shell.
