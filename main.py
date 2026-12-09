"""Hikvision resource-center PDF scraper (Playwright + SQLite).

Usage:
    python main.py                      # products first, then solutions
    python main.py products             # only products (Next-button pagination)
    python main.py solutions            # only solutions (infinite scroll)

Every other tunable value (paths, timeouts, concurrency, headless, verbose) lives in
the ScraperSettings class below.

How it works
    * products  : read every PDF link on a page, download it, click Next, repeat.
    * solutions : read every PDF card on the page, download them, scroll to the
                  bottom, wait for the next batch to load, repeat until nothing new.

Storage
    * ONE SQLite file (ScraperSettings.database_path) holds the PDFs as BLOBs. Too large for Git.
    * ONE small text manifest (ScraperSettings.manifest_path) lists what was downloaded. Commit it
      to Git: on a fresh checkout without the database the scraper still skips every
      PDF it has seen before. Matching is by stable id (not by file hash, not by
      expiring signed URL), so recompressing the PDFs elsewhere does not matter.
    * No screenshots, HTML dumps, log files or PDF files are written.

Manifest format (tab-separated, sorted, rewritten atomically at the end of each run)
    key <TAB> target <TAB> size_bytes <TAB> downloaded_at_utc <TAB> title
"""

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
from pathlib import Path  # Cleaner file and folder handling than raw strings.
from urllib.parse import parse_qs, unquote, urljoin, urlparse  # URL parsing helpers.

from playwright.async_api import (  # Import the Playwright pieces we need.
    Browser,  # Type for a running browser.
    BrowserContext,  # Type for an isolated browser session.
    Page,  # Type for a single browser tab.
    async_playwright,  # Entry point that starts Playwright.
    TimeoutError as PlaywrightTimeoutError,  # Renamed so it does not clash with the builtin.
)  # End of the Playwright import list.

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
BASE_URL = "https://www.hikvision.com/sa/support/download/resource-center/resource-center-list-page/"  # Listing page URL without the query string.
MODE_PAGINATE = "paginate"  # Load more items by clicking a Next button.
MODE_SCROLL = "scroll"  # Load more items by scrolling to the bottom (infinite scroll).
NEXT_BUTTON_SELECTOR = (
    ".pagination-section.show li span.next"  # CSS selector of the Next button.
)
CARD_SELECTOR = (
    "a.marketing-item"  # CSS selector of one item card on the solutions page.
)
COOKIE_BANNER_SELECTORS = [  # Common "accept cookies" buttons that can cover the page or block clicks.
    "#onetrust-accept-btn-handler",  # OneTrust consent banner.
    "button:has-text('Accept All')",  # Generic "Accept All" button.
    "button:has-text('Accept')",  # Generic "Accept" button.
    ".cookie-accept",  # Common class name for custom banners.
]  # End of COOKIE_BANNER_SELECTORS.
PERMANENT_FAILURE_STATUSES = (404, 410)  # HTTP statuses where retrying cannot help.
PDF_IN_SOURCE_PATTERN = re.compile(
    r"""https?:(?:\\?/){2}[^\s"'<>\\]+?\.pdf(?:\?[^\s"'<>\\]*)?""", re.IGNORECASE
)  # Finds .pdf URLs inside raw page source, including JSON-escaped ones.
ANCHOR_JAVASCRIPT = """elements => elements.map(element => {  // For every <a>: its href and the best title we can find.
    const moduleAttribute = element.getAttribute('data-at-module') || '';  // e.g. 'resource_center::solutions_Brochure/Leaflet::[Public] Name.pdf'
    const titleElement = element.querySelector('.item-title');  // Visible title element on the cards.
    const name = (titleElement ? titleElement.textContent : '') || (moduleAttribute.includes('::') ? moduleAttribute.split('::').pop() : moduleAttribute) || element.getAttribute('title') || '';  // Prefer the visible title.
    return {href: element.getAttribute('href'), name: name.trim()};  // Plain object returned to Python.
})"""  # End of ANCHOR_JAVASCRIPT.
MANIFEST_HEADER = (  # Comment block written at the top of the manifest file.
    "# Hikvision downloaded-PDF manifest (format v2). Commit this file to Git; it is small.\n"  # What the file is.
    "# Columns, tab-separated: key, target, size_bytes, downloaded_at_utc, title\n"  # Column layout.
    "# Keys are stable ids, not expiring URLs. The scraper rewrites this file sorted at the end of each run.\n"  # Maintenance note.
)  # End of MANIFEST_HEADER.


@dataclass(frozen=True)  # Immutable: a target never changes while running.
class TargetConfig:  # Describes one listing we can scrape.
    name: str  # Short name used on the command line and in logs.
    url: str  # Listing page URL.
    mode: str  # MODE_PAGINATE or MODE_SCROLL.


TARGETS = {  # All supported targets, by name.
    "products": TargetConfig(
        "products", f"{BASE_URL}?type=products", MODE_PAGINATE
    ),  # Product documents, paginated.
    "solutions": TargetConfig(
        "solutions", f"{BASE_URL}?type=solutions", MODE_SCROLL
    ),  # Solution documents, infinite scroll.
}  # End of TARGETS.


@dataclass(frozen=True)  # Immutable settings shared by the whole run.
class ScraperSettings:  # Every tunable value in one place.
    database_path: Path = Path("hikvision_v2.db")  # Main storage; too big for GitHub.
    manifest_path: Path = Path(
        "downloaded_manifest.txt"
    )  # Small list of downloaded items; safe to commit.
    headless: bool = False  # False = visible browser window.
    verbose: bool = False  # True = also log DEBUG messages.
    browser_timeout_ms: int = 60_000  # Default Playwright timeout in milliseconds.
    navigation_timeout_ms: int = (
        120_000  # Longer timeout for loading a listing page (the site can be slow after heavy use).
    )
    entries_wait_seconds: int = (
        45  # How long to wait for the list to render after loading.
    )
    page_change_wait_seconds: int = (
        20  # How long to wait for new content after clicking Next.
    )
    page_change_attempts: int = (
        3  # How many times to click Next if the content does not change.
    )
    empty_render_retries: int = (
        3  # How many times to reload a listing that renders empty.
    )
    download_concurrency: int = 4  # How many PDFs to download at the same time.
    download_retries: int = 3  # Attempts per PDF before it is recorded as failed.
    page_size: str = "60"  # Items per page to select (pagination mode only).
    scroll_wait_seconds: int = (
        30  # How long to wait after scrolling for the next batch.
    )
    scroll_idle_rounds: int = (
        2  # Empty scroll-and-wait rounds before we decide the list has ended.
    )


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
logger = logging.getLogger("hikvision")  # Logger used throughout this script.
current_target_name: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_target_name", default="-"
)  # Name of the target being processed, shown on every log line.


class TargetContextFilter(
    logging.Filter
):  # Adds the current target name to every log record.
    def filter(
        self, record: logging.LogRecord
    ) -> bool:  # Called by logging for each record.
        record.target_name = (
            current_target_name.get()
        )  # Attach the target name for the formatter.
        return True  # Never drop a record.


