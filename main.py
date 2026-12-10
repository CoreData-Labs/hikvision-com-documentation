# Hikvision resource-center PDF scraper (Playwright + SQLite).
#
# Usage:
#     python main.py              # products first, then solutions
#     python main.py products     # only products (Next-button pagination)
#     python main.py solutions    # only solutions (infinite scroll)
#
# How it works:
#     products  : read every PDF link on a page, download it, click Next, repeat.
#     solutions : download the PDFs on screen, scroll to the bottom, wait for more, repeat until
#                 the page stops growing and 10 attempts in a row bring nothing new.
#
# Storage:
#     One SQLite file holds the PDFs as BLOBs. One small text manifest (safe to commit to Git)
#     lists what was downloaded, matched by stable id, so reruns skip known PDFs.
#     No screenshots, HTML dumps, log files or PDF files are written.

import argparse  # Command-line parsing.
import asyncio  # Async runtime used by Playwright and for concurrent downloads.
import contextvars  # Per-task context used to tag every log line with the current target.
import hashlib  # Short hash that keeps generated filenames unique.
import html  # Unescapes HTML entities found in raw page source.
import logging  # Standard logging.
import os  # Atomic file replacement for the manifest rewrite.
import re  # Regular expressions for filenames and PDF URL extraction.
import sqlite3  # Local database that stores the PDFs.
import sys  # Exit codes.
import time  # Monotonic clock for durations.
from dataclasses import dataclass, field  # Lightweight data containers.
from datetime import datetime, timezone  # UTC timestamps.
from enum import Enum  # Fixed set of download outcomes.
from pathlib import Path  # Cleaner file handling than raw strings.
from urllib.parse import parse_qs, unquote, urljoin, urlparse  # URL parsing helpers.

from playwright.async_api import (  # Import the Playwright pieces we need.
    Browser,  # Type for a running browser.
    BrowserContext,  # Type for an isolated browser session.
    Error as PlaywrightError,  # Base class of every Playwright error.
    Page,  # Type for a single browser tab.
    async_playwright,  # Entry point that starts Playwright.
    TimeoutError as PlaywrightTimeoutError,  # Renamed so it does not clash with the builtin.
)  # End of the Playwright import list.

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
BASE_URL = "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/"  # Listing page without the query string.
MODE_PAGINATE = "paginate"  # Load more items by clicking a Next button.
MODE_SCROLL = "scroll"  # Load more items by scrolling to the bottom.
NEXT_BUTTON_SELECTOR = (
    ".pagination-section.show li span.next"  # CSS selector of the Next button.
)
CARD_SELECTOR = (
    "a.marketing-item"  # CSS selector of one item card on the solutions page.
)
COOKIE_BANNER_SELECTORS = [  # Common "accept cookies" buttons that can block clicks.
    "#onetrust-accept-btn-handler",  # OneTrust consent banner.
    "button:has-text('Accept All')",  # Generic "Accept All" button.
    "button:has-text('Accept')",  # Generic "Accept" button.
    ".cookie-accept",  # Common class name for custom banners.
]  # End of COOKIE_BANNER_SELECTORS.
PERMANENT_FAILURE_STATUSES = (404, 410)  # HTTP statuses where retrying cannot help.
PDF_IN_SOURCE_PATTERN = re.compile(  # Compiled once and reused for every page.
    r"""https?://[^\s"'<>\\]+?\.pdf(?![A-Za-z0-9])(?:\?[^\s"'<>\\]*)?""",
    re.IGNORECASE,  # http(s) address ending in .pdf plus optional query; ignores case.
)  # Finds .pdf URLs in page source after its escapes have been removed.
ANCHOR_JAVASCRIPT = """elements => elements.map(element => {  // For every link: its href and best title.
    const moduleAttribute = element.getAttribute('data-at-module') || '';  // Tracking attribute that holds the name.
    const titleElement = element.querySelector('.item-title');  // Visible title element on the cards.
    const name = (titleElement ? titleElement.textContent : '') || (moduleAttribute.includes('::') ? moduleAttribute.split('::').pop() : moduleAttribute) || element.getAttribute('title') || '';  // Prefer the visible title.
    return {href: element.getAttribute('href'), name: name.trim()};  // Plain object returned to Python.
})"""  # End of ANCHOR_JAVASCRIPT.
SCROLL_JAVASCRIPT = """() => {  // Push the window and every inner scroll container to its bottom.
    const root = document.scrollingElement || document.documentElement;  // The window's scroller.
    const containers = Array.from(document.querySelectorAll('body *')).filter(element =>  // Inner elements...
        element.scrollHeight > element.clientHeight + 5 &&  // ...with hidden content...
        /(auto|scroll)/.test(getComputedStyle(element).overflowY));  // ...that can actually scroll.
    for (const element of [...containers, root]) element.scrollTop = element.scrollHeight;  // Window last.
}"""  # End of SCROLL_JAVASCRIPT.
PAGE_SIZE_JAVASCRIPT = """cardSelector => {  // Measure how much content the page holds.
    const root = document.scrollingElement || document.documentElement;  // The window's scroller.
    let height = root.scrollHeight;  // Height of the document.
    for (const element of document.querySelectorAll('body *')) {  // Add inner scroll containers.
        if (element.scrollHeight > element.clientHeight + 5 && /(auto|scroll)/.test(getComputedStyle(element).overflowY)) height += element.scrollHeight;  // Their content height.
    }  // End of the loop.
    return {cards: document.querySelectorAll(cardSelector).length, height: height};  // Both measures.
}"""  # End of PAGE_SIZE_JAVASCRIPT.
MANIFEST_HEADER = (  # Comment block written at the top of the manifest file.
    "# Hikvision downloaded-PDF manifest (format v2). Commit this file to Git; it is small.\n"  # What the file is.
    "# Columns, tab-separated: key, target, size_bytes, downloaded_at_utc, title\n"  # Column layout.
    "# Keys are stable ids, not expiring URLs. The scraper rewrites this file sorted at the end of each run.\n"  # Maintenance note.
)  # End of MANIFEST_HEADER.


# Holds the three facts that differ between the two listings: name, address and loading style.
# Adding a third listing only needs a new entry in TARGETS.
@dataclass(frozen=True)  # Immutable: a target never changes while running.
class TargetConfig:  # Describes one listing we can scrape.
    name: str  # Short name used on the command line and in logs.
    url: str  # Listing page URL.
    mode: str  # MODE_PAGINATE or MODE_SCROLL.


TARGETS = {  # All supported targets, by name.
    "products": TargetConfig(
        "products", f"{BASE_URL}?type=products", MODE_PAGINATE
    ),  # Paginated listing.
    "solutions": TargetConfig(
        "solutions", f"{BASE_URL}?type=solutions", MODE_SCROLL
    ),  # Infinite-scroll listing.
}  # End of TARGETS.


# All timeouts, retry counts and file paths. Change behaviour here instead of searching through the
# code.
@dataclass(frozen=True)  # Immutable settings shared by the whole run.
class ScraperSettings:  # Every tunable value in one place.
    database_path: Path = Path("hikvision_v2.db")  # Main storage; too big for GitHub.
    manifest_path: Path = Path(
        "downloaded_manifest.txt"
    )  # Small list of downloaded items.
    headless: bool = False  # False = visible browser window.
    browser_timeout_ms: int = 60_000  # Default Playwright timeout.
    navigation_timeout_ms: int = 120_000  # Longer timeout for loading a listing page.
    entries_wait_seconds: int = 45  # How long to wait for the list to render.
    page_change_wait_seconds: int = 20  # How long to wait for new content after Next.
    page_change_attempts: int = 3  # Next clicks to try if the content does not change.
    empty_render_retries: int = 3  # Reloads to try if a listing renders empty.
    download_concurrency: int = 4  # PDFs downloaded at the same time.
    download_retries: int = 3  # Attempts per PDF before it is recorded as failed.
    page_size: str = "60"  # Items per page (pagination mode only).
    scroll_wait_seconds: int = 30  # Wait after each scroll for the next batch.
    scroll_idle_rounds: int = 10  # Attempts in a row with no growth before we stop.


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
logger = logging.getLogger("hikvision")  # Logger used throughout this script.
current_target_name: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_target_name", default="-"
)  # Target shown on every log line.


