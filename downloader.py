#!/usr/bin/env python3
"""
MediaFire Downloader Script
Downloads individual files and entire folders from MediaFire.
Uses Playwright to extract direct download links and a streaming HTTP client
for downloads with progress indicators.

Files are downloaded concurrently by a pool of worker threads (2 by default).

Network resilience:
  * All HTTP requests are retried with exponential backoff.
  * File downloads are written to a ``.part`` file and resumed with HTTP
    Range requests, so an interrupted transfer continues where it stopped
    instead of restarting from zero.
  * Downloads are verified against the expected content length, so a
    truncated transfer is reported as a failure rather than a success.
  * Expired MediaFire direct links (403/410) trigger a fresh link resolve.
  * Cloudflare challenge pages are detected and waited out; --headful can help.
"""

import os
import sys
import re
import time
import queue
import threading
import argparse
import requests
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlparse
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from tqdm import tqdm

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except Exception:
    cffi_requests = None
    HAS_CURL_CFFI = False


# ---------------------------------------------------------------------------
# Retry / timeout configuration
# ---------------------------------------------------------------------------

DEFAULT_MAX_RETRIES = 5      # retries *after* the initial attempt
DEFAULT_RETRY_DELAY = 2.0    # seconds, doubled on every consecutive failure
MAX_RETRY_DELAY = 60.0       # cap for the exponential backoff
CONNECT_TIMEOUT = 15         # seconds to establish a connection
READ_TIMEOUT = 120           # seconds of silence before a read is abandoned
CHUNK_SIZE = 1024 * 256      # bytes per streamed chunk
RETRY_STATUS = (408, 429, 500, 502, 503, 504)

DEFAULT_CONCURRENCY = 2      # files downloaded in parallel
DEFAULT_CF_WAIT = 90         # seconds to wait for Cloudflare challenge to clear

CF_TITLES = {
    "just a moment...",
    "just a moment",
    "请稍候…",
    "请稍候...",
    "请稍候",
    "attention required! | cloudflare",
    "checking your browser before accessing",
}


class FolderEnumerationError(Exception):
    """Raised when a folder listing could not be fetched completely."""


class DirectLinkExpired(Exception):
    """Raised when the resolved MediaFire direct link has expired."""


# ---------------------------------------------------------------------------
# Concurrency helpers
# ---------------------------------------------------------------------------

_print_lock = threading.Lock()
_shutdown = threading.Event()


def log(message):
    """
    Thread-safe console output.

    tqdm.write() moves the cursor around any live progress bars, so worker
    messages never shred the bars of the downloads running alongside them.
    """
    with _print_lock:
        tqdm.write(str(message))


# --- Per-thread HTTP sessions ---------------------------------------------
# requests.Session is not guaranteed thread-safe, so each worker thread gets
# its own.  They are registered so main() can close them all on exit.

_thread_local = threading.local()
_sessions = []
_sessions_lock = threading.Lock()


def get_session():
    """Return this thread's HTTP session, creating it on first use."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = make_session()
        _thread_local.session = session
        with _sessions_lock:
            _sessions.append(session)
    return session


def get_stream_session():
    """Return this thread's streaming HTTP session (plain requests)."""
    session = getattr(_thread_local, "stream_session", None)
    if session is None:
        session = make_stream_session()
        _thread_local.stream_session = session
        with _sessions_lock:
            _sessions.append(session)
    return session


def close_all_sessions():
    """Close every session handed out by get_session()."""
    with _sessions_lock:
        pending, _sessions[:] = list(_sessions), []
    for session in pending:
        try:
            session.close()
        except Exception:
            pass


# --- In-flight output path reservation -------------------------------------
# Two MediaFire files can carry the same name (e.g. in different sub-folders).
# Downloading both at once would have the workers writing the same '.part'
# file, so concurrent claims on a path are disambiguated with a ' (n)' suffix.

_reserved_paths = set()
_reserve_lock = threading.Lock()