def configure_logging(verbose: bool) -> None:  # Set up console logging once at startup.
    handler = (
        logging.StreamHandler()
    )  # Log to the console only; no log files are written.
    handler.addFilter(
        TargetContextFilter()
    )  # Make %(target_name)s available to the format.
    handler.setFormatter(  # Define the line layout.
        logging.Formatter(
            "%(asctime)s | %(levelname)-7s | %(target_name)-9s | %(message)s"
        )  # Time | level | target | message.
    )  # End of setFormatter.
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO, handlers=[handler], force=True
    )  # Install the handler and level.
    logging.getLogger("asyncio").setLevel(
        logging.WARNING
    )  # Silence asyncio's own chatter.


def format_bytes(byte_count: int) -> str:  # Human-readable size, for example "1.5 MB".
    size = float(byte_count)  # Work in floating point while dividing.
    for unit in ("B", "KB", "MB"):  # Smaller units first.
        if size < 1024:  # Fits in this unit.
            return (
                f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            )  # Whole bytes, or one decimal place.
        size /= 1024  # Move to the next unit.
    return f"{size:.1f} GB"  # Anything larger is reported in gigabytes.


def format_duration(
    seconds: float,
) -> str:  # Human-readable duration, for example "1h 02m 03s".
    minutes, remaining_seconds = divmod(int(seconds), 60)  # Split off whole minutes.
    hours, minutes = divmod(minutes, 60)  # Split off whole hours.
    if hours:  # Long run.
        return f"{hours}h {minutes:02d}m {remaining_seconds:02d}s"  # Hours, minutes, seconds.
    if minutes:  # Medium run.
        return f"{minutes}m {remaining_seconds:02d}s"  # Minutes and seconds.
    return f"{remaining_seconds}s"  # Short run: seconds only.


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
def looks_like_pdf(url: str) -> bool:  # Quick check that a URL path points to a PDF.
    return (
        urlparse(url).path.lower().endswith(".pdf")
    )  # Ignore the query string, check the path extension.


def build_stable_key(
    url: str,
) -> str:  # Identity of a PDF that does not change between runs.
    """Content-hub links: contentId + id (the signature and expiresAt change on every load).
    Other links: the lower-cased URL path (host, scheme and ?query are ignored)."""
    if not url.lower().startswith(
        "http"
    ):  # Already a key (for example read back from the database).
        return url  # Use it as it is.
    parsed_url = urlparse(url)  # Split the URL into parts.
    if (
        "contenthub" in parsed_url.netloc.lower()
    ):  # Hikvision content-hub presigned link (no .pdf in the URL).
        parameters = parse_qs(parsed_url.query)  # Query parameters as {name: [values]}.
        content_id = (parameters.get("contentId") or [""])[0]  # Stable content id.
        file_id = (parameters.get("id") or [""])[0]  # Stable file id.
        if content_id or file_id:  # At least one id is present.
            return f"content:{content_id}:{file_id}"  # Same value on every run, whatever the signature is.
    return parsed_url.path.lower()  # For example /sa/.../some_manual_20251105.pdf


@dataclass(frozen=True)  # Immutable and hashable.
class PdfLink:  # One downloadable PDF found on a page.
    url: str  # URL to fetch (may be a short-lived signed link).
    title: str = ""  # Title shown on the page, if known.

    @property  # Computed on demand.
    def key(self) -> str:  # Stable identity used for de-duplication.
        return build_stable_key(self.url)  # Independent of signatures and expiry times.

    @property  # Computed on demand.
    def filename(
        self,
    ) -> (
        str
    ):  # Safe, readable, unique file name (used as the label inside the database).
        title_without_extension = re.sub(
            r"\.pdf$", "", self.title, flags=re.IGNORECASE
        )  # Drop a trailing .pdf from the title.
        source_name = (
            title_without_extension or Path(unquote(urlparse(self.url).path)).stem
        )  # Prefer the page title, else the URL's file name.
        readable_stem = (
            re.sub(r"[^A-Za-z0-9._-]+", "_", source_name or "document")
            .strip("_")
            .lower()[:120]
            or "document"
        )  # Sanitise, trim and cap the length.
        digest = hashlib.sha1(self.key.encode("utf-8")).hexdigest()[
            :10
        ]  # Short hash of the stable key for uniqueness.
        return f"{readable_stem}_{digest}.pdf"  # Final file name.


class DownloadOutcome(Enum):  # What happened to one PDF.
    DOWNLOADED = "downloaded"  # Fetched and stored.
    SKIPPED = "skipped"  # Already known; nothing to do.
    FAILED = "failed"  # Could not be fetched or stored.


@dataclass(frozen=True)  # Immutable result record.
class DownloadResult:  # Outcome of processing one PdfLink.
    link: PdfLink  # The link that was processed.
    outcome: DownloadOutcome  # What happened.
    size_bytes: int = 0  # Size of the stored PDF (downloads only).
    error: str = ""  # Reason for failure (failures only).


@dataclass  # Mutable: counters change during the crawl.
class TargetStatistics:  # Running totals for one target.
    target_name: str  # Which target these numbers belong to.
    batches: int = 0  # Pages (pagination) or scroll batches processed.
    links_found: int = 0  # Unique PDF links seen.
    downloaded: int = 0  # PDFs fetched and stored.
    skipped: int = 0  # PDFs already known.
    failed: int = 0  # PDFs that could not be fetched.
    bytes_downloaded: int = 0  # Total size of the PDFs downloaded in this run.
    started_at: float = field(default_factory=time.monotonic)  # When the crawl began.
    finished_at: float | None = None  # When the crawl ended (None while running).

    def record_results(
        self, results: list[DownloadResult]
    ) -> None:  # Add a batch of results to the totals.
        for result in results:  # Look at each PDF's outcome.
            if result.outcome is DownloadOutcome.DOWNLOADED:  # Newly stored.
                self.downloaded += 1  # Count it.
                self.bytes_downloaded += result.size_bytes  # Add its size.
            elif result.outcome is DownloadOutcome.SKIPPED:  # Already known.
                self.skipped += 1  # Count it.
            else:  # Failed.
                self.failed += 1  # Count it.

    def finish(self) -> None:  # Freeze the duration.
        self.finished_at = time.monotonic()  # Remember when we stopped.

    @property  # Computed on demand.
    def duration_seconds(
        self,
    ) -> float:  # How long the crawl took (or has taken so far).
        return (
            self.finished_at or time.monotonic()
        ) - self.started_at  # End minus start.

    def describe(self) -> str:  # One-line summary for the logs.
        return (  # Build the text.
            f"{self.target_name:<9} batches={self.batches} found={self.links_found} "  # Progress counters.
            f"downloaded={self.downloaded} ({format_bytes(self.bytes_downloaded)}) "  # Downloads and their size.
            f"skipped={self.skipped} failed={self.failed} time={format_duration(self.duration_seconds)}"  # Remaining counters and time.
        )  # End of the text.