# Logging filters can add fields to a log record. This one adds target_name so every line shows
# whether it came from products or solutions.
class TargetContextFilter(
    logging.Filter
):  # Adds the current target name to log records.
    # Called automatically for every message. Returning True lets the message through.
    def filter(
        self, record: logging.LogRecord
    ) -> bool:  # Called by logging for each record.
        record.target_name = current_target_name.get()  # Attach the target name.
        return True  # Never drop a record.


# Sends all messages to the console with time, level, target and text. DEBUG level also shows
# browser traffic; change it to INFO for quieter output.
def configure_logging() -> None:  # Set up console logging once at startup.
    handler = logging.StreamHandler()  # Log to the console only.
    handler.addFilter(
        TargetContextFilter()
    )  # Make target_name available to the format.
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)-7s | %(target_name)-9s | %(message)s"
        )
    )  # Line layout.
    logging.basicConfig(
        level=logging.DEBUG, handlers=[handler], force=True
    )  # Install handler.
    logger.debug("Logging configured at DEBUG level.")  # Confirm the level.


# Divides by 1024 until the number is small enough to read, then attaches the matching unit.
def format_bytes(byte_count: int) -> str:  # Human-readable size, for example "1.5 MB".
    size = float(byte_count)  # Work in floating point while dividing.
    for unit in ("B", "KB", "MB"):  # Smaller units first.
        if size < 1024:  # Fits in this unit.
            return (
                f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            )  # Whole bytes or one decimal.
        size /= 1024  # Move to the next unit.
    return f"{size:.1f} GB"  # Anything larger is gigabytes.


# Splits a number of seconds into hours, minutes and seconds, leaving out leading units that are
# zero.
def format_duration(seconds: float) -> str:  # Human-readable duration.
    minutes, remaining_seconds = divmod(int(seconds), 60)  # Split off whole minutes.
    hours, minutes = divmod(minutes, 60)  # Split off whole hours.
    if hours:  # Long run.
        return f"{hours}h {minutes:02d}m {remaining_seconds:02d}s"  # Hours, minutes, seconds.
    if minutes:  # Medium run.
        return f"{minutes}m {remaining_seconds:02d}s"  # Minutes and seconds.
    return f"{remaining_seconds}s"  # Seconds only.


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
# Checks only the path, so 'file.pdf?token=abc' still counts as a PDF.
def looks_like_pdf(url: str) -> bool:  # Does the URL path point to a PDF?
    return urlparse(url).path.lower().endswith(".pdf")  # Ignore the query string.


# Download links may carry signatures that change on every visit, so the full URL cannot identify a
# file. This keeps only the parts that stay the same: the content-hub ids, or the path (plus the
# query for download scripts). The key is what prevents downloading a file twice.
def build_stable_key(
    url: str,
) -> str:  # Identity of a PDF that stays the same between runs.
    if not url.lower().startswith(
        "http"
    ):  # Already a key (read back from the database).
        return url  # Use it as it is.
    parsed_url = urlparse(url)  # Split the URL into parts.
    if "contenthub" in parsed_url.netloc.lower():  # Signed content-hub link.
        parameters = parse_qs(parsed_url.query)  # Query parameters as lists.
        content_id = (parameters.get("contentId") or [""])[0]  # Stable content id.
        file_id = (parameters.get("id") or [""])[0]  # Stable file id.
        if content_id or file_id:  # At least one id is present.
            return (
                f"content:{content_id}:{file_id}"  # Unaffected by changing signatures.
            )
    path = parsed_url.path.lower()  # Normal links are identified by their path.
    if (
        not path.endswith(".pdf") and parsed_url.query
    ):  # Download script: the query names the file.
        return (
            f"{path}?{parsed_url.query}"  # Keep different files from sharing one key.
        )
    return path  # Plain PDF path.


# One PDF as found on the page: where to fetch it and what the page calls it.
@dataclass(frozen=True)  # Immutable and hashable.
class PdfLink:  # One downloadable PDF found on a page.
    url: str  # URL to fetch (may be a short-lived signed link).
    title: str = ""  # Title shown on the page, if known.

    # Identity used by the manifest and the database.
    @property  # Computed on demand.
    def key(self) -> str:  # Stable identity used for de-duplication.
        return build_stable_key(self.url)  # Independent of signatures and expiry.

    # Builds a readable name from the title (or URL), replaces unsafe characters, limits the length,
    # and adds a short hash of the key so two documents with the same title stay distinct. No file
    # with this name is written to disk.
    @property  # Computed on demand.
    def filename(self) -> str:  # Safe, readable, unique file name.
        title_without_extension = re.sub(
            r"\.pdf$", "", self.title, flags=re.IGNORECASE
        )  # Drop a trailing .pdf.
        source_name = (
            title_without_extension or Path(unquote(urlparse(self.url).path)).stem
        )  # Title, else URL name.
        readable_stem = (
            re.sub(r"[^A-Za-z0-9._-]+", "_", source_name or "document")
            .strip("_")
            .lower()[:120]
            or "document"
        )  # Sanitise and cap.
        digest = hashlib.sha1(self.key.encode("utf-8")).hexdigest()[
            :10
        ]  # Short hash for uniqueness.
        return f"{readable_stem}_{digest}.pdf"  # Final file name.


# The only three things that can happen to a link.
class DownloadOutcome(Enum):  # What happened to one PDF.
    DOWNLOADED = "downloaded"  # Fetched and stored.
    SKIPPED = "skipped"  # Already known.
    FAILED = "failed"  # Could not be fetched or stored.


# Pairs a link with what happened to it, for counting.
@dataclass(frozen=True)  # Immutable result record.
class DownloadResult:  # Outcome of processing one PdfLink.
    link: PdfLink  # The link that was processed.
    outcome: DownloadOutcome  # What happened.
    size_bytes: int = 0  # Size of the stored PDF.
    error: str = ""  # Reason for failure.


# Counters for one listing, shown in the progress lines and the final summary.
@dataclass  # Mutable: counters change during the crawl.
class TargetStatistics:  # Running totals for one target.
    target_name: str  # Which target these numbers belong to.
    batches: int = 0  # Pages or scroll batches processed.
    links_found: int = 0  # Unique PDF links seen.
    downloaded: int = 0  # PDFs fetched and stored.
    skipped: int = 0  # PDFs already known.
    failed: int = 0  # PDFs that could not be fetched.
    bytes_downloaded: int = 0  # Total size downloaded in this run.
    started_at: float = field(default_factory=time.monotonic)  # When the crawl began.
    finished_at: float | None = None  # When the crawl ended.

    # Adds one page or batch of results to the running totals.
    def record_results(
        self, results: list[DownloadResult]
    ) -> None:  # Add a batch to the totals.
        for result in results:  # Look at each outcome.
            if result.outcome is DownloadOutcome.DOWNLOADED:  # Newly stored.
                self.downloaded += 1  # Count it.
                self.bytes_downloaded += result.size_bytes  # Add its size.
            elif result.outcome is DownloadOutcome.SKIPPED:  # Already known.
                self.skipped += 1  # Count it.
            else:  # Failed.
                self.failed += 1  # Count it.

    # Stops the clock.
    def finish(self) -> None:  # Freeze the duration.
        self.finished_at = time.monotonic()  # Remember when we stopped.

    # Uses the finish time if set, otherwise the current time.
    @property  # Computed on demand.
    def duration_seconds(self) -> float:  # How long the crawl has taken.
        return (
            self.finished_at or time.monotonic()
        ) - self.started_at  # End minus start.

    # Combines all counters into one line of text.
    def describe(self) -> str:  # One-line summary for the logs.
        return (  # Build the text.
            f"{self.target_name:<9} batches={self.batches} found={self.links_found} "  # Progress counters.
            f"downloaded={self.downloaded} ({format_bytes(self.bytes_downloaded)}) "  # Downloads and size.
            f"skipped={self.skipped} failed={self.failed} time={format_duration(self.duration_seconds)}"  # The rest.
        )  # End of the text.


