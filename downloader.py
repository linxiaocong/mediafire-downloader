#!/usr/bin/env python3
"""
MediaFire Downloader Script
Downloads individual files and entire folders from MediaFire.
Uses Playwright to extract direct download links and requests+tqdm for
streaming downloads with progress indicators.

Network resilience:
  * All HTTP requests are retried with exponential backoff.
  * File downloads are written to a ``.part`` file and resumed with HTTP
    Range requests, so an interrupted transfer continues where it stopped
    instead of restarting from zero.
  * Downloads are verified against the expected content length, so a
    truncated transfer is reported as a failure rather than a success.
"""

import os
import sys
import re
import time
import argparse
import requests
from urllib.parse import unquote
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from tqdm import tqdm


# ---------------------------------------------------------------------------
# Retry / timeout configuration
# ---------------------------------------------------------------------------

DEFAULT_MAX_RETRIES = 5      # retries *after* the initial attempt
DEFAULT_RETRY_DELAY = 2.0    # seconds, doubled on every consecutive failure
MAX_RETRY_DELAY = 60.0       # cap for the exponential backoff
CONNECT_TIMEOUT = 15         # seconds to establish a connection
READ_TIMEOUT = 60            # seconds of silence before a read is abandoned
CHUNK_SIZE = 8192            # bytes per streamed chunk
RETRY_STATUS = (408, 429, 500, 502, 503, 504)


class FolderEnumerationError(Exception):
    """Raised when a folder listing could not be fetched completely."""


def backoff_delay(attempt, base):
    """Exponential backoff: base, 2*base, 4*base ... capped at MAX_RETRY_DELAY."""
    return min(base * (2 ** max(0, attempt - 1)), MAX_RETRY_DELAY)