# --------------------------------------------------------------------------- #
# Manifest (small, committable record of what was downloaded)
# --------------------------------------------------------------------------- #
def clean_field(value: str) -> str:  # Make a value safe for a tab-separated line.
    return " ".join(
        value.split()
    )  # Collapse tabs, newlines and repeated spaces into single spaces.


@dataclass(frozen=True)  # Immutable manifest row.
class ManifestEntry:  # One downloaded PDF.
    key: str  # Stable id of the PDF.
    target: str = ""  # Which target it came from.
    size_bytes: int = 0  # Size of the stored PDF.
    downloaded_at: str = ""  # UTC timestamp of the download.
    title: str = ""  # Title shown on the page.

    def to_line(self) -> str:  # Serialise to one tab-separated line.
        values = [
            self.key,
            self.target,
            str(self.size_bytes),
            self.downloaded_at,
            self.title,
        ]  # Columns in file order.
        return "\t".join(
            clean_field(value) for value in values
        )  # Join the cleaned columns with tabs.

    @classmethod  # Alternative constructor.
    def from_line(
        cls, line: str
    ) -> "ManifestEntry":  # Parse one line (old key-only lines are accepted too).
        columns = line.rstrip("\r\n").split("\t")  # Split into columns.
        columns += [""] * (5 - len(columns))  # Pad short (older-format) lines.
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


class DownloadManifest:  # Append-as-you-go, compact-at-the-end record of downloaded PDFs.
    def __init__(self, path: Path) -> None:  # Create an empty manifest bound to a file.
        self.path = path  # Where the manifest lives on disk.
        self.entries: dict[str, ManifestEntry] = (
            {}
        )  # In-memory copy, keyed by stable id.

    def load(self) -> None:  # Read the file into memory (a missing file is fine).
        skipped_lines = 0  # Lines that could not be used.
        if self.path.exists():  # First run on a fresh checkout has no manifest yet.
            for line in self.path.read_text(
                encoding="utf-8"
            ).splitlines():  # One entry per line.
                stripped_line = line.strip()  # Ignore surrounding whitespace.
                if not stripped_line or stripped_line.startswith(
                    "#"
                ):  # Blank line or comment.
                    continue  # Nothing to load.
                entry = ManifestEntry.from_line(line)  # Parse the line.
                if not entry.key:  # No usable key.
                    skipped_lines += 1  # Count it.
                    continue  # Move on.
                self.entries.setdefault(
                    entry.key, entry
                )  # Keep the first entry for each key.
        logger.info(
            "Manifest loaded from %s: %d known PDFs%s.",
            self.path,
            len(self.entries),
            f" ({skipped_lines} unusable lines ignored)" if skipped_lines else "",
        )  # Report what we found.

    def contains(self, key: str) -> bool:  # Has this PDF been downloaded before?
        return key in self.entries  # Dictionary lookup.

    def add_many(
        self, new_entries: list[ManifestEntry]
    ) -> int:  # Remember several PDFs, appending to the file once.
        unseen_entries = [
            entry for entry in new_entries if entry.key not in self.entries
        ]  # Only keys we do not know yet.
        if not unseen_entries:  # Nothing new.
            return 0  # Nothing to write.
        file_exists_with_content = (
            self.path.exists() and self.path.stat().st_size > 0
        )  # Is there an existing, non-empty file?
        needs_leading_newline = (
            False  # Whether the last existing line lacks its newline.
        )
        if file_exists_with_content:  # Check the final byte of the file.
            with self.path.open(
                "rb"
            ) as existing_file:  # Open in binary mode to inspect the last byte.
                existing_file.seek(-1, os.SEEK_END)  # Jump to the last byte.
                needs_leading_newline = (
                    existing_file.read(1) != b"\n"
                )  # True if the file does not end with a newline.
        with self.path.open(
            "a", encoding="utf-8", newline="\n"
        ) as manifest_file:  # Append so a crash never loses earlier lines.
            if not file_exists_with_content:  # Brand-new file.
                manifest_file.write(
                    MANIFEST_HEADER
                )  # Start with the explanatory header.
            elif needs_leading_newline:  # Protect the previous line.
                manifest_file.write("\n")  # Finish it first.
            for entry in unseen_entries:  # Write each new row.
                self.entries[entry.key] = entry  # Remember it in memory.
                manifest_file.write(entry.to_line() + "\n")  # One row per line.
        return len(unseen_entries)  # Tell the caller how many were added.

    def compact(
        self,
    ) -> (
        None
    ):  # Rewrite the file sorted, header included, without losing data on a crash.
        if not self.entries:  # Nothing to write.
            return  # Leave any existing file alone.
        sorted_entries = sorted(
            self.entries.values(), key=lambda entry: (entry.target, entry.key)
        )  # Stable order keeps Git diffs small.
        content = MANIFEST_HEADER + "".join(
            entry.to_line() + "\n" for entry in sorted_entries
        )  # Header plus every row.
        temporary_path = self.path.with_name(
            self.path.name + ".tmp"
        )  # Sibling file used for the atomic swap.
        temporary_path.write_text(
            content, encoding="utf-8", newline="\n"
        )  # Write the complete new file first.
        os.replace(
            temporary_path, self.path
        )  # Atomically swap it in; the temporary file disappears.
        logger.info(
            "Manifest saved: %d PDFs in %s.", len(self.entries), self.path
        )  # Confirm.

    def count_by_target(self) -> dict[str, int]:  # How many entries each target has.
        counts: dict[str, int] = {}  # Target name -> count.
        for entry in self.entries.values():  # Walk every entry.
            counts[entry.target or "unknown"] = (
                counts.get(entry.target or "unknown", 0) + 1
            )  # Increment.
        return dict(sorted(counts.items()))  # Sorted for stable output.