# --------------------------------------------------------------------------- #
# Manifest (small, committable record of what was downloaded)
# --------------------------------------------------------------------------- #
# Tabs and newlines would break the manifest's one-row-per-line layout, so they become single
# spaces.
def clean_field(value: str) -> str:  # Make a value safe for a tab-separated line.
    return " ".join(value.split())  # Collapse tabs, newlines and repeated spaces.


# One row of the manifest text file.
@dataclass(frozen=True)  # Immutable manifest row.
class ManifestEntry:  # One downloaded PDF.
    key: str  # Stable id of the PDF.
    target: str = ""  # Which target it came from.
    size_bytes: int = 0  # Size of the stored PDF.
    downloaded_at: str = ""  # UTC download time.
    title: str = ""  # Title shown on the page.

    # Turns the entry into tab-separated text.
    def to_line(self) -> str:  # Serialise to one line.
        values = [
            self.key,
            self.target,
            str(self.size_bytes),
            self.downloaded_at,
            self.title,
        ]  # Columns in file order.
        return "\t".join(clean_field(value) for value in values)  # Join with tabs.

    # The reverse of to_line. Short rows are padded so older manifests still load.
    @classmethod  # Alternative constructor.
    def from_line(cls, line: str) -> "ManifestEntry":  # Parse one line.
        columns = line.rstrip("\r\n").split("\t")  # Split into columns.
        columns += [""] * (5 - len(columns))  # Pad short, older-format lines.
        size_text = columns[2].strip()  # Raw size column.
        return cls(  # Build the entry.
            key=columns[0].strip(),  # Stable id.
            target=columns[1].strip(),  # Target name.
            size_bytes=(
                int(size_text) if size_text.isdigit() else 0
            ),  # Size, or 0 if missing.
            downloaded_at=columns[3].strip(),  # Timestamp.
            title=columns[4].strip(),  # Title.
        )  # End of the constructor call.


# The small text file that remembers what has been downloaded, even when the large database is not
# available (for example on a fresh clone).
class DownloadManifest:  # Record of downloaded PDFs, appended as we go.
    # Only remembers the path; load() does the reading.
    def __init__(self, path: Path) -> None:  # Bind to a file.
        self.path = path  # Where the manifest lives.
        self.entries: dict[str, ManifestEntry] = (
            {}
        )  # In-memory copy keyed by stable id.

    # Reads every row into a dictionary, so later lookups are instant.
    def load(self) -> None:  # Read the file into memory.
        skipped_lines = 0  # Lines that could not be used.
        if self.path.exists():  # A fresh checkout may have none.
            for line in self.path.read_text(
                encoding="utf-8"
            ).splitlines():  # One entry per line.
                stripped_line = line.strip()  # Ignore surrounding whitespace.
                if not stripped_line or stripped_line.startswith(
                    "#"
                ):  # Blank or comment.
                    continue  # Nothing to load.
                entry = ManifestEntry.from_line(line)  # Parse the line.
                if not entry.key:  # No usable key.
                    skipped_lines += 1  # Count it.
                    continue  # Move on.
                self.entries.setdefault(
                    entry.key, entry
                )  # Keep the first entry per key.
        ignored_note = (
            f" ({skipped_lines} unusable lines ignored)" if skipped_lines else ""
        )  # Optional warning text.
        logger.info(
            "Manifest loaded from %s: %d known PDFs%s.",
            self.path,
            len(self.entries),
            ignored_note,
        )  # Report.

    # True if this key was downloaded in this or an earlier run.
    def contains(self, key: str) -> bool:  # Has this PDF been downloaded before?
        return key in self.entries  # Dictionary lookup.

    # Appends new rows immediately, so an interrupted run loses nothing. Rows already known, or
    # repeated in the same call, are not written again.
    def add_many(
        self, new_entries: list[ManifestEntry]
    ) -> int:  # Append several entries at once.
        unseen_entries = list(
            {
                entry.key: entry
                for entry in new_entries
                if entry.key not in self.entries
            }.values()
        )  # New keys, no repeats.
        if not unseen_entries:  # Nothing new.
            return 0  # Nothing to write.
        file_has_content = (
            self.path.exists() and self.path.stat().st_size > 0
        )  # Existing non-empty file?
        needs_leading_newline = False  # Whether the last line lacks its newline.
        if file_has_content:  # Check the final byte.
            with self.path.open("rb") as existing_file:  # Open in binary mode.
                existing_file.seek(-1, os.SEEK_END)  # Jump to the last byte.
                needs_leading_newline = (
                    existing_file.read(1) != b"\n"
                )  # True if no trailing newline.
        with self.path.open(
            "a", encoding="utf-8", newline="\n"
        ) as manifest_file:  # Append so a crash loses nothing.
            if not file_has_content:  # Brand-new file.
                manifest_file.write(MANIFEST_HEADER)  # Write the header.
            elif needs_leading_newline:  # Protect the previous line.
                manifest_file.write("\n")  # Finish it first.
            for entry in unseen_entries:  # Write each new row.
                self.entries[entry.key] = entry  # Remember it in memory.
                manifest_file.write(entry.to_line() + "\n")  # One row per line.
        return len(unseen_entries)  # How many were added.

    # Rewrites the file in sorted order for tidy Git changes. It writes a temporary file first and
    # then swaps it in, so a crash cannot leave a half-written manifest.
    def compact(self) -> None:  # Rewrite the file sorted, without risking data loss.
        if not self.entries:  # Nothing to write.
            return  # Leave any existing file alone.
        sorted_entries = sorted(
            self.entries.values(), key=lambda entry: (entry.target, entry.key)
        )  # Stable order.
        content = MANIFEST_HEADER + "".join(
            entry.to_line() + "\n" for entry in sorted_entries
        )  # Header plus rows.
        temporary_path = self.path.with_name(
            self.path.name + ".tmp"
        )  # Sibling file for the swap.
        temporary_path.write_text(
            content, encoding="utf-8", newline="\n"
        )  # Write the new file first.
        os.replace(temporary_path, self.path)  # Atomically swap it in.
        logger.info(
            "Manifest saved: %d PDFs in %s.", len(self.entries), self.path
        )  # Confirm.

    # Number of known PDFs for each listing.
    def count_by_target(self) -> dict[str, int]:  # Entries per target.
        counts: dict[str, int] = {}  # Target name to count.
        for entry in self.entries.values():  # Walk every entry.
            counts[entry.target or "unknown"] = (
                counts.get(entry.target or "unknown", 0) + 1
            )  # Increment.
        return dict(sorted(counts.items()))  # Sorted for stable output.


