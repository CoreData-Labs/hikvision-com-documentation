"""Hikvision resource-center PDF scraper (Playwright + SQLite).

Usage:
    python main.py # products, then solutions
    python main.py products
    python main.py solutions

Modes: 'products' uses Next-button pagination. 'solutions' uses infinite scroll:
download the current batch, scroll to the bottom, wait up to 30s for the next
batch to load, repeat until nothing new appears.

Fixes over the previous version:
  * End of pagination returns False instead of raising a 60s TimeoutError.
  * Page change is detected by comparing the set of PDF URLs, not a page number.
  * An empty first page is an ERROR (logged diagnostics only), never a clean finish.
  * Each target runs in a fresh browser context, with retries on empty render.
  * Failed downloads are stored in the DB and retried at the end of each target.

Storage: everything lives in ONE SQLite file (DATABASE_PATH). PDFs are stored as BLOBs
in the `pdfs` table. No PNG, HTML, PDF or other files are written to disk.

The one exception is a tiny text manifest (MANIFEST_PATH): one URL key per line,
no PDF content. Commit it to GitHub so a fresh checkout (without the huge DB)
still knows what was downloaded and never fetches the same PDF twice. Matching is
by URL, not by file hash, so it still works after the PDFs are recompressed.

NOTE: this is a standalone rewrite. It uses its own DB file (DATABASE_PATH) so it
cannot clobber an existing hikvision.db. Point DATABASE_PATH at the old file only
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
from urllib.parse import parse_qs, unquote, urljoin, urlparse  # URL parsing helpers.

from playwright.async_api import (  # Import the Playwright pieces we need.
    BrowserContext,  # Type for an isolated browser session.
    Page,  # Type for a single browser tab.
    async_playwright,  # Entry point that starts Playwright.
    TimeoutError as PlaywrightTimeoutError,  # Renamed so it doesn't clash with the builtin.
)  # End of the Playwright import list.

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
BASE_URL = "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/"  # Listing page URL without the query string.
TARGETS = {  # Map of target name to the URL that lists its documents.
    "products": f"{BASE_URL}?type=products",  # Product documentation listing.
    "solutions": f"{BASE_URL}?type=solutions",  # Solutions documentation listing.
}  # End of TARGETS.
DATABASE_PATH = Path(
    "hikvision_v2.db"
)  # Main storage: PDFs (as BLOBs) and their status. Too big for GitHub.
MANIFEST_PATH = Path(
    "downloaded_manifest.txt"
)  # Tiny list of already-downloaded URL keys. Safe to commit to GitHub.
MANIFEST: set[str] = set()  # In-memory copy of the manifest, loaded at startup.
DOCUMENT_TITLES: dict[str, str] = (
    {}
)  # Maps a fetch URL to the document title shown on the page (used for filenames).
ANCHOR_JAVASCRIPT = """elements => elements.map(element => {  // For every <a>: its href and the best title we can find.
    const moduleAttribute = element.getAttribute('data-at-module') || '';  // e.g. 'resource_center::solutions_Brochure/Leaflet::[Public] Name.pdf'
    const titleElement = element.querySelector('.item-title');  // Visible title element on the cards.
    const name = (titleElement ? titleElement.textContent : '') || (moduleAttribute.includes('::') ? moduleAttribute.split('::').pop() : moduleAttribute) || element.getAttribute('title') || '';  // Prefer the visible title.
    return {href: element.getAttribute('href'), name: name.trim()};  // Plain object returned to Python.
})"""  # End of ANCHOR_JAVASCRIPT.

BROWSER_TIMEOUT = 60_000  # Default Playwright timeout in milliseconds.
ENTRIES_WAIT_SECONDS = 45  # How long to wait for the list to render after loading.
PAGE_CHANGE_WAIT_SECONDS = 20  # How long to wait for new content after clicking Next.
PAGE_CHANGE_ATTEMPTS = 3  # How many times to click Next if the content doesn't change.
EMPTY_RENDER_RETRIES = 3  # How many times to reload a listing that renders empty.
DOWNLOAD_CONCURRENCY = 4  # How many PDFs to download at the same time.
PAGE_SIZE = "60"  # Number of items per page we try to select (pagination mode only).
TARGET_MODE = {
    "products": "paginate",
    "solutions": "scroll",
}  # How each target loads more items.
SCROLL_WAIT_SECONDS = 30  # How long to wait after scrolling for the next batch to load.
SCROLL_IDLE_ROUNDS = (
    2  # Scroll-and-wait rounds with nothing new before we decide we've reached the end.
)
HEADLESS = False  # Visible browser window (headed mode): behaves more like a real user and is easier to watch.
DOWNLOAD_RETRIES = 3  # Attempts per PDF before it is recorded as failed.
COOKIE_SELECTORS = [  # Common "accept cookies" buttons that can cover the page or block clicks.
    "#onetrust-accept-btn-handler",  # OneTrust consent banner.
    "button:has-text('Accept All')",  # Generic "Accept All" button.
    "button:has-text('Accept')",  # Generic "Accept" button.
    ".cookie-accept",  # Common class name for custom banners.
]  # End of COOKIE_SELECTORS.

NEXT_SELECTOR = ".pagination-section.show li span.next"  # CSS selector of the Next button (from your traceback).
PDF_IN_SOURCE = re.compile(
    r"""https?:(?:\\?/){2}[^\s"'<>\\]+?\.pdf(?:\?[^\s"'<>\\]*)?""", re.I
)  # Finds .pdf URLs inside raw page source, including JSON-escaped ones.

