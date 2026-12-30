import argparse
import json
import random
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import math
from playwright.sync_api import sync_playwright

from db import (
    get_calendar_ids,
    get_events_by_dm_status,
    has_recent_lead_for_handle,
    init_db,
    is_post_seen,
    mark_handle_scanned,
    sort_targets_by_staleness,
    update_dm_status,
    upsert_event,
)
from extractor import analyze_post, draft_dm_message
from google_sync import (
    get_active_targets,
    refresh_sheet_colors_and_expired,
    sync_calendar_alerts,
    upsert_sheet_row,
)
from schemas import BandEventExtraction

SESSION_DIR = Path("ig_session")
TEMP_IMG_DIR = Path("tmp_posters")
TEMP_IMG_DIR.mkdir(exist_ok=True)

KEYWORDS = [
    # Direct band/music terms
    "band", "battle of bands", "war of bands", "wob", "bob", "livewire",
    "rock", "music", "jam", "riff", "acoustic", "concert", "audition",
    # Performing arts & fest umbrella terms
    "performing arts", "cultural", "registrations", "registration",
    "register now", "entries open", "events live", "rulebook",
    "brochure", "lineup", "link in bio", "unstop", "contingent",
]

LOOKBACK_DAYS = 30
MAX_POSTS_PER_ACCOUNT = 12
MAX_DMS_PER_RUN = 5


def human_sleep(low: float = 2.0, high: float = 5.0):
    time.sleep(random.uniform(low, high))


def find_brave() -> str:
    candidates = [
        Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"),
        Path(r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe"),
        Path.home() / r"AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe",
    ]
    for path in candidates:
        if path.exists():
            return str(path)
    raise FileNotFoundError("Could not find brave.exe. Check its install path and update find_brave().")

def launch_context(playwright, headless: bool = False):
    kwargs = dict(
        user_data_dir=str(SESSION_DIR.resolve()),
        executable_path=find_brave(),
        headless=headless,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--window-size=1280,900",
        ],
        ignore_default_args=["--enable-automation"],
    )
    if headless:
        kwargs["viewport"] = {"width": 1280, "height": 900}
    else:
        kwargs["no_viewport"] = True
    return playwright.chromium.launch_persistent_context(**kwargs)


def extract_bio_context(page, ctx) -> str:
    """Grabs profile bio text and checks the external bio link (fest site / Linktree / Unstop)."""
    try:
        header_text = page.locator("header").inner_text()[:1000]
    except Exception:
        header_text = ""

    bio_urls = []
    for a in page.locator('header a[href*="l.instagram.com"], header a[target="_blank"]').all():
        href = a.get_attribute("href") or ""
        if "l.instagram.com" in href:
            qs = parse_qs(urlparse(href).query)
            if "u" in qs:
                bio_urls.append(unquote(qs["u"][0]))
        elif href.startswith("http") and "instagram.com" not in href:
            bio_urls.append(href)

    if not bio_urls:
        return header_text

    target_url = bio_urls[0]
    page_snippet = ""
    try:
        resp = ctx.request.get(target_url, timeout=8000)
        if resp.ok and "text/html" in resp.headers.get("content-type", ""):
            raw_html = resp.text()
            if any(k in raw_html.lower() for k in ["band", "performing", "music", "war of", "livewire", "register"]):
                tmp_page = ctx.new_page()
                try:
                    tmp_page.goto(target_url, wait_until="domcontentloaded", timeout=10000)
                    page_snippet = tmp_page.locator("body").inner_text()[:2500]
                finally:
                    tmp_page.close()
    except Exception:
        pass

    return f"Bio text:\n{header_text}\n\nBio URL: {target_url}\n{page_snippet}"


def cmd_login():
    brave_exe = find_brave()
    profile_dir = str(SESSION_DIR.resolve())
    print("\n>>> Opening a clean, separate Brave window (no Playwright attached)...")
    print(">>> Log into your scout account, pass reCAPTCHA, and wait until the home feed loads.")
    print(">>> Then CLOSE that Brave window completely so the session unlocks.")
    subprocess.run(
        [
            brave_exe,
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "https://www.instagram.com/accounts/login/",
        ]
    )
    print("Brave closed. Session saved to ./ig_session")


