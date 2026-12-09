import asyncio  # Run the asynchronous browser and download tasks.
import hashlib  # Hash URLs and file contents with SHA-256.
import html  # Decode HTML entities found in page source.
import logging  # Print scraper activity to the terminal.
import re  # Sanitize filenames and match PDF URLs.
import sqlite3  # Store scraper state in SQLite.
import urllib.error  # Handle HTTP and URL errors.
import urllib.request  # Stream PDF downloads over HTTP.
from datetime import datetime, timezone  # Create UTC timestamps.
from pathlib import Path  # Work with filesystem paths.
from urllib.parse import (
    quote,
    unquote,
    urlparse,
    urlsplit,
    urlunsplit,
)  # Parse and encode URLs.

from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)  # Import Playwright's timeout error.
from playwright.async_api import (
    async_playwright,
)  # Import the async Playwright entry point.

TARGETS = [  # List every page to scrape.
    {  # Start the products target.
        "name": "products",  # Name stored in the database.
        "url": "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/?type=products",  # Products page.
        "directory": Path("PDFs"),  # Output folder.
    },  # End the products target.
    {  # Start the solutions target.
        "name": "solutions",  # Name stored in the database.
        "url": "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/?type=solutions",  # Solutions page.
        "directory": Path("PDFs"),  # Same output folder as products.
    },  # End the solutions target.
]  # End the target list.

DATABASE_PATH = Path("hikvision.db")  # SQLite database file.
LOG_LEVEL = logging.INFO  # Terminal log level.
PAGE_SIZE = "60"  # Resources requested per page.
BROWSER_TIMEOUT = 60000  # Browser timeout in milliseconds.
DROPDOWN_TIMEOUT = 10000  # How long to wait for a visible page-size dropdown.
DOWNLOAD_TIMEOUT = 90  # Download timeout in seconds.
DOWNLOAD_RETRIES = 4  # Maximum attempts per PDF.
RETRY_DELAY_SECONDS = 2  # Base delay between attempts.
RETRY_NOT_FOUND = False  # Whether to retry 404/410 URLs on later runs.
PAGE_UPDATE_WAIT = 2500  # Wait after the list changes, in milliseconds.
PAGINATION_TIMEOUT = 20000  # Wait for pagination to change, in milliseconds.
NEXT_PAGE_RETRIES = 3  # Attempts for a stuck Next button.
SCROLL_PAUSE_MS = 900  # Pause after each scroll step.
MAX_SCROLL_ROUNDS = 60  # Maximum scroll steps per page.
MAX_LOAD_MORE_CLICKS = 50  # Maximum "load more" clicks per page.
HEADLESS_MODE = False  # Keep Chromium visible.
DOWNLOAD_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"  # Browser user agent.
ITEM_SELECTOR = "a.tech-doc-item"  # One resource entry.
PAGE_SIZE_SELECTOR = "select.number-select"  # Page-size dropdown.
CURRENT_PAGE_SELECTOR = (
    ".pagination-section.show li.active span.current"  # Active page number.
)
NEXT_PAGE_SELECTOR = ".pagination-section.show li span.next"  # Next-page control.

PDF_URL_PATTERN = re.compile(
    r"\.pdf(?:$|[?#])", re.IGNORECASE
)  # Match a URL ending in .pdf.
HTML_PDF_PATTERN = re.compile(
    r"""(?:https?:)?//[^\s"'<>\\()]+?\.pdf(?=[\s"'<>\\()?#&]|$)(?:\?[^\s"'<>\\()]*)?""",
    re.IGNORECASE,
)  # Find PDF URLs in raw source.
SIGNATURE_JS = "() => Array.from(document.querySelectorAll('a.tech-doc-item')).map((l) => (l.getAttribute('href') || '') + '#' + (l.textContent || '').trim().slice(0, 80)).join('|')"  # Fingerprint the visible entries.