logging.basicConfig(  # Configure logging once for the whole program.
    level=logging.INFO,  # Show INFO and above.
    format="%(asctime)s | %(levelname)s | %(message)s",  # Same style as your existing logs.
)  # End of logging config.
logger = logging.getLogger("hikvision")  # Logger used throughout this script.


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def open_database() -> (
    sqlite3.Connection
):  # Open the database and make sure the table exists.
    connection = sqlite3.connect(
        DATABASE_PATH
    )  # Connect to (or create) the SQLite file.
    connection.execute("""
        CREATE TABLE IF NOT EXISTS pdfs (  -- One row per PDF URL.
            url           TEXT PRIMARY KEY,  -- Stable key of the PDF (see url_key), unique.
            source_url    TEXT,  -- Last URL used to fetch it (presigned links expire).
            target        TEXT NOT NULL,  -- 'products' or 'solutions'.
            filename      TEXT NOT NULL,  -- Logical filename for this PDF (not written to disk).
            status        TEXT NOT NULL,  -- 'stored' or 'failed'.
            error         TEXT,  -- Reason for the last failure, if any.
            content       BLOB,  -- The PDF bytes themselves.
            updated_at    TEXT NOT NULL  -- UTC timestamp of the last change.
        )
        """)  # Create the table if it isn't there yet.  # End of the CREATE TABLE call.
    columns = [
        row[1] for row in connection.execute("PRAGMA table_info(pdfs)")
    ]  # Column names already in the table.
    if (
        "content" not in columns
    ):  # An older DB from a previous version lacks the BLOB column.
        connection.execute(
            "ALTER TABLE pdfs ADD COLUMN content BLOB"
        )  # Add it so old DBs keep working.
    if "source_url" not in columns:  # An older DB lacks the fetch-URL column.
        connection.execute(
            "ALTER TABLE pdfs ADD COLUMN source_url TEXT"
        )  # Add it so old DBs keep working.
    connection.commit()  # Save the table definition.
    return connection  # Hand the connection back to the caller.


def is_stored(
    connection: sqlite3.Connection, url: str
) -> bool:  # Check whether a URL was already downloaded.
    row = connection.execute(
        "SELECT status FROM pdfs WHERE url = ?", (url_key(url),)
    ).fetchone()  # Look the stable key up.
    return (
        bool(row) and row[0] == "stored"
    )  # True only if a row exists and it succeeded.


