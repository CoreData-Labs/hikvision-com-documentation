from pathlib import Path

# Import asyncio to run browser automation and asynchronous download tasks.
import asyncio  # Provide asynchronous execution support.
# Import hashlib to generate stable suffixes for duplicate PDF filenames.
import hashlib  # Provide SHA-256 hashing.
# Import logging to record detailed scraper activity.
import logging  # Provide application logging.
# Import re to sanitize downloaded filenames.
import re  # Provide regular-expression support.
# Import urllib request utilities for streamed HTTP downloads.
import urllib.error  # Provide HTTP error handling.
import urllib.request  # Provide standard-library HTTP requests.
# Import Path for filesystem operations.
from pathlib import Path  # Provide filesystem path handling.
# Import unquote and urlparse to extract filenames from URLs.
from urllib.parse import unquote, urlparse  # Provide URL parsing.
# Import Playwright's asynchronous API and timeout exception.
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError  # Provide browser automation.

# Set the Hikvision resource-center page to scrape.
STARTING_URL = "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/?type=products"  # Set the starting URL.
# Set the directory where PDF files will be saved.
DOWNLOAD_DIRECTORY = Path("PDFs")  # Set the PDF output directory.
# Set the directory where logs and screenshots will be saved.
LOG_DIRECTORY = Path("logs")  # Set the log output directory.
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
# Set the delay after changing the page size in milliseconds.
PAGE_UPDATE_WAIT = 2500  # Allow the resource list to refresh.
# Set the maximum time to wait for pagination content to change.
PAGINATION_TIMEOUT = 30000  # Set the pagination update timeout.
# Keep Chromium visible while scraping.
HEADLESS_MODE = False  # Disable headless browser mode.
# Set the user agent used for direct PDF downloads.
DOWNLOAD_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"  # Identify as a normal browser.
# Define the CSS selector for the visible pagination component.
PAGINATION_SELECTOR = ".pagination-section.show"  # Locate the visible pagination section.
# Define the CSS selector for the current active page number.
CURRENT_PAGE_SELECTOR = ".pagination-section.show li.active span.current"  # Locate the active page.
# Define the CSS selector for the next-page control.
NEXT_PAGE_SELECTOR = ".pagination-section.show li span.next"  # Locate the next-page control.

# Create the application logger.
logger = logging.getLogger("hikvision_pdf_scraper")  # Initialize the logger.


# Configure DEBUG logging for the terminal and log file.
def configure_logging():  # Define the logging setup function.
    # Create the log directory when it does not already exist.
    LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)  # Create the log directory.
    # Define the path to the scraper log file.
    log_file_path = LOG_DIRECTORY / "scraper.log"  # Set the log file path.
    # Define a detailed log message format.
    log_format = "%(asctime)s | %(levelname)s | %(filename)s:%(lineno)d | %(message)s"  # Set the log format.
    # Configure logging to write to both the terminal and log file.
    logging.basicConfig(level=logging.DEBUG, format=log_format, handlers=[logging.StreamHandler(), logging.FileHandler(log_file_path, encoding="utf-8")], force=True)  # Configure logging handlers.
    # Record that logging has been configured.
    logger.debug("Logging configured successfully.")  # Log initialization.
    # Record the absolute log file path.
    logger.debug("Log file: %s", log_file_path.resolve())  # Log the log file location.


# Create the output directories.
def initialize_directories():  # Define the directory initialization function.
    # Create the PDF directory.
    DOWNLOAD_DIRECTORY.mkdir(parents=True, exist_ok=True)  # Ensure the PDF directory exists.
    # Record the absolute PDF directory path.
    logger.debug("Download directory initialized: %s", DOWNLOAD_DIRECTORY.resolve())  # Log the output directory.