def reserve_path(filepath):
    """
    Claim *filepath* for the calling worker, returning the path actually
    reserved.  Only collisions with downloads that are in flight right now are
    renamed; a path that merely exists on disk is still overwritten, as before.
    """
    base, ext = os.path.splitext(filepath)
    with _reserve_lock:
        candidate = filepath
        counter = 2
        while candidate in _reserved_paths:
            candidate = f"{base} ({counter}){ext}"
            counter += 1
        _reserved_paths.add(candidate)
        return candidate


def release_path(filepath):
    """Release a claim made by reserve_path()."""
    with _reserve_lock:
        _reserved_paths.discard(filepath)


class SlotPool:
    """
    Hands out the fixed terminal rows that concurrent progress bars draw on,
    so two workers never render onto the same line.
    """

    def __init__(self, size):
        self._free = queue.Queue()
        for slot in range(size):
            self._free.put(slot)

    def acquire(self):
        return self._free.get()

    def release(self, slot):
        self._free.put(slot)


def backoff_delay(attempt, base):
    """Exponential backoff: base, 2*base, 4*base ... capped at MAX_RETRY_DELAY."""
    return min(base * (2 ** max(0, attempt - 1)), MAX_RETRY_DELAY)


def make_session():
    """
    Build an HTTP Session used for connection pooling.

    Prefers curl_cffi with browser impersonation (like ouo-bypasser) to reduce
    Cloudflare/TLS-fingerprint blocks. Falls back to plain requests.
    """
    if HAS_CURL_CFFI:
        session = cffi_requests.Session(impersonate="chrome120")
    else:
        session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return session