def record(
    connection, url, target, filename, status, error=None, content=None
) -> None:  # Insert or update a download result.
    connection.execute(  # Upsert so reruns update existing rows.
        """
        INSERT INTO pdfs (url, source_url, target, filename, status, error, content, updated_at)  -- New row.
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)  -- Values are bound safely below.
        ON CONFLICT(url) DO UPDATE SET  -- If the URL exists already, update it.
            status = excluded.status,  -- Take the new status.
            source_url = excluded.source_url,  -- Take the newest fetch URL.
            error = excluded.error,  -- Take the new error (or clear it).
            content = excluded.content,  -- Take the new PDF bytes (NULL for failures).
            filename = excluded.filename,  -- Take the new filename.
            updated_at = excluded.updated_at  -- Take the new timestamp.
        """,
        (
            url_key(url),
            url,
            target,
            filename,
            status,
            error,
            content,
            datetime.now(timezone.utc).isoformat(),
        ),  # Bound parameter values (key first, real URL second).
    )  # End of the upsert.
    connection.commit()  # Persist immediately so a crash loses nothing.


def failed_urls(
    connection, target: str
) -> list[str]:  # Return URLs that failed for a given target.
    rows = connection.execute(  # Query failed rows.
        "SELECT COALESCE(source_url, url) FROM pdfs WHERE status = 'failed' AND target = ?",
        (target,),  # Fetch URLs of failures for this target.
    ).fetchall()  # Fetch every matching row.
    return [row[0] for row in rows]  # Reduce the rows to a plain list of URLs.


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def url_key(
    url: str,
) -> (
    str
):  # Stable identity for a PDF, independent of the PDF's bytes and of expiring URLs.
    """Content-hub links: contentId + id (the signature and expiresAt change on every page load).
    Other links: the lower-cased URL path (host, scheme and ?query are ignored)."""
    if not url.lower().startswith(
        "http"
    ):  # Already a key (for example read back from the database).
        return url  # Use it as it is.
    parsed = urlparse(url)  # Split the URL into parts.
    if (
        "contenthub" in parsed.netloc.lower()
    ):  # Hikvision content-hub presigned link (no .pdf in the URL).
        params = parse_qs(parsed.query)  # Query parameters as {name: [values]}.
        content_id = (params.get("contentId") or [""])[0]  # Stable content id.
        file_id = (params.get("id") or [""])[0]  # Stable file id.
        if content_id or file_id:  # At least one id is present.
            return f"content:{content_id}:{file_id}"  # Same value on every run, whatever the signature is.
    return parsed.path.lower()  # e.g. /sa/.../some_manual_20251105.pdf


def load_manifest() -> None:  # Read the manifest file into memory.
    if MANIFEST_PATH.exists():  # First run on a fresh checkout has no manifest yet.
        for line in MANIFEST_PATH.read_text(
            encoding="utf-8"
        ).splitlines():  # One key per line.
            if line.strip():  # Ignore blank lines.
                MANIFEST.add(line.strip())  # Remember this key.
    logger.info(
        "Manifest loaded: %d known PDFs.", len(MANIFEST)
    )  # Report how many are already known.


def add_to_manifest(key: str) -> None:  # Remember a key in memory and on disk.
    if key in MANIFEST:  # Already recorded.
        return  # Nothing to do.
    MANIFEST.add(key)  # Remember it in memory.
    with MANIFEST_PATH.open(
        "a", encoding="utf-8"
    ) as manifest_file:  # Append so a crash never loses earlier lines.
        manifest_file.write(key + "\n")  # One key per line.


def seed_manifest_from_database(
    connection: sqlite3.Connection,
) -> None:  # Make sure an existing DB's PDFs are in the manifest too.
    added = 0  # Counter for the log message.
    for (url,) in connection.execute(
        "SELECT url FROM pdfs WHERE status = 'stored'"
    ):  # Every PDF already in the DB.
        if url_key(url) not in MANIFEST:  # Not yet in the manifest.
            add_to_manifest(url_key(url))  # Add it.
            added += 1  # Count it.
    if added:  # Only log when something changed.
        logger.info(
            "Added %d URLs from the database to the manifest.", added
        )  # Tell the user.


