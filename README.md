# 📥 OpenClaw Skill: MediaFire Downloader

A premium, autonomous OpenClaw skill written in Python that batch-downloads files from MediaFire.

---

## ✨ Features

- **MediaFire Downloader**: Locates and triggers downloads on MediaFire pages using a dynamic and robust set of fallback selectors, with built-in 15-second rendering auto-waiting.
- **Advanced Stealth**: Emulates real user behaviors and strips away automation traces (like `navigator.webdriver`).
- **Batch Processing**: Supports downloading multiple links passed as command line arguments or importing them in bulk from a `.txt` file.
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
- `--retries`: Number of retries after a network failure, per request (default: `5`; use `0` to disable retrying).
- `--retry-delay`: Initial backoff in seconds, doubled after each consecutive failure and capped at 60s (default: `2.0`).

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

### 3. Downloading over an unreliable connection
Increase the retry budget and start with a longer backoff:
```bash
python mediafire-downloader/downloader.py -f urls.txt --retries 10 --retry-delay 5
```
An interrupted run can simply be repeated - existing `.part` files resume automatically.

### 4. Custom Output Directory
Save downloads to a specific target folder:
```bash
python mediafire-downloader/downloader.py "https://www.mediafire.com/file/xxxxx/example.zip" -o "C:\MyDownloads"
```
