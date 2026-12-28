import os
from datetime import datetime, timedelta
import pytz
import httpx
from fastapi import FastAPI, Request, Query, HTTPException
from fastapi.responses import PlainTextResponse
from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, ForeignKey
from sqlalchemy.orm import declarative_base, sessionmaker
from apscheduler.schedulers.background import BackgroundScheduler
from google import genai
from calendar_helper import get_next_available_slots, create_calendar_event

IST = pytz.timezone("Asia/Kolkata")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./test.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "my_secret_verify_123")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()


class Clinic(Base):
    __tablename__ = "clinics"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, default="Demo Dental Clinic")
    virtual_number = Column(String, unique=True, index=True)
    whatsapp_phone_id = Column(String, unique=True, index=True)
    whatsapp_token = Column(String)
    google_calendar_id = Column(String, default="")
    gmb_review_link = Column(String, default="https://g.page")
    clinic_address = Column(String, default="Swaroop Nagar, Kanpur")
    doctor_alert_phone = Column(String, default="")
    slot_duration_mins = Column(Integer, default=20)


class Appointment(Base):
    __tablename__ = "appointments"
    id = Column(Integer, primary_key=True, index=True)
    clinic_id = Column(Integer, ForeignKey("clinics.id"))
    patient_phone = Column(String, index=True)
    slot_start = Column(DateTime(timezone=True))
    slot_end = Column(DateTime(timezone=True))
    google_event_id = Column(String, default="")
    status = Column(String, default="CONFIRMED")
    reminder_sent = Column(Boolean, default=False)
    review_sent = Column(Boolean, default=False)


class ProcessedEvent(Base):
    __tablename__ = "processed_events"
    event_id = Column(String, primary_key=True)


Base.metadata.create_all(bind=engine)
app = FastAPI(title="Clinic Missed-Call & WhatsApp Engine")


def normalize_phone(raw: str) -> str:
    digits = "".join(filter(str.isdigit, raw or ""))
    if len(digits) == 10:
        return "91" + digits
    if digits.startswith("0") and len(digits) == 11:
        return "91" + digits[1:]
    return digits


async def send_whatsapp_payload(phone_id: str, token: str, payload: dict):
    url = f"https://facebook.com{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.post(url, headers=headers, json=payload)
        return res.json()


async def send_buttons(clinic: Clinic, to_phone: str, body_text: str, buttons: list):
    btn_objs = [
        {"type": "reply", "reply": {"id": b["id"], "title": b["title"][:20]}}
        for b in buttons[:3]
    ]
    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text},
            "action": {"buttons": btn_objs},
        },
    }
    return await send_whatsapp_payload(clinic.whatsapp_phone_id, clinic.whatsapp_token, payload)


async def send_text(clinic: Clinic, to_phone: str, text: str):
    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "text",
        "text": {"body": text},
    }
    return await send_whatsapp_payload(clinic.whatsapp_phone_id, clinic.whatsapp_token, payload)


def classify_intent_ai(user_text: str) -> str:
    if not GEMINI_API_KEY:
        return "BOOK"
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        prompt = (
            f"Classify this clinic patient message (Hindi/Hinglish/English) into exactly one word: "
            f"BOOK, INFO, or OTHER. Message: '{user_text}'"
        )
        resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        word = resp.text.strip().upper()
        return word if word in {"BOOK", "INFO", "OTHER"} else "BOOK"
    except Exception:
        return "BOOK"


@app.get("/")
def health():
    return {"status": "running", "time_ist": datetime.now(IST).isoformat()}


@app.post("/seed-demo")
def seed_demo_clinic(
    virtual_number: str = Query(...),
    whatsapp_phone_id: str = Query(...),
    whatsapp_token: str = Query(...),
    clinic_name: str = Query("Smile Care Dental Clinic"),
    calendar_id: str = Query(""),
    gmb_review_link: str = Query("https://google.com"),
):
    db = SessionLocal()
    clinic = db.query(Clinic).filter_by(whatsapp_phone_id=whatsapp_phone_id).first()
    if not clinic:
        clinic = Clinic(
            name=clinic_name,
            virtual_number=normalize_phone(virtual_number),
            whatsapp_phone_id=whatsapp_phone_id,
            whatsapp_token=whatsapp_token,
            google_calendar_id=calendar_id,
            gmb_review_link=gmb_review_link,
        )
        db.add(clinic)
    else:
        clinic.virtual_number = normalize_phone(virtual_number)
        clinic.whatsapp_token = whatsapp_token
        clinic.name = clinic_name
        clinic.google_calendar_id = calendar_id
        clinic.gmb_review_link = gmb_review_link
    db.commit()
    db.close()
    return {"status": "saved", "clinic": clinic_name}