SCHEMA = """ -- Database schema.
CREATE TABLE IF NOT EXISTS files ( -- Unique stored files.
    id INTEGER PRIMARY KEY AUTOINCREMENT, -- File id.
    target TEXT NOT NULL, -- Target that stored it.
    filename TEXT NOT NULL, -- Name on disk.
    sha256 TEXT NOT NULL UNIQUE, -- Content hash.
    size_bytes INTEGER NOT NULL, -- File size.
    downloaded_at TEXT NOT NULL, -- Download time.
    UNIQUE (filename) -- No two files share a name.
); -- End files.
CREATE TABLE IF NOT EXISTS pdf_urls ( -- Every discovered URL.
    url TEXT PRIMARY KEY, -- PDF URL.
    target TEXT NOT NULL, -- Source target.
    filename TEXT, -- Assigned filename.
    status TEXT NOT NULL DEFAULT 'pending', -- Current state.
    file_id INTEGER REFERENCES files (id), -- Linked file.
    attempts INTEGER NOT NULL DEFAULT 0, -- Attempt count.
    last_error TEXT, -- Latest error.
    page_number INTEGER, -- Page where seen.
    first_seen_at TEXT NOT NULL, -- First sighting.
    last_seen_at TEXT NOT NULL, -- Latest sighting.
    last_attempt_at TEXT -- Latest attempt.
); -- End pdf_urls.
CREATE INDEX IF NOT EXISTS idx_pdf_urls_status ON pdf_urls (target, status); -- Speed up status queries.
CREATE TABLE IF NOT EXISTS non_pdf_entries ( -- Entries that are not PDFs.
    id INTEGER PRIMARY KEY AUTOINCREMENT, -- Row id.
    target TEXT NOT NULL, -- Source target.
    page_number INTEGER, -- Page number.
    text TEXT, -- Entry text.
    href TEXT NOT NULL, -- Entry link.
    seen_at TEXT NOT NULL, -- Time seen.
    UNIQUE (target, href) -- Store each once.
); -- End non_pdf_entries.
CREATE TABLE IF NOT EXISTS crawl_pages ( -- Pages crawled.
    id INTEGER PRIMARY KEY AUTOINCREMENT, -- Row id.
    run_id INTEGER NOT NULL REFERENCES runs (id), -- Owning run.
    target TEXT NOT NULL, -- Source target.
    page_number INTEGER NOT NULL, -- Page number.
    entries_count INTEGER NOT NULL, -- Entries found.
    pdf_count INTEGER NOT NULL, -- PDFs found.
    crawled_at TEXT NOT NULL -- Crawl time.
); -- End crawl_pages.
CREATE TABLE IF NOT EXISTS runs ( -- Run history.
    id INTEGER PRIMARY KEY AUTOINCREMENT, -- Run id.
    target TEXT NOT NULL, -- Target name.
    started_at TEXT NOT NULL, -- Start time.
    finished_at TEXT, -- End time.
    pages INTEGER DEFAULT 0, -- Pages processed.
    discovered INTEGER DEFAULT 0, -- URLs found.
    downloaded INTEGER DEFAULT 0, -- New downloads.
    duplicates INTEGER DEFAULT 0, -- Duplicate contents.
    skipped INTEGER DEFAULT 0, -- Skipped URLs.
    failed INTEGER DEFAULT 0 -- Failed URLs.
); -- End runs.
"""  # End the schema.

logger = logging.getLogger("hikvision_pdf_scraper")  # Create the logger.


def configure_logging():  # Set up terminal logging.
    logging.basicConfig(
        level=LOG_LEVEL, format="%(asctime)s | %(levelname)s | %(message)s", force=True
    )  # Configure the console handler.


def now():  # Get the current time.
    return datetime.now(timezone.utc).isoformat(
        timespec="seconds"
    )  # Return a UTC ISO string.


def new_totals():  # Build empty counters.
    return {
        "downloaded": 0,
        "skipped": 0,
        "duplicates": 0,
        "failed": 0,
        "pages": 0,
        "pdf_urls": 0,
    }  # Return zeroed totals.


def sanitize_filename(filename):  # Make a safe filename stem.
    cleaned = re.sub(r"[^a-z0-9]+", "_", filename.lower()).strip(
        "_"
    )  # Lowercase and replace unsafe characters.
    return cleaned or "document"  # Fall back if empty.


def extract_pdf_filename(pdf_url):  # Get a filename from a URL.
    stem = Path(
        unquote(urlparse(pdf_url).path)
    ).stem  # Decode the path and take the stem.
    return f"{sanitize_filename(stem)}.pdf"  # Return the safe filename.


def generate_unique_filename(filename, pdf_url):  # Resolve name collisions.
    url_hash = hashlib.sha256(pdf_url.encode("utf-8")).hexdigest()[
        :10
    ]  # Make a stable short hash.
    return f"{Path(filename).stem}_{url_hash}.pdf"  # Append the hash.