# Convert an arbitrary filename into the required safe format.
def sanitize_filename(filename):  # Define the filename sanitization function.
    # Convert the filename to lowercase.
    sanitized_filename = filename.lower()  # Normalize filename case.
    # Replace all characters other than lowercase letters and digits with underscores.
    sanitized_filename = re.sub(r"[^a-z0-9]+", "_", sanitized_filename)  # Replace unsupported characters.
    # Collapse consecutive underscores into one underscore.
    sanitized_filename = re.sub(r"_+", "_", sanitized_filename)  # Remove repeated underscores.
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
    url_hash = hashlib.sha256(pdf_url.encode("utf-8")).hexdigest()[:10]  # Generate a stable URL hash.
    # Return the filename with the hash suffix.
    return f"{filename_stem}_{url_hash}.pdf"  # Return the unique filename.


# Register browser event handlers for useful diagnostics.
def register_browser_diagnostics(page):  # Define browser diagnostics registration.
    # Log browser console messages.
    page.on("console", lambda message: logger.debug("Browser console [%s]: %s", message.type, message.text))  # Register console logging.
    # Log uncaught JavaScript errors.
    page.on("pageerror", lambda error: logger.error("Browser JavaScript error: %s", error))  # Register page error logging.
    # Log failed browser network requests.
    page.on("requestfailed", lambda request: logger.warning("Failed browser request: %s | %s", request.url, request.failure))  # Register request failure logging.
    # Log HTTP responses with error status codes.
    page.on("response", lambda response: logger.warning("HTTP response %s: %s", response.status, response.url) if response.status >= 400 else None)  # Register HTTP response logging.


# Open the resource center and wait for its JavaScript-rendered elements.
async def wait_for_javascript_rendering(page):  # Define the initial page-loading function.
    # Record the URL being opened.
    logger.info("Navigating to: %s", STARTING_URL)  # Log the starting URL.
    # Navigate to the resource center.
    response = await page.goto(STARTING_URL, wait_until="domcontentloaded", timeout=BROWSER_TIMEOUT)  # Open the starting page.
    # Record the initial HTTP response status.
    logger.info("Navigation HTTP status: %s", response.status if response else "Unavailable")  # Log the HTTP status.
    # Wait for the page load event where possible.
    try:  # Start the page-load wait.
        await page.wait_for_load_state("load", timeout=BROWSER_TIMEOUT)  # Wait for the load event.
    except PlaywrightTimeoutError:  # Handle a page-load timeout.
        logger.warning("Page load event timed out; continuing with available content.")  # Log the timeout.
    # Wait until the native page-size select exists.
    await page.wait_for_selector("select.number-select", state="attached", timeout=BROWSER_TIMEOUT)  # Wait for the dropdown.
    # Wait for resource links to appear.
    try:  # Start the resource-list wait.
        await page.wait_for_selector("a.tech-doc-item", state="attached", timeout=BROWSER_TIMEOUT)  # Wait for resource links.
    except PlaywrightTimeoutError:  # Handle missing resource links.
        logger.warning("Resource links were not detected before the timeout.")  # Log the missing links.
    # Record the page title.
    logger.debug("Current page title: %s", await page.title())  # Log the page title.
    # Record the current URL.
    logger.debug("Current page URL: %s", page.url)  # Log the current URL.
    # Save a screenshot of the initial page.
    await page.screenshot(path=str(LOG_DIRECTORY / "initial_page.png"), full_page=True)  # Save the initial screenshot.