# --------------------------------------------------------------------------- #
# Database (PDF contents)
# --------------------------------------------------------------------------- #
class PdfDatabase:  # Thin wrapper around the SQLite file.
    OPTIONAL_COLUMNS = {
        "source_url": "TEXT",
        "title": "TEXT",
        "content": "BLOB",
    }  # Columns added to older databases.

    def __init__(self, path: Path) -> None:  # Open (or create) the database file.
        self.path = path  # Where the database lives.
        self.connection = sqlite3.connect(path)  # Open the SQLite connection.

    def initialise(self) -> None:  # Create the table and upgrade older databases.
        self.connection.execute("""
            CREATE TABLE IF NOT EXISTS pdfs (  -- One row per PDF.
                url           TEXT PRIMARY KEY,  -- Stable key of the PDF (see build_stable_key), unique.
                source_url    TEXT,  -- Last URL used to fetch it (signed links expire).
                target        TEXT NOT NULL,  -- 'products' or 'solutions'.
                filename      TEXT NOT NULL,  -- Logical filename for this PDF (never written to disk).
                title         TEXT,  -- Title shown on the page.
                status        TEXT NOT NULL,  -- 'stored' or 'failed'.
                error         TEXT,  -- Reason for the last failure, if any.
                content       BLOB,  -- The PDF bytes themselves.
                updated_at    TEXT NOT NULL  -- UTC timestamp of the last change.
            )
            """)  # Create the table if it is missing.  # End of CREATE TABLE.
        existing_columns = {
            column_row[1]
            for column_row in self.connection.execute("PRAGMA table_info(pdfs)")
        }  # Column names already present.
        for (
            column_name,
            column_type,
        ) in (
            self.OPTIONAL_COLUMNS.items()
        ):  # Check each column added in later versions.
            if column_name not in existing_columns:  # An older database lacks it.
                self.connection.execute(
                    f"ALTER TABLE pdfs ADD COLUMN {column_name} {column_type}"
                )  # Add it so old databases keep working.
                logger.info(
                    "Database upgraded: added column '%s'.", column_name
                )  # Tell the user.
        self.connection.commit()  # Save the schema changes.

    def close(self) -> None:  # Release the file.
        self.connection.close()  # Close the connection.

    def is_stored(self, key: str) -> bool:  # Is this PDF already saved?
        row = self.connection.execute(
            "SELECT status FROM pdfs WHERE url = ?", (key,)
        ).fetchone()  # Look the stable key up.
        return (
            bool(row) and row[0] == "stored"
        )  # True only if a row exists and it succeeded.

    def save_pdf(
        self, link: PdfLink, target_name: str, content: bytes
    ) -> None:  # Store a downloaded PDF.
        self.write_row(
            link, target_name, "stored", "", content
        )  # Success row with the PDF bytes.

    def save_failure(
        self, link: PdfLink, target_name: str, error: str
    ) -> None:  # Record a failed download.
        self.write_row(
            link, target_name, "failed", error[:300], None
        )  # Failure row without content.

    def write_row(
        self,
        link: PdfLink,
        target_name: str,
        status: str,
        error: str,
        content: bytes | None,
    ) -> None:  # Insert or update one row.
        self.connection.execute(  # Upsert so reruns update existing rows.
            """
            INSERT INTO pdfs (url, source_url, target, filename, title, status, error, content, updated_at)  -- New row.
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)  -- Values are bound safely below.
            ON CONFLICT(url) DO UPDATE SET  -- If the key exists already, update it.
                source_url = excluded.source_url,  -- Take the newest fetch URL.
                target = excluded.target,  -- Take the target name.
                filename = excluded.filename,  -- Take the filename.
                title = excluded.title,  -- Take the title.
                status = excluded.status,  -- Take the new status.
                error = excluded.error,  -- Take the new error (or clear it).
                content = excluded.content,  -- Take the new PDF bytes (NULL for failures).
                updated_at = excluded.updated_at  -- Take the new timestamp.
            """,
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
            ),  # Bound values.
        )  # End of the upsert.
        self.connection.commit()  # Persist immediately so a crash loses nothing.

    def stored_records(
        self,
    ) -> list[
        tuple[str, str, str, int, str]
    ]:  # Everything stored, for seeding the manifest.
        rows = self.connection.execute(  # Query stored PDFs.
            "SELECT url, target, COALESCE(title, filename), COALESCE(LENGTH(content), 0), updated_at "  # Columns the manifest needs.
            "FROM pdfs WHERE status = 'stored'"  # Only successful downloads.
        ).fetchall()  # Fetch all rows.
        return [
            (row[0], row[1], row[2], int(row[3]), row[4]) for row in rows
        ]  # Normalise the types.

    def summary_rows(
        self,
    ) -> list[tuple[str, str, int, int]]:  # Counts and sizes per target and status.
        return self.connection.execute(  # Group the table.
            "SELECT target, status, COUNT(*), COALESCE(SUM(LENGTH(content)), 0) "  # What to report.
            "FROM pdfs GROUP BY target, status ORDER BY target, status"  # Grouping and order.
        ).fetchall()  # Fetch all rows.


def seed_manifest_from_database(
    database: PdfDatabase, manifest: DownloadManifest
) -> None:  # Make sure an existing database's PDFs are in the manifest.
    seeded_entries = [  # Build one manifest entry per stored PDF the manifest does not know yet.
        ManifestEntry(
            key=build_stable_key(key),
            target=target_name or "",
            size_bytes=size_bytes,
            downloaded_at=updated_at or "",
            title=title or "",
        )  # Convert the database row.
        for key, target_name, title, size_bytes, updated_at in database.stored_records()  # Every stored row.
        if not manifest.contains(build_stable_key(key))  # Skip the ones already known.
    ]  # End of the list.
    added_count = manifest.add_many(seeded_entries)  # Append them all in one write.
    if added_count:  # Only log when something changed.
        logger.info(
            "Added %d PDFs from the database to the manifest.", added_count
        )  # Tell the user.


# --------------------------------------------------------------------------- #
# Page helpers
# --------------------------------------------------------------------------- #
async def log_page_state(
    page: Page, label: str
) -> None:  # Log diagnostics about a page; writes NO files.
    try:  # Diagnostics must never crash the run.
        title = await page.title()  # The tab's <title>.
        visible_text = await page.evaluate(
            "() => (document.body ? document.body.innerText : '')"
        )  # Visible text on the page.
        visible_text = " ".join(
            visible_text.split()
        )  # Collapse whitespace so it logs on one line.
        card_count = await page.locator(
            CARD_SELECTOR
        ).count()  # How many item cards exist.
        logger.warning(
            "[%s] url=%s | title=%r | frames=%d | cards=%d | visible text (%d chars): %.300s",
            label,
            page.url,
            title,
            len(page.frames),
            card_count,
            len(visible_text),
            visible_text,
        )  # Log a short summary.
    except Exception as error:  # Page may be closed or mid-navigation.
        logger.warning("Could not read page state: %s", error)  # Just log it.


def attach_diagnostics(page: Page) -> None:  # Log browser-side problems at DEBUG level.
    page.on(
        "pageerror",
        lambda page_error: logger.debug("Page script error: %s", page_error),
    )  # JavaScript errors on the page.
    page.on(
        "requestfailed",
        lambda request: logger.debug(
            "Request failed: %s %s", request.method, request.url[:120]
        ),
    )  # Network failures.


async def collect_pdf_links(
    page: Page,
) -> list[PdfLink]:  # Gather every PDF link visible in the page and its frames.
    """PDF links from anchors and raw source of every frame, de-duplicated by stable key, in order."""
    discovered: dict[str, PdfLink] = (
        {}
    )  # Stable key -> link; a dict keeps insertion order.
    for frame in page.frames:  # Check the main page and any iframes.
        try:  # Frames can detach mid-read, so guard each one.
            anchors = await frame.eval_on_selector_all(
                "a[href]", ANCHOR_JAVASCRIPT
            )  # Read every link's href and title.
            for anchor in anchors:  # Walk through each link.
                href = (anchor.get("href") or "").strip()  # Raw href attribute.
                if not href:  # Skip empty values.
                    continue  # Nothing to use.
                url = urljoin(
                    frame.url, href
                )  # Turn relative links into absolute ones.
                title = (
                    anchor.get("name") or ""
                ).strip()  # The title shown on the page.
                if looks_like_pdf(url) or title.lower().endswith(
                    ".pdf"
                ):  # PDF by URL path, or by title (content-hub links have no .pdf in the URL; .jpg cards are skipped).
                    link = PdfLink(url=url, title=title)  # Build the link.
                    discovered.setdefault(
                        link.key, link
                    )  # Keep the first link for each key.
            source = await frame.content()  # Get the frame's raw HTML.
            for match in PDF_IN_SOURCE_PATTERN.findall(
                html.unescape(source)
            ):  # Find PDF URLs hidden in scripts or JSON.
                url = match.replace("\\/", "/")  # Un-escape JSON-style slashes.
                if looks_like_pdf(url):  # Keep only PDF links.
                    link = PdfLink(url=url)  # Build the link (no title known).
                    discovered.setdefault(
                        link.key, link
                    )  # Keep the first link for each key.
        except Exception:  # Frame detached or unreadable.
            logger.debug("Skipping an unreadable frame.")  # Note it quietly.
            continue  # Move on to the next frame.
    return list(discovered.values())  # Unique links in the order found.