def download_post_images(page, ctx, post_code: str) -> list[str]:
    saved_paths = []
    seen_srcs = set()

    page.keyboard.press("Escape")

    for _ in range(4):  # Grab up to 4 carousel slides
        imgs = page.locator("article img").all()
        for img in imgs:
            src = img.get_attribute("src") or ""
            if not src or src in seen_srcs or "s150x150" in src:
                continue
            box = img.bounding_box()
            if not box or box["width"] < 250:
                continue
            seen_srcs.add(src)
            try:
                resp = ctx.request.get(src, timeout=8000)
                if resp.ok:
                    out_path = TEMP_IMG_DIR / f"{post_code}_{len(saved_paths)}.jpg"
                    out_path.write_bytes(resp.body())
                    saved_paths.append(str(out_path))
            except Exception:
                continue

        next_btn = page.locator('article button[aria-label="Next"]').first
        if next_btn.is_visible():
            try:
                next_btn.click(timeout=3000)
                human_sleep(1.0, 2.0)
            except Exception:
                break
        else:
            break

    return saved_paths


def cmd_scan(headless: bool = False, limit: int = 18):
    init_db()
    all_targets = get_active_targets()
    if not all_targets:
        print("No active targets found in the 'Targets' sheet tab.")
        return

    targets = sort_targets_by_staleness(all_targets)[:limit]
    bad_handles = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)
    print(f"[BATCH] Scanning {len(targets)} of {len(all_targets)} active targets...")

    with sync_playwright() as p:
        ctx = launch_context(p, headless=headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # Verify Instagram session is still logged in
        page.goto("https://www.instagram.com/", wait_until="domcontentloaded")
        human_sleep(2.5, 4.0)
        if "/accounts/login" in page.url or page.locator('input[name="username"]').count() > 0:
            print("[AUTH] Instagram session expired. Run: python ig_monitor.py --login")
            ctx.close()
            return

        for idx_t, target in enumerate(targets, start=1):
            handle = target["handle"]
            college = target["college"]
            print(f"\n[SCAN {idx_t}/{len(targets)}] @{handle} ({college})")

            page.goto(f"https://www.instagram.com/{handle}/", wait_until="domcontentloaded")
            human_sleep(3.5, 6.0)

            try:
                body_preview = page.locator("body").inner_text()[:500]
            except Exception:
                body_preview = ""

            if "Sorry, this page isn't available" in body_preview or "Profile isn't available" in body_preview:
                print(f"     [BAD HANDLE] @{handle} not found — check spelling in Targets sheet.")
                bad_handles.append(handle)
                mark_handle_scanned(handle)
                continue

            bio_context = extract_bio_context(page, ctx)

            # Collect recent post links, skipping pinned tiles when detectable
            hrefs = []
            for a in page.locator('a[href*="/p/"], a[href*="/reel/"]').all():
                if a.locator('svg[aria-label*="Pinned"]').count() > 0:
                    continue
                h = a.get_attribute("href")
                if h and h not in hrefs:
                    hrefs.append(h)
                if len(hrefs) >= MAX_POSTS_PER_ACCOUNT:
                    break

            consecutive_old = 0

            for idx, href in enumerate(hrefs):
                post_url = f"https://www.instagram.com{href}"
                if is_post_seen(post_url):
                    continue

                post_code = href.strip("/").split("/")[-1]
                print(f"  -> Inspecting {post_url}")
                page.goto(post_url, wait_until="domcontentloaded")
                human_sleep(2.5, 4.5)

                time_el = page.locator("time[datetime]").first
                try:
                    time_el.wait_for(state="attached", timeout=4000)
                    post_ts = time_el.get_attribute("datetime") or ""
                except Exception:
                    post_ts = ""

                if not post_ts:
                    print("     Could not read post date -> skipping.")
                    continue

                post_date_str = post_ts[:10]
                dt = datetime.fromisoformat(post_ts.replace("Z", "+00:00"))

                if dt < cutoff:
                    print(f"     Older than {LOOKBACK_DAYS} days ({post_date_str}) -> skipping.")
                    upsert_event(post_url, handle, post_date_str, {"skipped": "old"}, dm_status="SKIPPED")
                    consecutive_old += 1
                    if idx >= 3 or consecutive_old >= 4:
                        print(f"     Hit posts older than 1 month for @{handle} -> moving to next account.")
                        break
                    continue

                consecutive_old = 0

                caption_parts = [el.inner_text() for el in page.locator("article h1, article span").all()[:15]]
                caption = "\n".join(dict.fromkeys(p.strip() for p in caption_parts if len(p.strip()) > 20))[:2500]

                lower_cap = caption.lower()
                if caption and not any(k in lower_cap for k in KEYWORDS):
                    print("     No band/fest keywords in caption -> skipping.")
                    upsert_event(post_url, handle, post_date_str, {"skipped": "irrelevant"}, dm_status="SKIPPED")
                    continue

                img_paths = download_post_images(page, ctx, post_code)
                try:
                    result = analyze_post(
                        college_hint=college,
                        caption=caption,
                        post_date=post_date_str,
                        image_paths=img_paths,
                        bio_context=bio_context,
                    )
                    time.sleep(4)
                except Exception as e:
                    print(f"     [ERROR] Failed to analyze {post_url}: {e}")
                    continue
                finally:
                    for fp in img_paths:
                        Path(fp).unlink(missing_ok=True)

                if result.match_type == "IRRELEVANT":
                    print("     Gemini classified as IRRELEVANT.")
                    upsert_event(post_url, handle, post_date_str, result.model_dump(), dm_status="SKIPPED")
                    continue

                if result.match_type == "PERFORMING_ARTS_LEAD" and has_recent_lead_for_handle(handle):
                    print(f"     Already have an active lead/DM for @{handle} -> skipping duplicate teaser.")
                    upsert_event(post_url, handle, post_date_str, result.model_dump(), dm_status="SKIPPED")
                    continue

                if result.match_type == "PERFORMING_ARTS_LEAD" or result.missing_critical_fields:
                    dm_status = "PENDING"
                else:
                    dm_status = "NOT_NEEDED"

                reg_id, gig_id = get_calendar_ids(post_url)
                reg_id, gig_id = sync_calendar_alerts(post_url, result, reg_id, gig_id)
                upsert_event(post_url, handle, post_date_str, result.model_dump(), dm_status, reg_id, gig_id)
                upsert_sheet_row(post_url, handle, result, dm_status)
                print(
                    f"     [{result.match_type}] {result.fest_name or result.event_name or handle} "
                    f"| Date: {result.event_date} | DM: {dm_status}"
                )

            mark_handle_scanned(handle)
            human_sleep(5.0, 10.0)

        ctx.close()

    if bad_handles:
        print("\n[ACTION NEEDED] Fix or deactivate these handles in your Targets tab:")
        for h in bad_handles:
            print(f"  - @{h}")

            refresh_sheet_colors_and_expired()


def cmd_dm(actually_send: bool = False, headless: bool = False, max_dms: int = MAX_DMS_PER_RUN) -> int:
    init_db()
    if max_dms <= 0:
        return 0

    pending = get_events_by_dm_status("PENDING")[:max_dms]
    if not pending:
        print("No PENDING events require a DM.")
        return 0

    sent_count = 0

    with sync_playwright() as p:
        ctx = launch_context(p, headless=headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # Verify session before attempting outbound DMs
        page.goto("https://www.instagram.com/", wait_until="domcontentloaded")
        human_sleep(2.5, 4.0)
        if "/accounts/login" in page.url or page.locator('input[name="username"]').count() > 0:
            print("[AUTH] Instagram session expired. Run: python ig_monitor.py --login")
            ctx.close()
            return 0

        for idx, row in enumerate(pending):
            try:
                event = BandEventExtraction.model_validate_json(row["extracted_json"])
            except Exception as e:
                print(f"[SKIP] Old/incompatible DB row for @{row['handle']} ({row['post_url']}): {e}")
                continue

            handle = row["handle"]
            post_url = row["post_url"]
            msg = draft_dm_message(event)

            print(f"\n[DM] To @{handle} ({event.match_type} | missing: {event.missing_critical_fields})")
            print(f"     Draft: {msg}")

            if not actually_send:
                print("     [DRY RUN] Pass --send to actually dispatch this DM.")
                continue

            page.goto(f"https://www.instagram.com/{handle}/", wait_until="domcontentloaded")
            human_sleep(3.5, 6.0)

            msg_btn = page.get_by_role("button", name="Message").first
            if not msg_btn.is_visible():
                msg_btn = page.locator('div[role="button"]:has-text("Message")').first

            if not msg_btn.is_visible():
                print(f"     Could not find Message button on @{handle} (account may restrict DMs).")
                continue

            msg_btn.click()
            human_sleep(3.0, 5.0)

            not_now = page.get_by_role("button", name="Not Now").first
            if not_now.is_visible():
                not_now.click()
                human_sleep(1.0, 2.0)

            textbox = page.locator('div[role="textbox"][contenteditable="true"]').first
            try:
                textbox.wait_for(state="visible", timeout=8000)
                textbox.click()
                textbox.type(msg, delay=random.randint(35, 85))
                human_sleep(1.0, 2.0)
                page.keyboard.press("Enter")
                human_sleep(2.0, 3.0)
            except Exception as e:
                print(f"     [ERROR] Failed to type/send DM to @{handle}: {e}")
                continue

            thread_url = page.url
            update_dm_status(post_url, "SENT", thread_id=thread_url)
            upsert_sheet_row(post_url, handle, event, "SENT")
            sent_count += 1
            print(f"     [SENT] Thread saved: {thread_url}")

            if idx < len(pending) - 1:
                cooldown = random.uniform(55, 105)
                print(f"     Cooling down {cooldown:.0f}s before next DM...")
                time.sleep(cooldown)

        ctx.close()

    return sent_count


def cmd_auto(
    headless: bool = True,
    chunk_size: int = 18,
    pause_mins: int = 15,
    max_dms: int = 10,
):
    """Full bi-weekly pipeline: check prior replies, sweep all targets in safe chunks, auto-send DMs."""
    init_db()
    all_targets = get_active_targets()
    if not all_targets:
        print("No active targets found in the 'Targets' sheet tab.")
        return

    print(f"[AUTO] Starting full sweep of {len(all_targets)} targets (chunks of {chunk_size}, max {max_dms} DMs).")

    # 1. Catch any replies from previous DMs first
    cmd_check_replies(headless=headless)

    # 2. Sweep all targets in chunks and send DMs right after each chunk
    total_chunks = math.ceil(len(all_targets) / chunk_size)
    dm_budget = max_dms

    for chunk_num in range(1, total_chunks + 1):
        print(f"\n[AUTO] === Chunk {chunk_num}/{total_chunks} ===")
        cmd_scan(headless=headless, limit=chunk_size)

        if dm_budget > 0:
            sent = cmd_dm(actually_send=True, headless=headless, max_dms=dm_budget)
            dm_budget -= sent
        else:
            print("[AUTO] Reached safe DM cap for this run; remaining PENDING leads will send next cycle.")

        if chunk_num < total_chunks:
            print(f"[AUTO] Pausing {pause_mins} minutes before next chunk to stay under Instagram rate limits...")
            time.sleep(pause_mins * 60)

    print(f"\n[AUTO] Bi-weekly run finished. Total DMs sent: {max_dms - dm_budget}")


def cmd_check_replies(headless: bool = False):
    init_db()
    sent_rows = get_events_by_dm_status("SENT")
    if not sent_rows:
        print("No active SENT threads to check.")
        return

    with sync_playwright() as p:
        ctx = launch_context(p, headless=headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        for row in sent_rows:
            thread_url = row["dm_thread_id"]
            if not thread_url or "/direct/t/" not in thread_url:
                continue

            handle = row["handle"]
            post_url = row["post_url"]
            prev_data = json.loads(row["extracted_json"])

            print(f"\n[INBOX] Checking @{handle} -> {thread_url}")
            page.goto(thread_url, wait_until="domcontentloaded")
            human_sleep(3.5, 5.5)

            bubbles = [
                el.inner_text().strip()
                for el in page.locator('div[role="row"] div[dir="auto"]').all()
                if el.inner_text().strip()
            ]
            if len(bubbles) < 2:
                print("     No reply detected yet.")
                continue

            convo_transcript = "\n".join(bubbles[-8:])
            updated = analyze_post(
                college_hint=prev_data.get("college_name") or handle,
                caption="",
                post_date=row["post_timestamp"] or datetime.utcnow().strftime("%Y-%m-%d"),
                image_paths=[],
                dm_reply_text=convo_transcript,
                previous_json=prev_data,
            )

            if updated.match_type == "IRRELEVANT":
                upsert_event(post_url, handle, row["post_timestamp"], updated.model_dump(), "NO_BAND_EVENT")
                upsert_sheet_row(post_url, handle, updated, "NO_BAND_EVENT")
                print("     [CLOSED] Club confirmed no Battle of Bands.")
            elif (
                updated.match_type != prev_data.get("match_type")
                or len(updated.missing_critical_fields) < len(prev_data.get("missing_critical_fields", []))
            ):
                new_status = "REPLIED" if not updated.missing_critical_fields else "PARTIAL_REPLY"
                reg_id, gig_id = get_calendar_ids(post_url)
                reg_id, gig_id = sync_calendar_alerts(post_url, updated, reg_id, gig_id)
                upsert_event(post_url, handle, row["post_timestamp"], updated.model_dump(), new_status, reg_id, gig_id)
                upsert_sheet_row(post_url, handle, updated, new_status)
                print(f"     [UPDATED] Sheet & Calendar patched! New status: {new_status}")
            else:
                print("     No new missing details found in thread yet.")

            human_sleep(3.0, 6.0)

        ctx.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Battle of Bands Instagram Scout")
    parser.add_argument("--login", action="store_true", help="Open browser to log into Instagram once")
    parser.add_argument("--scan", action="store_true", help="Scan active club accounts for Battle of Bands posts")
    parser.add_argument("--limit", type=int, default=18, help="Max accounts to scan per run")
    parser.add_argument("--dm", action="store_true", help="Draft (or send) DMs for PENDING events")
    parser.add_argument("--send", action="store_true", help="Use with --dm to actually send messages")
    parser.add_argument("--check-replies", action="store_true", help="Check SENT DM threads for club replies")
    parser.add_argument("--auto", action="store_true", help="Full sweep across all targets + auto-send DMs")
    parser.add_argument("--chunk-size", type=int, default=18, help="Accounts per chunk in --auto mode")
    parser.add_argument("--pause-mins", type=int, default=15, help="Cooldown minutes between chunks in --auto mode")
    parser.add_argument("--max-dms", type=int, default=10, help="Max total DMs to auto-send per --auto run")
    parser.add_argument("--headless", action="store_true", help="Run without visible browser window")
    args = parser.parse_args()

    if args.login:
        cmd_login()
    elif args.auto:
        cmd_auto(
            headless=args.headless,
            chunk_size=args.chunk_size,
            pause_mins=args.pause_mins,
            max_dms=args.max_dms,
        )
    elif args.scan:
        cmd_scan(headless=args.headless, limit=args.limit)
    elif args.dm:
        cmd_dm(actually_send=args.send, headless=args.headless, max_dms=args.max_dms)
    elif args.check_replies:
        cmd_check_replies(headless=args.headless)
    else:
        parser.print_help()