# Select the requested number of resources per page.
async def change_page_size(page, requested_page_size):  # Define the page-size selection function.
    # Record the requested page size.
    logger.info("Changing page size to %s.", requested_page_size)  # Log the requested page size.
    # Locate the native select element.
    page_size_dropdown = page.locator("select.number-select").first  # Find the page-size select.
    # Verify that the dropdown exists.
    if await page_size_dropdown.count() == 0:  # Check for the dropdown.
        logger.error("Page-size dropdown was not found.")  # Log the missing dropdown.
        return False  # Report that selection failed.
    # Extract the available dropdown options.
    available_options = await page_size_dropdown.locator("option").evaluate_all("(options) => options.map((option) => ({ value: option.value, text: option.textContent.trim() }))")  # Read available options.
    # Record the available options.
    logger.debug("Available page-size options: %s", available_options)  # Log dropdown options.
    # Check whether the requested value is present.
    requested_option_exists = any(option["value"] == requested_page_size for option in available_options)  # Check requested option.
    # Stop if the requested value is unavailable.
    if not requested_option_exists:  # Validate the requested value.
        logger.error("Requested page size %s is unavailable.", requested_page_size)  # Log unavailable option.
        return False  # Report selection failure.
    # Count the currently displayed resource links.
    initial_resource_count = await page.locator("a.tech-doc-item").count()  # Count current resource links.
    # Select the requested page size.
    await page_size_dropdown.select_option(value=requested_page_size, timeout=BROWSER_TIMEOUT)  # Select the requested value.
    # Wait for the page JavaScript to reflect the selected value.
    await page.wait_for_function("(requestedValue) => { const dropdown = document.querySelector('select.number-select'); return dropdown !== null && dropdown.value === requestedValue; }", arg=requested_page_size, timeout=BROWSER_TIMEOUT)  # Verify the selected value.
    # Allow the resource list to refresh.
    await page.wait_for_timeout(PAGE_UPDATE_WAIT)  # Wait for the page update.
    # Count resource links after the page-size change.
    updated_resource_count = await page.locator("a.tech-doc-item").count()  # Count updated resource links.
    # Log the resource count before and after the change.
    logger.info("Resource entries before page-size change: %s", initial_resource_count)  # Log the initial count.
    logger.info("Resource entries after page-size change: %s", updated_resource_count)  # Log the updated count.
    # Warn if fewer than the requested number of links are displayed.
    if updated_resource_count < int(requested_page_size):  # Compare the displayed count.
        logger.warning("The page currently displays %s entries, fewer than the requested %s.", updated_resource_count, requested_page_size)  # Log the lower count.
    # Save a screenshot after changing the page size.
    await page.screenshot(path=str(LOG_DIRECTORY / "updated_page.png"), full_page=True)  # Save the updated screenshot.
    # Record successful page-size selection.
    logger.info("Page size successfully changed to %s.", requested_page_size)  # Log success.
    # Return a successful result.
    return True  # Report successful selection.


# Extract and deduplicate PDF URLs from the currently displayed page.
async def extract_pdf_urls(page):  # Define the PDF URL extraction function.
    # Record the start of PDF extraction.
    logger.info("Extracting PDF URLs from the current page.")  # Log extraction start.
    # Read every link and retain URLs that end in a PDF path.
    extracted_pdf_urls = await page.locator("a[href]").evaluate_all("(links) => links.map((link) => link.href).filter((url) => /\\.pdf(?:$|[?#])/i.test(url))")  # Extract PDF links.
    # Remove duplicate URLs while preserving order.
    unique_pdf_urls = list(dict.fromkeys(extracted_pdf_urls))  # Deduplicate URLs.
    # Record the number of unique PDFs.
    logger.info("Found %s unique PDF URLs on this page.", len(unique_pdf_urls))  # Log the number of PDFs.
    # Log each discovered PDF URL.
    for pdf_url in unique_pdf_urls:  # Iterate through PDF URLs.
        logger.debug("Discovered PDF URL: %s", pdf_url)  # Log each PDF URL.
    # Return the discovered PDF URLs.
    return unique_pdf_urls  # Return the PDF URL list.


# Return the active pagination page number.
async def get_current_page_number(page):  # Define the current-page lookup function.
    # Locate the active page-number element.
    current_page_locator = page.locator(CURRENT_PAGE_SELECTOR).first  # Find the active page number.
    # Return no page number if the active element is missing.
    if await current_page_locator.count() == 0:  # Check for the active page element.
        return None  # Indicate that the page number is unavailable.
    # Read the active page-number text.
    current_page_text = (await current_page_locator.inner_text()).strip()  # Read the page number.
    # Convert the page-number text to an integer when possible.
    return int(current_page_text) if current_page_text.isdigit() else None  # Return the numeric page number.