# --------------------------------------------------------------------------- #
# Database (PDF contents)
# --------------------------------------------------------------------------- #
# All SQLite work is here. Each PDF is one row, with the file bytes stored in the content column.
class PdfDatabase:  # Thin wrapper around the SQLite file.
    OPTIONAL_COLUMNS = {
        "source_url": "TEXT",
        "title": "TEXT",
        "content": "BLOB",
    }  # Columns added to older databases.

    # Opens the database file, creating it if needed.
    def __init__(self, path: Path) -> None:  # Open or create the database.
        self.path = path  # Where the database lives.
        self.connection = sqlite3.connect(path)  # Open the connection.
        logger.debug("Opened database %s.", path)  # Trace the open.

    # Creates the table on first use and adds any columns missing from an older database.
    def initialise(self) -> None:  # Create or upgrade the table.
        self.connection.execute("""  -- Create the table if it is missing.
            CREATE TABLE IF NOT EXISTS pdfs (  -- One row per PDF.
                url         TEXT PRIMARY KEY,  -- Stable key of the PDF.
                source_url  TEXT,  -- Last URL used to fetch it.
                target      TEXT NOT NULL,  -- 'products' or 'solutions'.
                filename    TEXT NOT NULL,  -- Logical filename (never written to disk).
                title       TEXT,  -- Title shown on the page.
                status      TEXT NOT NULL,  -- 'stored' or 'failed'.
                error       TEXT,  -- Reason for the last failure.
                content     BLOB,  -- The PDF bytes.
                updated_at  TEXT NOT NULL  -- UTC time of the last change.
            )  -- End of the table.
        """)  # Run the statement.
        existing_columns = {
            column_row[1]
            for column_row in self.connection.execute("PRAGMA table_info(pdfs)")
        }  # Columns present.
        for (
            column_name,
            column_type,
        ) in self.OPTIONAL_COLUMNS.items():  # Check later-version columns.
            if column_name not in existing_columns:  # An older database lacks it.
                self.connection.execute(
                    f"ALTER TABLE pdfs ADD COLUMN {column_name} {column_type}"
                )  # Add it.
                logger.info(
                    "Database upgraded: added column '%s'.", column_name
                )  # Tell the user.
        self.connection.commit()  # Save schema changes.

    # Releases the database file.
    def close(self) -> None:  # Release the file.
        logger.debug("Closing database %s.", self.path)  # Trace the close.
        self.connection.close()  # Close the connection.

    # Only successful rows count, so failed downloads are tried again next run.
    def is_stored(self, key: str) -> bool:  # Is this PDF already saved?
        row = self.connection.execute(
            "SELECT status FROM pdfs WHERE url = ?", (key,)
        ).fetchone()  # Look it up.
        return bool(row) and row[0] == "stored"  # True only if it succeeded before.

    # Stores a successful download.
    def save_pdf(
        self, link: PdfLink, target_name: str, content: bytes
    ) -> None:  # Store a PDF.
        self.write_row(link, target_name, "stored", "", content)  # Success row.

    # Stores why a download failed, with the message cut to 300 characters.
    def save_failure(
        self, link: PdfLink, target_name: str, error: str
    ) -> None:  # Record a failure.
        self.write_row(
            link, target_name, "failed", error[:300], None
        )  # Failure row without content.

    # An 'upsert': inserts a new row, or updates the existing row with the same key. The ?
    # placeholders pass values safely. A failure never overwrites a stored PDF.
    def write_row(
        self,
        link: PdfLink,
        target_name: str,
        status: str,
        error: str,
        content: bytes | None,
    ) -> None:  # Upsert one row.
        logger.debug(
            "Writing row: key=%s status=%s bytes=%d error=%r",
            link.key,
            status,
            len(content or b""),
            error,
        )  # Trace the write.
        self.connection.execute(  # Reruns update existing rows.
            """  -- Insert or update.
            INSERT INTO pdfs (url, source_url, target, filename, title, status, error, content, updated_at)  -- Columns.
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)  -- Safely bound values.
            ON CONFLICT(url) DO UPDATE SET  -- If the key exists, update it.
                source_url = excluded.source_url,  -- Newest fetch URL.
                target = excluded.target,  -- Target name.
                filename = excluded.filename,  -- Filename.
                title = excluded.title,  -- Title.
                status = excluded.status,  -- New status.
                error = excluded.error,  -- New error, or cleared.
                content = excluded.content,  -- New PDF bytes.
                updated_at = excluded.updated_at  -- New timestamp.
            WHERE pdfs.status != 'stored' OR excluded.status = 'stored'  -- A failure never erases a stored PDF.
            """,  # End of the SQL.
            (
                link.key,
                link.url,
                target_name,
                link.filename,
                link.title,
                status,
                error,
                content,
                datetime.now(timezone.utc).isoformat(),
            ),  # Values.
        )  # End of the upsert.
        self.connection.commit()  # Persist immediately.

    # Details of every stored PDF, without loading the file bytes.
    def stored_records(
        self,
    ) -> list[tuple[str, str, str, int, str]]:  # Everything stored.
        rows = self.connection.execute(  # Query stored PDFs.
            "SELECT url, target, COALESCE(title, filename), COALESCE(LENGTH(content), 0), updated_at "  # Needed columns.
            "FROM pdfs WHERE status = 'stored'"  # Successful downloads only.
        ).fetchall()  # Fetch all rows.
        return [
            (row[0], row[1], row[2], int(row[3]), row[4]) for row in rows
        ]  # Normalise types.

    # Count and total size for each target and status.
    def summary_rows(
        self,
    ) -> list[tuple[str, str, int, int]]:  # Counts per target and status.
        return self.connection.execute(  # Group the table.
            "SELECT target, status, COUNT(*), COALESCE(SUM(LENGTH(content)), 0) "  # What to report.
            "FROM pdfs GROUP BY target, status ORDER BY target, status"  # Grouping and order.
        ).fetchall()  # Fetch all rows.


# If the database holds PDFs that the manifest does not list, add them, so the two records agree.
def seed_manifest_from_database(
    database: PdfDatabase, manifest: DownloadManifest
) -> None:  # Copy known PDFs into the manifest.
    seeded_entries = [  # One entry per stored PDF the manifest lacks.
        ManifestEntry(
            key=build_stable_key(key),
            target=target_name or "",
            size_bytes=size_bytes,
            downloaded_at=updated_at or "",
            title=title or "",
        )  # Convert the row.
        for key, target_name, title, size_bytes, updated_at in database.stored_records()  # Every stored row.
        if not manifest.contains(build_stable_key(key))  # Skip known ones.
    ]  # End of the list.
    added_count = manifest.add_many(seeded_entries)  # Append in one write.
    if added_count:  # Only log changes.
        logger.info(
            "Added %d PDFs from the database to the manifest.", added_count
        )  # Tell the user.


# --------------------------------------------------------------------------- #
# Page helpers
# --------------------------------------------------------------------------- #
# Used when something looks wrong. It logs the page address, title and visible text instead of
# saving a screenshot.
async def log_page_state(
    page: Page, label: str
) -> None:  # Log page diagnostics; writes no files.
    try:  # Diagnostics must never crash the run.
        title = await page.title()  # The tab title.
        visible_text = await page.evaluate(
            "() => (document.body ? document.body.innerText : '')"
        )  # Visible text.
        visible_text = " ".join(visible_text.split())  # Collapse whitespace.
        card_count = await page.locator(CARD_SELECTOR).count()  # Number of cards.
        logger.warning(  # Report enough about the page to see why it was empty.
            "[%s] url=%s | title=%r | frames=%d | cards=%d | visible text (%d chars): %.300s",  # Message template; each % placeholder is filled by the values below.
            label,
            page.url,
            title,
            len(page.frames),
            card_count,
            len(visible_text),
            visible_text,  # Values in the same order as the placeholders.
        )  # Summary.
    except Exception as error:  # Page may be closed or navigating.
        logger.warning("Could not read page state: %s", error)  # Just log it.