@app.post("/webhook/missed-call")
async def missed_call_webhook(request: Request):
    data = (
        dict(await request.form())
        if "form" in request.headers.get("content-type", "")
        else await request.json()
    )
    caller = normalize_phone(data.get("CallFrom") or data.get("From") or data.get("caller", ""))
    virtual_num = normalize_phone(data.get("To") or data.get("VirtualNumber") or data.get("to", ""))

    db = SessionLocal()
    clinic = db.query(Clinic).filter_by(virtual_number=virtual_num).first() or db.query(Clinic).first()
    if not clinic or not caller:
        db.close()
        return {"status": "ignored"}

    msg = (
        f"Namaste! Thanks for calling *{clinic.name}*. "
        f"Our desk is currently assisting a patient. How can we help you right now?"
    )
    await send_buttons(
        clinic,
        caller,
        msg,
        [
            {"id": "BOOK_NOW", "title": "Book Appointment"},
            {"id": "CLINIC_INFO", "title": "Timings & Location"},
        ],
    )
    db.close()
    return {"status": "sent", "to": caller}


@app.get("/webhook/whatsapp")
def verify_whatsapp(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_token == VERIFY_TOKEN:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook/whatsapp")
async def receive_whatsapp(request: Request):
    body = await request.json()
    db = SessionLocal()
    try:
        entry = body.get("entry", [{}])[0]
        changes = entry.get("changes", [{}])[0].get("value", {})
        phone_id = changes.get("metadata", {}).get("phone_number_id")
        messages = changes.get("messages", [])
        if not messages:
            return {"status": "no_message"}

        msg = messages[0]
        msg_id = msg.get("id")
        if db.query(ProcessedEvent).filter_by(event_id=msg_id).first():
            return {"status": "duplicate"}
        db.add(ProcessedEvent(event_id=msg_id))
        db.commit()

        clinic = db.query(Clinic).filter_by(whatsapp_phone_id=phone_id).first()
        if not clinic:
            return {"status": "unknown_clinic"}

        sender = normalize_phone(msg.get("from", ""))
        btn_id = ""
        text_body = ""

        if msg.get("type") == "interactive":
            btn_id = msg.get("interactive", {}).get("button_reply", {}).get("id", "")
        elif msg.get("type") == "text":
            text_body = msg.get("text", {}).get("body", "")

        if btn_id.startswith("SLOT_"):
            slot_iso = btn_id.replace("SLOT_", "", 1)
            start_dt = datetime.fromisoformat(slot_iso)
            end_dt = start_dt + timedelta(minutes=clinic.slot_duration_mins)
            ev_id = create_calendar_event(
                clinic.google_calendar_id, slot_iso, clinic.slot_duration_mins, sender
            )
            appt = Appointment(
                clinic_id=clinic.id,
                patient_phone=sender,
                slot_start=start_dt,
                slot_end=end_dt,
                google_event_id=ev_id,
            )
            db.add(appt)
            db.commit()
            pretty_time = start_dt.astimezone(IST).strftime("%A, %d %b at %I:%M %p")
            await send_text(
                clinic,
                sender,
                f"✅ *Appointment Confirmed!*\n\nClinic: *{clinic.name}*\nTime: *{pretty_time}*\nLocation: {clinic.clinic_address}\n\nWe will remind you 2 hours before your visit.",
            )
            return {"status": "booked"}

        if btn_id == "FEEDBACK_GOOD":
            await send_text(
                clinic,
                sender,
                f"Thank you so much! 🙏 It takes 10 seconds to support us on Google Maps:\n{clinic.gmb_review_link}",
            )
            return {"status": "review_sent"}

        if btn_id == "FEEDBACK_BAD":
            await send_text(
                clinic,
                sender,
                "We are sorry your visit wasn't 5-star. Our senior doctor has been notified personally.",
            )
            if clinic.doctor_alert_phone:
                await send_text(
