import os
import gspread
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from schemas import BandEventExtraction
import re
import sqlite3
from datetime import date, datetime, timedelta

load_dotenv()

SHEET_ID = os.getenv("GOOGLE_SHEET_ID")
CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID")
SA_FILE = os.getenv("SERVICE_ACCOUNT_FILE", "service_account.json")

HEADERS = [
    "Post URL",
    "Handle",
    "College",
    "Fest",
    "Event",
    "Event Date",
    "Reg Deadline",
    "Fee (INR)",
    "Band Size",
    "Time Limit",
    "Prize Pool",
    "Reg Link",
    "Contact",
    "Missing Fields",
    "DM Status",
]


def _get_sheet():
    gc = gspread.service_account(filename=SA_FILE)
    sh = gc.open_by_key(SHEET_ID)
    ws = sh.worksheet("Events")
    if ws.row_values(1) != HEADERS:
        ws.update(range_name="A1:O1", values=[HEADERS])
    return ws


def upsert_sheet_row(
    post_url: str, handle: str, event: BandEventExtraction, dm_status: str
):
    ws = _get_sheet()
    row_data = [
        post_url,
        handle,
        event.college_name or "",
        event.fest_name or "",
        event.event_name or "",
        event.event_date or "",
        event.registration_deadline or "",
        event.registration_fee_inr or "",
        event.band_size or "",
        event.time_limit or "",
        event.prize_pool or "",
        event.registration_link or "",
        event.contact_info or "",
        ", ".join(event.missing_critical_fields),
        dm_status,
    ]

    existing_urls = ws.col_values(1)
    if post_url in existing_urls:
        row_idx = existing_urls.index(post_url) + 1
    else:
        row_idx = max(len(existing_urls) + 1, 2)
        if row_idx > ws.row_count:
            ws.add_rows(50)

    ws.update(
        range_name=f"A{row_idx}:O{row_idx}",
        values=[row_data],
        value_input_option="USER_ENTERED",
    )


def _get_calendar_service():
    creds = service_account.Credentials.from_service_account_file(
        SA_FILE, scopes=["https://www.googleapis.com/auth/calendar"]
    )
    return build("calendar", "v3", credentials=creds)


def _upsert_all_day_event(
    service, existing_id: str | None, summary: str, day_str: str, description: str
) -> str:
    start_d = date.fromisoformat(day_str)
    end_d = start_d + timedelta(days=1)
    body = {
        "summary": summary,
        "description": description,
        "start": {"date": start_d.isoformat()},
        "end": {"date": end_d.isoformat()},
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": 3 * 24 * 60},
                {"method": "popup", "minutes": 24 * 60},
            ],
        },
    }
    if existing_id:
        updated = (
            service.events()
            .update(calendarId=CALENDAR_ID, eventId=existing_id, body=body)
            .execute()
        )
        return updated["id"]

    created = service.events().insert(calendarId=CALENDAR_ID, body=body).execute()
    return created["id"]


def sync_calendar_alerts(
    post_url: str,
    event: BandEventExtraction,
    reg_event_id: str | None,
    gig_event_id: str | None,
) -> tuple[str | None, str | None]:
    service = _get_calendar_service()
    title_base = f"{event.college_name or 'College'} - {event.fest_name or 'Battle of Bands'}"
    details = (
        f"Event: {event.event_name or 'Battle of Bands'}\n"
        f"Fee: {event.registration_fee_inr or 'TBD'}\n"
        f"Band Size: {event.band_size or 'TBD'}\n"
        f"Time Limit: {event.time_limit or 'TBD'}\n"
        f"Prize Pool: {event.prize_pool or 'TBD'}\n"
        f"Reg Link: {event.registration_link or 'TBD'}\n"
        f"Contact: {event.contact_info or 'TBD'}\n"
        f"Source Post: {post_url}"
    )

    new_reg_id = reg_event_id
    new_gig_id = gig_event_id

    if event.registration_deadline:
        new_reg_id = _upsert_all_day_event(
            service,
            reg_event_id,
            f"[REG DEADLINE] {title_base}",
            event.registration_deadline,
            details,
        )

    if event.event_date:
        new_gig_id = _upsert_all_day_event(
            service,
            gig_event_id,
            f"[GIG] {title_base}",
            event.event_date,
            details,
        )

    return new_reg_id, new_gig_id