# Subscribes to browser events so console messages, requests and errors appear in the log. A lambda
# is a small unnamed function run when the event happens.
def attach_diagnostics(page: Page) -> None:  # Log browser-side problems at DEBUG level.
    page.on(
        "console",
        lambda message: logger.debug(
            "Browser console [%s]: %.300s", message.type, message.text
        ),
    )  # Page console.
    page.on(
        "request",
        lambda request: logger.debug(
            "Request: %s %s %.200s", request.method, request.resource_type, request.url
        ),
    )  # Outgoing.
    page.on(
        "response",
        lambda response: logger.debug(
            "Response: %s %.200s", response.status, response.url
        ),
    )  # Incoming.
    page.on(
        "framenavigated",
        lambda frame: logger.debug("Frame navigated: %.200s", frame.url),
    )  # Navigation.
    page.on(
        "pageerror",
        lambda page_error: logger.debug("Page script error: %s", page_error),
    )  # JavaScript errors.
    page.on(
        "requestfailed",
        lambda request: logger.debug(
            "Request failed: %s %.120s", request.method, request.url
        ),
    )  # Network failures.


# Finds PDFs in two ways, in the page and every iframe: normal links, and addresses hidden inside
# the page source. A dictionary keyed by stable id removes duplicates.
async def collect_pdf_links(
    page: Page,
) -> list[PdfLink]:  # Every PDF link in the page and its frames.
    discovered: dict[str, PdfLink] = {}  # Stable key to link, in discovery order.
    for frame in page.frames:  # Main page and iframes.
        try:  # Frames can detach mid-read.
            anchors = await frame.eval_on_selector_all(
                "a[href]", ANCHOR_JAVASCRIPT
            )  # Read hrefs and titles.
            for anchor in anchors:  # Each link.
                href = (anchor.get("href") or "").strip()  # Raw href.
                if not href:  # Empty value.
                    continue  # Nothing to use.
                try:  # One malformed href must not hide the rest of the frame.
                    url = urljoin(frame.url, href)  # Make it absolute.
                    is_pdf_path = looks_like_pdf(url)  # PDF by URL?
                except ValueError:  # Unparseable URL.
                    continue  # Skip just this link.
                title = (anchor.get("name") or "").strip()  # Title on the page.
                is_web_link = url.lower().startswith(
                    "http"
                )  # Ignore javascript: and mailto: links.
                if is_web_link and (
                    is_pdf_path or title.lower().endswith(".pdf")
                ):  # PDF by URL or by title.
                    link = PdfLink(url=url, title=title)  # Build the link.
                    discovered.setdefault(link.key, link)  # Keep the first per key.
            source = html.unescape(
                await frame.content()
            )  # Raw HTML with entities decoded.
            source = source.replace("\\/", "/").replace(
                "\\u0026", "&"
            )  # Decode JSON escapes before matching.
            for url in PDF_IN_SOURCE_PATTERN.findall(source):  # URLs hidden in scripts.
                if looks_like_pdf(url):  # PDF links only.
                    link = PdfLink(url=url)  # No title known.
                    discovered.setdefault(link.key, link)  # Keep the first per key.
        except Exception as error:  # Frame unreadable.
            logger.debug("Skipping an unreadable frame: %s", error)  # Note it quietly.
    return list(discovered.values())  # Unique links.


# Pages fill in gradually. This polls until the links differ from the previous page and are the same
# on two checks in a row, or until time runs out.
async def wait_for_stable_links(
    page: Page, seconds: float, previous_links: list[PdfLink] | None = None
) -> list[PdfLink]:  # Wait until the list settles.
    previous_keys = {
        link.key for link in previous_links or []
    }  # Content that must be replaced.
    event_loop = asyncio.get_running_loop()  # Monotonic clock.
    deadline = event_loop.time() + seconds  # When we give up.
    last_keys: set[str] = set()  # Keys seen on the previous poll.
    latest_links: list[PdfLink] = []  # Best answer so far.
    while event_loop.time() < deadline:  # Poll until then.
        links = await collect_pdf_links(page)  # Look now.
        keys = {link.key for link in links}  # Compare by identity.
        if keys and keys != previous_keys:  # New content is showing.
            if keys == last_keys:  # Unchanged since the last poll.
                return links  # The list has finished rendering.
            latest_links = links  # Still rendering.
        last_keys = keys  # Remember for the next poll.
        await asyncio.sleep(1.5)  # Pause before checking again.
    return latest_links  # Empty if nothing new ever appeared.


# A consent banner can cover buttons, so click it away if one is visible.
async def dismiss_cookie_banner(page: Page) -> None:  # Close a consent banner if shown.
    for selector in COOKIE_BANNER_SELECTORS:  # Try each known button.
        try:  # A missing banner is normal.
            button = page.locator(selector).first  # First match.
            if (
                await button.count() > 0 and await button.is_visible()
            ):  # Button is on screen.
                await button.click(timeout=3_000)  # Click it.
                logger.info("Dismissed cookie banner via %s.", selector)  # Log it.
                await asyncio.sleep(1)  # Let it animate away.
                return  # One click is enough.
        except PlaywrightError:  # Not clickable or gone.
            continue  # Try the next selector.


# Asks the products list for 60 items per page, which means fewer Next clicks. If the control cannot
# be used, the default size is kept.
async def set_page_size(
    page: Page, current_links: list[PdfLink], settings: ScraperSettings
) -> list[PdfLink]:  # Try a bigger page size.
    logger.info("Changing page size to %s.", settings.page_size)  # Log the attempt.
    try:  # Failure here is not fatal.
        dropdown = page.locator("select").filter(
            has=page.locator(f"option[value='{settings.page_size}']")
        )  # Native dropdown.
        if await dropdown.count() > 0:  # It exists.
            await dropdown.first.select_option(
                settings.page_size, timeout=10_000
            )  # Choose the size.
        else:  # Custom dropdown.
            trigger = page.locator(
                ".pagination-section.show .page-size, .page-size-select"
            ).first  # Its button.
            await trigger.click(timeout=10_000)  # Open it.
            await page.get_by_text(settings.page_size, exact=True).first.click(
                timeout=10_000
            )  # Pick the option.
    except PlaywrightError as error:  # Dropdown missing or renamed.
        logger.warning(
            "Page-size control unavailable (%s); using the default size.",
            type(error).__name__,
        )  # Carry on.
        return current_links  # Nothing changed.
    resized_links = await wait_for_stable_links(
        page, settings.page_change_wait_seconds, current_links
    )  # Wait for the bigger list.
    return resized_links or await collect_pdf_links(
        page
    )  # The list may already have had every item.


# Opens the listing in a new tab and waits until PDF links appear, retrying with a growing pause.
# 'async' and 'await' let the program do other work while waiting.
async def open_listing(
    context: BrowserContext, target: TargetConfig, settings: ScraperSettings
) -> tuple[Page, list[PdfLink]]:  # Open and wait.
    page = await context.new_page()  # New tab.
    page.set_default_timeout(settings.browser_timeout_ms)  # Default timeout.
    attach_diagnostics(page)  # Log browser problems.
    for attempt in range(1, settings.empty_render_retries + 1):  # Retry empty renders.
        logger.info(
            "Opening %s (attempt %d/%d).",
            target.url,
            attempt,
            settings.empty_render_retries,
        )  # Log attempt.
        try:  # A slow or broken load must not abort the target.
            response = await page.goto(
                target.url, wait_until="commit", timeout=settings.navigation_timeout_ms
            )  # Load.
        except PlaywrightError as error:  # Timeout or network error.
            logger.warning(
                "Loading the listing failed (attempt %d/%d): %s",
                attempt,
                settings.empty_render_retries,
                error,
            )  # Report.
            await asyncio.sleep(10 * attempt)  # Back off.
            continue  # Try again.
        logger.info(
            "HTTP status: %s.", response.status if response else "n/a"
        )  # Log status.
        try:  # Let the document finish parsing.
            await page.wait_for_load_state(
                "domcontentloaded", timeout=30_000
            )  # Up to 30 seconds.
        except PlaywrightTimeoutError:  # Still loading.
            logger.debug(
                "Page is still loading; continuing anyway."
            )  # Polling copes with it.
        await dismiss_cookie_banner(page)  # Clear overlays.
        links = await wait_for_stable_links(
            page, settings.entries_wait_seconds
        )  # Wait for PDF links.
        if links:  # The list rendered.
            if target.mode == MODE_PAGINATE:  # Only products has a page-size control.
                links = await set_page_size(
                    page, links, settings
                )  # Show more per page.
            logger.info("Listing rendered with %d PDF links.", len(links))  # Report.
            return page, links  # Success.
        logger.warning(
            "No PDF links rendered (attempt %d/%d).",
            attempt,
            settings.empty_render_retries,
        )  # Empty.
        await log_page_state(page, f"empty-listing-attempt-{attempt}")  # Log evidence.
        await asyncio.sleep(5 * attempt)  # Back off.
    raise RuntimeError(  # All retries failed.
        f"'{target.name}' listing could not be loaded or rendered after {settings.empty_render_retries} attempts. "  # What failed.
        "See the WARNING lines above for the reason."  # Where to look.
    )  # End of the raise.