def make_safe_url(pdf_url):  # Encode characters urllib cannot send.
    parts = urlsplit(pdf_url)  # Split the URL.
    safe_path = quote(parts.path, safe="/%:@,+~!$&'()*;=")  # Encode the path.
    safe_query = quote(parts.query, safe="/%:@,+~!$&'()*;=?")  # Encode the query.
    return urlunsplit(
        (parts.scheme, parts.netloc, safe_path, safe_query, "")
    )  # Rebuild the URL.


def directory_for(target_name):  # Find a target's folder.
    return next(
        target["directory"] for target in TARGETS if target["name"] == target_name
    )  # Return the matching folder.


def open_database(path=None):  # Open the database.
    connection = sqlite3.connect(path or DATABASE_PATH)  # Connect to SQLite.
    connection.row_factory = sqlite3.Row  # Allow access by column name.
    connection.execute("PRAGMA foreign_keys = ON")  # Enforce foreign keys.
    connection.executescript(SCHEMA)  # Create missing tables.
    connection.commit()  # Save the schema.
    return connection  # Return the connection.


def start_run(connection, target_name):  # Record a run start.
    cursor = connection.execute(
        "INSERT INTO runs (target, started_at) VALUES (?, ?)", (target_name, now())
    )  # Insert the run.
    connection.commit()  # Save it.
    return cursor.lastrowid  # Return the run id.


def finish_run(connection, run_id, totals):  # Record a run end.
    values = (
        now(),
        totals["pages"],
        totals["pdf_urls"],
        totals["downloaded"],
        totals["duplicates"],
        totals["skipped"],
        totals["failed"],
        run_id,
    )  # Collect the values.
    connection.execute(
        "UPDATE runs SET finished_at = ?, pages = ?, discovered = ?, downloaded = ?, duplicates = ?, skipped = ?, failed = ? WHERE id = ?",
        values,
    )  # Update the run.
    connection.commit()  # Save it.


def register_url(
    connection, pdf_url, target_name, page_number
):  # Insert or refresh a URL.
    sql = "INSERT INTO pdf_urls (url, target, page_number, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT (url) DO UPDATE SET last_seen_at = excluded.last_seen_at, page_number = excluded.page_number"  # Define the upsert.
    connection.execute(
        sql, (pdf_url, target_name, page_number, now(), now())
    )  # Run the upsert.


def get_url_row(connection, pdf_url):  # Look up a URL.
    return connection.execute(
        "SELECT * FROM pdf_urls WHERE url = ?", (pdf_url,)
    ).fetchone()  # Return its row.


def update_url(connection, pdf_url, **fields):  # Update URL columns.
    assignments = ", ".join(
        f"{column} = ?" for column in fields
    )  # Build the SET clause.
    connection.execute(
        f"UPDATE pdf_urls SET {assignments} WHERE url = ?", (*fields.values(), pdf_url)
    )  # Apply the update.
    connection.commit()  # Save it.


def find_file_by_hash(connection, sha256):  # Look up a file by content.
    return connection.execute(
        "SELECT * FROM files WHERE sha256 = ?", (sha256,)
    ).fetchone()  # Return its row.


def insert_file(
    connection, target_name, filename, sha256, size_bytes
):  # Record a stored file.
    sql = "INSERT INTO files (target, filename, sha256, size_bytes, downloaded_at) VALUES (?, ?, ?, ?, ?)"  # Define the insert.
    return connection.execute(
        sql, (target_name, filename, sha256, size_bytes, now())
    ).lastrowid  # Insert and return the id.


def choose_filename(connection, pdf_url):  # Pick a stable filename.
    plain = extract_pdf_filename(pdf_url)  # Build the plain name.
    used_by_file = connection.execute(
        "SELECT 1 FROM files WHERE filename = ?", (plain,)
    ).fetchone()  # Check stored files.
    used_by_url = connection.execute(
        "SELECT 1 FROM pdf_urls WHERE filename = ? AND url <> ?", (plain, pdf_url)
    ).fetchone()  # Check other URLs.
    return (
        generate_unique_filename(plain, pdf_url)
        if (used_by_file or used_by_url)
        else plain
    )  # Hash only when taken.


def remove_partial_files():  # Clean up interrupted downloads.
    for target in TARGETS:  # Visit each target.
        for partial_path in target["directory"].glob("*.part"):  # Find partial files.
            partial_path.unlink(missing_ok=True)  # Delete each one.


