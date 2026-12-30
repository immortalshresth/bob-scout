from db import get_calendar_ids, init_db, upsert_event
from extractor import analyze_post
from google_sync import sync_calendar_alerts, upsert_sheet_row

init_db()

post_url = "https://www.instagram.com/p/TEST_POST_001/"
handle = "alegriapillai"
caption = "Amplify the noise! War of Bands registrations are LIVE. Link in bio. DM for queries."

result = analyze_post(
    college_hint="Pillai College of Engineering, New Panvel",
    caption=caption,
    post_date="2026-12-09",
    image_paths=["sample_poster.jpg"],
)

print(result.model_dump_json(indent=2))

if result.is_band_event:
    dm_status = "PENDING" if result.missing_critical_fields else "NOT_NEEDED"
    reg_id, gig_id = get_calendar_ids(post_url)
    reg_id, gig_id = sync_calendar_alerts(post_url, result, reg_id, gig_id)
    upsert_event(post_url, handle, "2026-12-09", result.model_dump(), dm_status, reg_id, gig_id)
    upsert_sheet_row(post_url, handle, result, dm_status)
    print(f"Synced to Sheet & Calendar. DM Status: {dm_status}")