def filename_for(url: str) -> str:  # Build a safe, unique filename from a URL.
    """Readable name plus a short hash so different URLs never collide."""
    title = DOCUMENT_TITLES.get(
        url, ""
    )  # Document title shown on the page, if we captured it.
    raw_name = (
        Path(title).stem if title else Path(unquote(urlparse(url).path)).stem
    )  # Prefer the page title; else the URL's file name.
    stem = (
        re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name or "document")
        .strip("_")
        .lower()[:120]
        or "document"
    )  # Sanitise, trim and cap the length.
    digest = hashlib.sha1(url_key(url).encode("utf-8")).hexdigest()[
        :10
    ]  # Short hash of the stable key (the URL itself changes per load).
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
        logger.warning(
            "[%s] url=%s | title=%r | visible text (%d chars): %.300s",
            label,
            page.url,
            title,
            len(text),
            text,
        )  # Log a short summary.
        logger.warning(
            "[%s] frames=%d | next-control count=%d",
            label,
            len(page.frames),
            await page.locator(NEXT_SELECTOR).count(),
        )  # Log structure hints.
    except Exception as exception:  # Page may be closed or mid-navigation.
        logger.warning("Could not read page state: %s", exception)  # Just log it.


async def collect_pdf_urls(
    page: Page,
) -> list[str]:  # Gather every PDF URL visible in the page and its frames.
    """PDF links from anchors and raw source of every frame, de-duplicated, in order."""
    found: dict[str, None] = {}  # A dict keeps insertion order and removes duplicates.
    for frame in page.frames:  # Check the main page and any iframes.
        try:  # Frames can detach mid-read, so guard each one.
            links = await frame.eval_on_selector_all(  # Run JS in the frame to read every link and its title.
                "a[href]",
                ANCHOR_JAVASCRIPT,  # Select anchors; return href + title for each.
            )  # End of the JS call.
            for link in links:  # Walk through each link.
                if not link.get("href"):  # Skip empty values.
                    continue  # Nothing to use.
                url = urljoin(
                    frame.url, link["href"].strip()
                )  # Turn relative links into absolute ones.
                name = (link.get("name") or "").strip()  # The title shown on the page.
                if looks_like_pdf(url) or name.lower().endswith(
                    ".pdf"
                ):  # PDF by URL path, or by title (content-hub links have no .pdf in the URL; .jpg cards are skipped).
                    found.setdefault(url, None)  # Add it if not already present.
                    if name:  # Remember the title for the filename.
                        DOCUMENT_TITLES.setdefault(
                            url, name
                        )  # Keep the first title seen.
            source = await frame.content()  # Get the frame's raw HTML.
            for match in PDF_IN_SOURCE.findall(
                html.unescape(source)
            ):  # Find PDF URLs hidden in scripts or JSON.
                url = match.replace("\\/", "/")  # Un-escape JSON-style slashes.
                if looks_like_pdf(url):  # Keep only PDF links.
                    found.setdefault(url, None)  # Add it if not already present.
        except Exception:  # Frame detached or unreadable.
            continue  # Skip it and move on to the next frame.
    unique: dict[str, str] = {}  # One URL per stable key, in order.
    for url in found:  # Walk through everything found.
        unique.setdefault(url_key(url), url)  # Keep the first URL for each key.
    return list(unique.values())  # Return the unique URLs in the order found.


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
async def dismiss_cookie_banner(
    page: Page,
) -> None:  # Close a cookie/consent banner if one is showing.
    for selector in COOKIE_SELECTORS:  # Try each known banner button.
        try:  # A missing banner is normal, never an error.
            button = page.locator(selector).first  # First matching element.
            if await button.count() > 0:  # Only click if the button exists.
                await button.click(timeout=3_000)  # Click it with a short timeout.
                logger.info(
                    "Dismissed cookie banner via %s.", selector
                )  # Log which selector worked.
                await asyncio.sleep(1)  # Let the banner animate away.
                return  # One click is enough.
        except Exception:  # Not clickable or already gone.
            continue  # Try the next selector.