# Build a compact signature for the PDF links currently displayed.
async def get_current_pdf_signature(page):  # Define the current-page signature function.
    # Read all visible resource PDF links from the current DOM.
    current_pdf_urls = await page.locator("a.tech-doc-item[href]").evaluate_all("(links) => links.map((link) => link.href).filter((url) => /\\.pdf(?:$|[?#])/i.test(url))")  # Read current PDF URLs.
    # Return the ordered URLs as one comparable string.
    return "|".join(current_pdf_urls)  # Return the page signature.


# Navigate to the next pagination page and wait for its content.
async def go_to_next_page(page):  # Define the next-page navigation function.
    # Locate the next-page span in the visible pagination component.
    next_page_locator = page.locator(NEXT_PAGE_SELECTOR).last  # Find the next-page control.
    # Stop if no next-page control exists.
    if await next_page_locator.count() == 0:  # Check for the next-page control.
        logger.info("Next-page control was not found; pagination is complete.")  # Log missing next control.
        return False  # Indicate that there is no next page.
    # Locate the list item that contains the next-page control.
    next_page_list_item = next_page_locator.locator("xpath=..")  # Find the next control's list item.
    # Read the list item's CSS class.
    next_page_class = (await next_page_list_item.get_attribute("class")) or ""  # Read the disabled state.
    # Stop when the next-page list item is disabled.
    if "disabled" in next_page_class.split():  # Check whether the next control is disabled.
        logger.info("Next-page control is disabled; reached the final page.")  # Log the final page.
        return False  # Indicate that pagination is complete.
    # Record the current active page number.
    previous_page_number = await get_current_page_number(page)  # Read the current page number.
    # Record the current PDF-link signature.
    previous_pdf_signature = await get_current_pdf_signature(page)  # Capture the current page content.
    # Log the page navigation attempt.
    logger.info("Moving from page %s to the next page.", previous_page_number)  # Log pagination.
    # Click the next-page control.
    await next_page_locator.click(timeout=BROWSER_TIMEOUT)  # Trigger the next-page action.
    # Wait until the active page number changes.
    try:  # Start waiting for the active page to change.
        await page.wait_for_function("(previousPage) => { const active = document.querySelector('.pagination-section.show li.active span.current'); return active !== null && active.textContent.trim() !== String(previousPage); }", arg=previous_page_number, timeout=PAGINATION_TIMEOUT)  # Wait for the page number.
    except PlaywrightTimeoutError:  # Handle a page-number update timeout.
        logger.warning("Active page number did not change after clicking Next.")  # Log the timeout.
        return False  # Stop pagination to avoid repeating the same page.
    # Wait for the PDF links to change when the page updates asynchronously.
    try:  # Start waiting for the new resource links.
        await page.wait_for_function("(previousSignature) => { const links = Array.from(document.querySelectorAll('a.tech-doc-item[href]')).map((link) => link.href).filter((url) => /\\.pdf(?:$|[?#])/i.test(url)); return links.join('|') !== previousSignature; }", arg=previous_pdf_signature, timeout=PAGINATION_TIMEOUT)  # Wait for new page content.
    except PlaywrightTimeoutError:  # Handle an unchanged resource-list signature.
        logger.warning("The page number changed, but the PDF-link list did not change before timeout.")  # Log unchanged content.
    # Allow the page to finish rendering.
    await page.wait_for_timeout(PAGE_UPDATE_WAIT)  # Wait for the page update.
    # Read the new active page number.
    new_page_number = await get_current_page_number(page)  # Read the new page number.
    # Log successful page navigation.
    logger.info("Now displaying page %s.", new_page_number)  # Log the new page number.
    # Save a screenshot of the new page.
    await page.screenshot(path=str(LOG_DIRECTORY / f"page_{new_page_number or 'unknown'}.png"), full_page=True)  # Save the page screenshot.
    # Confirm that pagination succeeded.
    return True  # Indicate that the next page is ready.