async def wait_for_links(
    page: Page, seconds: float
) -> list[PdfLink]:  # Wait until at least one PDF link shows up.
    event_loop = asyncio.get_running_loop()  # Provides a monotonic clock.
    deadline = event_loop.time() + seconds  # Absolute time when we give up.
    while event_loop.time() < deadline:  # Keep polling until the deadline.
        links = await collect_pdf_links(page)  # Look for PDF links right now.
        if links:  # Found something.
            return links  # Done.
        await asyncio.sleep(1.5)  # Wait a moment before checking again.
    return []  # Timed out with nothing found.


async def dismiss_cookie_banner(
    page: Page,
) -> None:  # Close a cookie/consent banner if one is showing.
    for selector in COOKIE_BANNER_SELECTORS:  # Try each known banner button.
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


async def set_page_size(
    page: Page, settings: ScraperSettings
) -> None:  # Try to switch to a bigger page size.
    """Best effort: failure to change the size is not fatal."""
    logger.info(
        "Changing page size to %s.", settings.page_size
    )  # Log what we are attempting.
    try:  # Any failure here is non-fatal.
        dropdown = page.locator("select").filter(
            has=page.locator(f"option[value='{settings.page_size}']")
        )  # Find a <select> that offers our size.
        if await dropdown.count() > 0:  # A native dropdown exists.
            await dropdown.first.select_option(
                settings.page_size, timeout=10_000
            )  # Choose the page size.
            await asyncio.sleep(3)  # Give the list time to reload.
            return  # Done.
        trigger = page.locator(
            ".pagination-section.show .page-size, .page-size-select"
        ).first  # Otherwise look for a custom dropdown trigger.
        await trigger.click(timeout=10_000)  # Open the custom dropdown.
        await page.get_by_text(settings.page_size, exact=True).first.click(
            timeout=10_000
        )  # Click the matching option.
        await asyncio.sleep(3)  # Give the list time to reload.
    except Exception as error:  # Dropdown missing, hidden or renamed.
        logger.warning(
            "Page-size control unavailable (%s); using the default size.",
            type(error).__name__,
        )  # Carry on with the default size.


async def open_listing(
    context: BrowserContext, target: TargetConfig, settings: ScraperSettings
) -> tuple[Page, list[PdfLink]]:  # Open a listing and wait for it to render.
    """Open the listing and wait for it to render, retrying on an empty render."""
    page = await context.new_page()  # Open a new tab.
    page.set_default_timeout(
        settings.browser_timeout_ms
    )  # Apply the default timeout to this tab.
    attach_diagnostics(page)  # Log browser-side problems at DEBUG level.
    for attempt in range(
        1, settings.empty_render_retries + 1
    ):  # Retry if the list comes back empty.
        logger.info(
            "Opening %s (attempt %d/%d).",
            target.url,
            attempt,
            settings.empty_render_retries,
        )  # Log the attempt.
        try:  # A slow page load must not abort the whole target.
            response = await page.goto(
                target.url, wait_until="commit", timeout=settings.navigation_timeout_ms
            )  # Return as soon as the server starts answering; scripts and ads can finish later.
        except PlaywrightTimeoutError:  # The server did not answer in time.
            logger.warning(
                "Loading the listing timed out after %ds (attempt %d/%d).",
                settings.navigation_timeout_ms // 1000,
                attempt,
                settings.empty_render_retries,
            )  # Say what happened.
            await asyncio.sleep(
                10 * attempt
            )  # Give the site a moment to recover, longer after each failure.
            continue  # Try loading it again.
        logger.info(
            "HTTP status: %s.", response.status if response else "n/a"
        )  # Log the HTTP status.
        try:  # Best effort: let the document finish parsing so the list can render.
            await page.wait_for_load_state(
                "domcontentloaded", timeout=30_000
            )  # Wait up to 30 seconds.
        except (
            PlaywrightTimeoutError
        ):  # Still loading; the polling below copes with that.
            logger.debug(
                "Page is still loading; continuing anyway."
            )  # Note it quietly.
        await dismiss_cookie_banner(
            page
        )  # Clear any consent overlay before reading the list.
        links = await wait_for_links(
            page, settings.entries_wait_seconds
        )  # Wait for PDF links to appear.
        if links:  # The list rendered.
            if (
                target.mode == MODE_PAGINATE
            ):  # Only the paginated listing has a page-size dropdown.
                await set_page_size(page, settings)  # Try to show more items per page.
                links = (
                    await wait_for_links(page, 15) or links
                )  # Re-read the list; fall back to the earlier result.
            logger.info(
                "Listing rendered with %d PDF links.", len(links)
            )  # Report what we found.
            return page, links  # Success: hand back the tab and its links.
        logger.warning(
            "No PDF links rendered (attempt %d/%d).",
            attempt,
            settings.empty_render_retries,
        )  # Nothing rendered this time.
        await log_page_state(
            page, f"empty-listing-attempt-{attempt}"
        )  # Log evidence for troubleshooting (no files).
        await asyncio.sleep(5 * attempt)  # Back off a little longer after each failure.
    raise RuntimeError(  # All retries failed: this is an error, not a clean finish.
        f"'{target.name}' listing could not be loaded or rendered after {settings.empty_render_retries} attempts. "  # First half of the message.
        "See the WARNING lines above for the page title and visible text."  # Point to the logged diagnostics.
    )  # End of the raise.