# The button is usable only if it exists, is visible and is not marked disabled.
async def next_button_is_available(
    page: Page,
) -> bool:  # Is there a usable Next button?
    button = page.locator(NEXT_BUTTON_SELECTOR).last  # Last matching control.
    try:  # Reads can fail while the page changes.
        if (
            await button.count() == 0 or not await button.is_visible()
        ):  # Missing or hidden.
            return False  # Not usable.
        own_classes = (
            await button.get_attribute("class") or ""
        ).lower()  # Button classes.
        parent_classes = (
            await button.locator("xpath=..").get_attribute("class") or ""
        ).lower()  # Parent classes.
        aria_disabled = (
            await button.get_attribute("aria-disabled") or ""
        ).lower()  # Accessibility flag.
    except PlaywrightError:  # Page was busy.
        return False  # Treat as unavailable.
    return not (
        "disabled" in own_classes
        or "disabled" in parent_classes
        or aria_disabled == "true"
    )  # Enabled?


# Clicks Next and returns the new page's links. An empty list means the last page was reached. A
# button that stays enabled but changes nothing raises an error.
async def go_to_next_page(
    page: Page, previous_links: list[PdfLink], settings: ScraperSettings
) -> list[PdfLink]:  # Empty = last page.
    try:  # Short wait for the control.
        await page.locator(NEXT_BUTTON_SELECTOR).last.wait_for(
            state="attached", timeout=5_000
        )  # 5 seconds.
    except PlaywrightTimeoutError:  # Never appeared.
        logger.info("Next control not present; this is the last page.")  # Report.
        return []  # Stop.
    if not await next_button_is_available(page):  # Hidden or disabled.
        logger.info(
            "Next control is hidden or disabled; this is the last page."
        )  # Report.
        return []  # Stop.
    for attempt in range(1, settings.page_change_attempts + 1):  # Try a few clicks.
        await dismiss_cookie_banner(page)  # A late banner can block the click.
        try:  # The click can time out.
            await page.locator(NEXT_BUTTON_SELECTOR).last.click(
                timeout=15_000
            )  # Click Next.
        except PlaywrightError as error:  # Click reported a problem.
            logger.warning(
                "Next click failed (attempt %d/%d): %s",
                attempt,
                settings.page_change_attempts,
                type(error).__name__,
            )  # Report.
        # Always check for new content, even after a click error, so a page is never skipped by clicking twice.
        links = await wait_for_stable_links(
            page, settings.page_change_wait_seconds, previous_links
        )  # Wait for the next page.
        if links:  # Content changed and settled.
            return links  # Moved to a new page.
        logger.warning(
            "Page content did not change (attempt %d/%d).",
            attempt,
            settings.page_change_attempts,
        )  # No effect.
    await log_page_state(page, "pagination-stuck")  # Log evidence.
    raise RuntimeError(
        "Next is still enabled but the page never changed; the products crawl is incomplete."
    )  # Do not report success.


# Returns the number of cards and the total scrollable height. If either grows, there is more
# content.
async def measure_page(
    page: Page,
) -> tuple[int, int]:  # (card count, total scrollable height).
    try:  # The page may be updating.
        size = await page.evaluate(
            PAGE_SIZE_JAVASCRIPT, CARD_SELECTOR
        )  # Read both measures.
    except PlaywrightError as error:  # Navigating or busy.
        if page.is_closed():  # A closed window is not "no more content".
            raise  # Stop with an error.
        logger.debug("Could not measure the page: %s", error)  # Try on the next poll.
        return 0, 0  # Counts as no growth.
    return size["cards"], size["height"]  # Both measures.


# Infinite-scroll pages load more when the end comes into view. This scrolls to the last card, then
# to the very bottom, and nudges the mouse wheel in case the page listens for real scrolling.
async def scroll_to_bottom(page: Page) -> None:  # Scroll so the lazy loader fires.
    try:  # Scrolling can fail mid-update.
        last_card = page.locator(CARD_SELECTOR).last  # Last card on the page.
        if await last_card.count() > 0:  # Cards exist.
            await last_card.scroll_into_view_if_needed(
                timeout=3_000
            )  # A loader often watches the last card.
            await asyncio.sleep(1)  # Let the page notice it.
        await page.evaluate(SCROLL_JAVASCRIPT)  # Then go to the very bottom.
        await page.mouse.move(500, 400)  # Put the pointer over the page.
        await page.mouse.wheel(0, -600)  # Nudge up...
        await asyncio.sleep(0.5)  # ...let the page register it...
        await page.mouse.wheel(0, 3000)  # ...and back down with real wheel events.
        await asyncio.sleep(0.5)  # Let the wheel scroll finish.
        await page.evaluate(SCROLL_JAVASCRIPT)  # Finish exactly at the bottom.
    except PlaywrightError as error:  # Page busy or navigating.
        if page.is_closed():  # The window was closed.
            raise  # Stop with an error.
        logger.debug(
            "Scroll attempt failed (%s); will retry on the next poll.", error
        )  # Try later.


# Keeps scrolling until unseen PDFs appear (returned for downloading) or the page stops growing for
# 10 attempts in a row (returns an empty list, meaning finished). Any growth resets the count.
async def scroll_for_more(
    page: Page, seen_keys: set[str], settings: ScraperSettings
) -> list[PdfLink]:  # Empty list = finished.
    event_loop = asyncio.get_running_loop()  # Monotonic clock.
    idle_rounds = 0  # Attempts in a row with no growth.
    highest_card_count, highest_height = await measure_page(
        page
    )  # Content loaded so far.
    while idle_rounds < settings.scroll_idle_rounds:  # Continue until the limit.
        logger.info(
            "Scrolling to the bottom (attempt %d/%d without new content).",
            idle_rounds + 1,
            settings.scroll_idle_rounds,
        )  # Progress.
        deadline = event_loop.time() + settings.scroll_wait_seconds  # End of this wait.
        page_grew = False  # Whether this attempt loaded anything.
        while (
            not page_grew and event_loop.time() < deadline
        ):  # Poll until growth or timeout.
            await scroll_to_bottom(page)  # Trigger the loader.
            await asyncio.sleep(3)  # Give the site time.
            new_links = [
                link
                for link in await collect_pdf_links(page)
                if link.key not in seen_keys
            ]  # Unhandled PDFs.
            if new_links:  # A new batch loaded.
                logger.info("Scrolling loaded %d new items.", len(new_links))  # Report.
                return new_links  # Hand back for downloading; later arrivals are caught next call.
            card_count, height = await measure_page(page)  # Measure again.
            page_grew = (
                card_count > highest_card_count or height > highest_height
            )  # More to scroll?
            logger.debug(
                "Poll: cards=%d height=%d grew=%s.", card_count, height, page_grew
            )  # Poll state.
            highest_card_count = max(
                highest_card_count, card_count
            )  # Remember the maximum.
            highest_height = max(highest_height, height)  # Remember the maximum.
        idle_rounds = 0 if page_grew else idle_rounds + 1  # Growth restarts the count.
    return []  # Nothing left to scroll to.


