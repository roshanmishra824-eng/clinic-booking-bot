import os
import json
from datetime import datetime, timedelta
import pytz
from google.oauth2 import service_account
from googleapiclient.discovery import build

IST = pytz.timezone("Asia/Kolkata")

def get_calendar_service():
    creds_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not creds_json:
        return None
    info = json.loads(creds_json)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://googleapis.com"]
    )
    return build("calendar", "v3", credentials=creds, cache_discovery=False)

def get_next_available_slots(calendar_id: str, duration_mins: int = 20, count: int = 3):
    service = get_calendar_service()
    now_ist = datetime.now(IST)
    slots = []

    # Check today and next 2 days
    for day_offset in range(3):
        target_date = (now_ist + timedelta(days=day_offset)).date()
        # Morning (10:00 - 14:00) and Evening (17:00 - 20:30) clinic windows
        windows = [(10, 0, 14, 0), (17, 0, 20, 30)]

        busy_periods = []
        if service and calendar_id:
            day_start = IST.localize(datetime.combine(target_date, datetime.min.time())).isoformat()
            day_end = IST.localize(datetime.combine(target_date, datetime.max.time())).isoformat()
            fb = service.freebusy().query(body={
                "timeMin": day_start,
                "timeMax": day_end,
                "items": [{"id": calendar_id}]
            }).execute()
            busy_periods = fb.get("calendars", {}).get(calendar_id, {}).get("busy", [])

        for sh, sm, eh, em in windows:
            cursor = IST.localize(datetime(target_date.year, target_date.month, target_date.day, sh, sm))
            end_win = IST.localize(datetime(target_date.year, target_date.month, target_date.day, eh, em))

            while cursor + timedelta(minutes=duration_mins) <= end_win:
                if cursor > now_ist + timedelta(minutes=30):
                    slot_end = cursor + timedelta(minutes=duration_mins)
                    is_busy = False
                    for b in busy_periods:
                        b_start = datetime.fromisoformat(b["start"])
                        b_end = datetime.fromisoformat(b["end"])
                        if cursor < b_end and slot_end > b_start:
                            is_busy = True
                            break
                    if not is_busy:
                        label = cursor.strftime("%d %b, %I:%M %p")
                        slots.append({"iso": cursor.isoformat(), "label": label})
                        if len(slots) >= count:
                            return slots
                cursor += timedelta(minutes=duration_mins)
    return slots

def create_calendar_event(calendar_id: str, start_iso: str, duration_mins: int, patient_phone: str):
    service = get_calendar_service()
    if not service or not calendar_id:
        return "local-only-id"
    start_dt = datetime.fromisoformat(start_iso)
    end_dt = start_dt + timedelta(minutes=duration_mins)
    event = {
        "summary": f"Patient Booking ({patient_phone})",
        "description": "Booked automatically via WhatsApp Missed-Call Bot",
        "start": {"dateTime": start_dt.isoformat(), "timeZone": "Asia/Kolkata"},
        "end": {"dateTime": end_dt.isoformat(), "timeZone": "Asia/Kolkata"},
    }
    created = service.events().insert(calendarId=calendar_id, body=event).execute()
    return created.get("id", "")