async def next_button_is_available(
    page: Page,
) -> bool:  # Is there a usable Next button right now?
    button = page.locator(NEXT_BUTTON_SELECTOR).last  # The last matching Next control.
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
    page: Page, previous_links: list[PdfLink], settings: ScraperSettings
) -> bool:  # Click Next; False means there are no more pages.
    """Click Next. Returns False when there are no further pages."""
    try:  # Short wait for the control to exist.
        await page.locator(NEXT_BUTTON_SELECTOR).last.wait_for(
            state="attached", timeout=5_000
        )  # Only wait 5 seconds, not 60.
    except PlaywrightTimeoutError:  # Control never appeared.
        logger.info(
            "Next control not present; this is the last page."
        )  # That means we are on the last page.
        return False  # Stop paginating.
    if not await next_button_is_available(page):  # Present but hidden or disabled.
        logger.info(
            "Next control is hidden or disabled; this is the last page."
        )  # Also means the last page.
        return False  # Stop paginating.
    previous_keys = [
        link.key for link in previous_links
    ]  # What the page showed before the click.
    for attempt in range(
        1, settings.page_change_attempts + 1
    ):  # Try clicking a few times.
        try:  # The click itself can time out.
            await page.locator(NEXT_BUTTON_SELECTOR).last.click(
                timeout=15_000
            )  # Click Next with a short timeout.
        except PlaywrightTimeoutError:  # Click failed.
            if not await next_button_is_available(
                page
            ):  # Did the button disappear meanwhile?
                logger.info(
                    "Next control vanished during click; this is the last page."
                )  # Then we were on the last page.
                return False  # Stop paginating.
            logger.warning(
                "Next click timed out (attempt %d/%d).",
                attempt,
                settings.page_change_attempts,
            )  # Button is there but unclickable.
            continue  # Try again.
        event_loop = asyncio.get_running_loop()  # Provides a monotonic clock.
        deadline = (
            event_loop.time() + settings.page_change_wait_seconds
        )  # How long to wait for new content.
        while event_loop.time() < deadline:  # Poll until time is up.
            await asyncio.sleep(1)  # Check once per second.
            current_links = await collect_pdf_links(
                page
            )  # Read the PDF links now on the page.
            if (
                current_links and [link.key for link in current_links] != previous_keys
            ):  # Content changed, so the click worked.
                return True  # Report that we moved to a new page.
        logger.warning(
            "Page content did not change (attempt %d/%d).",
            attempt,
            settings.page_change_attempts,
        )  # Click had no visible effect.
    logger.warning(
        "Content never changed after %d clicks; treating this as the last page.",
        settings.page_change_attempts,
    )  # Give up after all attempts.
    return False  # Stop paginating.


async def scroll_to_bottom(page: Page) -> None:  # Scroll so a lazy loader fires.
    try:  # Scrolling can fail if the page is mid-update.
        await page.evaluate(
            "() => window.scrollTo(0, document.documentElement.scrollHeight)"
        )  # Scroll the page to the very bottom.
        await page.keyboard.press(
            "End"
        )  # Also press End, which some lazy loaders listen for.
        last_card = page.locator(
            CARD_SELECTOR
        ).last  # The last card currently on the page.
        if await last_card.count() > 0:  # Cards exist.
            await last_card.scroll_into_view_if_needed(
                timeout=3_000
            )  # Scroll it into view: works even if an inner container scrolls.
    except Exception:  # Page busy or navigating.
        logger.debug(
            "Scroll attempt failed; will retry on the next poll."
        )  # Ignore and try again later.


async def scroll_for_more(
    page: Page, seen_keys: set[str], settings: ScraperSettings
) -> list[PdfLink]:  # Scroll to the bottom and wait for a new batch (infinite scroll).
    """Scroll to the bottom, wait up to scroll_wait_seconds for new PDF links.
    Returns only links not in `seen_keys`; an empty list means the end of the list."""
    event_loop = asyncio.get_running_loop()  # Provides a monotonic clock.
    for round_number in range(
        1, settings.scroll_idle_rounds + 1
    ):  # Give the site more than one chance before giving up.
        logger.info(
            "Scrolling to the bottom; waiting up to %ds for new items (round %d/%d).",
            settings.scroll_wait_seconds,
            round_number,
            settings.scroll_idle_rounds,
        )  # Log what we are doing.
        deadline = (
            event_loop.time() + settings.scroll_wait_seconds
        )  # When this round's wait ends.
        while event_loop.time() < deadline:  # Keep checking until the wait is over.
            await scroll_to_bottom(page)  # Trigger the lazy loader.
            await asyncio.sleep(3)  # Let the site react before looking again.
            current_links = await collect_pdf_links(
                page
            )  # Read every PDF link now on the page.
            new_links = [
                link for link in current_links if link.key not in seen_keys
            ]  # Keep only items we have not handled yet.
            if new_links:  # A new batch has loaded.
                logger.info(
                    "Scrolling loaded %d new items.", len(new_links)
                )  # Report it.
                return new_links  # Hand it back for downloading.
        logger.info(
            "No new items after %ds.", settings.scroll_wait_seconds
        )  # This round found nothing.
    return []  # Nothing new after every round: the list is finished.


# --------------------------------------------------------------------------- #
# Downloading
# --------------------------------------------------------------------------- #
@dataclass  # Mutable: the counter changes as downloads finish.
class BatchProgress:  # Shared progress counter for one batch.
    total: int  # How many links are in the batch.
    completed: int = 0  # How many have finished so far.

    def advance(self) -> int:  # Mark one link as finished.
        self.completed += 1  # Count it.
        return self.completed  # Return the new count for the log line.