def register_browser_diagnostics(page):  # Attach browser event logging.
    def on_console(message):  # Handle console messages.
        text = message.text  # Read the text.
        if (
            "was preloaded using link preload" in text
            or "iFrameSizer" in text
            or text.startswith("pageCount")
        ):  # Detect harmless noise.
            return  # Ignore it.
        logger.debug(
            "Browser console [%s]: %s", message.type, text
        )  # Log other messages.

    def on_response(response):  # Handle HTTP responses.
        if (
            response.status >= 400 and "assets.hikvision.com" in response.url
        ):  # Detect asset errors.
            logger.warning(
                "HTTP response %s: %s", response.status, response.url
            )  # Log them.

    page.on("console", on_console)  # Attach the console handler.
    page.on(
        "pageerror", lambda error: logger.debug("Browser JavaScript error: %s", error)
    )  # Log page errors.
    page.on("response", on_response)  # Attach the response handler.


async def save_debug_snapshot(page, target):  # Capture a page that showed no entries.
    try:  # Never let diagnostics stop the scraper.
        Path(f"debug_{target['name']}.html").write_text(
            await page.content(), encoding="utf-8"
        )  # Save the rendered HTML.
        await page.screenshot(
            path=f"debug_{target['name']}.png", full_page=True
        )  # Save a screenshot.
        for frame in page.frames:  # Check every frame, including iframes.
            logger.info(
                "Frame: %s | entries: %s",
                frame.url,
                await frame.locator(ITEM_SELECTOR).count(),
            )  # Log its entry count.
    except Exception as error:  # Catch any diagnostic failure.
        logger.warning("Could not save the debug snapshot: %s", error)  # Report it.


async def wait_for_javascript_rendering(page, target):  # Open a target page.
    logger.info("Navigating to: %s", target["url"])  # Log the URL.
    response = await page.goto(
        target["url"], wait_until="domcontentloaded", timeout=BROWSER_TIMEOUT
    )  # Navigate.
    logger.info(
        "Navigation HTTP status: %s", response.status if response else "Unavailable"
    )  # Log the status.
    try:  # Wait for loading.
        await page.wait_for_load_state(
            "load", timeout=BROWSER_TIMEOUT
        )  # Wait for the load event.
    except PlaywrightTimeoutError:  # Handle a slow page.
        logger.warning("Page load event timed out; continuing.")  # Log and continue.
    try:  # Wait for the resource list.
        await page.wait_for_selector(
            ITEM_SELECTOR, state="attached", timeout=BROWSER_TIMEOUT
        )  # Wait for an entry.
    except PlaywrightTimeoutError:  # No entries appeared.
        logger.warning(
            "Resource entries were not detected before the timeout."
        )  # Log it.
        await save_debug_snapshot(page, target)  # Capture the page for inspection.
    logger.info("Page title: %s", await page.title())  # Log the title.


async def change_page_size(page, requested_page_size):  # Set entries per page.
    logger.info("Changing page size to %s.", requested_page_size)  # Log the request.
    dropdown = page.locator(PAGE_SIZE_SELECTOR).first  # Find the dropdown.
    try:  # Check that it is usable.
        await dropdown.wait_for(
            state="visible", timeout=DROPDOWN_TIMEOUT
        )  # Require visibility, not just presence.
    except PlaywrightTimeoutError:  # Missing or hidden.
        logger.warning(
            "Page-size dropdown is missing or hidden; using the default size."
        )  # Log it.
        return False  # Continue without changing.
    options = await dropdown.locator("option").evaluate_all(
        "(options) => options.map((o) => o.value)"
    )  # Read the options.
    if requested_page_size not in options:  # Validate the request.
        logger.warning(
            "Page size %s is unavailable (options: %s).", requested_page_size, options
        )  # Log it.
        return False  # Continue without changing.
    await dropdown.select_option(
        value=requested_page_size, timeout=BROWSER_TIMEOUT
    )  # Select the size.
    await page.wait_for_timeout(PAGE_UPDATE_WAIT)  # Let the list refresh.
    logger.info(
        "Resource entries after page-size change: %s",
        await page.locator(ITEM_SELECTOR).count(),
    )  # Log the count.
    return True  # Report success.


async def scroll_to_bottom(page):  # Trigger lazy loading.
    stable_rounds = 0  # Count rounds without growth.
    for _ in range(MAX_SCROLL_ROUNDS):  # Limit the scrolling.
        before = await page.evaluate(
            "document.documentElement.scrollHeight"
        )  # Read the height.
        await page.evaluate(
            "window.scrollTo(0, document.documentElement.scrollHeight)"
        )  # Scroll down.
        await page.wait_for_timeout(SCROLL_PAUSE_MS)  # Wait for content.
        after = await page.evaluate(
            "document.documentElement.scrollHeight"
        )  # Read the new height.
        stable_rounds = (
            stable_rounds + 1 if after == before else 0
        )  # Update the counter.
        if stable_rounds >= 2:  # Reached the bottom.
            break  # Stop scrolling.