async def set_page_size(page: Page) -> None:  # Try to switch to a bigger page size.
    """Best effort: failure to change the size is not fatal."""
    logger.info("Changing page size to %s.", PAGE_SIZE)  # Log what we're attempting.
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
    except Exception as exception:  # Dropdown missing, hidden or renamed.
        logger.warning(
            "Page-size control unavailable (%s); using the default size.",
            type(exception).__name__,
        )  # Carry on with the default size.


async def open_listing(
    context: BrowserContext, target: str, use_page_size: bool
) -> tuple[Page, list[str]]:  # Open a listing and wait for it to render.
    """Open the listing and wait for it to render, retrying on an empty render."""
    page = await context.new_page()  # Open a new tab.
    page.set_default_timeout(BROWSER_TIMEOUT)  # Apply the default timeout to this tab.
    for attempt in range(
        1, EMPTY_RENDER_RETRIES + 1
    ):  # Retry if the list comes back empty.
        logger.info(
            "Navigating to: %s (attempt %d/%d)",
            TARGETS[target],
            attempt,
            EMPTY_RENDER_RETRIES,
        )  # Log the attempt.
        response = await page.goto(
            TARGETS[target], wait_until="domcontentloaded"
        )  # Load the page without waiting for every asset.
        logger.info(
            "Navigation HTTP status: %s", response.status if response else "n/a"
        )  # Log the HTTP status.
        await dismiss_cookie_banner(
            page
        )  # Clear any consent overlay before reading the list.
        urls = await wait_for_entries(
            page, ENTRIES_WAIT_SECONDS
        )  # Wait for PDF links to appear.
        if urls:  # The list rendered.
            if use_page_size:  # Only the paginated listing has a page-size dropdown.
                await set_page_size(page)  # Try to show more items per page.
                urls = (
                    await wait_for_entries(page, 15) or urls
                )  # Re-read the list; fall back to the earlier result.
            return page, urls  # Success: hand back the tab and its URLs.
        logger.warning(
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
        own_classes = (
            await button.get_attribute("class") or ""
        ).lower()  # CSS classes on the button itself.
        parent_classes = (
            await button.locator("xpath=..").get_attribute("class") or ""
        ).lower()  # CSS classes on its parent <li>.
        aria_disabled = (
            await button.get_attribute("aria-disabled") or ""
        ).lower()  # Accessibility disabled flag.
    except PlaywrightTimeoutError:  # The page was busy or changing.
        return False  # Treat as not available.
    return not (
        "disabled" in own_classes
        or "disabled" in parent_classes
        or aria_disabled == "true"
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
        logger.info(
            "Next control not present; this is the last page."
        )  # That means we're on the last page.
        return False  # Stop paginating.
    if not await next_is_available(page):  # Present but hidden or disabled.
        logger.info(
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
                logger.info(
                    "Next control vanished during click; this is the last page."
                )  # Then we were on the last page.
                return False  # Stop paginating.
            logger.warning(
                "Next click timed out (attempt %d/%d).", attempt, PAGE_CHANGE_ATTEMPTS
            )  # Button is there but unclickable.
            continue  # Try again.

        deadline = (
            asyncio.get_event_loop().time() + PAGE_CHANGE_WAIT_SECONDS
        )  # How long to wait for new content.
        while asyncio.get_event_loop().time() < deadline:  # Poll until time is up.
            await asyncio.sleep(1)  # Check once per second.
            current = await collect_pdf_urls(page)  # Read the PDF URLs now on the page.
            if current and [url_key(pdf_url) for pdf_url in current] != [
                url_key(pdf_url) for pdf_url in previous_urls
            ]:  # Content changed, so the click worked.
                return True  # Report that we moved to a new page.
        logger.warning(
            "Page content did not change (attempt %d/%d).",
            attempt,
            PAGE_CHANGE_ATTEMPTS,
        )  # Click had no visible effect.

    logger.warning(
        "Content never changed after %d clicks; treating as the last page.",
        PAGE_CHANGE_ATTEMPTS,
    )  # Give up after all attempts.
    return False  # Stop paginating.


async def scroll_for_more(
    page: Page, seen: set[str]
) -> list[str]:  # Scroll to the bottom and wait for a new batch (infinite scroll).
    """Scroll to the bottom, wait up to SCROLL_WAIT_SECONDS for new PDF URLs.
    Returns only URLs not in `seen`; an empty list means the end of the list."""
    for round_number in range(
        1, SCROLL_IDLE_ROUNDS + 1
    ):  # Give the site more than one chance before giving up.
        logger.info(
            "Scrolling to bottom, waiting up to %ds for new items (round %d/%d).",
            SCROLL_WAIT_SECONDS,
            round_number,
            SCROLL_IDLE_ROUNDS,
        )  # Log what we're doing.
        deadline = (
            asyncio.get_event_loop().time() + SCROLL_WAIT_SECONDS
        )  # When this round's wait ends.
        while (
            asyncio.get_event_loop().time() < deadline
        ):  # Keep checking until the wait is over.
            try:  # Scrolling can fail if the page is mid-update.
                await page.evaluate(
                    "() => window.scrollTo(0, document.documentElement.scrollHeight)"
                )  # Scroll the page to the very bottom.
                await page.keyboard.press(
                    "End"
                )  # Also press End, which some lazy loaders listen for.
                last_card = page.locator(
                    "a.marketing-item"
                ).last  # The last card currently on the page.
                if await last_card.count() > 0:  # Cards exist.
                    await last_card.scroll_into_view_if_needed(
                        timeout=3_000
                    )  # Scroll it into view: works even if an inner container scrolls.
            except Exception:  # Page busy or navigating.
                pass  # Ignore and try again on the next poll.
            await asyncio.sleep(3)  # Let the site react before looking again.
            current = await collect_pdf_urls(
                page
            )  # Read every PDF URL now on the page.
            new_urls = [
                pdf_url for pdf_url in current if url_key(pdf_url) not in seen
            ]  # Keep only items we haven't handled yet (by stable key, not by expiring URL).
            if new_urls:  # A new batch has loaded.
                return new_urls  # Hand it back for downloading.
        logger.info(
            "No new items after %ds.", SCROLL_WAIT_SECONDS
        )  # This round found nothing.
    return []  # Nothing new after every round: the list is finished.


# --------------------------------------------------------------------------- #
# Downloading
# --------------------------------------------------------------------------- #
async def fetch_pdf(
    context, url: str
) -> bytes:  # Download one PDF's bytes with retries.
    last_error = "unknown error"  # Message used if every attempt fails.
    for attempt in range(1, DOWNLOAD_RETRIES + 1):  # Try a few times before giving up.
        permanent = False  # Whether retrying is pointless (file is gone).
        try:  # Any problem is caught and retried.
            response = await context.request.get(
                url, timeout=BROWSER_TIMEOUT, headers={"Referer": BASE_URL}
            )  # Fetch (following redirects) using the browser's cookies.
            permanent = response.status in (
                404,
                410,
            )  # "Not found" or "gone" will not fix itself.
            if response.status != 200:  # Server returned an error.
                raise RuntimeError(f"HTTP {response.status}")  # Treat it as a failure.
            body = await response.body()  # Read the response bytes.
            if not body.startswith(b"%PDF"):  # Real PDFs start with this marker.
                raise RuntimeError(
                    "response is not a PDF"
                )  # Probably an HTML error page.
            return body  # Success.
        except Exception as exception:  # Network error, bad status or bad content.
            last_error = str(exception)  # Remember why it failed.
            if permanent or attempt == DOWNLOAD_RETRIES:  # No point continuing.
                break  # Stop retrying.
            await asyncio.sleep(
                2 * attempt
            )  # Back off a little longer after each failure.
    raise RuntimeError(
        f"{last_error} (after {attempt} attempt{'s' if attempt > 1 else ''})"
    )  # Report the final failure.


async def download_one(
    context, connection, semaphore, target, url, totals
) -> None:  # Download a single PDF.
    filename = filename_for(url)  # Compute the local filename.
    if url_key(url) in MANIFEST or is_stored(
        connection, url
    ):  # Already downloaded in an earlier run (manifest) or stored in the DB.
        totals["skipped"] += 1  # Count it as skipped.
        return  # Nothing more to do.
    async with semaphore:  # Limit how many downloads run at once.
        try:  # Any failure is recorded, not raised.
            body = await fetch_pdf(
                context, url
            )  # Download with retries and validation.
            record(
                connection, url, target, filename, "stored", content=body
            )  # Save the PDF bytes straight into the DB.
            add_to_manifest(
                url_key(url)
            )  # Remember the URL so future runs skip it, even without the DB.
            totals["downloaded"] += 1  # Count the download.
            logger.info("Downloaded: %s", filename)  # Log it.
        except (
            Exception
        ) as exception:  # Network error, bad status, bad content, database error...
            record(
                connection, url, target, filename, "failed", str(exception)[:300]
            )  # Store the failure and a short reason.
            totals["failed"] += 1  # Count the failure.
            logger.warning("Failed: %s (%s)", url, exception)  # Log it.


async def download_batch(
    context, connection, target, urls, totals
) -> None:  # Download many PDFs concurrently.
    semaphore = asyncio.Semaphore(
        DOWNLOAD_CONCURRENCY
    )  # Cap on simultaneous downloads.
    await asyncio.gather(
        *(
            download_one(context, connection, semaphore, target, pdf_url, totals)
            for pdf_url in urls
        )
    )  # Run them all and wait for completion.


# --------------------------------------------------------------------------- #
# Crawl
# --------------------------------------------------------------------------- #
async def crawl_target(
    browser, connection, target: str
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
        accept_downloads=True, no_viewport=True
    )  # New isolated session that uses the real window size.
    try:  # Make sure the context is always closed.
        mode = TARGET_MODE[target]  # 'paginate' or 'scroll'.
        page, urls = await open_listing(
            context, target, mode == "paginate"
        )  # Open the listing (page-size control only when paginating).
        page_number = 1  # We start on page/batch 1.
        while True:  # Loop until pagination ends.
            logger.info(
                "========== Processing %s %s %d ==========",
                target,
                "batch" if mode == "scroll" else "page",
                page_number,
            )  # Banner for this page or batch.
            new_urls = [
                pdf_url for pdf_url in urls if url_key(pdf_url) not in seen
            ]  # Drop items we've already seen on earlier pages or batches.
            seen.update(
                url_key(pdf_url) for pdf_url in new_urls
            )  # Remember the new ones by their stable key.
            logger.info(
                "Found %d PDF URLs (%d new).", len(urls), len(new_urls)
            )  # Log the counts.
            await download_batch(
                context, connection, target, new_urls, totals
            )  # Download this page's PDFs.
            totals["pages"] = page_number  # Update the page counter.
            totals["pdf_urls"] = len(seen)  # Update the unique-URL counter.
            logger.info(
                "Finished page %d. Totals: %s", page_number, totals
            )  # Log progress.

            if mode == "scroll":  # Infinite-scroll target.
                urls = await scroll_for_more(
                    page, seen
                )  # Scroll down and wait for the next batch.
                if not urls:  # Nothing new arrived.
                    logger.info(
                        "Scrolling complete for '%s' after %d batches.",
                        target,
                        page_number,
                    )  # No more items.
                    break  # Leave the loop.
                page_number += 1  # We're on the next batch now.
                continue  # Go back and download it.
            if not await go_to_next_page(
                page, urls
            ):  # Paginated target: try to move on.
                logger.info(
                    "Pagination complete for '%s' after %d pages.", target, page_number
                )  # No more pages.
                break  # Leave the loop.
            page_number += 1  # We're on the next page now.
            urls = await collect_pdf_urls(page)  # Read the new page's PDF URLs.

        # Retry pass for anything that failed earlier.
        retry = failed_urls(
            connection, target
        )  # All failures recorded for this target.
        if retry:  # Only if there is something to retry.
            logger.info("Retrying %d failed downloads.", len(retry))  # Log how many.
            retry_totals = {
                "downloaded": 0,
                "skipped": 0,
                "failed": 0,
            }  # Separate counters for the retry pass.
            await download_batch(
                context, connection, target, retry, retry_totals
            )  # Try them again.
            totals["downloaded"] += retry_totals[
                "downloaded"
            ]  # Add retry successes to the total.
            totals["failed"] = len(
                failed_urls(connection, target)
            )  # Failures still outstanding after the retry.
            logger.info("Retry done: %s", retry_totals)  # Log the retry result.
    finally:  # Runs on success and on error.
        await context.close()  # Always release the browser context.
    return totals  # Give the summary back to the caller.


def print_summary(
    connection: sqlite3.Connection,
) -> None:  # Log what the database holds.
    rows = connection.execute(  # Count PDFs and total size per target and status.
        "SELECT target, status, COUNT(*), COALESCE(SUM(LENGTH(content)), 0) "  # Columns to report.
        "FROM pdfs GROUP BY target, status ORDER BY target, status"  # Group and order the output.
    ).fetchall()  # Fetch all rows.
    for target, status, count, size in rows:  # One line per group.
        logger.info(
            "SUMMARY %-10s %-7s %6d PDFs %9.1f MB",
            target,
            status,
            count,
            size / 1_048_576,
        )  # Print it.


async def main(
    selected: list[str],
) -> int:  # Run the chosen targets and return an exit code.
    connection = open_database()  # Open the database.
    load_manifest()  # Load the list of already-downloaded URLs (works even if the DB is missing).
    seed_manifest_from_database(
        connection
    )  # Merge in anything the DB knows that the manifest doesn't.
    exit_code = 0  # Assume success.
    async with async_playwright() as playwright_instance:  # Start Playwright.
        browser = await playwright_instance.chromium.launch(  # Launch Chromium.
            headless=HEADLESS,  # False = show the window.
            args=[
                "--start-maximized",
                "--disable-blink-features=AutomationControlled",
            ],  # Open maximized and hide the automation flag.
        )  # End of launch.
        try:  # Make sure the browser is always closed.
            for target in selected:  # Process each requested target in turn.
                try:  # One target failing shouldn't stop the others.
                    totals = await crawl_target(
                        browser, connection, target
                    )  # Crawl it.
                    logger.info("DONE %s: %s", target, totals)  # Log the final totals.
                except (
                    Exception
                ):  # Anything unexpected, including the empty-listing error.
                    logger.exception(
                        "Target '%s' failed.", target
                    )  # Log with the full traceback.
                    exit_code = 1  # Remember that something failed.
        finally:  # Cleanup.
            await browser.close()  # Close Chromium.
            print_summary(connection)  # Show what is in the database.
            connection.close()  # Close the database.
    return exit_code  # 0 if everything worked, 1 otherwise.


if __name__ == "__main__":  # Only run when executed directly.
    command_line_argument = (
        sys.argv[1].lower() if len(sys.argv) > 1 else "all"
    )  # First CLI argument, defaulting to "all".
    if command_line_argument == "all":  # Run everything.
        chosen = ["products", "solutions"]  # Both targets, in order.
    elif command_line_argument in TARGETS:  # A single valid target.
        chosen = [command_line_argument]  # Just that one.
    else:  # Unknown argument.
        sys.exit(
            f"Unknown target '{command_line_argument}'. Use: products | solutions | all"
        )  # Print usage and quit.
    try:  # Allow a clean stop with Ctrl+C.
        sys.exit(
            asyncio.run(main(chosen))
        )  # Run the async main and pass its exit code to the shell.
    except KeyboardInterrupt:  # The user pressed Ctrl+C.
        logger.warning(
            "Interrupted. Everything downloaded so far is already saved; just run again to resume."
        )  # Reassure: each PDF is committed as it finishes.
        sys.exit(130)  # Conventional exit code for Ctrl+C.