# Stream one PDF to a temporary file using Python's standard-library HTTP client.
def stream_pdf_to_temporary_file(pdf_url, temporary_path):  # Define the blocking streaming download function.
    # Create an HTTP request with browser-like headers.
    request = urllib.request.Request(pdf_url, headers={"User-Agent": DOWNLOAD_USER_AGENT, "Accept": "application/pdf,application/octet-stream,*/*", "Referer": "https://www.hikvision.com/"})  # Build the HTTP request.
    # Open the URL with a bounded timeout.
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:  # Open the HTTP response.
        # Read the HTTP status code.
        response_status = getattr(response, "status", response.getcode())  # Get the response status.
        # Reject unsuccessful HTTP responses.
        if response_status < 200 or response_status >= 300:  # Validate the response status.
            raise urllib.error.HTTPError(pdf_url, response_status, "Unsuccessful HTTP response", response.headers, None)  # Raise an HTTP error.
        # Read the expected content length when the server provides it.
        content_length_header = response.headers.get("Content-Length")  # Read the content length header.
        # Convert the content length to an integer when available.
        expected_content_length = int(content_length_header) if content_length_header and content_length_header.isdigit() else None  # Parse expected size.
        # Initialize the number of bytes written.
        downloaded_bytes = 0  # Initialize the byte counter.
        # Initialize a buffer for checking the PDF signature.
        first_chunk = b""  # Initialize the signature buffer.
        # Open the temporary file for binary writing.
        with temporary_path.open("wb") as temporary_file:  # Create the temporary output file.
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
                # Update the downloaded byte count.
                downloaded_bytes += len(chunk)  # Update the byte counter.
            # Flush buffered data to the operating system.
            temporary_file.flush()  # Flush the temporary file.
        # Verify that the file begins with a PDF signature.
        if b"%PDF-" not in first_chunk:  # Validate the PDF signature.
            raise ValueError("The server response does not contain a valid PDF signature.")  # Reject invalid content.
        # Verify the downloaded size when Content-Length was supplied.
        if expected_content_length is not None and downloaded_bytes != expected_content_length:  # Check for an incomplete download.
            raise IOError(f"Incomplete download: expected {expected_content_length} bytes but received {downloaded_bytes} bytes.")  # Reject incomplete content.
        # Return the number of downloaded bytes.
        return downloaded_bytes  # Return the completed file size.