# --------------------------------------------------------------------------- #
# Downloading
# --------------------------------------------------------------------------- #
# Gives the [3/60] numbering in download messages.
@dataclass  # Mutable counter.
class BatchProgress:  # Progress for one batch.
    total: int  # Links in the batch.
    completed: int = 0  # Links finished.

    # Counts one more finished link.
    def advance(self) -> int:  # Mark one finished.
        self.completed += 1  # Count it.
        return self.completed  # New count.


# Fetches PDFs using the browser's session (and so its cookies) and records each result.
class PdfDownloader:  # Downloads PDFs and records results.
    # A semaphore is a gate that lets only a set number of downloads run at once.
    def __init__(
        self,
        context: BrowserContext,
        database: PdfDatabase,
        manifest: DownloadManifest,
        settings: ScraperSettings,
    ) -> None:  # Set up.
        self.context = context  # Browser session and cookies.
        self.database = database  # PDF storage.
        self.manifest = manifest  # Downloaded ids.
        self.settings = settings  # Retry and concurrency settings.
        self.semaphore = asyncio.Semaphore(
            settings.download_concurrency
        )  # Limit parallel downloads.

    # Checks both records of earlier downloads.
    def is_known(self, link: PdfLink) -> bool:  # Already downloaded?
        return self.manifest.contains(link.key) or self.database.is_stored(
            link.key
        )  # Manifest or database.

    # Tries up to 3 times with a growing pause. A 404 or 410 is not retried. The content must start
    # with %PDF, and each response is released to free memory.
    async def fetch_pdf_bytes(self, link: PdfLink) -> bytes:  # Download with retries.
        last_error = "unknown error"  # Fallback message.
        attempt = 0  # Attempts made.
        for attempt in range(1, self.settings.download_retries + 1):  # Try a few times.
            is_permanent_failure = False  # Whether retrying is pointless.
            response = None  # Nothing to release yet.
            try:  # Catch and retry problems.
                response = await self.context.request.get(
                    link.url,
                    timeout=self.settings.browser_timeout_ms,
                    headers={"Referer": BASE_URL},
                )  # Fetch.
                is_permanent_failure = (
                    response.status in PERMANENT_FAILURE_STATUSES
                )  # Gone for good?
                if response.status != 200:  # Server error.
                    raise RuntimeError(f"HTTP {response.status}")  # Treat as failure.
                body = await response.body()  # Read bytes.
                if not body.startswith(b"%PDF"):  # Real PDFs start with this.
                    raise RuntimeError("response is not a PDF")  # Likely an error page.
                return body  # Success.
            except Exception as error:  # Network, status or content problem.
                last_error = str(error) or type(error).__name__  # Remember why.
                logger.debug(
                    "Attempt %d/%d failed for %s: %s",
                    attempt,
                    self.settings.download_retries,
                    link.filename,
                    last_error,
                )  # Detail.
            finally:  # Success or failure.
                if response is not None:  # A response was received.
                    await response.dispose()  # Free its body, or memory grows with every PDF.
            if (
                is_permanent_failure or attempt == self.settings.download_retries
            ):  # No point continuing.
                break  # Stop retrying.
            await asyncio.sleep(2 * attempt)  # Back off.
        plural_suffix = "" if attempt == 1 else "s"  # "attempt" or "attempts".
        raise RuntimeError(
            f"{last_error} (after {attempt} attempt{plural_suffix})"
        )  # Final failure.

    # Handles one link from start to finish. Errors are recorded rather than raised, so one bad file
    # does not stop the batch.
    async def download_link(
        self, link: PdfLink, target_name: str, progress: BatchProgress
    ) -> DownloadResult:  # Skip, download or fail.
        if self.is_known(link):  # Safety net.
            progress.advance()  # Count it.
            return DownloadResult(link, DownloadOutcome.SKIPPED)  # Nothing to do.
        async with self.semaphore:  # Limit parallel downloads.
            try:  # Record failures instead of raising.
                content = await self.fetch_pdf_bytes(link)  # Download.
                self.database.save_pdf(link, target_name, content)  # Store the bytes.
                downloaded_at = datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )  # UTC timestamp.
                self.manifest.add_many(
                    [
                        ManifestEntry(
                            link.key,
                            target_name,
                            len(content),
                            downloaded_at,
                            link.title or link.filename,
                        )
                    ]
                )  # Remember it.
            except Exception as error:  # Any download or storage problem.
                message = str(error) or type(error).__name__  # Readable reason.
                self.database.save_failure(link, target_name, message)  # Record it.
                logger.warning(
                    "[%d/%d] FAILED %s: %s",
                    progress.advance(),
                    progress.total,
                    link.title or link.filename,
                    message,
                )  # Warn.
                return DownloadResult(
                    link, DownloadOutcome.FAILED, error=message
                )  # Report failure.
            logger.info(
                "[%d/%d] Downloaded %8s  %s",
                progress.advance(),
                progress.total,
                format_bytes(len(content)),
                link.filename,
            )  # Per PDF.
            return DownloadResult(
                link, DownloadOutcome.DOWNLOADED, size_bytes=len(content)
            )  # Report success.

    # asyncio.gather runs all downloads together; the semaphore limits how many are active.
    async def download_batch(
        self, links: list[PdfLink], target_name: str
    ) -> list[DownloadResult]:  # Many at once.
        progress = BatchProgress(total=len(links))  # Shared counter.
        tasks = [
            self.download_link(link, target_name, progress) for link in links
        ]  # One per PDF.
        return list(await asyncio.gather(*tasks))  # Run all and collect.


# --------------------------------------------------------------------------- #
# Crawl
# --------------------------------------------------------------------------- #
# Counts downloaded, skipped and failed results.
def count_outcomes(
    results: list[DownloadResult],
) -> tuple[int, int, int]:  # Tally a batch.
    downloaded = sum(
        1 for result in results if result.outcome is DownloadOutcome.DOWNLOADED
    )  # Newly stored.
    skipped = sum(
        1 for result in results if result.outcome is DownloadOutcome.SKIPPED
    )  # Already known.
    failed = sum(
        1 for result in results if result.outcome is DownloadOutcome.FAILED
    )  # Failed.
    return downloaded, skipped, failed  # All three.


