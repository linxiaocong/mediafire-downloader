# 📥 MediaFire Downloader (OpenClaw Skill)

A premium OpenClaw skill that downloads files from MediaFire. It now includes:

- **Progress Indicators** – Real‑time `tqdm` progress bars.
- **Folder Support** – Accept MediaFire folder URLs and automatically enumerate and download all contained files (including nested folders).
- **Concurrent Downloads** – A pool of worker threads downloads several files at once (2 by default, `-j` to change), each with its own progress bar.
- **Retry & Resume** – Automatic retries with exponential backoff, and interrupted transfers resume from the last received byte via HTTP Range requests.
- **Cloudflare-aware resolving** – Detects Cloudflare challenge pages, waits for them to clear, and can fall back to a visible browser when needed.
- **Streamlined Dependencies** – `playwright`, `requests`, `tqdm`, and `curl_cffi` (for browser impersonation on API/page requests).

---

## ✨ Features

- **MediaFire File Downloader** – Resolves the direct download link by extracting the page's `a#downloadButton` href (no fragile click-to-download event dependency), then streams the file.
- **Progress Bar** – Streams downloads via `requests` with a `tqdm` progress bar showing size, speed, and ETA.
- **Folder URL Handling** – Detect `mediafire.com/folder/...` links, use MediaFire's public API to list files recursively, and download each file.
- **Headful / Headless Modes** – Run invisibly (default) or with `--headful` for debugging/Cloudflare challenges. If a headless resolve gets stuck on Cloudflare, the resolver retries in headful mode automatically.
- **Batch Processing** – Accept multiple URLs via command‑line arguments, a text file, or stdin.
- **Parallel Workers** – `-j/--jobs` controls how many files download simultaneously (default 2, `1` for sequential). Each worker drives its own browser and HTTP session; concurrent name collisions get a ` (n)` suffix, and the summary keeps the original input order.
- **Network Resilience** – Retries every request with exponential backoff (`--retries`, `--retry-delay`), streams into a `.part` file and resumes it with `Range` requests after a disruption, refreshes expired direct links on HTTP 403/410, and verifies the finished size against the server's `Content-Length` so truncated files are never reported as successes.
- **Safer filenames** – Prefers RFC 5987 `filename*` from `Content-Disposition`, falls back to the page title/URL, and sanitizes invalid filename characters.

---

## 📁 Directory Structure

```
mediafire-downloader/
├── SKILL.md            # This descriptor (you are reading it)
├── README.md           # User documentation
├── requirements.txt    # Dependencies (playwright, requests, tqdm, curl_cffi)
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
python downloader.py --cf-wait 180 --headful -j 1 <url>            # Stubborn Cloudflare challenge
```

Notes:
- On this Windows + Hermes setup the default `python` may be the Hermes venv (missing deps). Run with the system interpreter that has deps, e.g. `"C:/Program Files/Python314/python.exe" downloader.py ...` (verify with `python -c "import playwright,requests,tqdm,curl_cffi"`).
- Pass a Windows-native `-o` path (forward slashes ok, e.g. `E:/Downloads/IvyWorkspace`); avoid MSYS `/e/...` paths for native Python.
- Links behind a shortener (ouo.io, ouo.press …) must be resolved first (`ouo-bypasser` skill) to `https://www.mediafire.com/file/<key>`. **That short form has no filename segment**, so the saved name must come from the response: prefer RFC 5987 `filename*=UTF-8''…` in `Content-Disposition` (URL-decode it), else `filename=`, else the page title; then strip `\ / : * ? " < > |` before writing.

---

## 🛠️ Troubleshooting

- **No progress bar** – Ensure `tqdm` is installed.
- **Folder enumeration fails** – Folder must be public; private folders are not supported.
- **Playwright errors** – Re‑run `python -m playwright install chromium`.
- **Download keeps failing** – Re‑run the same command; `.part` files resume automatically. Raise `--retries` for very unstable links, or delete the `.part` file to start clean.
- **`Found download element` then `Timeout occurred while waiting for the page or download`** – the old click/`expect_download` path can fail when the click navigates instead of raising a browser download event. The downloader now resolves `a#downloadButton`'s `href` and streams it via HTTP (primary path), which avoids this.
- **Cloudflare "Just a moment…" blocks the direct link** – the resolver waits for the challenge to clear (`--cf-wait`, default 90s) and auto-retries in headful mode if headless is stuck. If it still fails, rerun with `--headful --cf-wait 180 -j 1`. If you must do it manually: load each page, wait until `a#downloadButton` has a real href (CF interstitial can take 30-60s), save links, then download promptly with `requests`/`curl -L` (direct links are time-limited) and verify size matches `Content-Length`.
- **Direct link expired mid-download (403/410)** – the downloader re-resolves the MediaFire page for a fresh href and resumes from the `.part` offset. If driving downloads manually, re-fetch the href and resume with `Range: bytes=<have>-`.
- **Stray `.part` files** – A `.part` file means that download did not finish. Re‑run to resume it, or delete it to discard the partial data.
- **Filename is mojibake (`ìë¸ë¦¬…`)** – Content-Disposition sometimes carries raw latin-1 bytes instead of UTF-8; never trust it for naming. Use the page `<title>` or a hardcoded name, and write the file from Python (bash heredocs/`mv` mangle non-ASCII names).
- **Never resume a `.part` without proving it came from the same URL** – key partials on the URL, and before resuming confirm the page title matches the file you expect. A stale `.part` reused against a *different* file yields a size-correct but silently corrupted archive (each file's tail overwritten with the other's bytes). Verify size == `Content-Length` **and** the RAR/ZIP signature (`52 61 72 21 1a 07 01 00` for RAR5), and note these archives are often password-protected so `7z t` only prompts for a password and cannot CRC-check.
- **Garbled progress bars** – Resize the terminal, or run with `-j 1`; each parallel worker needs one terminal row.
- **High memory use / rate limiting** – Lower `-j`; every parallel slot runs its own Chromium instance.
- **Long downloads** – a multi-hundred-MB transfer outlives the 600s foreground cap: launch it as a tracked background process and report filenames + sizes when it completes, instead of retrying in the foreground.
- **Editing `downloader.py`** – Keep streaming downloads on plain `requests` (not `curl_cffi`); `curl_cffi`'s `Session.request` does not accept `stream=` the same way as `requests`. Use `curl_cffi` only where browser impersonation is needed and streaming kwargs are not.

---

Enjoy fast, transparent MediaFire downloads with clear progress and folder support!
