@'
# bob-scout

Automated Instagram scout for discovering college **Battle of Bands** competitions across Mumbai and Navi Mumbai, extracting structured event details with the Gemini API, syncing leads to Google Sheets and Google Calendar, and handling follow-up DMs and replies.

## How It Works

`bob-scout` runs as a stateful pipeline backed by SQLite (`bob_scout.db`):

1. **Discover & Pre-Filter (`--scan`)** — Reads active Instagram handles from the Google Sheets `Targets` tab, rotates them by staleness (`target_scans` table) in safe batches, checks profile bios and external bio links (Linktree, Unstop, fest sites), skips pinned tiles and posts older than 30 days, and runs a keyword gate (bypassed for poster-only posts with empty captions).
2. **Multimodal Extraction (`extractor.py` + `schemas.py`)** — Downloads up to 4 carousel images per post, sends posters, caption, post date, and bio-link text to the Gemini API, and enforces structured JSON output (`BandEventExtraction`) classified into:
   - `IRRELEVANT` — Cached as `SKIPPED` in SQLite.
   - `PERFORMING_ARTS_LEAD` — Umbrella fest registration post (deduplicated to one lead per handle per 30 days, queued as `PENDING`).
   - `DIRECT_BAND_EVENT` — Queued as `PENDING` if critical fields are missing, otherwise `NOT_NEEDED`.
3. **Sync, Color-Code & Expire (`google_sync.py`)** — Upserts rows directly to `A:O` in the `Events` tab (avoiding sparse-row shift bugs from `append_row`), creates/updates all-day `[REG DEADLINE]` and `[GIG]` Google Calendar alerts with 3-day and 1-day popup reminders, and colors rows automatically after each scan:
   - **Green:** Upcoming/active date
   - **Yellow:** Date unknown (teaser post)
   - **Red:** Event/deadline passed or closed (`PENDING` flips to `EXPIRED`)
4. **Outreach & Reply Loop (`--dm` / `--check-replies`)** — Drafts short context-aware DMs (dry-run by default), sends capped batches with human-paced delays, stores `/direct/t/...` thread URLs, and parses replies via Gemini to patch Google Sheets and Calendar automatically.
5. **Bi-Weekly Autopilot (`--auto`)** — Checks existing replies first, sweeps all active targets in chunks with cooldown pauses, color-codes/expires old leads, and sends DMs within the configured cap.

## Project Structure

| File | Purpose |
| :--- | :--- |
| `ig_monitor.py` | CLI entry point and Playwright browser automation (Brave on Windows, Chromium on Termux) |
| `schemas.py` | Pydantic schema (`BandEventExtraction`) for structured Gemini output |
| `extractor.py` | Multimodal Gemini extraction, reply merging, and DM drafting |
| `db.py` | SQLite helpers (`events`, `target_scans`, Calendar IDs, DM statuses) |
| `google_sync.py` | Google Sheets target reading, explicit-range row upserts, row coloring/expiry, and Calendar sync |
| `.env.example` | Environment variable template |

## Setup

### 1. Install Dependencies

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\activate
# Linux / Termux:
# source .venv/bin/activate

pip install -r requirements.txt


USAGE:
# Scan the next batch of stalest accounts (default limit: 18)
python ig_monitor.py --scan --limit 18

# Preview drafted DMs without sending (dry run)
python ig_monitor.py --dm

# Send a capped batch of DMs (add --headless to hide the browser)
python ig_monitor.py --dm --send --max-dms 5

# Check SENT DM threads for replies and patch Sheets & Calendar
python ig_monitor.py --check-replies --headless

# Full bi-weekly sweep: check replies -> chunked scan -> color/expire -> auto-DM
python ig_monitor.py --auto --headless --chunk-size 18 --pause-mins 15 --max-dms 10