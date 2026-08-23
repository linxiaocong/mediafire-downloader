# 📥 MediaFire Downloader (OpenClaw Skill)

A premium OpenClaw skill that downloads files from MediaFire. It now includes:

- **Progress Indicators** – Real‑time `tqdm` progress bars.
- **Folder Support** – Accept MediaFire folder URLs and automatically enumerate and download all contained files (including nested folders).
- **Concurrent Downloads** – A pool of worker threads downloads several files at once (2 by default, `-j` to change), each with its own progress bar.
- **Retry & Resume** – Automatic retries with exponential backoff, and interrupted transfers resume from the last received byte via HTTP Range requests.
- **Streamlined Dependencies** – Only `playwright`, `requests`, and `tqdm` are required.

---

## ✨ Features

- **MediaFire File Downloader** – Robust selector fallback to locate and click the download button.
- **Progress Bar** – Streams downloads via `requests` with a `tqdm` progress bar showing size, speed, and ETA.
- **Folder URL Handling** – Detect `mediafire.com/folder/...` links, use MediaFire's public API to list files recursively, and download each file.
- **Headful / Headless Modes** – Run invisibly (default) or with `--headful` for debugging or Cloudflare challenges.
- **Batch Processing** – Accept multiple URLs via command‑line arguments, a text file, or stdin.
- **Parallel Workers** – `-j/--jobs` controls how many files download simultaneously (default 2, `1` for sequential). Each worker drives its own browser and HTTP session; concurrent name collisions get a ` (n)` suffix, and the summary keeps the original input order.
- **Network Resilience** – Retries every request with exponential backoff (`--retries`, `--retry-delay`), streams into a `.part` file and resumes it with `Range` requests after a disruption, and verifies the finished size against the server's `Content-Length` so truncated files are never reported as successes.

---

## 📁 Directory Structure

```
mediafire-downloader/
├── SKILL.md            # This descriptor (you are reading it)
├── README.md           # User documentation
├── requirements.txt    # Dependencies (playwright, requests, tqdm)
└── downloader.py       # Core automation script
```

---

## 🚀 Setup & Installation

1. Create a virtual environment and activate it.
2. Install dependencies with `pip install -r requirements.txt`.
3. Install Playwright Chromium binaries via `python -m playwright install chromium`.

---

## 💻 Usage

```bash
python downloader.py <url1> <url2> ...            # Direct file URLs
python downloader.py "https://www.mediafire.com/folder/KEY"   # Folder URL
python downloader.py -f urls.txt -o my_downloads   # Batch from file
python downloader.py --headful "https://www.mediafire.com/file/..."  # Visible mode
python downloader.py --retries 10 --retry-delay 5 -f urls.txt       # Unreliable connection
python downloader.py -j 4 -f urls.txt                              # 4 downloads in parallel
```

---

## 🛠️ Troubleshooting

- **No progress bar** – Ensure `tqdm` is installed.
- **Folder enumeration fails** – Folder must be public; private folders are not supported.
- **Playwright errors** – Re‑run `python -m playwright install chromium`.
- **Download keeps failing** – Re‑run the same command; `.part` files resume automatically. Raise `--retries` for very unstable links, or delete the `.part` file to start clean.
- **Stray `.part` files** – A `.part` file means that download did not finish. Re‑run to resume it, or delete it to discard the partial data.
- **Garbled progress bars** – Resize the terminal, or run with `-j 1`; each parallel worker needs one terminal row.
- **High memory use / rate limiting** – Lower `-j`; every parallel slot runs its own Chromium instance.

---

Enjoy fast, transparent MediaFire downloads with clear progress and folder support!
