# Import asyncio to run browser automation and asynchronous download tasks.
import asyncio  # Provide asynchronous execution support.

# Import hashlib to hash URLs (filename suffixes) and file contents (duplicate detection).
import hashlib  # Provide SHA-256 hashing.

# Import html to decode HTML entities such as &amp; found in page source.
import html  # Provide HTML entity decoding.

# Import logging to print scraper activity to the terminal only.
import logging  # Provide application logging.

# Import re to sanitize filenames and match PDF URLs.
import re  # Provide regular-expression support.

# Import sqlite3 for the persistent database.
import sqlite3  # Provide the SQLite database engine.

# Import urllib error utilities for HTTP failure handling.
import urllib.error  # Provide HTTP error classes.

# Import urllib request utilities for streamed HTTP downloads.
import urllib.request  # Provide standard-library HTTP requests.

# Import datetime helpers for UTC timestamps stored in the database.
from datetime import datetime, timezone  # Provide timestamp support.

# Import Path for filesystem operations.
from pathlib import Path  # Provide filesystem path handling.

# Import URL helpers for filename extraction and safe URL encoding.
from urllib.parse import (
    quote,
    unquote,
    urlparse,
    urlsplit,
    urlunsplit,
)  # Provide URL parsing.

# Import Playwright's asynchronous API and timeout exception.
from playwright.async_api import (  # Begin the Playwright import list.
    async_playwright,  # Import the async Playwright entry point.
    TimeoutError as PlaywrightTimeoutError,  # Import the timeout exception under a clear name.
)  # Provide browser automation.

# Define every Hikvision resource-center page to scrape, with its own output folder.
TARGETS = [  # Begin the list of scrape targets.
    {  # Begin the products target.
        "name": "products",  # Short name stored in the database.
        "url": "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/?type=products",  # Products page URL.
        "directory": Path("PDFs"),  # Keep the existing output folder.
    },  # End the products target.
    {  # Begin the solutions target.
        "name": "solutions",  # Short name stored in the database.
        "url": "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/?type=solutions",  # Solutions page URL.
        "directory": Path(
            "PDFs"
        ),  # Save solutions PDFs in the same folder as products.
    },  # End the solutions target.
]  # End the target list.

# Set the SQLite database file that stores all scraper state.
DATABASE_PATH = Path("hikvision.db")  # Set the database path.
# Set the terminal log level (use logging.DEBUG for every discovered URL).
LOG_LEVEL = logging.INFO  # Set the log verbosity.
# Set the number of resources requested per page.
PAGE_SIZE = "60"  # Request 60 resources per page.
# Set the browser operation timeout in milliseconds.
BROWSER_TIMEOUT = 60000  # Set the browser timeout.
# Set the timeout for each individual HTTP download in seconds.
DOWNLOAD_TIMEOUT = 90  # Set the per-download timeout.
# Set the maximum number of attempts for each PDF.
DOWNLOAD_RETRIES = 4  # Retry failed downloads up to four times.
# Set the delay between retry attempts in seconds.
RETRY_DELAY_SECONDS = 2  # Wait before retrying a failed download.
# Choose whether URLs that returned 404/410 earlier are tried again on later runs.
RETRY_NOT_FOUND = False  # Skip known-missing URLs by default.
# Set the delay after changing the page size or page in milliseconds.
PAGE_UPDATE_WAIT = 2500  # Allow the resource list to refresh.
# Set the maximum time to wait for pagination content to change.
PAGINATION_TIMEOUT = 20000  # Set the pagination update timeout.
# Set how many times the Next button is clicked when the page number does not change.
NEXT_PAGE_RETRIES = 3  # Retry a stuck Next click up to three times.
# Set the pause between scroll steps in milliseconds.
SCROLL_PAUSE_MS = 900  # Give lazy-loaded content time to appear after each scroll.
# Set the maximum number of scroll steps per page.
MAX_SCROLL_ROUNDS = 60  # Prevent endless scrolling on infinite pages.
# Set the maximum number of "load more" clicks per page.
MAX_LOAD_MORE_CLICKS = 50  # Prevent endless clicking on a "load more" button.
# Keep Chromium visible while scraping (also helps with the site's bot challenge).
HEADLESS_MODE = False  # Disable headless browser mode.
# Set the user agent used for direct PDF downloads.
DOWNLOAD_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"  # Identify as a normal browser.
# Define the CSS selector for one resource entry.
ITEM_SELECTOR = "a.tech-doc-item"  # Locate resource entries.
# Define the CSS selector for the page-size dropdown.
PAGE_SIZE_SELECTOR = "select.number-select"  # Locate the page-size select.
# Define the CSS selector for the current active page number.
CURRENT_PAGE_SELECTOR = (
    ".pagination-section.show li.active span.current"  # Locate the active page.
)
# Define the CSS selector for the next-page control.
NEXT_PAGE_SELECTOR = (
    ".pagination-section.show li span.next"  # Locate the next-page control.
)

# Define a pattern that recognises a URL ending in .pdf (optionally followed by ? or #).
PDF_URL_PATTERN = re.compile(r"\.pdf(?:$|[?#])", re.IGNORECASE)  # Match PDF URLs.
# Define a pattern that finds PDF URLs anywhere inside raw page source (data attributes, inline JSON, scripts).
HTML_PDF_PATTERN = re.compile(  # Begin the source-scanning pattern.
    r"""(?:https?:)?//[^\s"'<>\\()]+?\.pdf(?=[\s"'<>\\()?#&]|$)(?:\?[^\s"'<>\\()]*)?""",  # Match absolute or protocol-relative PDF URLs.
    re.IGNORECASE,  # Ignore case so .PDF is matched too.
)  # End the pattern definition.
# Define JavaScript that builds a signature of the resource entries currently displayed (all types, not only PDFs).
SIGNATURE_JS = "() => Array.from(document.querySelectorAll('a.tech-doc-item')).map((l) => (l.getAttribute('href') || '') + '#' + (l.textContent || '').trim().slice(0, 80)).join('|')"  # Signature builder.