# Download one PDF with retries and safe temporary-file handling.
async def download_pdf(pdf_url, destination_path):  # Define the asynchronous PDF download function.
    # Skip files that already exist and are not empty.
    if destination_path.exists() and destination_path.stat().st_size > 0:  # Check for an existing file.
        logger.info("Skipping existing PDF: %s", destination_path.name)  # Log the skipped file.
        return "skipped"  # Return the skipped status.
    # Define a temporary file path that cannot be mistaken for a completed PDF.
    temporary_path = destination_path.with_name(destination_path.name + ".part")  # Set the temporary path.
    # Attempt the download the configured number of times.
    for attempt_number in range(1, DOWNLOAD_RETRIES + 1):  # Iterate through retry attempts.
        # Log the current download attempt.
        logger.info("Downloading PDF (attempt %s/%s): %s", attempt_number, DOWNLOAD_RETRIES, pdf_url)  # Log the attempt.
        # Remove an incomplete temporary file from a previous attempt.
        if temporary_path.exists():  # Check for an old temporary file.
            temporary_path.unlink()  # Remove the old temporary file.
        # Run the blocking streaming download in a worker thread.
        try:  # Start the download attempt.
            downloaded_bytes = await asyncio.to_thread(stream_pdf_to_temporary_file, pdf_url, temporary_path)  # Stream the PDF without blocking the event loop.
            # Atomically rename the verified temporary file to its final filename.
            temporary_path.replace(destination_path)  # Commit the completed PDF.
            # Log successful download and its size.
            logger.info("Successfully downloaded %s (%s bytes).", destination_path.name, downloaded_bytes)  # Log download success.
            # Return the successful download status.
            return "downloaded"  # Return the downloaded status.
        # Handle HTTP, network, timeout, and validation errors.
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as error:  # Catch expected download failures.
            # Log the current attempt failure.
            logger.warning("Download attempt %s failed for %s: %s", attempt_number, pdf_url, error)  # Log the download failure.
            # Remove the partial file before retrying.
            if temporary_path.exists():  # Check for a partial file.
                temporary_path.unlink()  # Delete the partial file.
            # Wait before another attempt when attempts remain.
            if attempt_number < DOWNLOAD_RETRIES:  # Check whether another retry is available.
                await asyncio.sleep(RETRY_DELAY_SECONDS * attempt_number)  # Wait with a gradually increasing delay.
        # Handle any unexpected exception without stopping the entire batch.
        except Exception:  # Catch unexpected download errors.
            # Record the complete exception traceback.
            logger.exception("Unexpected download error for %s", pdf_url)  # Log the unexpected exception.
            # Remove the partial file if it exists.
            if temporary_path.exists():  # Check for a partial file.
                temporary_path.unlink()  # Delete the partial file.
            # Stop retrying after an unexpected error.
            break  # Exit the retry loop.
    # Record that all download attempts failed.
    logger.error("All download attempts failed: %s", pdf_url)  # Log final download failure.
    # Return the failed download status.
    return "failed"  # Return the failed status.


# Download all PDFs from one page and update shared filename tracking and counters.
async def download_page_pdfs(pdf_urls, used_filenames, totals):  # Define the per-page download function.
    # Process each discovered PDF URL.
    for pdf_url in pdf_urls:  # Iterate over this page's PDF URLs.
        # Generate a safe filename for the current PDF.
        pdf_filename = extract_pdf_filename(pdf_url)  # Extract the sanitized filename.
        # Detect another URL that has already claimed this filename in this crawl.
        if pdf_filename in used_filenames and used_filenames[pdf_filename] != pdf_url:  # Detect filename collisions.
            pdf_filename = generate_unique_filename(pdf_filename, pdf_url)  # Generate a URL-specific filename.
        # Record the filename and its source URL.
        used_filenames[pdf_filename] = pdf_url  # Track the filename across all pages.
        # Build the final output path.
        destination_path = DOWNLOAD_DIRECTORY / pdf_filename  # Create the destination path.
        # Download the PDF and capture its result.
        download_status = await download_pdf(pdf_url, destination_path)  # Run the resilient downloader.
        # Update the relevant summary counter.
        if download_status == "downloaded":  # Check for a successful download.
            totals["downloaded"] += 1  # Increment successful downloads.
        elif download_status == "skipped":  # Check for an existing file.
            totals["skipped"] += 1  # Increment skipped downloads.
        else:  # Handle a failed download.
            totals["failed"] += 1  # Increment failed downloads.