# The main loop for one listing: read links, skip known ones, download the rest, retry failures once
# more, then load the next page or batch.
async def crawl_target(
    browser: Browser,
    database: PdfDatabase,
    manifest: DownloadManifest,
    settings: ScraperSettings,
    target: TargetConfig,
    statistics: TargetStatistics,
) -> None:  # One target.
    context = await browser.new_context(
        accept_downloads=True, no_viewport=True
    )  # Fresh session, real window size.
    try:  # Always close the context.
        page, links = await open_listing(context, target, settings)  # First batch.
        downloader = PdfDownloader(
            context, database, manifest, settings
        )  # Download helper.
        seen_keys: set[str] = set()  # Ids handled in this run.
        batch_label = (
            "page" if target.mode == MODE_PAGINATE else "batch"
        )  # Log wording.
        batch_number = 1  # First batch.
        while True:  # Until the listing ends.
            batch_started_at = time.monotonic()  # Batch timer.
            fresh_links = [
                link for link in links if link.key not in seen_keys
            ]  # Not handled yet.
            seen_keys.update(link.key for link in fresh_links)  # Remember them.
            statistics.batches = batch_number  # Update batch count.
            statistics.links_found = len(seen_keys)  # Update unique links.
            known_links = [
                link for link in fresh_links if downloader.is_known(link)
            ]  # Downloaded earlier.
            new_links = [
                link for link in fresh_links if not downloader.is_known(link)
            ]  # Still needed.
            logger.info(  # One line announcing what this page or batch contains.
                "========== %s %d: %d links, %d to download, %d already downloaded (skipped) ==========",  # Message template for the banner.
                batch_label,
                batch_number,
                len(links),
                len(new_links),
                len(
                    known_links
                ),  # Label, number, total links, links to download, links skipped.
            )  # Banner.
            results = [
                DownloadResult(link, DownloadOutcome.SKIPPED) for link in known_links
            ]  # Count skips.
            results += await downloader.download_batch(
                new_links, target.name
            )  # Download new ones.
            failed_links = [
                result.link
                for result in results
                if result.outcome is DownloadOutcome.FAILED
            ]  # Failures.
            if failed_links:  # Retry while links are fresh.
                logger.info(
                    "Retrying %d failed downloads from this %s while their links are still valid.",
                    len(failed_links),
                    batch_label,
                )  # Explain.
                retry_results = await downloader.download_batch(
                    failed_links, target.name
                )  # Second attempt.
                results = [
                    result
                    for result in results
                    if result.outcome is not DownloadOutcome.FAILED
                ] + retry_results  # Replace failures.
            statistics.record_results(results)  # Add to totals.
            downloaded_count, skipped_count, failed_count = count_outcomes(
                results
            )  # Batch tally.
            logger.info(  # Batch summary.
                "Finished %s %d in %s: %d downloaded, %d skipped (already downloaded), %d failed. Totals: found=%d downloaded=%d (%s) skipped=%d failed=%d",  # Format.
                batch_label,
                batch_number,
                format_duration(
                    time.monotonic() - batch_started_at
                ),  # Label, number, duration.
                downloaded_count,
                skipped_count,
                failed_count,  # Batch counts.
                statistics.links_found,
                statistics.downloaded,
                format_bytes(statistics.bytes_downloaded),
                statistics.skipped,
                statistics.failed,  # Totals.
            )  # End of the log call.
            if target.mode == MODE_SCROLL:  # Infinite scroll.
                links = await scroll_for_more(
                    page, seen_keys, settings
                )  # Wait for more.
                if not links:  # Nothing new after all attempts.
                    logger.info(
                        "COMPLETED: reached the bottom; no new data after %d scroll attempts.",
                        settings.scroll_idle_rounds,
                    )  # Final message.
                    break  # Leave the loop.
            else:  # Paginated.
                links = await go_to_next_page(
                    page, links, settings
                )  # Next page's links.
                if not links:  # No next page.
                    logger.info(
                        "Pagination complete after %d pages.", batch_number
                    )  # Report.
                    break  # Leave the loop.
            batch_number += 1  # Next batch.
    finally:  # On success or error.
        statistics.finish()  # Freeze duration.
        await context.close()  # Release the context.


# Prints totals for this run, the database and the manifest.
def log_run_summary(
    all_statistics: list[TargetStatistics],
    database: PdfDatabase,
    manifest: DownloadManifest,
    run_started_at: float,
) -> None:  # Final report.
    logger.info("=" * 78)  # Separator.
    logger.info(
        "RUN SUMMARY (total time %s)",
        format_duration(time.monotonic() - run_started_at),
    )  # Heading.
    for statistics in all_statistics:  # Each crawled target.
        logger.info("THIS RUN  %s", statistics.describe())  # This run's totals.
    for (
        target_name,
        status,
        count,
        total_bytes,
    ) in database.summary_rows():  # Database totals.
        logger.info(
            "DATABASE  %-9s %-7s %6d PDFs %10s",
            target_name,
            status,
            count,
            format_bytes(total_bytes),
        )  # Per group.
    for target_name, count in manifest.count_by_target().items():  # Manifest totals.
        logger.info("MANIFEST  %-9s %6d PDFs known", target_name, count)  # Per target.
    logger.info("=" * 78)  # Separator.


# Sets up storage and the browser, crawls each selected listing, and always saves and summarises at
# the end, even after an error. Returns 0 for success and 1 if a listing failed.
async def run(
    settings: ScraperSettings, selected_targets: list[TargetConfig]
) -> int:  # Run targets, return exit code.
    run_started_at = time.monotonic()  # Total timer.
    database = PdfDatabase(settings.database_path)  # Open database.
    database.initialise()  # Create or upgrade table.
    manifest = DownloadManifest(settings.manifest_path)  # Bind manifest.
    manifest.load()  # Load known PDFs.
    seed_manifest_from_database(database, manifest)  # Merge database entries.
    logger.info(  # Record the settings used for this run.
        "Starting: targets=%s | headless=%s | database=%s | manifest=%s | concurrency=%d",  # Message template for the starting line.
        ", ".join(target.name for target in selected_targets),
        settings.headless,  # Selected target names and the browser mode.
        settings.database_path,
        settings.manifest_path,
        settings.download_concurrency,  # Output files and the number of parallel downloads.
    )  # Banner.
    exit_code = 0  # Assume success.
    all_statistics: list[TargetStatistics] = []  # For the summary.
    try:  # Always compact and summarise.
        async with async_playwright() as playwright_instance:  # Start Playwright.
            browser = await playwright_instance.chromium.launch(  # Start a Chromium browser controlled by this script.
                headless=settings.headless,  # False shows the browser window.
                args=[
                    "--start-maximized",
                    "--disable-blink-features=AutomationControlled",
                ],  # Open maximised and hide the most obvious automation flag.
            )  # Launch.
            try:  # Always close the browser.
                for target in selected_targets:  # Each target in turn.
                    token = current_target_name.set(target.name)  # Tag log lines.
                    statistics = TargetStatistics(
                        target_name=target.name
                    )  # Running totals.
                    all_statistics.append(
                        statistics
                    )  # Summarised even if the target fails.
                    try:  # One failure must not stop the others.
                        await crawl_target(
                            browser, database, manifest, settings, target, statistics
                        )  # Crawl.
                        logger.info("DONE: %s", statistics.describe())  # Final totals.
                    except Exception:  # Unexpected error.
                        logger.exception("Target failed.")  # Log traceback.
                        exit_code = 1  # Mark failure.
                    finally:  # Restore the tag.
                        current_target_name.reset(token)  # Back to "-".
            finally:  # Cleanup.
                await browser.close()  # Close Chromium.
    finally:  # Runs even on Ctrl+C.
        manifest.compact()  # Rewrite the manifest.
        log_run_summary(all_statistics, database, manifest, run_started_at)  # Report.
        database.close()  # Close database.
    return exit_code  # 0 = success.


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
# Reads the optional word 'products' or 'solutions' from the command line.
def parse_arguments(
    argument_list: list[str] | None = None,
) -> argparse.Namespace:  # Read the command line.
    parser = argparse.ArgumentParser(
        description="Download Hikvision resource-center PDFs into a SQLite database."
    )  # Parser.
    parser.add_argument(
        "target",
        nargs="?",
        choices=list(TARGETS),
        help="optional: products or solutions; omit to run both",
    )  # One argument.
    return parser.parse_args(argument_list)  # Parse and return.


# Program entry point: read arguments, set up logging, then start the asynchronous run.
def main(argument_list: list[str] | None = None) -> int:  # Entry point.
    arguments = parse_arguments(argument_list)  # Read arguments.
    settings = ScraperSettings()  # Default settings.
    configure_logging()  # Set up logging first.
    logger.debug(
        "Arguments: %s | settings: %s", arguments, settings
    )  # Starting values.
    selected_targets = (
        list(TARGETS.values())
        if arguments.target is None
        else [TARGETS[arguments.target]]
    )  # Which targets.
    try:  # Allow a clean Ctrl+C.
        return asyncio.run(run(settings, selected_targets))  # Run and return exit code.
    except KeyboardInterrupt:  # User pressed Ctrl+C.
        logger.warning(
            "Interrupted. Everything downloaded so far is already saved; run again to resume."
        )  # Reassure.
        return 130  # Conventional Ctrl+C code.


if __name__ == "__main__":  # Only when executed directly.
    sys.exit(main())  # Pass the exit code to the shell.