async def click_load_more(page):  # Expand "load more" lists.
    button = page.get_by_role(
        "button", name=re.compile(r"^\s*(load|view|show)\s+more\s*$", re.IGNORECASE)
    )  # Locate the button.
    for click_number in range(MAX_LOAD_MORE_CLICKS):  # Limit the clicks.
        if (
            await button.count() == 0 or not await button.first.is_visible()
        ):  # No visible button.
            break  # Stop clicking.
        await button.first.click(timeout=BROWSER_TIMEOUT)  # Click it.
        logger.info(
            "Clicked a 'load more' button (%s).", click_number + 1
        )  # Log progress.
        await page.wait_for_timeout(PAGE_UPDATE_WAIT)  # Wait for content.
        await scroll_to_bottom(page)  # Scroll again.


async def extract_pdf_urls(page):  # Collect PDF URLs.
    hrefs = await page.locator("a[href]").evaluate_all(
        "(links) => links.map((link) => link.href)"
    )  # Read all links.
    anchor_urls = [
        url for url in hrefs if PDF_URL_PATTERN.search(url)
    ]  # Keep PDF links.
    source = (
        html.unescape(await page.content()).replace("\\u002F", "/").replace("\\/", "/")
    )  # Normalize the page source.
    source_urls = [
        ("https:" + url if url.startswith("//") else url)
        for url in HTML_PDF_PATTERN.findall(source)
    ]  # Scan the source.
    unique_urls = list(
        dict.fromkeys(anchor_urls + source_urls)
    )  # Deduplicate in order.
    logger.info(
        "Found %s unique PDF URLs on this page (%s anchors, %s from source).",
        len(unique_urls),
        len(anchor_urls),
        len(source_urls),
    )  # Log counts.
    for pdf_url in unique_urls:  # Visit each URL.
        logger.debug("Discovered PDF URL: %s", pdf_url)  # Log it in debug mode.
    return unique_urls  # Return the list.


async def read_entries(page):  # Read visible entries.
    script = "(links) => links.map((l) => ({ href: l.href || '', text: (l.textContent || '').trim().slice(0, 100) }))"  # Extract link and text.
    return await page.locator(ITEM_SELECTOR).evaluate_all(script)  # Return the entries.


def save_non_pdf_entries(
    connection, target_name, page_number, entries
):  # Store non-PDF entries.
    sql = "INSERT OR IGNORE INTO non_pdf_entries (target, page_number, text, href, seen_at) VALUES (?, ?, ?, ?, ?)"  # Define the insert.
    for entry in entries:  # Visit each entry.
        connection.execute(
            sql, (target_name, page_number, entry["text"], entry["href"], now())
        )  # Save it once.
    connection.commit()  # Commit the rows.


async def get_current_page_number(page):  # Read the active page.
    locator = page.locator(CURRENT_PAGE_SELECTOR).first  # Find the page number.
    if await locator.count() == 0:  # No pagination.
        return None  # Number unavailable.
    text = (await locator.inner_text()).strip()  # Read the text.
    return int(text) if text.isdigit() else None  # Convert to a number.