class PdfDownloader:  # Downloads PDFs and records the results.
    def __init__(
        self,
        context: BrowserContext,
        database: PdfDatabase,
        manifest: DownloadManifest,
        settings: ScraperSettings,
    ) -> None:  # Wire up the collaborators.
        self.context = context  # Browser session (its cookies are used for requests).
        self.database = database  # Where PDF contents are stored.
        self.manifest = manifest  # Where downloaded ids are remembered.
        self.settings = settings  # Retry and concurrency settings.
        self.semaphore = asyncio.Semaphore(
            settings.download_concurrency
        )  # Cap on simultaneous downloads.

    def is_known(self, link: PdfLink) -> bool:  # Have we already downloaded this PDF?
        return self.manifest.contains(link.key) or self.database.is_stored(
            link.key
        )  # Known from an earlier run (manifest) or already stored (database).

    async def fetch_pdf_bytes(
        self, link: PdfLink
    ) -> bytes:  # Download one PDF's bytes with retries.
        last_error = "unknown error"  # Message used if every attempt fails.
        attempt = 0  # Number of attempts made so far.
        for attempt in range(
            1, self.settings.download_retries + 1
        ):  # Try a few times before giving up.
            is_permanent_failure = (
                False  # Whether retrying is pointless (the file is gone).
            )
            try:  # Any problem is caught and retried.
                response = await self.context.request.get(
                    link.url,
                    timeout=self.settings.browser_timeout_ms,
                    headers={"Referer": BASE_URL},
                )  # Fetch (following redirects) using the browser's cookies.
                is_permanent_failure = (
                    response.status in PERMANENT_FAILURE_STATUSES
                )  # "Not found" or "gone" will not fix itself.
                if response.status != 200:  # Server returned an error.
                    raise RuntimeError(
                        f"HTTP {response.status}"
                    )  # Treat it as a failure.
                body = await response.body()  # Read the response bytes.
                if not body.startswith(b"%PDF"):  # Real PDFs start with this marker.
                    raise RuntimeError(
                        "response is not a PDF"
                    )  # Probably an HTML error page.
                return body  # Success.
            except Exception as error:  # Network error, bad status or bad content.
                last_error = (
                    str(error) or type(error).__name__
                )  # Remember why it failed.
                logger.debug(
                    "Attempt %d/%d failed for %s: %s",
                    attempt,
                    self.settings.download_retries,
                    link.filename,
                    last_error,
                )  # Quiet detail for troubleshooting.
                if (
                    is_permanent_failure or attempt == self.settings.download_retries
                ):  # No point continuing.
                    break  # Stop retrying.
                await asyncio.sleep(
                    2 * attempt
                )  # Back off a little longer after each failure.
        plural_suffix = "" if attempt == 1 else "s"  # "attempt" or "attempts".
        raise RuntimeError(
            f"{last_error} (after {attempt} attempt{plural_suffix})"
        )  # Report the final failure.

    async def download_link(
        self, link: PdfLink, target_name: str, progress: BatchProgress
    ) -> DownloadResult:  # Process one PDF: skip, download or fail.
        if self.is_known(
            link
        ):  # Safety net: the crawl already filters these out before downloading.
            logger.debug(
                "[%d/%d] Already stored, skipping: %s",
                progress.advance(),
                progress.total,
                link.filename,
            )  # Quiet: thousands of these would drown the log.
            return DownloadResult(link, DownloadOutcome.SKIPPED)  # Nothing to do.
        async with self.semaphore:  # Limit how many downloads run at once.
            try:  # Any failure is recorded, not raised.
                content = await self.fetch_pdf_bytes(
                    link
                )  # Download with retries and validation.
                self.database.save_pdf(
                    link, target_name, content
                )  # Save the PDF bytes straight into the database.
                self.manifest.add_many(
                    [
                        ManifestEntry(  # Remember the id so future runs skip it, even without the database.
                            key=link.key,  # Stable id.
                            target=target_name,  # Which target it came from.
                            size_bytes=len(content),  # Size of the PDF.
                            downloaded_at=datetime.now(timezone.utc).strftime(
                                "%Y-%m-%dT%H:%M:%SZ"
                            ),  # UTC timestamp.
                            title=link.title
                            or link.filename,  # Best human-readable name.
                        )
                    ]
                )  # End of the manifest call.
            except (
                Exception
            ) as error:  # Network error, bad status, bad content, database error...
                message = str(error) or type(error).__name__  # Readable reason.
                self.database.save_failure(
                    link, target_name, message
                )  # Store the failure so it is visible in the database.
                logger.warning(
                    "[%d/%d] FAILED %s: %s",
                    progress.advance(),
                    progress.total,
                    link.title or link.filename,
                    message,
                )  # Make failures stand out.
                return DownloadResult(
                    link, DownloadOutcome.FAILED, error=message
                )  # Report the failure.
            logger.info(
                "[%d/%d] Downloaded %8s  %s",
                progress.advance(),
                progress.total,
                format_bytes(len(content)),
                link.filename,
            )  # One line per new PDF.
            return DownloadResult(
                link, DownloadOutcome.DOWNLOADED, size_bytes=len(content)
            )  # Report the success.

    async def download_batch(
        self, links: list[PdfLink], target_name: str
    ) -> list[DownloadResult]:  # Process many PDFs concurrently.
        progress = BatchProgress(total=len(links))  # Shared counter for the log lines.
        tasks = [
            self.download_link(link, target_name, progress) for link in links
        ]  # One coroutine per PDF.
        return list(
            await asyncio.gather(*tasks)
        )  # Run them all and collect the results in order.


# --------------------------------------------------------------------------- #
# Crawl
# --------------------------------------------------------------------------- #
def count_outcomes(
    results: list[DownloadResult],
) -> tuple[int, int, int]:  # Tally a batch as (downloaded, skipped, failed).
    downloaded = sum(
        1 for result in results if result.outcome is DownloadOutcome.DOWNLOADED
    )  # Newly stored.
    skipped = sum(
        1 for result in results if result.outcome is DownloadOutcome.SKIPPED
    )  # Already known.
    failed = sum(
        1 for result in results if result.outcome is DownloadOutcome.FAILED
    )  # Could not be fetched.
    return downloaded, skipped, failed  # Return all three.


async def crawl_target(
    browser: Browser,
    database: PdfDatabase,
    manifest: DownloadManifest,
    settings: ScraperSettings,
    target: TargetConfig,
) -> TargetStatistics:  # Crawl every page or batch of one target.
    statistics = TargetStatistics(
        target_name=target.name
    )  # Running totals for this target.
    context = await browser.new_context(
        accept_downloads=True, no_viewport=True
    )  # Fresh isolated session that uses the real window size.
    try:  # Make sure the context is always closed.
        page, links = await open_listing(
            context, target, settings
        )  # Open the listing and read the first batch.
        downloader = PdfDownloader(
            context, database, manifest, settings
        )  # Download helper bound to this session.
        seen_keys: set[str] = set()  # Stable ids already handled in this run.
        batch_label = (
            "page" if target.mode == MODE_PAGINATE else "batch"
        )  # Word used in the log.
        batch_number = 1  # We start on page/batch 1.
        while True:  # Loop until the listing ends.
            batch_started_at = time.monotonic()  # For the batch duration.
            fresh_links = [
                link for link in links if link.key not in seen_keys
            ]  # Drop items already handled on earlier pages or batches.
            seen_keys.update(
                link.key for link in fresh_links
            )  # Remember the new ones by their stable id.
            statistics.batches = batch_number  # Update the counter.
            statistics.links_found = len(seen_keys)  # Update the unique-link counter.
            known_links: list[PdfLink] = (
                []
            )  # PDFs we already downloaded in an earlier run.
            new_links: list[PdfLink] = []  # PDFs that still need downloading.
            for link in fresh_links:  # Sort each link into one of the two groups.
                if downloader.is_known(
                    link
                ):  # Already in the manifest or the database.
                    known_links.append(link)  # Skip it: no request is made.
                else:  # Not seen before.
                    new_links.append(link)  # Download it.
            logger.info(
                "========== %s %d: %d links on screen, %d to download, %d already downloaded (skipped) ==========",
                batch_label,
                batch_number,
                len(links),
                len(new_links),
                len(known_links),
            )  # Banner for this page or batch.
            if not links:  # A page with no PDFs at all is suspicious.
                logger.warning(
                    "This %s contained no PDF links.", batch_label
                )  # Make it visible.
            results = [
                DownloadResult(link, DownloadOutcome.SKIPPED) for link in known_links
            ]  # Count the skipped PDFs in the totals.
            results += await downloader.download_batch(
                new_links, target.name
            )  # Download only what is new.
            failed_links = [
                result.link
                for result in results
                if result.outcome is DownloadOutcome.FAILED
            ]  # Links that failed.
            if failed_links:  # Retry while the signed links are still fresh.
                logger.info(
                    "Retrying %d failed downloads from this %s while their links are still valid.",
                    len(failed_links),
                    batch_label,
                )  # Explain the retry.
                retry_results = await downloader.download_batch(
                    failed_links, target.name
                )  # Second attempt.
                results = [
                    result
                    for result in results
                    if result.outcome is not DownloadOutcome.FAILED
                ] + retry_results  # Replace the failures with the retry outcomes.
            statistics.record_results(results)  # Add this batch to the totals.
            downloaded_count, skipped_count, failed_count = count_outcomes(
                results
            )  # Tally the batch.
            logger.info(  # Batch summary line.
                "Finished %s %d in %s: %d downloaded, %d skipped (already downloaded), %d failed. Totals: found=%d downloaded=%d (%s) skipped=%d failed=%d",  # Format.
                batch_label,
                batch_number,
                format_duration(
                    time.monotonic() - batch_started_at
                ),  # Batch label, number and duration.
                downloaded_count,
                skipped_count,
                failed_count,  # Batch counts.
                statistics.links_found,
                statistics.downloaded,
                format_bytes(statistics.bytes_downloaded),
                statistics.skipped,
                statistics.failed,  # Running totals.
            )  # End of the log call.
            if target.mode == MODE_SCROLL:  # Infinite-scroll target.
                links = await scroll_for_more(
                    page, seen_keys, settings
                )  # Scroll down and wait for the next batch.
                if not links:  # Nothing new arrived.
                    logger.info(
                        "Scrolling complete after %d batches.", batch_number
                    )  # No more items.
                    break  # Leave the loop.
            else:  # Paginated target.
                if not await go_to_next_page(page, links, settings):  # Try to move on.
                    logger.info(
                        "Pagination complete after %d pages.", batch_number
                    )  # No more pages.
                    break  # Leave the loop.
                links = await collect_pdf_links(page)  # Read the new page's PDF links.
            batch_number += 1  # We are on the next page or batch now.
        return statistics  # Give the totals back to the caller.
    finally:  # Runs on success and on error.
        statistics.finish()  # Freeze the duration.
        await context.close()  # Always release the browser context.


