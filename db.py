import json
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta

DB_PATH = Path("bob_scout.db")


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                post_url TEXT PRIMARY KEY,
                handle TEXT NOT NULL,
                post_timestamp TEXT,
                extracted_json TEXT,
                dm_status TEXT DEFAULT 'PENDING', -- PENDING, NOT_NEEDED, SENT, REPLIED
                dm_thread_id TEXT,
                reg_cal_event_id TEXT,
                gig_cal_event_id TEXT,
                updated_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS target_scans (
                handle TEXT PRIMARY KEY,
                last_scanned_at TEXT
            )
            """
        )


def is_post_seen(post_url: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM events WHERE post_url = ?", (post_url,)
        ).fetchone()
        return row is not None


def upsert_event(
    post_url: str,
    handle: str,
    post_timestamp: str,
    data: dict,
    dm_status: str = "PENDING",
    reg_cal_event_id: str | None = None,
    gig_cal_event_id: str | None = None,
):
    now = datetime.utcnow().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO events (
                post_url, handle, post_timestamp, extracted_json,
                dm_status, reg_cal_event_id, gig_cal_event_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(post_url) DO UPDATE SET
                extracted_json = excluded.extracted_json,
                dm_status = excluded.dm_status,
                reg_cal_event_id = COALESCE(excluded.reg_cal_event_id, events.reg_cal_event_id),
                gig_cal_event_id = COALESCE(excluded.gig_cal_event_id, events.gig_cal_event_id),
                updated_at = excluded.updated_at
            """,
            (
                post_url,
                handle,
                post_timestamp,
                json.dumps(data),
                dm_status,
                reg_cal_event_id,
                gig_cal_event_id,
                now,
            ),
        )


def get_calendar_ids(post_url: str) -> tuple[str | None, str | None]:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT reg_cal_event_id, gig_cal_event_id FROM events WHERE post_url = ?",
            (post_url,),
        ).fetchone()
        return (row[0], row[1]) if row else (None, None)


def get_events_by_dm_status(status: str) -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM events WHERE dm_status = ?", (status,)
        ).fetchall()
        return [dict(r) for r in rows]


def update_dm_status(post_url: str, status: str, thread_id: str | None = None):
    now = datetime.utcnow().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE events
            SET dm_status = ?, dm_thread_id = COALESCE(?, dm_thread_id), updated_at = ?
            WHERE post_url = ?
            """,
            (status, thread_id, now, post_url),
        )

def has_recent_lead_for_handle(handle: str, days: int = 30) -> bool:
    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM events
            WHERE handle = ?
              AND dm_status IN ('PENDING', 'SENT', 'REPLIED', 'PARTIAL_REPLY', 'NOT_NEEDED')
              AND updated_at >= ?
            LIMIT 1
            """,
            (handle, cutoff),
        ).fetchone()
        return row is not None

def mark_handle_scanned(handle: str):
    now = datetime.utcnow().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO target_scans (handle, last_scanned_at)
            VALUES (?, ?)
            ON CONFLICT(handle) DO UPDATE SET last_scanned_at = excluded.last_scanned_at
            """,
            (handle, now),
        )


def sort_targets_by_staleness(targets: list[dict]) -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT handle, last_scanned_at FROM target_scans").fetchall()
        last_map = {h: ts for h, ts in rows}
    # Never-scanned handles ("") always sort first, then oldest-scanned
    return sorted(targets, key=lambda t: last_map.get(t["handle"], ""))