def get_active_targets() -> list[dict]:
    gc = gspread.service_account(filename=SA_FILE)
    ws = gc.open_by_key(SHEET_ID).worksheet("Targets")
    rows = ws.get_all_records()
    return [
        {"college": str(r["College"]).strip(), "handle": str(r["Handle"]).strip().lstrip("@")}
        for r in rows
        if str(r.get("Active", "")).strip().upper() == "TRUE" and r.get("Handle")
    ]

COLOR_RED = {"red": 0.96, "green": 0.80, "blue": 0.80}     # Finished / closed
COLOR_YELLOW = {"red": 1.00, "green": 0.95, "blue": 0.80}  # Date unknown
COLOR_GREEN = {"red": 0.85, "green": 0.92, "blue": 0.83}   # Live / upcoming


def _parse_latest_date(raw: str) -> date | None:
    """Extracts the latest date from ISO strings, date ranges, or common text formats."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()

    # Handles YYYY-MM-DD and multi-day ranges like "2026-12-20 to 2026-12-22"
    iso_matches = re.findall(r"\d{4}-\d{2}-\d{2}", text)
    if iso_matches:
        parsed = []
        for m in iso_matches:
            try:
                parsed.append(date.fromisoformat(m))
            except ValueError:
                pass
        if parsed:
            return max(parsed)

    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%b %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def classify_event_status(event_date_str: str, reg_deadline_str: str, dm_status: str = "") -> str:
    if dm_status.strip().upper() == "NO_BAND_EVENT":
        return "FINISHED"

    today = date.today()
    ev_date = _parse_latest_date(event_date_str)
    reg_date = _parse_latest_date(reg_deadline_str)

    if ev_date and ev_date < today:
        return "FINISHED"
    if reg_date and reg_date < today:
        return "FINISHED"
    if (ev_date and ev_date >= today) or (reg_date and reg_date >= today):
        return "ACTIVE"
    return "UNKNOWN"


def refresh_sheet_colors_and_expired(db_path: str = "bob_scout.db"):
    """Color-codes all rows in Events (Red/Yellow/Green) and marks finished PENDING leads EXPIRED."""
    ws = _get_sheet()
    all_rows = ws.get_all_values()
    if len(all_rows) <= 1:
        return

    format_requests = []
    status_updates = []
    expired_urls = []
    counts = {"ACTIVE": 0, "UNKNOWN": 0, "FINISHED": 0}

    for row_idx, raw_row in enumerate(all_rows[1:], start=2):
        row = raw_row + [""] * (len(HEADERS) - len(raw_row))
        post_url = row[0].strip()
        if not post_url:
            continue

        event_date_str = row[5]
        reg_deadline_str = row[6]
        dm_status = row[14].strip()

        state = classify_event_status(event_date_str, reg_deadline_str, dm_status)
        counts[state] += 1

        if state == "FINISHED":
            color = COLOR_RED
            if dm_status == "PENDING":
                status_updates.append({"range": f"O{row_idx}", "values": [["EXPIRED"]]})
                expired_urls.append(post_url)
        elif state == "ACTIVE":
            color = COLOR_GREEN
        else:
            color = COLOR_YELLOW

        format_requests.append(
            {
                "range": f"A{row_idx}:O{row_idx}",
                "format": {"backgroundColor": color},
            }
        )

    if format_requests:
        ws.batch_format(format_requests)

    if status_updates:
        ws.batch_update(status_updates, value_input_option="USER_ENTERED")

    if expired_urls:
        now = datetime.utcnow().isoformat()
        with sqlite3.connect(db_path) as conn:
            conn.executemany(
                "UPDATE events SET dm_status = 'EXPIRED', updated_at = ? WHERE post_url = ? AND dm_status = 'PENDING'",
                [(now, u) for u in expired_urls],
            )

    print(
        f"[STATUS] Colored {len(format_requests)} rows -> "
        f"Green (On): {counts['ACTIVE']} | Yellow (Unknown): {counts['UNKNOWN']} | "
        f"Red (Finished): {counts['FINISHED']} (marked {len(expired_urls)} PENDING leads EXPIRED)"
    )