def log_run_summary(
    all_statistics: list[TargetStatistics],
    database: PdfDatabase,
    manifest: DownloadManifest,
    run_started_at: float,
) -> None:  # Final report.
    logger.info("=" * 78)  # Visual separator.
    logger.info(
        "RUN SUMMARY (total time %s)",
        format_duration(time.monotonic() - run_started_at),
    )  # Heading with the total duration.
    for statistics in all_statistics:  # One line per crawled target.
        logger.info("THIS RUN  %s", statistics.describe())  # Totals for this run.
    for (
        target_name,
        status,
        count,
        total_bytes,
    ) in database.summary_rows():  # What the database holds overall.
        logger.info(
            "DATABASE  %-9s %-7s %6d PDFs %10s",
            target_name,
            status,
            count,
            format_bytes(total_bytes),
        )  # One line per group.
    for (
        target_name,
        count,
    ) in manifest.count_by_target().items():  # What the manifest holds overall.
        logger.info(
            "MANIFEST  %-9s %6d PDFs known", target_name, count
        )  # One line per target.
    logger.info("=" * 78)  # Visual separator.


async def run(
    settings: ScraperSettings, selected_targets: list[TargetConfig]
) -> int:  # Run the chosen targets and return an exit code.
    run_started_at = time.monotonic()  # For the total duration.
    database = PdfDatabase(settings.database_path)  # Open the database file.
    database.initialise()  # Create or upgrade the table.
    manifest = DownloadManifest(
        settings.manifest_path
    )  # Bind the manifest to its file.
    manifest.load()  # Load the list of already-downloaded PDFs (works even if the database is missing).
    seed_manifest_from_database(
        database, manifest
    )  # Merge in anything the database knows that the manifest does not.
    logger.info(  # Start-up banner.
        "Starting: targets=%s | headless=%s | database=%s | manifest=%s | concurrency=%d",  # Format.
        ", ".join(target.name for target in selected_targets),
        settings.headless,
        settings.database_path,
        settings.manifest_path,
        settings.download_concurrency,  # Values.
    )  # End of the banner.
    exit_code = 0  # Assume success.
    all_statistics: list[TargetStatistics] = []  # Results for the final summary.
    try:  # Always compact the manifest and print the summary.
        async with async_playwright() as playwright_instance:  # Start Playwright.
            browser = await playwright_instance.chromium.launch(  # Launch Chromium.
                headless=settings.headless,  # False = show the window.
                args=[
                    "--start-maximized",
                    "--disable-blink-features=AutomationControlled",
                ],  # Open maximized and hide the automation flag.
            )  # End of launch.
            try:  # Make sure the browser is always closed.
                for (
                    target
                ) in selected_targets:  # Process each requested target in turn.
                    token = current_target_name.set(
                        target.name
                    )  # Tag log lines with this target.
                    try:  # One target failing should not stop the others.
                        statistics = await crawl_target(
                            browser, database, manifest, settings, target
                        )  # Crawl it.
                        all_statistics.append(statistics)  # Keep it for the summary.
                        logger.info(
                            "DONE: %s", statistics.describe()
                        )  # Log the final totals.
                    except (
                        Exception
                    ):  # Anything unexpected, including the empty-listing error.
                        logger.exception(
                            "Target failed."
                        )  # Log with the full traceback.
                        exit_code = 1  # Remember that something failed.
                    finally:  # Always restore the log tag.
                        current_target_name.reset(token)  # Back to "-".
            finally:  # Cleanup.
                await browser.close()  # Close Chromium.
    finally:  # Runs even on Ctrl+C.
        manifest.compact()  # Rewrite the manifest sorted and atomically.
        log_run_summary(
            all_statistics, database, manifest, run_started_at
        )  # Print the report.
        database.close()  # Close the database.
    return exit_code  # 0 if everything worked, 1 otherwise.


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def parse_arguments(
    argument_list: list[str] | None = None,
) -> argparse.Namespace:  # Read the command line.
    parser = argparse.ArgumentParser(
        description="Download Hikvision resource-center PDFs into a SQLite database."
    )  # Create the parser.
    parser.add_argument(
        "target",
        nargs="?",
        choices=list(TARGETS),
        help="optional: products (pagination) or solutions (infinite scroll); omit to run products, then solutions",
    )  # The only argument: which single target (omit it to run both).
    return parser.parse_args(argument_list)  # Parse and return.


def main(
    argument_list: list[str] | None = None,
) -> int:  # Program entry point; returns the exit code.
    arguments = parse_arguments(argument_list)  # Read the command line.
    settings = (
        ScraperSettings()
    )  # All other values come from the defaults in ScraperSettings.
    configure_logging(
        settings.verbose
    )  # Set up logging first so everything else can log.
    selected_targets = (
        list(TARGETS.values())
        if arguments.target is None
        else [TARGETS[arguments.target]]
    )  # No argument: every target in order (products, then solutions).
    try:  # Allow a clean stop with Ctrl+C.
        return asyncio.run(
            run(settings, selected_targets)
        )  # Run the async program and return its exit code.
    except KeyboardInterrupt:  # The user pressed Ctrl+C.
        logger.warning(
            "Interrupted. Everything downloaded so far is already saved; run again to resume."
        )  # Reassure: each PDF is committed as it finishes.
        return 130  # Conventional exit code for Ctrl+C.


if __name__ == "__main__":  # Only run when executed directly.
    sys.exit(main())  # Run and pass the exit code to the shell.
