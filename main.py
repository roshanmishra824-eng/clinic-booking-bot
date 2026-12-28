import os
from datetime import datetime, timedelta
import pytz, httpx
from fastapi import FastAPI, Request, Query, HTTPException
from fastapi.responses import PlainTextResponse
from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, ForeignKey
from sqlalchemy.orm import declarative_base, sessionmaker
from apscheduler.schedulers.background import BackgroundScheduler
from google import genai
from calendar_helper import get_next_available_slots, create_calendar_event

IST = pytz.timezone("Asia/Kolkata")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./test.db").replace("postgres://", "postgresql://", 1)
VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "my_secret_verify_123")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GRAPH_BASE = "https://graph.facebook.com/v21.0"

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
    gmb_review_link = Column(String, default="https://google.com")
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

def norm_phone(raw: str) -> str:
    d = "".join(filter(str.isdigit, raw or ""))
    return "91" + d if len(d) == 10 else ("91" + d[1:] if d.startswith("0") and len(d) == 11 else d)

async def send_wa(phone_id: str, token: str, payload: dict):
    async with httpx.AsyncClient(timeout=15) as c:
        return (await c.post(f"{GRAPH_BASE}/{phone_id}/messages", headers={"Authorization": f"Bearer {token}"}, json=payload)).json()

async def send_buttons(clinic: Clinic, to: str, text: str, buttons: list):
    btns = [{"type": "reply", "reply": {"id": b["id"], "title": b["title"][:20]}} for b in buttons[:3]]
    return await send_wa(clinic.whatsapp_phone_id, clinic.whatsapp_token, {"messaging_product": "whatsapp", "to": to, "type": "interactive", "interactive": {"type": "button", "body": {"text": text}, "action": {"buttons": btns}}})
async def send_text(clinic: Clinic, to: str, text: str):
    return await send_wa(clinic.whatsapp_phone_id, clinic.whatsapp_token, {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}})

def classify_ai(text: str) -> str:
    if not GEMINI_API_KEY: return "BOOK"
    try:
        w = genai.Client(api_key=GEMINI_API_KEY).models.generate_content(model="gemini-2.5-flash", contents=f"One word (BOOK, INFO, OTHER): '{text}'").text.strip().upper()
        return w if w in {"BOOK", "INFO", "OTHER"} else "BOOK"
    except Exception: return "BOOK"

@app.get("/")
def health(): return {"status": "running", "time_ist": datetime.now(IST).isoformat()}

@app.post("/seed-demo")
def seed_demo(virtual_number: str = Query(...), whatsapp_phone_id: str = Query(...), whatsapp_token: str = Query(...), clinic_name: str = Query("Smile Care Clinic"), calendar_id: str = Query(""), gmb_review_link: str = Query("https://google.com")):
    db = SessionLocal()
    c = db.query(Clinic).filter_by(whatsapp_phone_id=whatsapp_phone_id).first() or Clinic(whatsapp_phone_id=whatsapp_phone_id)
    c.name, c.virtual_number, c.whatsapp_token, c.google_calendar_id, c.gmb_review_link = clinic_name, norm_phone(virtual_number), whatsapp_token, calendar_id, gmb_review_link
    db.add(c); db.commit(); db.close()
    return {"status": "saved", "clinic": clinic_name}

@app.post("/webhook/missed-call")
async def missed_call(request: Request, caller: str = Query(""), to: str = Query("919876543210")):
    try:
        data = dict(await request.form()) if "form" in request.headers.get("content-type", "") else await request.json()
    except Exception:
        data = {}
    c_num = norm_phone(caller or data.get("CallFrom") or data.get("From") or data.get("caller", ""))
    v_num = norm_phone(to or data.get("To") or data.get("VirtualNumber") or data.get("to", ""))
    db = SessionLocal()
    c = db.query(Clinic).filter_by(virtual_number=v_num).first() or db.query(Clinic).first()
    if c and c_num:
        await send_buttons(c, c_num, f"Namaste! Thanks for calling *{c.name}*. Our desk is busy. How can we help?", [{"id": "BOOK_NOW", "title": "Book Appointment"}, {"id": "CLINIC_INFO", "title": "Timings & Location"}])
    db.close()
    return {"status": "sent" if (c and c_num) else "ignored", "to": c_num}


@app.get("/webhook/whatsapp")
def verify_wa(hub_mode: str = Query(None, alias="hub.mode"), hub_token: str = Query(None, alias="hub.verify_token"), hub_challenge: str = Query(None, alias="hub.challenge")):
    if hub_mode == "subscribe" and hub_token == VERIFY_TOKEN: return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verification failed")