async def go_to_next_page(page):  # Advance pagination.
    next_button = page.locator(NEXT_PAGE_SELECTOR).last  # Find the Next control.
    if await next_button.count() == 0:  # No control exists.
        logger.info(
            "Next-page control was not found; pagination is complete."
        )  # Log it.
        return False  # Stop.
    item_class = (
        await next_button.locator("xpath=..").get_attribute("class")
    ) or ""  # Read the parent class.
    if "disabled" in item_class.split():  # Final page.
        logger.info("Next-page control is disabled; reached the final page.")  # Log it.
        return False  # Stop.
    previous_number = await get_current_page_number(page)  # Remember the page.
    previous_signature = await page.evaluate(SIGNATURE_JS)  # Remember the entries.
    logger.info(
        "Moving from page %s to the next page.", previous_number
    )  # Log the move.
    changed_js = "(previous) => { const a = document.querySelector('.pagination-section.show li.active span.current'); return a !== null && a.textContent.trim() !== String(previous); }"  # Detect a new page number.
    for attempt in range(1, NEXT_PAGE_RETRIES + 1):  # Retry stuck clicks.
        await next_button.click(timeout=BROWSER_TIMEOUT)  # Click Next.
        try:  # Wait for the change.
            await page.wait_for_function(
                changed_js, arg=previous_number, timeout=PAGINATION_TIMEOUT
            )  # Wait for the number.
            break  # The page changed.
        except PlaywrightTimeoutError:  # No change yet.
            logger.warning(
                "Page number did not change (attempt %s/%s).",
                attempt,
                NEXT_PAGE_RETRIES,
            )  # Log it.
    else:  # Every attempt failed.
        return False  # Avoid repeating the page.
    if previous_signature:  # Only compare non-empty lists.
        try:  # Wait for new entries.
            await page.wait_for_function(
                "(previous) => (" + SIGNATURE_JS + ")() !== previous",
                arg=previous_signature,
                timeout=PAGINATION_TIMEOUT,
            )  # Compare entries.
        except PlaywrightTimeoutError:  # List unchanged.
            logger.warning(
                "The resource list did not change before timeout."
            )  # Log it.
    await page.wait_for_timeout(PAGE_UPDATE_WAIT)  # Finish rendering.
    logger.info(
        "Now displaying page %s.", await get_current_page_number(page)
    )  # Log the new page.
    return True  # Next page is ready.


def stream_pdf_to_temporary_file(
    pdf_url, temporary_path
):  # Download one PDF (blocking).
    headers = {
        "User-Agent": DOWNLOAD_USER_AGENT,
        "Accept": "application/pdf,application/octet-stream,*/*",
        "Referer": "https://www.hikvision.com/",
    }  # Browser-like headers.
    request = urllib.request.Request(
        make_safe_url(pdf_url), headers=headers
    )  # Build the request.
    with urllib.request.urlopen(
        request, timeout=DOWNLOAD_TIMEOUT
    ) as response:  # Open the response.
        length = response.headers.get("Content-Length")  # Read the declared size.
        expected = (
            int(length) if length and length.isdigit() else None
        )  # Parse the size.
        size = 0  # Count bytes received.
        first_chunk = b""  # Hold the file header.
        content_hash = hashlib.sha256()  # Start the hash.
        with temporary_path.open("wb") as output:  # Open the temporary file.
            while chunk := response.read(262144):  # Read 256 KiB at a time.
                first_chunk = first_chunk or chunk[:1024]  # Keep the first bytes.
                output.write(chunk)  # Write to disk.
                content_hash.update(chunk)  # Update the hash.
                size += len(chunk)  # Update the size.
    if b"%PDF-" not in first_chunk:  # Check the PDF signature.
        raise ValueError(
            "The server response does not contain a valid PDF signature."
        )  # Reject non-PDFs.
    if expected is not None and size != expected:  # Check completeness.
        raise IOError(
            f"Incomplete download: expected {expected} bytes but received {size} bytes."
        )  # Reject partial files.
    return size, content_hash.hexdigest()  # Return size and hash.


def hash_existing_file(file_path):  # Hash a file already on disk.
    content_hash = hashlib.sha256()  # Start the hash.
    with file_path.open("rb") as existing:  # Open the file.
        for block in iter(lambda: existing.read(1048576), b""):  # Read 1 MiB blocks.
            content_hash.update(block)  # Update the hash.
    return file_path.stat().st_size, content_hash.hexdigest()  # Return size and hash.


async def download_pdf(pdf_url, temporary_path):  # Download with retries.
    last_error = None  # Remember the latest error.
    for attempt in range(1, DOWNLOAD_RETRIES + 1):  # Try several times.
        logger.info(
            "Downloading PDF (attempt %s/%s): %s", attempt, DOWNLOAD_RETRIES, pdf_url
        )  # Log the attempt.
        temporary_path.unlink(missing_ok=True)  # Remove old partial data.
        try:  # Attempt the download.
            size, sha256 = await asyncio.to_thread(
                stream_pdf_to_temporary_file, pdf_url, temporary_path
            )  # Download in a thread.
            return "ok", size, sha256, None  # Success.
        except urllib.error.HTTPError as error:  # HTTP status error.
            last_error = f"HTTP {error.code}"  # Store it.
            logger.warning(
                "HTTP %s for %s (attempt %s).", error.code, pdf_url, attempt
            )  # Log it.
            if error.code in (404, 410):  # File is gone.
                temporary_path.unlink(missing_ok=True)  # Remove partial data.
                return "not_found", 0, None, last_error  # Do not retry.
            if 400 <= error.code < 500 and error.code not in (
                408,
                429,
            ):  # Permanent client error.
                break  # Give up.
        except (OSError, ValueError) as error:  # Network, timeout or validation error.
            last_error = str(error)  # Store it.
            logger.warning(
                "Download attempt %s failed for %s: %s", attempt, pdf_url, error
            )  # Log it.
        except Exception as error:  # Unexpected error.
            last_error = repr(error)  # Store it.
            logger.exception(
                "Unexpected download error for %s", pdf_url
            )  # Log the traceback.
            break  # Give up.
        if attempt < DOWNLOAD_RETRIES:  # More attempts remain.
            await asyncio.sleep(RETRY_DELAY_SECONDS * attempt)  # Back off.
    temporary_path.unlink(missing_ok=True)  # Remove partial data.
    logger.error("All download attempts failed: %s", pdf_url)  # Log the failure.
    return "failed", 0, None, last_error  # Report failure.