def make_stream_session():
    """Plain requests session for streaming downloads (curl_cffi stream API differs)."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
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
                allow_redirects=True,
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
            log(f"[!] {label} failed ({e}); retrying in {delay:.1f}s "
                f"(attempt {attempt}/{max_retries})")
            time.sleep(delay)

    raise last_error


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_cloudflare_title(title):
    t = (title or "").strip().lower()
    if not t:
        return False
    if t in CF_TITLES:
        return True
    return (
        "just a moment" in t
        or "checking your browser" in t
        or ("cloudflare" in t and "attention" in t)
        or t in ("请稍候", "请稍候…", "请稍候...")
    )


def sanitize_filename(name, fallback="download.bin"):
    name = (name or "").strip().replace("\n", " ").replace("\r", " ")
    name = re.sub(r"[\\/:*?\"<>|]+", "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = name.rstrip(". ")
    return name or fallback


def filename_from_content_disposition(cd):
    if not cd:
        return None
    # RFC 5987: filename*=UTF-8''...
    m = re.search(r"filename\*\s*=\s*([^;]+)", cd, flags=re.I)
    if m:
        val = m.group(1).strip().strip('"')
        if "''" in val:
            val = val.split("''", 1)[1]
        try:
            return sanitize_filename(unquote(val))
        except Exception:
            pass
    m = re.search(r'filename\s*=\s*"([^"]+)"', cd, flags=re.I)
    if m:
        return sanitize_filename(m.group(1))
    m = re.search(r"filename\s*=\s*([^;]+)", cd, flags=re.I)
    if m:
        return sanitize_filename(m.group(1).strip().strip('"'))
    return None


def filename_from_title(title):
    t = (title or "").strip()
    if not t or is_cloudflare_title(t):
        return None
    # Common MediaFire title forms
    t = re.sub(r"\s*[-|]\s*MediaFire\s*$", "", t, flags=re.I).strip()
    t = re.sub(r"^\s*MediaFire\s*[-|]\s*", "", t, flags=re.I).strip()
    if not t or is_cloudflare_title(t):
        return None
    return sanitize_filename(t)


def filename_from_url(url):
    try:
        name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    except Exception:
        name = ""
    name = sanitize_filename(name, fallback="")
    if not name or name.lower() in {"file", "download"}:
        return None
    return name


def pick_download_filename(response, page_title=None, direct_url=None, fallback="download.bin"):
    name = filename_from_content_disposition(response.headers.get("Content-Disposition"))
    if not name:
        name = filename_from_title(page_title)
    if not name:
        name = filename_from_url(getattr(response, "url", "") or direct_url or "")
    if not name:
        name = filename_from_url(direct_url or "")
    if not name:
        name = sanitize_filename(fallback)
    # Ensure extension if missing but present in response URL
    if "." not in os.path.basename(name):
        resp_name = filename_from_url(getattr(response, "url", "") or "")
        if resp_name and "." in resp_name:
            name = name + os.path.splitext(resp_name)[1]
    return name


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
                log(f"[*]   Scanning sub-folder: {sub_name}")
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
                log(f"[-] Could not extract folder key from: {url}")
                errors.append((url, "could not extract folder key"))
                continue

            # Extract human-readable folder name from URL for display
            parts = url.rstrip("/").split("/")
            folder_label = unquote(parts[-1]) if len(parts) > 4 else folder_key

            log(f"\n[*] Enumerating folder: {folder_label}")
            try:
                file_links = get_folder_file_links(
                    folder_key,
                    folder_name=folder_label,
                    session=session,
                    max_retries=max_retries,
                    retry_delay=retry_delay,
                )
            except FolderEnumerationError as e:
                log(f"[-] Folder enumeration failed: {e}")
                log(f"[-] Skipping folder '{folder_label}' - its listing is incomplete.")
                errors.append((url, str(e)))
                continue

            if file_links:
                log(f"[+] Found {len(file_links)} file(s) in folder '{folder_label}'")
                expanded.extend(file_links)
            else:
                log(f"[-] No files found in folder '{folder_label}'")
        else:
            expanded.append(url)
    return expanded, errors


# ---------------------------------------------------------------------------
# Download with progress, retries and resume
# ---------------------------------------------------------------------------

def _parse_content_range_total(header_value):
    """Extract the total size from a 'Content-Range: bytes X-Y/TOTAL' header."""
    match = re.search(r"/\s*(\d+|\*)\s*$", (header_value or "").strip())
    if not match:
        return None
    val = match.group(1)
    return int(val) if val.isdigit() else None


def download_with_progress(direct_url, filepath, *, session=None, referer=None,
                           page_title=None, max_retries=DEFAULT_MAX_RETRIES,
                           retry_delay=DEFAULT_RETRY_DELAY, prefix="",
                           position=0, leave=True, url_resolver=None, path_ref=None):
    """
    Stream-download a file from *direct_url* to *filepath* while displaying
    a tqdm progress bar showing size, speed, and ETA.

    The transfer is written to ``<filepath>.part`` and is resumed with an HTTP
    Range request whenever the connection drops.

    If the direct link expires (HTTP 403/410), *url_resolver* is called
    (when provided) to obtain a fresh direct URL and the download resumes.

    Returns (success: bool, final_path: str|None, error: str|None).
    """
    session = session or get_stream_session()
    part_path = filepath + ".part"
    filename = os.path.basename(filepath)

    def say(message):
        log(f"{prefix}{message}")

    downloaded = os.path.getsize(part_path) if os.path.exists(part_path) else 0
    if downloaded > 0:
        say(f"[*] Found partial download ({downloaded:,} bytes) - attempting to resume")

    expected_total = None
    progress = None
    attempt = 0
    total_attempts = 0
    max_total_attempts = max(100, max_retries * 20)
    completed = False
    current_url = direct_url
    last_error = None
    final_path = filepath

    try:
        while True:
            if _shutdown.is_set():
                last_error = "cancelled"
                say("[-] Cancelled.")
                break

            total_attempts += 1
            if total_attempts > max_total_attempts:
                last_error = f"reached retry ceiling ({max_total_attempts})"
                say(f"[-] Giving up: {last_error}.")
                break

            headers = {}
            if referer:
                headers["Referer"] = referer
            if downloaded > 0:
                headers["Range"] = f"bytes={downloaded}-"
            resume_requested = "Range" in headers
            bytes_before = downloaded

            try:
                with session.get(
                    current_url,
                    stream=True,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                    headers=headers,
                    allow_redirects=True,
                ) as resp:
                    # 416: range past end - likely already complete
                    if resp.status_code == 416:
                        if expected_total is not None and downloaded >= expected_total:
                            completed = True
                            break
                        say("[!] Server rejected the resume range; restarting from the beginning.")
                        downloaded = 0
                        if os.path.exists(part_path):
                            os.remove(part_path)
                        continue

                    # Expired direct link -> refresh
                    if resp.status_code in (403, 410):
                        raise DirectLinkExpired(f"HTTP {resp.status_code}")

                    if resp.status_code in RETRY_STATUS:
                        raise requests.exceptions.HTTPError(
                            f"HTTP {resp.status_code} from server", response=resp
                        )
                    resp.raise_for_status()

                    # Determine/refresh filename on first successful response
                    if progress is None:
                        chosen_name = pick_download_filename(
                            resp,
                            page_title=page_title,
                            direct_url=current_url,
                            fallback=filename,
                        )
                        # Keep explicit .part name stable for resume; only adjust final name
                        if chosen_name and chosen_name != filename:
                            new_final = reserve_path(os.path.join(os.path.dirname(filepath), chosen_name))
                            # release old reservation and switch
                            release_path(filepath)
                            filepath = new_final
                            final_path = filepath
                            part_path = filepath + ".part"
                            filename = os.path.basename(filepath)
                            if path_ref is not None:
                                path_ref["path"] = filepath
                            say(f"[*] Using filename: {filename}")

                    if resume_requested and resp.status_code != 206:
                        # Server ignored Range and restarted body.
                        say("[!] Server ignored the resume request; restarting from the beginning.")
                        downloaded = 0
                        mode = "wb"
                    else:
                        mode = "ab" if downloaded > 0 else "wb"

                    # Determine expected final size.
                    content_length = resp.headers.get("content-length")
                    if content_length is not None:
                        try:
                            if resp.status_code == 206:
                                # content-length is remaining bytes
                                expected_total = downloaded + int(content_length)
                            else:
                                expected_total = int(content_length)
                        except ValueError:
                            pass
                    range_total = _parse_content_range_total(resp.headers.get("content-range"))
                    if range_total is not None:
                        expected_total = range_total

                    if progress is None:
                        progress = tqdm(
                            desc=f"{prefix}{filename}" if prefix else filename,
                            total=expected_total if expected_total else None,
                            initial=downloaded,
                            unit="B",
                            unit_scale=True,
                            unit_divisor=1024,
                            ncols=80,
                            position=position,
                            leave=leave,
                            bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{rate_fmt}, {elapsed}<{remaining}]",
                        )
                    else:
                        progress.total = expected_total if expected_total else None
                        progress.n = downloaded
                        progress.refresh()

                    with open(part_path, mode) as f:
                        for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                            if not chunk:
                                continue
                            f.write(chunk)
                            downloaded += len(chunk)
                            progress.update(len(chunk))

                if expected_total is None or downloaded >= expected_total:
                    completed = True
                    break

                raise IOError(
                    f"connection closed after {downloaded:,} of {expected_total:,} bytes"
                )

            except DirectLinkExpired as e:
                last_error = str(e)
                if not url_resolver:
                    say(f"[-] Direct link expired ({e}) and no resolver is available.")
                    break
                attempt += 1
                if attempt > max_retries:
                    say(f"[-] Direct link expired and retries exhausted: {e}")
                    break
                delay = backoff_delay(attempt, retry_delay)
                say(f"[!] Direct link expired ({e}); refreshing link in {delay:.1f}s "
                    f"(attempt {attempt}/{max_retries})")
                _shutdown.wait(delay)
                try:
                    fresh = url_resolver()
                except Exception as re_err:
                    last_error = f"refresh failed: {re_err}"
                    say(f"[-] Failed to refresh direct link: {re_err}")
                    continue
                if not fresh:
                    last_error = "refresh returned no link"
                    say("[-] Failed to refresh direct link: no URL returned.")
                    continue
                current_url = fresh
                say("[*] Got refreshed direct link; resuming.")
                continue

            except Exception as e:
                last_error = str(e)
                # A meaningful number of bytes gained since the last failure means
                # real progress, so the backoff series restarts.
                if downloaded - bytes_before >= CHUNK_SIZE:
                    attempt = 1
                else:
                    attempt += 1

                if attempt > max_retries:
                    say(f"[-] Download failed after {max_retries} retries: {e}")
                    break

                delay = backoff_delay(attempt, retry_delay)
                say(f"[!] Network error: {e}")
                say(f"[*] Retrying in {delay:.1f}s (attempt {attempt}/{max_retries}), "
                    f"resuming at {downloaded:,} bytes")
                _shutdown.wait(delay)
    finally:
        if progress is not None:
            progress.close()

    if not completed:
        if os.path.exists(part_path):
            if os.path.getsize(part_path) > 0:
                say(f"[*] Partial file kept for a future resume: {part_path}")
            else:
                os.remove(part_path)
        return False, None, last_error or "download incomplete"

    actual_size = os.path.getsize(part_path)
    if expected_total is not None and actual_size != expected_total:
        say(f"[-] Size mismatch: got {actual_size:,} bytes, expected {expected_total:,}.")
        say(f"[*] Partial file kept for a future resume: {part_path}")
        return False, part_path, f"size mismatch: got {actual_size} expected {expected_total}"

    os.replace(part_path, final_path)
    return True, final_path, None


# ---------------------------------------------------------------------------
# MediaFire page resolution (Playwright)
# ---------------------------------------------------------------------------

def _extract_download_href(page):
    """Return the download href from the page, or None."""
    try:
        href = page.evaluate(
            """() => {
                const selectors = [
                    'a#downloadButton',
                    'a.download_link[data-scrambled-url]',
                    'a.download_link',
                    'a[href*="download"][id*="download"]',
                ];
                for (const sel of selectors) {
                    const a = document.querySelector(sel);
                    if (!a) continue;
                    const h = (a.getAttribute('href') || '').trim();
                    if (!h) continue;
                    const low = h.toLowerCase();
                    if (low.startsWith('javascript:') || low === '#') continue;
                    if (low.startsWith('http://') || low.startsWith('https://')) return h;
                }
                // Fallback: any visible anchor with download-looking href
                const anchors = Array.from(document.querySelectorAll('a[href]'));
                for (const a of anchors) {
                    const h = (a.getAttribute('href') || '').trim();
                    const low = h.toLowerCase();
                    if (!low.startsWith('http')) continue;
                    if (low.includes('mediafire.com') && !low.includes('/file/')) continue;
                    const text = (a.textContent || '').toLowerCase();
                    const id = (a.id || '').toLowerCase();
                    if (id.includes('download') || text.includes('download') || low.includes('download')) {
                        const rect = a.getBoundingClientRect();
                        if (rect && rect.width > 0 && rect.height > 0) return h;
                    }
                }
                return null;
            }"""
        )
    except Exception:
        return None
    if not href:
        return None
    href = str(href).strip()
    if href.lower().startswith("javascript:") or href == "#":
        return None
    return href


def _page_debug_title(page):
    try:
        return page.title() or ""
    except Exception:
        return ""


def resolve_mediafire_direct(url, *, headless=True, max_retries=DEFAULT_MAX_RETRIES,
                             retry_delay=DEFAULT_RETRY_DELAY, cf_wait=DEFAULT_CF_WAIT,
                             prefix=""):
    """
    Open a MediaFire file page and extract the direct download URL.

    Returns dict: {"direct_url": str, "title": str, "page_url": str}
    Raises RuntimeError on failure.
    """
    def say(msg):
        log(f"{prefix}{msg}")

    last_error = None
    attempts = max(1, max_retries + 1)
    modes = [headless]
    # If headless run gets stuck on CF, try headful once as fallback.
    if headless:
        modes.append(False)

    for mode in modes:
        mode_name = "headless" if mode else "headful"
        for attempt in range(1, attempts + 1):
            if _shutdown.is_set():
                raise RuntimeError("cancelled")

            browser = None
            context = None
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        headless=mode,
                        args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
                    )
                    context = browser.new_context(
                        accept_downloads=False,
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/120.0.0.0 Safari/537.36"
                        ),
                        viewport={"width": 1280, "height": 900},
                        locale="en-US",
                    )
                    page = context.new_page()
                    page.set_default_timeout(45000)

                    say(f"[*] Loading MediaFire page ({mode_name}, attempt {attempt}/{attempts}): {url}")
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=60000)
                    except Exception as e:
                        # Sometimes domcontentloaded times out but page is usable; continue.
                        say(f"[!] goto warning: {e}")

                    # Give the page a moment to settle / start CF challenge.
                    try:
                        page.wait_for_timeout(1500)
                    except Exception:
                        pass

                    deadline = time.time() + cf_wait
                    href = None
                    title = ""
                    cf_seen = False
                    last_title_log = 0.0

                    while time.time() < deadline:
                        if _shutdown.is_set():
                            raise RuntimeError("cancelled")
                        title = _page_debug_title(page) or title
                        if is_cloudflare_title(title):
                            cf_seen = True
                            now = time.time()
                            if now - last_title_log > 10:
                                say(f"[*] Cloudflare challenge detected (title: {title!r}), waiting...")
                                last_title_log = now
                        href = _extract_download_href(page)
                        if href:
                            break
                        try:
                            page.wait_for_timeout(2000)
                        except Exception:
                            time.sleep(2)

                    title = _page_debug_title(page) or title

                    # One extra attempt: sometimes button exists but not "visible" in our JS check;
                    # try raw href attribute.
                    if not href:
                        try:
                            href = page.evaluate(
                                """() => {
                                    const a = document.querySelector('a#downloadButton');
                                    if (!a) return null;
                                    return a.getAttribute('href') || a.href || null;
                                }"""
                            )
                        except Exception:
                            href = None
                        if href:
                            href = str(href).strip()
                            low = href.lower()
                            if low.startswith('javascript:') or low == '#':
                                href = None

                    if href:
                        say(f"[+] Resolved direct link (title: {title})")
                        return {"direct_url": href, "title": title, "page_url": url}

                    last_error = f"no download link found (title: {title!r})"
                    if cf_seen:
                        last_error += " - Cloudflare challenge did not clear"
                    say(f"[-] {last_error}")

                    # Save debug screenshot only on last attempt of last mode
                    if attempt == attempts and mode == modes[-1]:
                        try:
                            shot_dir = os.environ.get("TMPDIR") or os.getcwd()
                            shot = os.path.join(shot_dir, f"mediafire_debug_{threading.get_ident()}.png")
                            page.screenshot(path=shot, full_page=True)
                            say(f"[*] Saved debug screenshot: {shot}")
                        except Exception:
                            pass
            except RuntimeError:
                raise
            except Exception as e:
                last_error = str(e)
                say(f"[-] Resolver error ({mode_name} attempt {attempt}/{attempts}): {e}")
            finally:
                try:
                    if context:
                        context.close()
                except Exception:
                    pass
                try:
                    if browser:
                        browser.close()
                except Exception:
                    pass

            if attempt < attempts:
                delay = backoff_delay(attempt, retry_delay)
                say(f"[*] Retrying page resolve in {delay:.1f}s...")
                _shutdown.wait(delay)

        # If we were headless and saw CF, the loop will continue to headful mode.

    raise RuntimeError(last_error or "failed to resolve MediaFire direct link")


# ---------------------------------------------------------------------------
# Core download logic (single file)
# ---------------------------------------------------------------------------

def download_file(url, output_dir, *, headless=True, max_retries=DEFAULT_MAX_RETRIES,
                  retry_delay=DEFAULT_RETRY_DELAY, cf_wait=DEFAULT_CF_WAIT,
                  session=None, prefix="", position=0, leave=True):
    """
    Download a single MediaFire file.
    1. Resolve the direct download URL from the MediaFire page (Playwright).
       Primary path is extracting a#downloadButton href (no click needed).
    2. Stream-download via HTTP with progress, retries, resume, and link refresh.

    Safe to call from a worker thread.
    """
    def say(message):
        log(f"{prefix}{message}")

    say(f"[+] Processing URL: {url}")

    if not is_file_url(url) and not is_folder_url(url):
        say(f"[-] URL does not appear to be a valid MediaFire file link: {url}")
        return False

    if _shutdown.is_set():
        say("[-] Cancelled before start.")
        return False

    try:
        resolved = resolve_mediafire_direct(
            url,
            headless=headless,
            max_retries=max_retries,
            retry_delay=retry_delay,
            cf_wait=cf_wait,
            prefix=prefix,
        )
    except Exception as e:
        say(f"[-] Could not resolve direct link: {e}")
        return False

    direct_url = resolved["direct_url"]
    page_title = resolved.get("title") or ""

    # Pick a provisional filename; may be refined from Content-Disposition later.
    provisional = filename_from_title(page_title) or filename_from_url(direct_url) or "download.bin"
    filepath = reserve_path(os.path.join(output_dir, provisional))
    path_ref = {"path": filepath}  # mutable so download_with_progress can update on rename

    def url_resolver():
        r = resolve_mediafire_direct(
            url,
            headless=headless,
            max_retries=max(1, min(2, max_retries)),
            retry_delay=retry_delay,
            cf_wait=cf_wait,
            prefix=prefix,
        )
        return r.get("direct_url")

    try:
        success, final_path, err = download_with_progress(
            direct_url,
            filepath,
            session=session,
            referer=url,
            page_title=page_title,
            max_retries=max_retries,
            retry_delay=retry_delay,
            prefix=prefix,
            position=position,
            leave=leave,
            url_resolver=url_resolver,
            path_ref=path_ref,
        )
    finally:
        release_path(path_ref.get("path", filepath))

    if success and final_path and os.path.exists(final_path) and os.path.getsize(final_path) > 0:
        size_mb = os.path.getsize(final_path) / (1024 * 1024)
        say(f"[+] Success! Saved to: {final_path} ({size_mb:.2f} MB)")
        return True

    say(f"[-] Error: Download failed. {err or ''}".rstrip())
    return False


# ---------------------------------------------------------------------------
# Concurrent orchestration
# ---------------------------------------------------------------------------

def _run_download_task(index, total, file_url, output_dir, slots, args, concurrency):
    """
    Worker body: download one file, holding a progress-bar row for the
    duration.  Returns (index, file_url, success).
    """
    if _shutdown.is_set():
        return index, file_url, False

    slot = slots.acquire()
    try:
        prefix = f"[{index}/{total}] "
        success = download_file(
            file_url,
            output_dir,
            headless=not args.headful,
            max_retries=args.retries,
            retry_delay=args.retry_delay,
            cf_wait=args.cf_wait,
            prefix=prefix,
            # With a single worker keep the classic single bar on row 0 and
            # leave it on screen; with several, each worker owns a row and
            # clears it so the next file can reuse it.
            position=slot,
            leave=(concurrency == 1),
        )
        return index, file_url, success
    except Exception as e:
        log(f"[{index}/{total}] [-] Unexpected worker error: {e}")
        return index, file_url, False
    finally:
        slots.release(slot)


def download_all(file_urls, output_dir, args):
    """
    Download every URL in *file_urls* using a pool of worker threads.

    Returns (success_count, failures) with *failures* in input order.
    """
    total = len(file_urls)
    concurrency = max(1, min(args.jobs, total))
    slots = SlotPool(concurrency)
    results = {}

    # Shared by every bar so concurrent redraws do not interleave.
    tqdm.set_lock(threading.RLock())

    try:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [
                pool.submit(_run_download_task, idx, total, url, output_dir,
                            slots, args, concurrency)
                for idx, url in enumerate(file_urls, 1)
            ]
            try:
                for future in futures:
                    idx, url, ok = future.result()
                    results[idx] = (url, ok)
            except KeyboardInterrupt:
                _shutdown.set()
                log("\n[!] Interrupted - finishing in-flight downloads, "
                    "partial files are kept for resume.")
                for future in futures:
                    future.cancel()
                raise
    finally:
        # Concurrent bars reserve rows below the cursor; step past them so the
        # summary is not written on top of the last bar.
        if concurrency > 1:
            sys.stdout.write("\n" * concurrency)
            sys.stdout.flush()

    success_count = sum(1 for _, ok in results.values() if ok)
    failures = [url for idx, (url, ok) in sorted(results.items()) if not ok]
    return success_count, failures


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
        "-j",
        "--jobs",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"Files to download in parallel (default: {DEFAULT_CONCURRENCY}; 1 = sequential)",
    )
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
    parser.add_argument(
        "--cf-wait",
        type=int,
        default=DEFAULT_CF_WAIT,
        help=f"Seconds to wait for Cloudflare challenge to clear per attempt (default: {DEFAULT_CF_WAIT})",
    )

    args = parser.parse_args()

    if args.retries < 0:
        log("[-] Error: --retries cannot be negative.")
        sys.exit(1)
    if args.retry_delay < 0:
        log("[-] Error: --retry-delay cannot be negative.")
        sys.exit(1)
    if args.jobs < 1:
        log("[-] Error: --jobs must be at least 1.")
        sys.exit(1)
    if args.cf_wait < 5:
        log("[-] Error: --cf-wait must be at least 5 seconds.")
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
            log(f"[-] Error: Specified file not found: {args.file}")
            sys.exit(1)

    # If no URLs provided, check standard input
    if not urls and not sys.stdin.isatty():
        log("[*] Reading URLs from standard input...")
        for line in sys.stdin:
            line_clean = line.strip()
            if line_clean and not line_clean.startswith("#"):
                urls.append(line_clean)

    if not urls:
        log("[-] Error: No URLs provided.")
        parser.print_help()
        sys.exit(1)

    # Standardize output directory
    output_dir = os.path.abspath(args.output)
    os.makedirs(output_dir, exist_ok=True)

    # Expand folder URLs into individual file URLs
    log(f"[*] Resolving {len(urls)} input URL(s)...")
    log(f"[*] Network retries: {args.retries} (initial backoff {args.retry_delay:.1f}s)")
    if HAS_CURL_CFFI:
        log("[*] HTTP client: curl_cffi (browser impersonation enabled)")
    else:
        log("[*] HTTP client: requests (curl_cffi not available)")
    expanded_urls, enumeration_errors = expand_folder_urls(
        urls,
        session=get_session(),
        max_retries=args.retries,
        retry_delay=args.retry_delay,
    )

    if not expanded_urls:
        log("[-] Error: No downloadable file URLs found.")
        close_all_sessions()
        sys.exit(1)

    concurrency = max(1, min(args.jobs, len(expanded_urls)))
    log(f"\n[*] Starting download task for {len(expanded_urls)} file(s)")
    log(f"[*] Output directory: {output_dir}")
    log(f"[*] Parallel downloads: {concurrency}")

    interrupted = False
    try:
        success_count, failures = download_all(expanded_urls, output_dir, args)
    except KeyboardInterrupt:
        interrupted = True
        success_count, failures = 0, list(expanded_urls)
    finally:
        close_all_sessions()

    if interrupted:
        log("\n[-] Aborted by user. Re-run the same command to resume.")
        sys.exit(1)

    log("\n==============================")
    log("       DOWNLOAD SUMMARY       ")
    log("==============================")
    log(f"Total processed: {len(expanded_urls)}")
    log(f"Successful:      {success_count}")
    log(f"Failed:          {len(failures)}")

    if enumeration_errors:
        log(f"Folders skipped: {len(enumeration_errors)}")
        log("\nFolders that could not be listed:")
        for folder_url, reason in enumeration_errors:
            log(f" - {folder_url}\n   ({reason})")

    if failures:
        log("\nFailed URLs:")
        for fail in failures:
            log(f" - {fail}")
        log("\n[*] Partial '.part' files were kept - re-run the same command to resume.")

    if success_count == len(expanded_urls) and not enumeration_errors:
        log("\n[+] All downloads completed successfully!")
        sys.exit(0)
    elif success_count > 0:
        log("\n[!] Task completed with some failures.")
        sys.exit(2)
    else:
        log("\n[-] All downloads failed.")
        sys.exit(1)


if __name__ == "__main__":
    main()