# Define the database schema (created automatically on first run).
SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    size_bytes INTEGER NOT NULL,
    downloaded_at TEXT NOT NULL,
    UNIQUE (filename)
);
CREATE TABLE IF NOT EXISTS pdf_urls (
    url TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    filename TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    file_id INTEGER REFERENCES files (id),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    page_number INTEGER,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_attempt_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pdf_urls_status ON pdf_urls (target, status);
CREATE TABLE IF NOT EXISTS non_pdf_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    page_number INTEGER,
    text TEXT,
    href TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    UNIQUE (target, href)
);
CREATE TABLE IF NOT EXISTS crawl_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs (id),
    target TEXT NOT NULL,
    page_number INTEGER NOT NULL,
    entries_count INTEGER NOT NULL,
    pdf_count INTEGER NOT NULL,
    crawled_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    pages INTEGER DEFAULT 0,
    discovered INTEGER DEFAULT 0,
    downloaded INTEGER DEFAULT 0,
    duplicates INTEGER DEFAULT 0,
    skipped INTEGER DEFAULT 0,
    failed INTEGER DEFAULT 0
);
"""  # End the schema.

# Create the application logger.
logger = logging.getLogger("hikvision_pdf_scraper")  # Initialize the logger.


# Configure terminal-only logging (no log files are written).
def configure_logging():  # Define the logging setup function.
    # Configure logging to write to the terminal only.
    logging.basicConfig(
        level=LOG_LEVEL, format="%(asctime)s | %(levelname)s | %(message)s", force=True
    )  # Set up the console handler.


# Return the current UTC time as an ISO string for database columns.
def now():  # Define the timestamp helper.
    # Format the current UTC time to the second.
    return datetime.now(timezone.utc).isoformat(
        timespec="seconds"
    )  # Return the timestamp.


# Convert an arbitrary filename into the required safe format.
def sanitize_filename(filename):  # Define the filename sanitization function.
    # Convert the filename to lowercase.
    sanitized_filename = filename.lower()  # Normalize filename case.
    # Replace all characters other than lowercase letters and digits with underscores.
    sanitized_filename = re.sub(
        r"[^a-z0-9]+", "_", sanitized_filename
    )  # Replace unsupported characters.
    # Collapse consecutive underscores into one underscore.
    sanitized_filename = re.sub(
        r"_+", "_", sanitized_filename
    )  # Remove repeated underscores.
    # Remove underscores from the beginning and end.
    sanitized_filename = sanitized_filename.strip("_")  # Trim surrounding underscores.
    # Return a fallback name if the result is empty.
    return sanitized_filename or "document"  # Return a safe filename stem.


# Extract a safe PDF filename from a URL.
def extract_pdf_filename(pdf_url):  # Define the filename extraction function.
    # Parse the supplied PDF URL.
    parsed_url = urlparse(pdf_url)  # Parse the URL.
    # Decode encoded characters in the URL path.
    decoded_path = unquote(parsed_url.path)  # Decode the URL path.
    # Extract the filename without its extension.
    original_filename = Path(decoded_path).stem  # Extract the filename stem.
    # Sanitize the filename stem.
    safe_filename = sanitize_filename(original_filename)  # Sanitize the filename.
    # Return the sanitized filename with its PDF extension.
    return f"{safe_filename}.pdf"  # Return the final filename.


# Add a stable hash to a filename when different URLs have the same filename.
def generate_unique_filename(filename, pdf_url):  # Define the unique filename function.
    # Extract the filename stem.
    filename_stem = Path(filename).stem  # Get the filename stem.
    # Calculate a short SHA-256 hash from the URL.
    url_hash = hashlib.sha256(pdf_url.encode("utf-8")).hexdigest()[
        :10
    ]  # Generate a stable URL hash.
    # Return the filename with the hash suffix.
    return f"{filename_stem}_{url_hash}.pdf"  # Return the unique filename.


# Percent-encode characters (spaces, non-ASCII) that urllib cannot send, keeping existing %XX escapes.
def make_safe_url(pdf_url):  # Define the URL-encoding function.
    # Split the URL into its components.
    parts = urlsplit(pdf_url)  # Split the URL.
    # Encode the path while preserving characters that are already valid.
    safe_path = quote(parts.path, safe="/%:@,+~!$&'()*;=")  # Encode the path.
    # Encode the query string in the same way.
    safe_query = quote(parts.query, safe="/%:@,+~!$&'()*;=?")  # Encode the query.
    # Rebuild and return the URL.
    return urlunsplit(
        (parts.scheme, parts.netloc, safe_path, safe_query, "")
    )  # Return the safe URL.


# Look up a target's output directory by its name.
def directory_for(target_name):  # Define the directory lookup.
    # Find the matching target and return its directory.
    return next(
        target["directory"] for target in TARGETS if target["name"] == target_name
    )  # Return the directory.


# Open the SQLite database and create the schema.
def open_database(path=None):  # Define the database opener.
    # Connect to the database file.
    connection = sqlite3.connect(path or DATABASE_PATH)  # Open the connection.
    # Return rows that can be read by column name.
    connection.row_factory = sqlite3.Row  # Enable named columns.
    # Enforce foreign keys.
    connection.execute("PRAGMA foreign_keys = ON")  # Turn on foreign keys.
    # Create any missing tables.
    connection.executescript(SCHEMA)  # Apply the schema.
    # Save the schema changes.
    connection.commit()  # Commit the schema.
    # Return the ready connection.
    return connection  # Return the connection.


# Record the start of a run for one target.
def start_run(connection, target_name):  # Define the run starter.
    # Insert the run row.
    cursor = connection.execute(
        "INSERT INTO runs (target, started_at) VALUES (?, ?)", (target_name, now())
    )  # Create the run.
    # Save the row.
    connection.commit()  # Commit the insert.
    # Return the new run id.
    return cursor.lastrowid  # Return the id.


# Record the final totals of a run.
def finish_run(connection, run_id, totals):  # Define the run finisher.
    # Update the run row with its totals.
    connection.execute(
        "UPDATE runs SET finished_at = ?, pages = ?, discovered = ?, downloaded = ?, duplicates = ?, skipped = ?, failed = ? WHERE id = ?",
        (
            now(),
            totals["pages"],
            totals["pdf_urls"],
            totals["downloaded"],
            totals["duplicates"],
            totals["skipped"],
            totals["failed"],
            run_id,
        ),
    )  # Save totals.
    # Save the update.
    connection.commit()  # Commit the update.


# Insert a URL, or refresh its last-seen time and page number.
def register_url(
    connection, pdf_url, target_name, page_number
):  # Define the URL registration function.
    # Upsert the URL row.
    connection.execute(
        "INSERT INTO pdf_urls (url, target, page_number, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT (url) DO UPDATE SET last_seen_at = excluded.last_seen_at, page_number = excluded.page_number",
        (pdf_url, target_name, page_number, now(), now()),
    )  # Save the URL.


# Fetch the stored row for a URL.
def get_url_row(connection, pdf_url):  # Define the URL lookup.
    # Query by primary key.
    return connection.execute(
        "SELECT * FROM pdf_urls WHERE url = ?", (pdf_url,)
    ).fetchone()  # Return the row.


# Update selected columns of a URL row (column names come from this file only).
def update_url(connection, pdf_url, **fields):  # Define the URL updater.
    # Build the SET clause from the keyword arguments.
    assignments = ", ".join(f"{column} = ?" for column in fields)  # Build the clause.
    # Run the update.
    connection.execute(
        f"UPDATE pdf_urls SET {assignments} WHERE url = ?", (*fields.values(), pdf_url)
    )  # Apply the update.
    # Save the update.
    connection.commit()  # Commit the update.


# Find a stored file by its content hash.
def find_file_by_hash(connection, sha256):  # Define the hash lookup.
    # Query by the unique hash.
    return connection.execute(
        "SELECT * FROM files WHERE sha256 = ?", (sha256,)
    ).fetchone()  # Return the row.


# Insert a stored file and return its id.
def insert_file(
    connection, target_name, filename, sha256, size_bytes
):  # Define the file insert.
    # Insert the file row.
    cursor = connection.execute(
        "INSERT INTO files (target, filename, sha256, size_bytes, downloaded_at) VALUES (?, ?, ?, ?, ?)",
        (target_name, filename, sha256, size_bytes, now()),
    )  # Save the file.
    # Return the new file id.
    return cursor.lastrowid  # Return the id.


# Choose a stable filename for a URL so reruns never depend on page order.
def choose_filename(connection, pdf_url, target_name):  # Define the filename chooser.
    # Build the plain filename from the URL.
    plain_filename = extract_pdf_filename(pdf_url)  # Extract the plain filename.
    # Check whether a stored file already uses this name (all targets share one folder).
    used_by_file = connection.execute(
        "SELECT 1 FROM files WHERE filename = ?", (plain_filename,)
    ).fetchone()  # Look in files.
    # Check whether another URL, from any target, has already claimed this name.
    used_by_url = connection.execute(
        "SELECT 1 FROM pdf_urls WHERE filename = ? AND url <> ?",
        (plain_filename, pdf_url),
    ).fetchone()  # Look in URLs.
    # Add a URL hash only when the plain name is taken.
    return (
        generate_unique_filename(plain_filename, pdf_url)
        if (used_by_file or used_by_url)
        else plain_filename
    )  # Return the filename.


# Delete leftover partial downloads from interrupted runs.
def remove_partial_files():  # Define the cleanup function.
    # Visit every target directory.
    for target in TARGETS:  # Iterate through targets.
        # Delete each partial file.
        for partial_path in target["directory"].glob("*.part"):  # Find partial files.
            partial_path.unlink()  # Remove the partial file.


# Register browser event handlers for useful diagnostics.
def register_browser_diagnostics(page):  # Define browser diagnostics registration.
    # Define a handler that logs console messages but hides known harmless noise.
    def on_console(message):  # Define the console handler.
        # Read the console text.
        text = message.text  # Get the message text.
        # Skip known harmless preload and iFrame-resizer noise.
        if (
            "was preloaded using link preload" in text
            or "iFrameSizer" in text
            or text.startswith("pageCount")
        ):  # Detect noise.
            return  # Ignore it.
        # Log every other console message.
        logger.debug("Browser console [%s]: %s", message.type, text)  # Log the message.

    # Register the console handler.
    page.on("console", on_console)  # Attach console logging.
    # Log uncaught JavaScript errors as debug (the site's postMessage error is harmless).
    page.on(
        "pageerror",
        lambda error: logger.debug(
            "Browser JavaScript error (usually harmless): %s", error
        ),
    )  # Attach page-error logging.
    # Log HTTP responses with error status codes.
    page.on(
        "response",
        lambda response: (
            logger.warning("HTTP response %s: %s", response.status, response.url)
            if response.status >= 400 and "assets.hikvision.com" in response.url
            else None
        ),
    )  # Attach response logging.


# Open a resource-center page and wait for its JavaScript-rendered elements.
async def wait_for_javascript_rendering(
    page, target
):  # Define the initial page-loading function.
    # Record the URL being opened.
    logger.info("Navigating to: %s", target["url"])  # Log the starting URL.
    # Navigate to the resource center.
    response = await page.goto(
        target["url"], wait_until="domcontentloaded", timeout=BROWSER_TIMEOUT
    )  # Open the page.
    # Record the initial HTTP response status.
    logger.info(
        "Navigation HTTP status: %s", response.status if response else "Unavailable"
    )  # Log the HTTP status.
    # Wait for the page load event where possible.
    try:  # Start the page-load wait.
        # Wait for the load event (this also covers the site's bot-check redirect).
        await page.wait_for_load_state(
            "load", timeout=BROWSER_TIMEOUT
        )  # Wait for the load event.
    # Handle a page-load timeout.
    except PlaywrightTimeoutError:  # Catch the timeout.
        # Continue with whatever has rendered.
        logger.warning(
            "Page load event timed out; continuing with available content."
        )  # Log the timeout.
    # Wait for resource links to appear (the list may be absent on some pages).
    try:  # Start the resource-list wait.
        # Wait for at least one resource entry.
        await page.wait_for_selector(
            ITEM_SELECTOR, state="attached", timeout=BROWSER_TIMEOUT
        )  # Wait for resource links.
    # Handle missing resource links.
    except PlaywrightTimeoutError:  # Catch the timeout.
        # Continue because PDFs may still be present elsewhere in the page.
        logger.warning(
            "Resource entries were not detected before the timeout."
        )  # Log the missing links.
    # Record the page title.
    logger.info("Page title: %s", await page.title())  # Log the page title.


# Select the requested number of resources per page (non-fatal when the dropdown is absent).
async def change_page_size(
    page, requested_page_size
):  # Define the page-size selection function.
    # Record the requested page size.
    logger.info(
        "Changing page size to %s.", requested_page_size
    )  # Log the requested page size.
    # Locate the native select element.
    page_size_dropdown = page.locator(
        PAGE_SIZE_SELECTOR
    ).first  # Find the page-size select.
    # Continue without changing the size if the dropdown is missing.
    if await page_size_dropdown.count() == 0:  # Check for the dropdown.
        # Warn instead of aborting, so pages without the dropdown are still scraped.
        logger.warning(
            "Page-size dropdown not found; continuing with the default size."
        )  # Log the missing dropdown.
        return False  # Report that no change was made.
    # Extract the available dropdown options.
    available_options = await page_size_dropdown.locator("option").evaluate_all(
        "(options) => options.map((option) => option.value)"
    )  # Read available option values.
    # Check whether the requested value is present.
    if requested_page_size not in available_options:  # Validate the requested value.
        # Warn and continue with the default size.
        logger.warning(
            "Requested page size %s is unavailable (options: %s); continuing.",
            requested_page_size,
            available_options,
        )  # Log unavailable option.
        return False  # Report that no change was made.
    # Select the requested page size.
    await page_size_dropdown.select_option(
        value=requested_page_size, timeout=BROWSER_TIMEOUT
    )  # Select the requested value.
    # Wait for the page JavaScript to reflect the selected value.
    await page.wait_for_function(
        "(requestedValue) => { const dropdown = document.querySelector('select.number-select'); return dropdown !== null && dropdown.value === requestedValue; }",
        arg=requested_page_size,
        timeout=BROWSER_TIMEOUT,
    )  # Verify the selected value.
    # Allow the resource list to refresh.
    await page.wait_for_timeout(PAGE_UPDATE_WAIT)  # Wait for the page update.
    # Count resource entries after the page-size change.
    logger.info(
        "Resource entries after page-size change: %s",
        await page.locator(ITEM_SELECTOR).count(),
    )  # Log the updated count.
    # Return a successful result.
    return True  # Report successful selection.


# Scroll to the bottom repeatedly so lazy-loaded content is rendered.
async def scroll_to_bottom(page):  # Define the scrolling function.
    # Count consecutive rounds in which the page height did not grow.
    stable_rounds = 0  # Initialize the stability counter.
    # Scroll up to the configured maximum number of rounds.
    for _ in range(MAX_SCROLL_ROUNDS):  # Iterate through scroll rounds.
        # Read the page height before scrolling.
        height_before = await page.evaluate(
            "document.documentElement.scrollHeight"
        )  # Read the height.
        # Jump to the bottom of the page.
        await page.evaluate(
            "window.scrollTo(0, document.documentElement.scrollHeight)"
        )  # Scroll down.
        # Give lazy-loaded content time to appear.
        await page.wait_for_timeout(SCROLL_PAUSE_MS)  # Wait after scrolling.
        # Read the page height after scrolling.
        height_after = await page.evaluate(
            "document.documentElement.scrollHeight"
        )  # Read the new height.
        # Count a stable round when nothing new loaded.
        stable_rounds = (
            stable_rounds + 1 if height_after == height_before else 0
        )  # Update the counter.
        # Stop after two stable rounds in a row.
        if stable_rounds >= 2:  # Check for the bottom.
            break  # Exit the scroll loop.


# Click any visible "load more" button until none remain.
async def click_load_more(page):  # Define the load-more function.
    # Build a locator for common "load more" button labels.
    load_more = page.get_by_role(
        "button", name=re.compile(r"^\s*(load|view|show)\s+more\s*$", re.IGNORECASE)
    )  # Find the button.
    # Click the button up to the configured maximum.
    for click_number in range(MAX_LOAD_MORE_CLICKS):  # Iterate through possible clicks.
        # Stop when no visible load-more button exists.
        if (
            await load_more.count() == 0 or not await load_more.first.is_visible()
        ):  # Check for the button.
            break  # Exit the click loop.
        # Click the button.
        await load_more.first.click(timeout=BROWSER_TIMEOUT)  # Load more content.
        # Log the click.
        logger.info(
            "Clicked a 'load more' button (%s).", click_number + 1
        )  # Log progress.
        # Wait for the new content.
        await page.wait_for_timeout(PAGE_UPDATE_WAIT)  # Wait for content.
        # Scroll to reveal any newly added content.
        await scroll_to_bottom(page)  # Scroll again.


# Extract and deduplicate PDF URLs from anchors AND the raw page source.
async def extract_pdf_urls(page):  # Define the PDF URL extraction function.
    # Read every anchor's absolute href.
    anchor_urls = await page.locator("a[href]").evaluate_all(
        "(links) => links.map((link) => link.href)"
    )  # Read all hrefs.
    # Keep only anchors that point to a PDF.
    anchor_pdf_urls = [
        url for url in anchor_urls if PDF_URL_PATTERN.search(url)
    ]  # Filter PDF anchors.
    # Read the full rendered page source.
    page_source = await page.content()  # Get the HTML.
    # Decode HTML entities and escaped slashes so embedded URLs match.
    page_source = (
        html.unescape(page_source).replace("\\u002F", "/").replace("\\/", "/")
    )  # Normalize the source.
    # Find PDF URLs hidden in data attributes, scripts and inline JSON.
    source_pdf_urls = [
        ("https:" + url if url.startswith("//") else url)
        for url in HTML_PDF_PATTERN.findall(page_source)
    ]  # Scan the source.
    # Merge both lists and remove duplicates while preserving order.
    unique_pdf_urls = list(
        dict.fromkeys(anchor_pdf_urls + source_pdf_urls)
    )  # Deduplicate URLs.
    # Record the number of unique PDFs.
    logger.info(
        "Found %s unique PDF URLs on this page (%s anchors, %s from source).",
        len(unique_pdf_urls),
        len(anchor_pdf_urls),
        len(source_pdf_urls),
    )  # Log the counts.
    # Log each discovered PDF URL.
    for pdf_url in unique_pdf_urls:  # Iterate through PDF URLs.
        logger.debug("Discovered PDF URL: %s", pdf_url)  # Log each PDF URL.
    # Return the discovered PDF URLs.
    return unique_pdf_urls  # Return the PDF URL list.


# Read every resource entry (link and text) currently displayed.
async def read_entries(page):  # Define the entry reader.
    # Collect href and text for each entry.
    return await page.locator(ITEM_SELECTOR).evaluate_all(
        "(links) => links.map((l) => ({ href: l.href || '', text: (l.textContent || '').trim().slice(0, 100) }))"
    )  # Return the entries.


# Save non-PDF entries to the database so pages with 0 PDFs can be inspected with SQL.
def save_non_pdf_entries(
    connection, target_name, page_number, entries
):  # Define the diagnostic saver.
    # Insert each entry once per target.
    for entry in entries:  # Iterate through entries.
        # Ignore entries that are already stored.
        connection.execute(
            "INSERT OR IGNORE INTO non_pdf_entries (target, page_number, text, href, seen_at) VALUES (?, ?, ?, ?, ?)",
            (target_name, page_number, entry["text"], entry["href"], now()),
        )  # Save the entry.
    # Save the inserts.
    connection.commit()  # Commit the entries.


# Return the active pagination page number.
async def get_current_page_number(page):  # Define the current-page lookup function.
    # Locate the active page-number element.
    current_page_locator = page.locator(
        CURRENT_PAGE_SELECTOR
    ).first  # Find the active page number.
    # Return no page number if the active element is missing.
    if await current_page_locator.count() == 0:  # Check for the active page element.
        return None  # Indicate that the page number is unavailable.
    # Read the active page-number text.
    current_page_text = (
        await current_page_locator.inner_text()
    ).strip()  # Read the page number.
    # Convert the page-number text to an integer when possible.
    return (
        int(current_page_text) if current_page_text.isdigit() else None
    )  # Return the numeric page number.


# Navigate to the next pagination page and wait for its content.
async def go_to_next_page(page):  # Define the next-page navigation function.
    # Locate the next-page span in the visible pagination component.
    next_page_locator = page.locator(
        NEXT_PAGE_SELECTOR
    ).last  # Find the next-page control.
    # Stop if no next-page control exists.
    if await next_page_locator.count() == 0:  # Check for the next-page control.
        # Record that there is no pagination.
        logger.info(
            "Next-page control was not found; pagination is complete."
        )  # Log missing next control.
        return False  # Indicate that there is no next page.
    # Locate the list item that contains the next-page control.
    next_page_list_item = next_page_locator.locator(
        "xpath=.."
    )  # Find the control's list item.
    # Read the list item's CSS class.
    next_page_class = (
        await next_page_list_item.get_attribute("class")
    ) or ""  # Read the disabled state.
    # Stop when the next-page list item is disabled.
    if (
        "disabled" in next_page_class.split()
    ):  # Check whether the next control is disabled.
        # Record that the last page was reached.
        logger.info(
            "Next-page control is disabled; reached the final page."
        )  # Log the final page.
        return False  # Indicate that pagination is complete.
    # Record the current active page number.
    previous_page_number = await get_current_page_number(
        page
    )  # Read the current page number.
    # Record the signature of every resource entry (not only PDFs).
    previous_signature = await page.evaluate(
        SIGNATURE_JS
    )  # Capture the current page content.
    # Log the page navigation attempt.
    logger.info(
        "Moving from page %s to the next page.", previous_page_number
    )  # Log pagination.
    # Track whether the page number changed.
    page_changed = False  # Initialize the flag.
    # Click Next, retrying when the page number does not change.
    for attempt_number in range(
        1, NEXT_PAGE_RETRIES + 1
    ):  # Iterate through click attempts.
        # Click the next-page control.
        await next_page_locator.click(
            timeout=BROWSER_TIMEOUT
        )  # Trigger the next-page action.
        # Wait until the active page number changes.
        try:  # Start waiting for the active page to change.
            # Wait for a different active page number.
            await page.wait_for_function(
                "(previousPage) => { const active = document.querySelector('.pagination-section.show li.active span.current'); return active !== null && active.textContent.trim() !== String(previousPage); }",
                arg=previous_page_number,
                timeout=PAGINATION_TIMEOUT,
            )  # Wait for the page number.
            # Record success and leave the retry loop.
            page_changed = True  # Mark the page as changed.
            break  # Exit the retry loop.
        # Handle a page-number update timeout.
        except PlaywrightTimeoutError:  # Catch the timeout.
            # Log the failed attempt.
            logger.warning(
                "Page number did not change after clicking Next (attempt %s/%s).",
                attempt_number,
                NEXT_PAGE_RETRIES,
            )  # Log the timeout.
    # Stop pagination if every click failed, to avoid repeating the same page.
    if not page_changed:  # Check the flag.
        return False  # Stop pagination.
    # Wait for the entries to change only when the previous page had entries (an empty signature can never change).
    if previous_signature:  # Check for a non-empty signature.
        # Wait for the resource list to differ from the previous page.
        try:  # Start waiting for new resource entries.
            # Compare the live signature with the previous one.
            await page.wait_for_function(
                "(previous) => (" + SIGNATURE_JS + ")() !== previous",
                arg=previous_signature,
                timeout=PAGINATION_TIMEOUT,
            )  # Wait for new content.
        # Handle an unchanged resource list.
        except PlaywrightTimeoutError:  # Catch the timeout.
            # Log that the list did not change.
            logger.warning(
                "The page number changed, but the resource list did not change before timeout."
            )  # Log unchanged content.
    # Allow the page to finish rendering.
    await page.wait_for_timeout(PAGE_UPDATE_WAIT)  # Wait for the page update.
    # Log successful page navigation.
    logger.info(
        "Now displaying page %s.", await get_current_page_number(page)
    )  # Log the new page number.
    # Confirm that pagination succeeded.
    return True  # Indicate that the next page is ready.


# Stream one PDF to a temporary file, hashing it on the fly (blocking; runs in a worker thread).
def stream_pdf_to_temporary_file(
    pdf_url, temporary_path
):  # Define the blocking streaming download function.
    # Create an HTTP request with browser-like headers.
    request = urllib.request.Request(  # Begin building the request.
        make_safe_url(pdf_url),  # Use a safely encoded URL.
        headers={  # Begin the header dictionary.
            "User-Agent": DOWNLOAD_USER_AGENT,  # Identify as a normal browser.
            "Accept": "application/pdf,application/octet-stream,*/*",  # Accept PDF content.
            "Referer": "https://www.hikvision.com/",  # Send the site as the referrer.
        },  # End the header dictionary.
    )  # Finish building the request.
    # Open the URL with a bounded timeout.
    with urllib.request.urlopen(
        request, timeout=DOWNLOAD_TIMEOUT
    ) as response:  # Open the HTTP response.
        # Read the expected content length when the server provides it.
        content_length_header = response.headers.get(
            "Content-Length"
        )  # Read the content length header.
        # Convert the content length to an integer when available.
        expected_content_length = (
            int(content_length_header)
            if content_length_header and content_length_header.isdigit()
            else None
        )  # Parse the expected size.
        # Initialize the number of bytes written.
        downloaded_bytes = 0  # Initialize the byte counter.
        # Initialize a buffer for checking the PDF signature.
        first_chunk = b""  # Initialize the signature buffer.
        # Create the running content hash.
        content_hash = hashlib.sha256()  # Initialize SHA-256.
        # Open the temporary file for binary writing.
        with temporary_path.open(
            "wb"
        ) as temporary_file:  # Create the temporary output file.
            # Read the response in 256 KiB chunks until it ends.
            while True:  # Start the streaming loop.
                # Read the next chunk from the HTTP response.
                chunk = response.read(262144)  # Read up to 256 KiB.
                # Stop when the server has no more data.
                if not chunk:  # Check for end of response.
                    break  # Exit the streaming loop.
                # Preserve the first chunk for PDF signature validation.
                if not first_chunk:  # Check whether this is the first chunk.
                    first_chunk = chunk[:1024]  # Save the initial bytes.
                # Write the current chunk to disk.
                temporary_file.write(chunk)  # Write the chunk.
                # Feed the chunk into the content hash.
                content_hash.update(chunk)  # Update the hash.
                # Update the downloaded byte count.
                downloaded_bytes += len(chunk)  # Update the byte counter.
        # Verify that the file begins with a PDF signature.
        if b"%PDF-" not in first_chunk:  # Validate the PDF signature.
            # Reject invalid content such as an HTML error page.
            raise ValueError(
                "The server response does not contain a valid PDF signature."
            )  # Raise a validation error.
        # Verify the downloaded size when Content-Length was supplied.
        if (
            expected_content_length is not None
            and downloaded_bytes != expected_content_length
        ):  # Check for an incomplete download.
            # Reject incomplete content.
            raise IOError(
                f"Incomplete download: expected {expected_content_length} bytes but received {downloaded_bytes} bytes."
            )  # Raise an error.
        # Return the size and content hash.
        return downloaded_bytes, content_hash.hexdigest()  # Return the results.


# Hash an existing file (blocking; runs in a worker thread).
def hash_existing_file(file_path):  # Define the file hasher.
    # Create the running content hash.
    content_hash = hashlib.sha256()  # Initialize SHA-256.
    # Open the file for reading.
    with file_path.open("rb") as existing_file:  # Open the file.
        # Read the file in 1 MiB blocks.
        for block in iter(
            lambda: existing_file.read(1048576), b""
        ):  # Iterate through blocks.
            content_hash.update(block)  # Update the hash.
    # Return the size and hash.
    return file_path.stat().st_size, content_hash.hexdigest()  # Return the results.


# Download one PDF with retries; returns (outcome, size, sha256, error).
async def download_pdf(
    pdf_url, temporary_path
):  # Define the asynchronous PDF download function.
    # Remember the last error message.
    last_error = None  # Initialize the error.
    # Attempt the download the configured number of times.
    for attempt_number in range(
        1, DOWNLOAD_RETRIES + 1
    ):  # Iterate through retry attempts.
        # Log the current download attempt.
        logger.info(
            "Downloading PDF (attempt %s/%s): %s",
            attempt_number,
            DOWNLOAD_RETRIES,
            pdf_url,
        )  # Log the attempt.
        # Remove an incomplete temporary file from a previous attempt.
        temporary_path.unlink(missing_ok=True)  # Remove the old temporary file.
        # Run the download and handle failures.
        try:  # Start the download attempt.
            # Stream the PDF in a worker thread so the event loop is not blocked.
            size_bytes, sha256 = await asyncio.to_thread(
                stream_pdf_to_temporary_file, pdf_url, temporary_path
            )  # Download the PDF.
            # Report success.
            return "ok", size_bytes, sha256, None  # Return the result.
        # Handle HTTP errors first because they carry a status code.
        except urllib.error.HTTPError as error:  # Catch HTTP status errors.
            # Remember the error.
            last_error = f"HTTP {error.code}"  # Store the message.
            # Log the failure.
            logger.warning(
                "HTTP %s for %s (attempt %s).", error.code, pdf_url, attempt_number
            )  # Log the status.
            # Report permanently missing files without retrying.
            if error.code in (404, 410):  # Detect missing files.
                temporary_path.unlink(missing_ok=True)  # Delete any partial file.
                return "not_found", 0, None, last_error  # Return the result.
            # Do not retry other permanent client errors (but retry 408 and 429).
            if 400 <= error.code < 500 and error.code not in (
                408,
                429,
            ):  # Detect permanent failures.
                break  # Give up immediately.
        # Handle network, timeout, and validation errors.
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            ValueError,
        ) as error:  # Catch expected failures.
            # Remember the error.
            last_error = str(error)  # Store the message.
            # Log the current attempt failure.
            logger.warning(
                "Download attempt %s failed for %s: %s", attempt_number, pdf_url, error
            )  # Log the failure.
        # Handle any unexpected exception without stopping the entire batch.
        except Exception as error:  # Catch unexpected errors.
            # Remember the error.
            last_error = repr(error)  # Store the message.
            # Record the complete traceback.
            logger.exception(
                "Unexpected download error for %s", pdf_url
            )  # Log the exception.
            # Stop retrying after an unexpected error.
            break  # Exit the retry loop.
        # Remove the partial file before retrying.
        temporary_path.unlink(missing_ok=True)  # Delete the partial file.
        # Wait before another attempt when attempts remain.
        if (
            attempt_number < DOWNLOAD_RETRIES
        ):  # Check whether another retry is available.
            await asyncio.sleep(
                RETRY_DELAY_SECONDS * attempt_number
            )  # Wait with a growing delay.
    # Clean up and report the final failure.
    temporary_path.unlink(missing_ok=True)  # Delete any partial file.
    logger.error("All download attempts failed: %s", pdf_url)  # Log the final failure.
    return "failed", 0, None, last_error  # Return the result.


# Download (or skip) one PDF using the database; returns downloaded/skipped/duplicate/failed.
async def process_pdf(
    connection, target_name, pdf_url, page_number
):  # Define the per-PDF function.
    # Record that this URL was seen on this page.
    register_url(connection, pdf_url, target_name, page_number)  # Upsert the URL.
    # Load the stored state for this URL.
    row = get_url_row(connection, pdf_url)  # Read the row.
    # Skip URLs that are already finished and whose file still exists.
    if (
        row["status"] in ("downloaded", "duplicate") and row["file_id"] is not None
    ):  # Check for finished URLs.
        # Look up the stored file.
        stored_file = connection.execute(
            "SELECT * FROM files WHERE id = ?", (row["file_id"],)
        ).fetchone()  # Read the file row.
        # Skip when the file is still on disk.
        if (
            stored_file
            and (
                directory_for(stored_file["target"]) / stored_file["filename"]
            ).exists()
        ):  # Check the disk.
            connection.commit()  # Save the last-seen update.
            logger.info(
                "Already stored, skipping: %s", stored_file["filename"]
            )  # Log the skip.
            return "skipped"  # Report the skip.
        # Warn that a stored file vanished and will be downloaded again.
        logger.warning(
            "Stored file is missing from disk; downloading again: %s", pdf_url
        )  # Log the missing file.
    # Skip URLs known to be missing on the server unless retrying is enabled.
    if row["status"] == "not_found" and not RETRY_NOT_FOUND:  # Check for missing URLs.
        connection.commit()  # Save the last-seen update.
        return "skipped"  # Report the skip.
    # Reuse the filename already assigned to this URL, or choose one.
    filename = row["filename"] or choose_filename(
        connection, pdf_url, target_name
    )  # Resolve the filename.
    # Build the destination path.
    destination_path = (
        directory_for(target_name) / filename
    )  # Create the destination path.
    # Build the temporary download path.
    temporary_path = destination_path.with_name(
        destination_path.name + ".part"
    )  # Create the temporary path.
    # Track whether the file was already on disk (for example from an earlier version of this script).
    adopted = (
        destination_path.exists() and destination_path.stat().st_size > 0
    )  # Check for an existing file.
    # Count this attempt in the database.
    update_url(
        connection,
        pdf_url,
        filename=filename,
        attempts=row["attempts"] + 1,
        last_attempt_at=now(),
    )  # Save the attempt.
    # Hash the existing file instead of downloading it again.
    if adopted:  # Handle an existing file.
        logger.info(
            "Found existing file on disk, registering it: %s", filename
        )  # Log the adoption.
        size_bytes, sha256 = await asyncio.to_thread(
            hash_existing_file, destination_path
        )  # Hash the file.
    # Otherwise download the file.
    else:  # Handle a missing file.
        outcome, size_bytes, sha256, error = await download_pdf(
            pdf_url, temporary_path
        )  # Download the PDF.
        # Record permanently missing URLs.
        if outcome == "not_found":  # Check the outcome.
            update_url(
                connection, pdf_url, status="not_found", last_error=error
            )  # Save the status.
            return "failed"  # Report the failure.
        # Record other failures so the next run retries them.
        if outcome != "ok":  # Check the outcome.
            update_url(
                connection, pdf_url, status="failed", last_error=error
            )  # Save the status.
            return "failed"  # Report the failure.
    # Look for a stored file with identical content.
    existing_file = find_file_by_hash(connection, sha256)  # Check the hash.
    # Detect whether that stored file is this very file.
    is_same_file = (
        bool(existing_file) and existing_file["filename"] == filename
    )  # Compare the names.
    # Handle identical content stored under another name or URL.
    if existing_file and not is_same_file:  # Check for a duplicate.
        # Remove the freshly downloaded copy (an adopted file is never deleted).
        if not adopted:  # Check whether the copy is new.
            temporary_path.unlink(missing_ok=True)  # Delete the copy.
        # Point this URL at the existing file.
        update_url(
            connection,
            pdf_url,
            status="duplicate",
            file_id=existing_file["id"],
            filename=existing_file["filename"],
            last_error=None,
        )  # Save the duplicate.
        # Log the duplicate.
        logger.info(
            "Duplicate content, already stored as %s: %s",
            existing_file["filename"],
            pdf_url,
        )  # Log the result.
        # Adopted duplicates are not new downloads.
        return "skipped" if adopted else "duplicate"  # Report the outcome.
    # Move the verified download into place.
    if not adopted:  # Check whether a move is needed.
        temporary_path.replace(destination_path)  # Commit the completed PDF.
    # Insert the file row unless it already exists.
    file_id = (
        existing_file["id"]
        if existing_file
        else insert_file(connection, target_name, filename, sha256, size_bytes)
    )  # Get the file id.
    # Mark the URL as downloaded.
    update_url(
        connection, pdf_url, status="downloaded", file_id=file_id, last_error=None
    )  # Save the status.
    # Log the success.
    logger.info("Stored %s (%s bytes).", filename, size_bytes)  # Log the result.
    # Adopted files are not new downloads.
    return "skipped" if adopted else "downloaded"  # Report the outcome.


# Crawl every pagination page (or the single page when there is no pagination).
async def crawl_all_pages(
    page, connection, target, run_id
):  # Define the complete crawler.
    # Initialize aggregate counters.
    totals = {
        "downloaded": 0,
        "skipped": 0,
        "duplicates": 0,
        "failed": 0,
        "pages": 0,
        "pdf_urls": 0,
    }  # Create crawl totals.
    # Process pages until the Next control is unavailable.
    while True:  # Start the page loop.
        # Increment the number of pages processed.
        totals["pages"] += 1  # Count the current page.
        # Read the active page number, defaulting to the loop count when there is no pagination.
        page_number = (
            await get_current_page_number(page) or totals["pages"]
        )  # Determine the page label.
        # Log the page being processed.
        logger.info(
            "========== Processing %s page %s ==========", target["name"], page_number
        )  # Log page start.
        # Scroll to the bottom so lazy-loaded entries exist in the DOM.
        await scroll_to_bottom(page)  # Scroll down.
        # Click any "load more" buttons that appear.
        await click_load_more(page)  # Load extra content.
        # Extract all PDF URLs from the current page.
        pdf_urls = await extract_pdf_urls(page)  # Collect this page's PDF URLs.
        # Read all resource entries for diagnostics.
        entries = await read_entries(page)  # Collect entries.
        # Store entries that are not PDFs.
        save_non_pdf_entries(
            connection,
            target["name"],
            page_number,
            [entry for entry in entries if not PDF_URL_PATTERN.search(entry["href"])],
        )  # Save non-PDF entries.
        # Record this page in the database.
        connection.execute(
            "INSERT INTO crawl_pages (run_id, target, page_number, entries_count, pdf_count, crawled_at) VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, target["name"], page_number, len(entries), len(pdf_urls), now()),
        )  # Save the page.
        # Save the page record.
        connection.commit()  # Commit the page.
        # Update the total number of discovered PDF URLs.
        totals["pdf_urls"] += len(pdf_urls)  # Count discovered URLs.
        # Process each PDF before navigating away from this page.
        for pdf_url in pdf_urls:  # Iterate over this page's PDF URLs.
            # Download or skip the PDF.
            result = await process_pdf(
                connection, target["name"], pdf_url, page_number
            )  # Run the database-backed downloader.
            # Update the matching counter.
            totals[
                {
                    "downloaded": "downloaded",
                    "skipped": "skipped",
                    "duplicate": "duplicates",
                }.get(result, "failed")
            ] += 1  # Increment the counter.
        # Log the current page's progress.
        logger.info(
            "Finished page %s. Totals: pages=%s, discovered=%s, downloaded=%s, duplicates=%s, skipped=%s, failed=%s",
            page_number,
            totals["pages"],
            totals["pdf_urls"],
            totals["downloaded"],
            totals["duplicates"],
            totals["skipped"],
            totals["failed"],
        )  # Log progress.
        # Scroll back to the top so the pagination control is in view.
        await page.evaluate("window.scrollTo(0, 0)")  # Return to the top.
        # Navigate to the next page and stop if no next page is available.
        if not await go_to_next_page(page):  # Attempt to advance pagination.
            break  # Exit the pagination loop.
    # Return the totals to the caller.
    return totals  # Return crawl statistics.


# Print an overall summary read from the database.
def print_summary(connection):  # Define the summary printer.
    # Count URLs by status.
    for row in connection.execute(
        "SELECT target, status, COUNT(*) AS n FROM pdf_urls GROUP BY target, status ORDER BY target, status"
    ):  # Query the counts.
        logger.info(
            "Summary | %-10s | %-10s | %s URLs", row["target"], row["status"], row["n"]
        )  # Log each count.
    # Total the stored files.
    total = connection.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS size FROM files"
    ).fetchone()  # Query the files.
    # Log the totals.
    logger.info(
        "Summary | %s unique files, %.1f MB on disk",
        total["n"],
        total["size"] / 1048576,
    )  # Log the total.


# Run the full Hikvision scraping workflow for every target.
async def main():  # Define the main asynchronous entry point.
    # Configure terminal logging before doing any work.
    configure_logging()  # Initialize logging.
    # Create every output directory.
    for target in TARGETS:  # Iterate through targets.
        target["directory"].mkdir(
            parents=True, exist_ok=True
        )  # Ensure the directory exists.
    # Remove partial files left by interrupted runs.
    remove_partial_files()  # Clean up.
    # Open the database.
    connection = open_database()  # Connect to SQLite.
    # Record scraper startup.
    logger.info(
        "Starting Hikvision PDF scraper (database: %s).", DATABASE_PATH.resolve()
    )  # Log startup.
    # Start the Playwright runtime.
    async with async_playwright() as playwright:  # Initialize Playwright.
        # Launch Chromium.
        browser = await playwright.chromium.launch(
            headless=HEADLESS_MODE, args=["--start-maximized"]
        )  # Launch the browser.
        # Create a browser context with the requested locale.
        browser_context = await browser.new_context(
            viewport=None, accept_downloads=True, locale="en-US"
        )  # Create the context.
        # Open a new browser page.
        page = await browser_context.new_page()  # Create the page.
        # Set the default page operation timeout.
        page.set_default_timeout(BROWSER_TIMEOUT)  # Configure page timeout.
        # Register browser diagnostics.
        register_browser_diagnostics(page)  # Enable diagnostics.
        # Run the scraper workflow with guaranteed cleanup.
        try:  # Start the scraping workflow.
            # Process each target page in turn.
            for target in TARGETS:  # Iterate through targets.
                # Record the run in the database.
                run_id = start_run(connection, target["name"])  # Start the run.
                # Prepare empty totals in case the target fails early.
                totals = {
                    "downloaded": 0,
                    "skipped": 0,
                    "duplicates": 0,
                    "failed": 0,
                    "pages": 0,
                    "pdf_urls": 0,
                }  # Create totals.
                # Wrap each target so one failure does not stop the others.
                try:  # Start the target workflow.
                    # Wait for the resource center to render.
                    await wait_for_javascript_rendering(
                        page, target
                    )  # Load the website.
                    # Change the page size (non-fatal if unavailable).
                    await change_page_size(page, PAGE_SIZE)  # Select 60 entries.
                    # Crawl every page and download every PDF.
                    totals = await crawl_all_pages(
                        page, connection, target, run_id
                    )  # Process all pages.
                # Catch unexpected errors for this target.
                except Exception:  # Handle target-level errors.
                    # Log the exception and continue with the next target.
                    logger.exception(
                        "An unexpected error occurred while scraping %s.",
                        target["name"],
                    )  # Log the failure.
                # Always record the run's end, even after errors.
                finally:  # Begin target cleanup.
                    finish_run(connection, run_id, totals)  # Save the totals.
            # Print the database summary.
            print_summary(connection)  # Show the results.
            # Record successful completion of the workflow.
            logger.info("Hikvision PDF scraper completed.")  # Log completion.
        # Always close browser and database resources.
        finally:  # Begin cleanup.
            await browser_context.close()  # Close the browser context.
            await browser.close()  # Close Chromium.
            connection.close()  # Close the database.
            logger.info("Browser and database closed.")  # Log shutdown.


# Run the scraper only when this script is executed directly.
if __name__ == "__main__":  # Check the Python entry point.
    asyncio.run(main())  # Execute the asynchronous scraper.