async def process_pdf(
    connection, target_name, pdf_url, page_number
):  # Handle one PDF URL.
    register_url(connection, pdf_url, target_name, page_number)  # Record the sighting.
    row = get_url_row(connection, pdf_url)  # Load its state.
    if (
        row["status"] in ("downloaded", "duplicate") and row["file_id"] is not None
    ):  # Already finished.
        stored = connection.execute(
            "SELECT * FROM files WHERE id = ?", (row["file_id"],)
        ).fetchone()  # Load the file row.
        if (
            stored and (directory_for(stored["target"]) / stored["filename"]).exists()
        ):  # File is still present.
            connection.commit()  # Save the sighting.
            logger.info(
                "Already stored, skipping: %s", stored["filename"]
            )  # Log the skip.
            return "skipped"  # Skip it.
        logger.warning(
            "Stored file is missing; downloading again: %s", pdf_url
        )  # File vanished.
    if row["status"] == "not_found" and not RETRY_NOT_FOUND:  # Known missing URL.
        connection.commit()  # Save the sighting.
        return "skipped"  # Skip it.
    filename = row["filename"] or choose_filename(
        connection, pdf_url
    )  # Resolve the filename.
    destination = directory_for(target_name) / filename  # Build the final path.
    temporary = destination.with_name(
        destination.name + ".part"
    )  # Build the temporary path.
    adopted = (
        destination.exists() and destination.stat().st_size > 0
    )  # Check for an existing file.
    update_url(
        connection,
        pdf_url,
        filename=filename,
        attempts=row["attempts"] + 1,
        last_attempt_at=now(),
    )  # Count the attempt.
    if adopted:  # File already on disk.
        logger.info(
            "Found existing file on disk, registering it: %s", filename
        )  # Log it.
        size, sha256 = await asyncio.to_thread(
            hash_existing_file, destination
        )  # Hash it.
    else:  # File must be downloaded.
        outcome, size, sha256, error = await download_pdf(
            pdf_url, temporary
        )  # Download it.
        if outcome != "ok":  # Download failed.
            status = (
                "not_found" if outcome == "not_found" else "failed"
            )  # Choose the status.
            update_url(connection, pdf_url, status=status, last_error=error)  # Save it.
            return "failed"  # Report failure.
    existing = find_file_by_hash(connection, sha256)  # Look for identical content.
    if existing and existing["filename"] != filename:  # Duplicate under another name.
        if not adopted:  # Only remove a new copy.
            temporary.unlink(missing_ok=True)  # Delete it.
        update_url(
            connection,
            pdf_url,
            status="duplicate",
            file_id=existing["id"],
            filename=existing["filename"],
            last_error=None,
        )  # Link to the original.
        logger.info(
            "Duplicate content, already stored as %s: %s", existing["filename"], pdf_url
        )  # Log it.
        return "skipped" if adopted else "duplicate"  # Report the outcome.
    if not adopted:  # New download.
        temporary.replace(destination)  # Move it into place.
    file_id = (
        existing["id"]
        if existing
        else insert_file(connection, target_name, filename, sha256, size)
    )  # Get the file id.
    update_url(
        connection, pdf_url, status="downloaded", file_id=file_id, last_error=None
    )  # Mark it downloaded.
    logger.info("Stored %s (%s bytes).", filename, size)  # Log success.
    return "skipped" if adopted else "downloaded"  # Report the outcome.


