# 📥 OpenClaw Skill: MediaFire Downloader

A premium, autonomous OpenClaw skill written in Python that batch-downloads files from MediaFire.

---

## ✨ Features

- **MediaFire Downloader**: Locates and triggers downloads on MediaFire pages using a dynamic and robust set of fallback selectors, with built-in 15-second rendering auto-waiting.
- **Advanced Stealth**: Emulates real user behaviors and strips away automation traces (like `navigator.webdriver`).
- **Batch Processing**: Supports downloading multiple links passed as command line arguments or importing them in bulk from a `.txt` file.
- **Concurrent Downloads**: Downloads several files in parallel (2 at a time by default, tunable with `-j`), each with its own progress bar.
- **Resilient Downloads**: Every request is retried with exponential backoff, and interrupted transfers resume from the exact byte they stopped at via HTTP Range requests - a dropped connection costs seconds, not the whole file.
- **Verified Transfers**: Completed downloads are checked against the size the server advertised, so a truncated file is reported as a failure instead of a success.
- **Timeouts & Debugging**: Generous interactive timeouts and full debugging screenshot generation on error.

---

## 📁 Directory Structure

```
mediafire-downloader/
├── SKILL.md            # OpenClaw skill descriptor & gateway runbook
├── README.md           # User documentation (this file)
├── requirements.txt    # Skill dependencies (Playwright, bypass-ouo, DrissionPage, lxml)
└── downloader.py       # Core automation script
```

---

## 🚀 Setup & Installation

### 1. Set Up Environment
Create and activate a virtual environment in the parent folder:

```bash
# Create a virtual environment
python -m venv .venv

# Activate (Windows)
.venv\Scripts\Activate.ps1

# Activate (macOS/Linux)
source .venv/bin/activate
```

### 2. Install Dependencies
Install requirements and download the Chromium browser binaries:

```bash
# Install Python packages
pip install -r requirements.txt

# Install Playwright Chromium binaries
python -m playwright install chromium
```

---

## 💻 CLI Usage Guide

The downloader is extremely flexible and can be customized with various arguments.

### Positional Arguments
- `urls`: List of MediaFire URLs to download.

### Optional Flags
- `-f`, `--file`: Path to a text file containing one URL per line.
- `-o`, `--output`: Target folder for downloaded files (defaults to `downloads`).
- `--headful`: Run in visible browser mode (essential when running in interactive sessions to allow Cloudflare passive checks or manual clicks to clear).
- `-j`, `--jobs`: Number of files to download in parallel (default: `2`; use `1` for sequential downloads).
- `--retries`: Number of retries after a network failure, per request (default: `5`; use `0` to disable retrying).
- `--retry-delay`: Initial backoff in seconds, doubled after each consecutive failure and capped at 60s (default: `2.0`).

---

## ⚡ Concurrent Downloads

Files are downloaded by a pool of worker threads - **2 at a time by default**:

```bash
python mediafire-downloader/downloader.py -f urls.txt          # 2 in parallel (default)
python mediafire-downloader/downloader.py -f urls.txt -j 4     # 4 in parallel
python mediafire-downloader/downloader.py -f urls.txt -j 1     # sequential
```

- **One progress bar per worker.** Each in-flight download owns a terminal row, and log messages are
  written through `tqdm.write()` so they never shred the bars. Every line is tagged with its file's
  position, e.g. `[3/10]`.
- **A browser per worker.** Each worker drives its own Playwright instance and Chromium browser, so
  raise `-j` with an eye on memory - each parallel slot costs a browser. Values above ~4 also risk
  MediaFire rate-limiting.
- **Independent failures.** One file failing does not disturb the others; the summary lists failures in
  the original input order regardless of the order they finished in.
- **Name collisions are handled.** Two files downloading at the same time under the same name (MediaFire
  allows duplicates across sub-folders) get a ` (2)` suffix instead of fighting over one `.part` file.
- **Ctrl-C** sets a shutdown flag: in-flight downloads stop retrying and their `.part` files are kept, so
  re-running the same command resumes them.

---

## 🔁 Network Resilience

Downloads survive network disruption rather than failing outright:

- **Resume, don't restart.** Each file streams into `<filename>.part`. If the connection drops, the
  downloader reconnects with a `Range: bytes=<offset>-` header and continues from that offset. A 4 GB
  file that dies at 99% resumes at 99%.
- **Exponential backoff.** Retries wait `--retry-delay`, then 2x, 4x, ... capped at 60 seconds, so a
  brief outage is ridden out without hammering the server. Retryable HTTP statuses (408, 429, 500, 502,
  503, 504) are retried alongside connection errors and timeouts.
- **Progress resets the budget.** When a retry transfers real data (at least one 8 KB chunk) before
  dropping again, the retry counter resets. A long download over a flaky link keeps making forward
  progress instead of exhausting its budget, while a server that dribbles a few bytes and stalls still
  gives up (bounded by a per-file attempt ceiling).
- **Resume across runs.** A failed download leaves its `.part` file in place. Re-run the same command
  and it picks up where it left off. Delete the `.part` file to force a clean re-download.
- **No silent truncation.** The final file is only created once the transfer matches the size the
  server advertised, so a partial download is never reported as a success. Likewise, if a folder
  listing can't be fetched completely, the folder is reported as failed rather than contributing a
  short file list.

---

## 📖 Command Examples

### 1. Download a single direct MediaFire URL (Headless)
```bash
python mediafire-downloader/downloader.py "https://www.mediafire.com/file/xxxxx/example.zip"
```

### 2. Batch Download from a Text File
Create a `urls.txt` file (one URL per line, lines starting with `#` are ignored) and run:
```bash
python mediafire-downloader/downloader.py -f urls.txt --headful
```

### 3. Faster batch downloads
Run four downloads at once:
```bash
python mediafire-downloader/downloader.py -f urls.txt -j 4
```

### 4. Downloading over an unreliable connection
Increase the retry budget and start with a longer backoff:
```bash
python mediafire-downloader/downloader.py -f urls.txt --retries 10 --retry-delay 5
```
An interrupted run can simply be repeated - existing `.part` files resume automatically.

### 5. Custom Output Directory
Save downloads to a specific target folder:
```bash
python mediafire-downloader/downloader.py "https://www.mediafire.com/file/xxxxx/example.zip" -o "C:\MyDownloads"
```