# Crawl every pagination page until the Next control is disabled.
async def crawl_all_pages(page):  # Define the complete pagination crawler.
    # Initialize shared filename tracking for the entire crawl.
    used_filenames = {}  # Track filename collisions across pages.
    # Initialize aggregate download counters.
    totals = {"downloaded": 0, "skipped": 0, "failed": 0, "pages": 0, "pdf_urls": 0}  # Create crawl totals.
    # Read the initial active page number.
    current_page_number = await get_current_page_number(page)  # Read the first page number.
    # Start at the current page, normally page one.
    while current_page_number is not None:  # Continue while a numbered page is active.
        # Increment the number of pages processed.
        totals["pages"] += 1  # Count the current page.
        # Log the page being processed.
        logger.info("========== Processing page %s ==========", current_page_number)  # Log page start.
        # Extract all PDF URLs from the current page.
        pdf_urls = await extract_pdf_urls(page)  # Collect this page's PDF URLs.
        # Update the total number of discovered PDF URLs.
        totals["pdf_urls"] += len(pdf_urls)  # Count discovered URLs.
        # Download the PDFs before navigating away from this page.
        await download_page_pdfs(pdf_urls, used_filenames, totals)  # Download this page's files.
        # Log the current page's download progress.
        logger.info("Finished page %s. Cumulative totals: pages=%s, discovered=%s, downloaded=%s, skipped=%s, failed=%s", current_page_number, totals["pages"], totals["pdf_urls"], totals["downloaded"], totals["skipped"], totals["failed"])  # Log progress.
        # Navigate to the next page and stop if no next page is available.
        if not await go_to_next_page(page):  # Attempt to advance pagination.
            break  # Exit the pagination loop.
        # Read the new active page number.
        current_page_number = await get_current_page_number(page)  # Update the current page number.
    # Log the final crawl statistics.
    logger.info("========== Crawl completed ==========")  # Log crawl completion.
    # Log the aggregate download summary.
    logger.info("Final summary: pages=%s, discovered_pdf_urls=%s, downloaded=%s, skipped=%s, failed=%s", totals["pages"], totals["pdf_urls"], totals["downloaded"], totals["skipped"], totals["failed"])  # Log final totals.
    # Return the totals to the caller.
    return totals  # Return crawl statistics.


# Run the full Hikvision scraping workflow.
async def main():  # Define the main asynchronous entry point.
    # Configure logging before doing any work.
    configure_logging()  # Initialize logging.
    # Create the output directories.
    initialize_directories()  # Initialize directories.
    # Record scraper startup.
    logger.info("Starting Hikvision PDF scraper.")  # Log startup.
    # Start the Playwright runtime.
    async with async_playwright() as playwright:  # Initialize Playwright.
        # Launch visible Chromium.
        browser = await playwright.chromium.launch(headless=HEADLESS_MODE, args=["--start-maximized"])  # Launch the browser.
        # Create a browser context with the requested locale.
        browser_context = await browser.new_context(viewport=None, accept_downloads=True, locale="en-US")  # Create the browser context.
        # Open a new browser page.
        page = await browser_context.new_page()  # Create the page.
        # Set the default page operation timeout.
        page.set_default_timeout(BROWSER_TIMEOUT)  # Configure page timeout.
        # Register browser diagnostics.
        register_browser_diagnostics(page)  # Enable diagnostics.
        # Run the scraper workflow with guaranteed browser cleanup.
        try:  # Start the scraping workflow.
            # Wait for the resource center to render.
            await wait_for_javascript_rendering(page)  # Load the website.
            # Change the page size to the requested value.
            page_size_changed = await change_page_size(page, PAGE_SIZE)  # Select 60 entries.
            # Stop if the page-size selection failed.
            if not page_size_changed:  # Check page-size selection.
                logger.error("Unable to change page size; stopping the scraper.")  # Log the failure.
                return  # Stop the workflow.
            # Crawl every page and download every PDF.
            await crawl_all_pages(page)  # Process all pagination pages.
            # Record successful completion of the workflow.
            logger.info("Hikvision PDF scraper completed.")  # Log completion.
        # Catch unexpected scraping or browser errors.
        except Exception:  # Handle unexpected workflow errors.
            logger.exception("An unexpected error occurred during scraping.")  # Log the exception.
        # Always close browser resources.
        finally:  # Begin cleanup.
            await browser_context.close()  # Close the browser context.
            await browser.close()  # Close Chromium.
            logger.info("Browser closed.")  # Log browser shutdown.


# Run the scraper only when this script is executed directly.
if __name__ == "__main__":  # Check the Python entry point.
    asyncio.run(main())  # Execute the asynchronous scraper.