async def crawl_all_pages(
    page, connection, target, totals, run_id
):  # Crawl one target.
    counter_keys = {
        "downloaded": "downloaded",
        "skipped": "skipped",
        "duplicate": "duplicates",
        "failed": "failed",
    }  # Map results to counters.
    while True:  # Loop through pages.
        totals["pages"] += 1  # Count the page.
        page_number = (
            await get_current_page_number(page) or totals["pages"]
        )  # Label the page.
        logger.info(
            "========== Processing %s page %s ==========", target["name"], page_number
        )  # Log the start.
        await scroll_to_bottom(page)  # Load lazy content.
        await click_load_more(page)  # Expand the list.
        pdf_urls = await extract_pdf_urls(page)  # Collect PDFs.
        entries = await read_entries(page)  # Collect entries.
        non_pdfs = [
            entry for entry in entries if not PDF_URL_PATTERN.search(entry["href"])
        ]  # Filter non-PDFs.
        save_non_pdf_entries(
            connection, target["name"], page_number, non_pdfs
        )  # Store them.
        sql = "INSERT INTO crawl_pages (run_id, target, page_number, entries_count, pdf_count, crawled_at) VALUES (?, ?, ?, ?, ?, ?)"  # Define the insert.
        connection.execute(
            sql,
            (run_id, target["name"], page_number, len(entries), len(pdf_urls), now()),
        )  # Record the page.
        connection.commit()  # Save it.
        totals["pdf_urls"] += len(pdf_urls)  # Count the URLs.
        for pdf_url in pdf_urls:  # Visit each PDF.
            result = await process_pdf(
                connection, target["name"], pdf_url, page_number
            )  # Process it.
            totals[counter_keys[result]] += 1  # Count the result.
        logger.info(
            "Finished page %s. Totals: %s", page_number, totals
        )  # Log progress.
        await page.evaluate("window.scrollTo(0, 0)")  # Return to the top.
        if not await go_to_next_page(page):  # No further pages.
            break  # Finish the target.


def print_summary(connection):  # Show database totals.
    for row in connection.execute(
        "SELECT target, status, COUNT(*) AS n FROM pdf_urls GROUP BY target, status ORDER BY target, status"
    ):  # Count by status.
        logger.info(
            "Summary | %-10s | %-10s | %s URLs", row["target"], row["status"], row["n"]
        )  # Log each count.
    total = connection.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS size FROM files"
    ).fetchone()  # Total the files.
    logger.info(
        "Summary | %s unique files, %.1f MB on disk",
        total["n"],
        total["size"] / 1048576,
    )  # Log the totals.


async def main():  # Run the whole scraper.
    configure_logging()  # Set up logging.
    for target in TARGETS:  # Visit each target.
        target["directory"].mkdir(parents=True, exist_ok=True)  # Create its folder.
    remove_partial_files()  # Clean up old partial files.
    connection = open_database()  # Open SQLite.
    logger.info(
        "Starting Hikvision PDF scraper (database: %s).", DATABASE_PATH.resolve()
    )  # Log startup.
    async with async_playwright() as playwright:  # Start Playwright.
        browser = await playwright.chromium.launch(
            headless=HEADLESS_MODE, args=["--start-maximized"]
        )  # Launch Chromium.
        context = await browser.new_context(
            viewport=None, accept_downloads=True, locale="en-US"
        )  # Create a context.
        page = await context.new_page()  # Open a tab.
        page.set_default_timeout(BROWSER_TIMEOUT)  # Set the default timeout.
        register_browser_diagnostics(page)  # Enable diagnostics.
        try:  # Guarantee cleanup.
            for target in TARGETS:  # Process each target.
                run_id = start_run(connection, target["name"])  # Record the run.
                totals = new_totals()  # Reset counters.
                try:  # Isolate target failures.
                    await wait_for_javascript_rendering(page, target)  # Load the page.
                    await change_page_size(page, PAGE_SIZE)  # Set the page size.
                    await crawl_all_pages(
                        page, connection, target, totals, run_id
                    )  # Crawl it.
                except Exception:  # Target failed.
                    logger.exception(
                        "An unexpected error occurred while scraping %s.",
                        target["name"],
                    )  # Log it.
                finally:  # Always run.
                    finish_run(
                        connection, run_id, totals
                    )  # Save totals, even partial ones.
            print_summary(connection)  # Show results.
            logger.info("Hikvision PDF scraper completed.")  # Log completion.
        finally:  # Release resources.
            await context.close()  # Close the context.
            await browser.close()  # Close Chromium.
            connection.close()  # Close the database.
            logger.info("Browser and database closed.")  # Log shutdown.


if __name__ == "__main__":  # Run only when executed directly.
    asyncio.run(main())  # Start the scraper.