@app.post("/webhook/whatsapp")
async def receive_wa(request: Request):
    body, db = await request.json(), SessionLocal()
    try:
        val = body.get("entry", [{}])[0].get("changes", [{}])[0].get("value", {})
        msgs = val.get("messages", [])
        if not msgs: return {"status": "no_message"}
        msg = msgs[0]
        if db.query(ProcessedEvent).filter_by(event_id=msg.get("id")).first(): return {"status": "duplicate"}
        db.add(ProcessedEvent(event_id=msg.get("id"))); db.commit()
        c = db.query(Clinic).filter_by(whatsapp_phone_id=val.get("metadata", {}).get("phone_number_id")).first()
        if not c: return {"status": "unknown_clinic"}
        sender = norm_phone(msg.get("from", ""))
        btn = msg.get("interactive", {}).get("button_reply", {}).get("id", "") if msg.get("type") == "interactive" else ""
        txt = msg.get("text", {}).get("body", "") if msg.get("type") == "text" else ""
        if btn.startswith("SLOT_"):
            iso = btn.replace("SLOT_", "", 1)
            st = datetime.fromisoformat(iso)
            en = st + timedelta(minutes=c.slot_duration_mins)
            ev = create_calendar_event(c.google_calendar_id, iso, c.slot_duration_mins, sender)
            db.add(Appointment(clinic_id=c.id, patient_phone=sender, slot_start=st, slot_end=en, google_event_id=ev)); db.commit()
            await send_text(c, sender, f"✅ *Confirmed!*\nClinic: *{c.name}*\nTime: *{st.astimezone(IST).strftime('%A, %d %b at %I:%M %p')}*\nLocation: {c.clinic_address}")
        elif btn == "FEEDBACK_GOOD":
            await send_text(c, sender, f"Thank you! 🙏 Please leave a 10-sec Google review:\n{c.gmb_review_link}")
        elif btn == "FEEDBACK_BAD":
            await send_text(c, sender, "Sorry your visit wasn't 5-star. Our senior doctor has been notified.")
            if c.doctor_alert_phone: await send_text(c, c.doctor_alert_phone, f"⚠️ Patient {sender} reported an issue at {c.name}.")
        elif (btn == "CLINIC_INFO") or (not btn and classify_ai(txt) == "INFO"):
            await send_buttons(c, sender, f"📍 *{c.name}*\nAddress: {c.clinic_address}\nTimings: 10 AM–2 PM & 5 PM–8:30 PM", [{"id": "BOOK_NOW", "title": "Book Appointment"}])
        else:
            slots = get_next_available_slots(c.google_calendar_id, c.slot_duration_mins, count=3)
            if not slots: await send_text(c, sender, "All slots for the next 48 hours are full. Reception will call you shortly.")
            else: await send_buttons(c, sender, f"Select an available slot at *{c.name}*:", [{"id": f"SLOT_{s['iso']}", "title": s["label"]} for s in slots])
        return {"status": "ok"}
    finally:
        db.close()

def run_jobs():
    db, now = SessionLocal(), datetime.now(pytz.UTC)
    try:
        for a in db.query(Appointment).filter(Appointment.status == "CONFIRMED", Appointment.reminder_sent == False, Appointment.slot_start >= now + timedelta(minutes=90), Appointment.slot_start <= now + timedelta(minutes=150)).all():
            c = db.query(Clinic).filter_by(id=a.clinic_id).first()
            if c: httpx.post(f"{GRAPH_BASE}/{c.whatsapp_phone_id}/messages", headers={"Authorization": f"Bearer {c.whatsapp_token}"}, json={"messaging_product": "whatsapp", "to": a.patient_phone, "type": "text", "text": {"body": f"⏰ Reminder: Your visit at *{c.name}* is today at *{a.slot_start.astimezone(IST).strftime('%I:%M %p')}*.\n📍 {c.clinic_address}"}})
            a.reminder_sent = True
        for a in db.query(Appointment).filter(Appointment.status == "CONFIRMED", Appointment.review_sent == False, Appointment.slot_end <= now - timedelta(hours=1), Appointment.slot_end >= now - timedelta(hours=3)).all():
            c = db.query(Clinic).filter_by(id=a.clinic_id).first()
            if c: httpx.post(f"{GRAPH_BASE}/{c.whatsapp_phone_id}/messages", headers={"Authorization": f"Bearer {c.whatsapp_token}"}, json={"messaging_product": "whatsapp", "to": a.patient_phone, "type": "interactive", "interactive": {"type": "button", "body": {"text": f"Namaste! How was your visit at *{c.name}* today?"}, "action": {"buttons": [{"type": "reply", "reply": {"id": "FEEDBACK_GOOD", "title": "Great Experience"}}, {"type": "reply", "reply": {"id": "FEEDBACK_BAD", "title": "Had an Issue"}}]}}})
            a.review_sent = True
        db.commit()
    finally:
        db.close()

scheduler = BackgroundScheduler()
scheduler.add_job(run_jobs, "interval", minutes=15)
scheduler.start()