def make_session():
    """
    Build a requests Session used for connection pooling.

    Retries are handled explicitly by the callers rather than by an adapter,
    so that every attempt can be reported to the user and so that download
    retries can re-issue a Range request from the correct offset.
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    })
    return session


def request_with_retry(session, url, *, params=None, max_retries=DEFAULT_MAX_RETRIES,
                       retry_delay=DEFAULT_RETRY_DELAY, label="request"):
    """
    Perform a GET request, retrying transient network failures and retryable
    HTTP status codes with exponential backoff.

    Returns the successful Response, or raises the last exception.
    """
    last_error = None
    for attempt in range(1, max_retries + 2):
        try:
            resp = session.get(
                url,
                params=params,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            )
            if resp.status_code in RETRY_STATUS:
                raise requests.exceptions.HTTPError(
                    f"HTTP {resp.status_code} from server", response=resp
                )
            resp.raise_for_status()
            return resp
        except Exception as e:
            last_error = e
            if attempt > max_retries:
                break
            delay = backoff_delay(attempt, retry_delay)
            print(f"[!] {label} failed ({e}); retrying in {delay:.1f}s "
                  f"(attempt {attempt}/{max_retries})")
            time.sleep(delay)

    raise last_error


# ---------------------------------------------------------------------------
# Folder URL helpers
# ---------------------------------------------------------------------------

def is_folder_url(url):
    """Check if a URL is a MediaFire folder link."""
    return bool(re.search(r"mediafire\.com/folder/", url))


def is_file_url(url):
    """Check if a URL is a MediaFire single-file link."""
    return bool(re.search(r"mediafire\.com/file/", url))


def extract_folder_key(url):
    """
    Extract the folder key from a MediaFire folder URL.
    E.g. https://www.mediafire.com/folder/6n49l4tgmirt5/SomeName -> 6n49l4tgmirt5
    """
    match = re.search(r"mediafire\.com/folder/([a-zA-Z0-9]+)", url)
    return match.group(1) if match else None


def get_folder_file_links(folder_key, folder_name="root", session=None,
                          max_retries=DEFAULT_MAX_RETRIES, retry_delay=DEFAULT_RETRY_DELAY):
    """
    Use MediaFire's public API to list all files inside a folder (including
    nested sub-folders, recursively).

    Returns a list of file page URLs:
        https://www.mediafire.com/file/<quickkey>/<filename>/file

    Raises FolderEnumerationError if the listing could not be completed, so
    that a network failure is never mistaken for an empty/short folder.
    """
    api_base = "https://www.mediafire.com/api/1.5/folder/get_content.php"
    session = session or make_session()
    file_urls = []

    def fetch(content_type, chunk):
        params = {
            "folder_key": folder_key,
            "content_type": content_type,
            "response_format": "json",
            "chunk": chunk,
        }
        try:
            resp = request_with_retry(
                session,
                api_base,
                params=params,
                max_retries=max_retries,
                retry_delay=retry_delay,
                label=f"API request for folder '{folder_name}' ({content_type}, chunk {chunk})",
            )
            return resp.json()
        except Exception as e:
            raise FolderEnumerationError(
                f"could not list {content_type} of folder '{folder_name}' "
                f"(chunk {chunk}) after {max_retries} retries: {e}"
            ) from e

    # --- Collect files ---
    chunk = 1
    while True:
        data = fetch("files", chunk)

        result = data.get("response", {}).get("result", "")
        if result != "Success":
            error_msg = data.get("response", {}).get("message", "Unknown error")
            raise FolderEnumerationError(
                f"API error for folder '{folder_name}': {error_msg}"
            )

        folder_content = data["response"].get("folder_content", {})
        files = folder_content.get("files", [])

        if not files:
            break

        for f in files:
            quickkey = f.get("quickkey", "")
            filename = f.get("filename", "unknown")
            if quickkey:
                file_url = f"https://www.mediafire.com/file/{quickkey}/{filename}/file"
                file_urls.append(file_url)

        # Check if there are more chunks
        more_chunks = folder_content.get("more_chunks", "no")
        if more_chunks == "yes":
            chunk += 1
        else:
            break

    # --- Recursively collect files from sub-folders ---
    chunk = 1
    while True:
        data = fetch("folders", chunk)

        result = data.get("response", {}).get("result", "")
        if result != "Success":
            break

        folder_content = data["response"].get("folder_content", {})
        folders = folder_content.get("folders", [])

        if not folders:
            break

        for sub in folders:
            sub_key = sub.get("folderkey", "")
            sub_name = sub.get("name", "subfolder")
            if sub_key:
                print(f"[*]   Scanning sub-folder: {sub_name}")
                sub_files = get_folder_file_links(
                    sub_key,
                    folder_name=sub_name,
                    session=session,
                    max_retries=max_retries,
                    retry_delay=retry_delay,
                )
                file_urls.extend(sub_files)

        more_chunks = folder_content.get("more_chunks", "no")
        if more_chunks == "yes":
            chunk += 1
        else:
            break

    return file_urls


def expand_folder_urls(urls, session=None, max_retries=DEFAULT_MAX_RETRIES,
                       retry_delay=DEFAULT_RETRY_DELAY):
    """
    Given a list of URLs, expand any folder URLs into individual file URLs
    using the MediaFire API.  Non-folder URLs are kept as-is.

    Returns (expanded_urls, enumeration_errors).  A folder whose listing could
    not be completed is reported in *enumeration_errors* instead of silently
    contributing a truncated file list.
    """
    expanded = []
    errors = []
    for url in urls:
        if is_folder_url(url):
            folder_key = extract_folder_key(url)
            if not folder_key:
                print(f"[-] Could not extract folder key from: {url}")
                errors.append((url, "could not extract folder key"))
                continue

            # Extract human-readable folder name from URL for display
            parts = url.rstrip("/").split("/")
            folder_label = unquote(parts[-1]) if len(parts) > 4 else folder_key

            print(f"\n[*] Enumerating folder: {folder_label}")
            try:
                file_links = get_folder_file_links(
                    folder_key,
                    folder_name=folder_label,
                    session=session,
                    max_retries=max_retries,
                    retry_delay=retry_delay,
                )
            except FolderEnumerationError as e:
                print(f"[-] Folder enumeration failed: {e}")
                print(f"[-] Skipping folder '{folder_label}' - its listing is incomplete.")
                errors.append((url, str(e)))
                continue

            if file_links:
                print(f"[+] Found {len(file_links)} file(s) in folder '{folder_label}'")
                expanded.extend(file_links)
            else:
                print(f"[-] No files found in folder '{folder_label}'")
        else:
            expanded.append(url)
    return expanded, errors


# ---------------------------------------------------------------------------
# Download with progress, retries and resume
# ---------------------------------------------------------------------------

def _parse_content_range_total(header_value):
    """Extract the total size from a 'Content-Range: bytes X-Y/TOTAL' header."""
    match = re.search(r"/\s*(\d+)\s*$", header_value or "")
    return int(match.group(1)) if match else None


def download_with_progress(direct_url, filepath, max_retries=DEFAULT_MAX_RETRIES,
                           retry_delay=DEFAULT_RETRY_DELAY, session=None):
    """
    Stream-download a file from *direct_url* to *filepath* while displaying
    a tqdm progress bar showing size, speed, and ETA.

    The transfer is written to ``<filepath>.part`` and is resumed with an HTTP
    Range request whenever the connection drops, so a network disruption costs
    only the bytes in flight rather than the whole file.  The partial file is
    kept on failure so that a later run can continue from the same offset.

    Returns True only when the complete file has been written and its size
    matches the size advertised by the server.
    """
    own_session = session is None
    session = session or make_session()

    part_path = filepath + ".part"
    filename = os.path.basename(filepath)

    downloaded = os.path.getsize(part_path) if os.path.exists(part_path) else 0
    if downloaded > 0:
        print(f"[*] Found partial download ({downloaded:,} bytes) - attempting to resume")

    expected_total = None
    progress = None
    attempt = 0
    total_attempts = 0
    # Hard ceiling so a server that dribbles a few bytes and dies cannot loop forever.
    max_total_attempts = max(100, max_retries * 20)
    completed = False

    try:
        while True:
            total_attempts += 1
            if total_attempts > max_total_attempts:
                print(f"\n[-] Giving up: reached the ceiling of {max_total_attempts} "
                      f"download attempts for this file.")
                break

            headers = {}
            if downloaded > 0:
                headers["Range"] = f"bytes={downloaded}-"
            resume_requested = bool(headers)
            bytes_before = downloaded

            try:
                # The response is closed on every path, so a retry never leaks a
                # connection back into the shared session's pool.
                with session.get(
                    direct_url,
                    stream=True,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                    headers=headers,
                    allow_redirects=True,
                ) as resp:
                    # 416: the requested range is past the end of the resource.
                    if resp.status_code == 416:
                        if expected_total is not None and downloaded >= expected_total:
                            completed = True
                            break
                        print("[!] Server rejected the resume range; restarting from the beginning.")
                        downloaded = 0
                        if os.path.exists(part_path):
                            os.remove(part_path)
                        continue

                    if resp.status_code in RETRY_STATUS:
                        raise requests.exceptions.HTTPError(
                            f"HTTP {resp.status_code} from server", response=resp
                        )
                    resp.raise_for_status()

                    if resume_requested and resp.status_code != 206:
                        # Server ignored the Range header and restarted the body.
                        print("[!] Server ignored the resume request; restarting from the beginning.")
                        downloaded = 0
                        mode = "wb"
                    else:
                        mode = "ab" if downloaded > 0 else "wb"

                    # Determine the expected final size.
                    content_length = resp.headers.get("content-length")
                    if content_length is not None:
                        try:
                            expected_total = downloaded + int(content_length)
                        except ValueError:
                            pass
                    range_total = _parse_content_range_total(resp.headers.get("content-range"))
                    if range_total is not None:
                        expected_total = range_total

                    if progress is None:
                        progress = tqdm(
                            desc=filename,
                            total=expected_total if expected_total else None,
                            initial=downloaded,
                            unit="B",
                            unit_scale=True,
                            unit_divisor=1024,
                            ncols=80,
                            bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{rate_fmt}, {elapsed}<{remaining}]",
                        )
                    else:
                        # Re-sync the bar with the real offset after a retry.
                        progress.total = expected_total if expected_total else None
                        progress.n = downloaded
                        progress.refresh()

                    with open(part_path, mode) as f:
                        for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                            if chunk:
                                f.write(chunk)
                                downloaded += len(chunk)
                                progress.update(len(chunk))

                if expected_total is None or downloaded >= expected_total:
                    completed = True
                    break

                raise IOError(
                    f"connection closed after {downloaded:,} of {expected_total:,} bytes"
                )

            except Exception as e:
                # A meaningful number of bytes gained since the last failure means
                # real progress, so the backoff series restarts instead of
                # exhausting the retry budget on a long download that hits
                # occasional blips.  Requiring at least one full chunk stops a
                # server that dribbles a few bytes per attempt from resetting the
                # budget forever; max_total_attempts bounds the rest.
                if downloaded - bytes_before >= CHUNK_SIZE:
                    attempt = 1
                else:
                    attempt += 1

                if attempt > max_retries:
                    print(f"\n[-] Download failed after {max_retries} retries: {e}")
                    break

                delay = backoff_delay(attempt, retry_delay)
                print(f"\n[!] Network error: {e}")
                print(f"[*] Retrying in {delay:.1f}s (attempt {attempt}/{max_retries}), "
                      f"resuming at {downloaded:,} bytes")
                time.sleep(delay)
    finally:
        if progress is not None:
            progress.close()
        if own_session:
            session.close()

    if not completed:
        if os.path.exists(part_path):
            if os.path.getsize(part_path) > 0:
                print(f"[*] Partial file kept for a future resume: {part_path}")
            else:
                os.remove(part_path)
        return False

    actual_size = os.path.getsize(part_path)
    if expected_total is not None and actual_size != expected_total:
        print(f"[-] Size mismatch: got {actual_size:,} bytes, expected {expected_total:,}.")
        print(f"[*] Partial file kept for a future resume: {part_path}")
        return False

    os.replace(part_path, filepath)
    return True


# ---------------------------------------------------------------------------
# Core download logic (single file)
# ---------------------------------------------------------------------------

def download_file(url, output_dir, headless=True, max_retries=DEFAULT_MAX_RETRIES,
                  retry_delay=DEFAULT_RETRY_DELAY, session=None):
    """
    Download a single MediaFire file.
    1. Use Playwright to navigate to the MediaFire page and locate the
       download button / extract the direct download link.
    2. Stream-download the file using requests + tqdm for a progress bar,
       retrying and resuming on network disruption.
    """
    print(f"\n[+] Processing URL: {url}")

    if not is_file_url(url) and not is_folder_url(url):
        print(f"[-] URL does not appear to be a valid MediaFire file link: {url}")
        return False

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=["--disable-web-security", "--no-sandbox"],
        )

        user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
        context = browser.new_context(
            accept_downloads=True,
            user_agent=user_agent,
            viewport={"width": 1280, "height": 800},
        )

        page = context.new_page()
        page.set_default_timeout(45000)

        try:
            print(f"[*] Loading MediaFire page: {url}")
            for attempt in range(1, max_retries + 2):
                try:
                    page.goto(url, wait_until="domcontentloaded")
                    break
                except Exception as e:
                    if attempt > max_retries:
                        print(f"[-] Could not load the page after {max_retries} retries: {e}")
                        return False
                    delay = backoff_delay(attempt, retry_delay)
                    print(f"[!] Page load failed ({e}); retrying in {delay:.1f}s "
                          f"(attempt {attempt}/{max_retries})")
                    time.sleep(delay)

            page.wait_for_timeout(3000)

            title = page.title()
            print(f"[*] Page title: {title}")

            # Wait for the download button to appear
            print("[*] Waiting for download button to render on page...")
            try:
                page.wait_for_selector(
                    "a#downloadButton, a.download_link, .downloadButton",
                    state="visible",
                    timeout=15000,
                )
            except Exception:
                print("[*] Timeout waiting for specific download button. Trying fallback...")

            # Robust selector strategies for the main MediaFire download button
            selectors = [
                "a#downloadButton",
                "a.download_link",
                "a[href*='download']",
                "a:has-text('Download')",
                ".downloadButton",
            ]

            download_btn = None
            for selector in selectors:
                try:
                    locator = page.locator(selector)
                    if locator.count() > 0:
                        for i in range(locator.count()):
                            item = locator.nth(i)
                            if item.is_visible() and item.is_enabled():
                                download_btn = item
                                print(f"[+] Found download element with selector: '{selector}'")
                                break
                    if download_btn:
                        break
                except Exception:
                    continue

            if not download_btn:
                # Last-resort: scan all <a> tags for anything with "download"
                print("[-] Specific download button not found. Searching all links...")
                links = page.locator("a")
                for i in range(links.count()):
                    link = links.nth(i)
                    href = link.get_attribute("href") or ""
                    text = link.text_content() or ""
                    if "download" in href.lower() or "download" in text.lower():
                        if link.is_visible():
                            download_btn = link
                            print(f"[+] Found fallback link: text='{text.strip()}', href='{href}'")
                            break

            if not download_btn:
                print("[-] Error: Could not locate the download button on the page.")
                screenshot_path = os.path.join(output_dir, "error_screenshot.png")
                page.screenshot(path=screenshot_path)
                print(f"[*] Saved debug screenshot to: {screenshot_path}")
                return False

            download_btn.scroll_into_view_if_needed()

            # ---------------------------------------------------------------
            # Strategy: Click the button and intercept the Playwright download
            # to get the direct URL, then download via requests for progress.
            # ---------------------------------------------------------------
            print("[*] Triggering download click...")
            with page.expect_download(timeout=60000) as download_info:
                download_btn.click()

            download = download_info.value
            direct_url = download.url
            filename = download.suggested_filename
            filepath = os.path.join(output_dir, filename)

            # Cancel Playwright's own download - we'll use requests instead
            download.cancel()

            print(f"[+] Captured direct download URL for: {filename}")
            print(f"[*] Downloading with progress bar...")

            success = download_with_progress(
                direct_url,
                filepath,
                max_retries=max_retries,
                retry_delay=retry_delay,
                session=session,
            )

            if success and os.path.exists(filepath) and os.path.getsize(filepath) > 0:
                size_mb = os.path.getsize(filepath) / (1024 * 1024)
                print(f"[+] Success! Saved to: {filepath} ({size_mb:.2f} MB)")
                return True
            else:
                print("[-] Error: Download failed or file is empty.")
                return False

        except PlaywrightTimeoutError:
            print("[-] Timeout occurred while waiting for the page or download.")
            return False
        except Exception as e:
            print(f"[-] An unexpected error occurred: {e}")
            return False
        finally:
            context.close()
            browser.close()


# ---------------------------------------------------------------------------
# CLI entry-point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="MediaFire Downloader (supports files & folders)")
    parser.add_argument("urls", nargs="*", help="MediaFire file or folder URLs to download")
    parser.add_argument("-f", "--file", help="File containing list of URLs (one per line)")
    parser.add_argument("-o", "--output", default="downloads", help="Output directory (default: 'downloads')")
    parser.add_argument("--headful", action="store_true", help="Run browser in headful (visible) mode")
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_MAX_RETRIES,
        help=f"Retries after a network failure, per request (default: {DEFAULT_MAX_RETRIES}; 0 disables)",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=DEFAULT_RETRY_DELAY,
        help=f"Initial backoff in seconds, doubled per consecutive failure (default: {DEFAULT_RETRY_DELAY})",
    )

    args = parser.parse_args()

    if args.retries < 0:
        print("[-] Error: --retries cannot be negative.")
        sys.exit(1)
    if args.retry_delay < 0:
        print("[-] Error: --retry-delay cannot be negative.")
        sys.exit(1)

    # Collate URLs
    urls = []
    if args.urls:
        urls.extend(args.urls)

    if args.file:
        if os.path.exists(args.file):
            with open(args.file, "r", encoding="utf-8") as f:
                for line in f:
                    line_clean = line.strip()
                    if line_clean and not line_clean.startswith("#"):
                        urls.append(line_clean)
        else:
            print(f"[-] Error: Specified file not found: {args.file}")
            sys.exit(1)

    # If no URLs provided, check standard input
    if not urls and not sys.stdin.isatty():
        print("[*] Reading URLs from standard input...")
        for line in sys.stdin:
            line_clean = line.strip()
            if line_clean and not line_clean.startswith("#"):
                urls.append(line_clean)

    if not urls:
        print("[-] Error: No URLs provided.")
        parser.print_help()
        sys.exit(1)

    # Standardize output directory
    output_dir = os.path.abspath(args.output)
    os.makedirs(output_dir, exist_ok=True)

    session = make_session()

    # Expand folder URLs into individual file URLs
    print(f"[*] Resolving {len(urls)} input URL(s)...")
    print(f"[*] Network retries: {args.retries} (initial backoff {args.retry_delay:.1f}s)")
    expanded_urls, enumeration_errors = expand_folder_urls(
        urls,
        session=session,
        max_retries=args.retries,
        retry_delay=args.retry_delay,
    )

    if not expanded_urls:
        print("[-] Error: No downloadable file URLs found.")
        session.close()
        sys.exit(1)

    print(f"\n[*] Starting download task for {len(expanded_urls)} file(s)")
    print(f"[*] Output directory: {output_dir}")

    success_count = 0
    failures = []

    try:
        for idx, file_url in enumerate(expanded_urls, 1):
            print(f"\n{'='*50}")
            print(f"  File {idx}/{len(expanded_urls)}")
            print(f"{'='*50}")
            success = download_file(
                file_url,
                output_dir,
                headless=not args.headful,
                max_retries=args.retries,
                retry_delay=args.retry_delay,
                session=session,
            )
            if success:
                success_count += 1
            else:
                failures.append(file_url)
    finally:
        session.close()

    print("\n==============================")
    print("       DOWNLOAD SUMMARY       ")
    print("==============================")
    print(f"Total processed: {len(expanded_urls)}")
    print(f"Successful:      {success_count}")
    print(f"Failed:          {len(failures)}")

    if enumeration_errors:
        print(f"Folders skipped: {len(enumeration_errors)}")
        print("\nFolders that could not be listed:")
        for folder_url, reason in enumeration_errors:
            print(f" - {folder_url}\n   ({reason})")

    if failures:
        print("\nFailed URLs:")
        for fail in failures:
            print(f" - {fail}")
        print("\n[*] Partial '.part' files were kept - re-run the same command to resume.")

    if success_count == len(expanded_urls) and not enumeration_errors:
        print("\n[+] All downloads completed successfully!")
        sys.exit(0)
    elif success_count > 0:
        print("\n[!] Task completed with some failures.")
        sys.exit(2)
    else:
        print("\n[-] All downloads failed.")
        sys.exit(1)


if __name__ == "__main__":
    main()
