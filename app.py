"""Train ticket demo: search, book, pay (mock), e-ticket, gate scan, refund, resend.

Everything is sample data. No real payment or railway system is used.
On this computer it uses SQLite. On Vercel it uses Postgres and turns off the test tools.
"""
import hashlib
import hmac
import html
import os
import re
import secrets
import smtplib
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Literal

import httpx
import qrcode
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

HERE = Path(__file__).parent
DB_PATH = os.environ.get("TICKET_DEMO_DB", str(HERE / "demo-v3.db"))
ONLINE = bool(os.environ.get("VERCEL"))  # Vercel sets this itself
# DATABASE_URL is only used on Vercel, so another project's database is never opened by mistake.
POSTGRES_URL = os.environ.get("DATABASE_URL" if ONLINE else "TICKET_DEMO_POSTGRES")
if ONLINE and not POSTGRES_URL:
    raise RuntimeError("Connect a Postgres database to this Vercel project (DATABASE_URL is missing)")
SMS_SETTINGS = HERE / "sms.env"
SMS_NAMES = ("SMS_PHONE_URL", "SMS_USERNAME", "SMS_PASSWORD")
EMAIL_SETTINGS = HERE / "email.env"
SL_TIME = timezone(timedelta(hours=5, minutes=30))

ACTIVATE_AFTER = timedelta(0)  # no waiting. The live site uses timedelta(minutes=30)
PAY_WITHIN = timedelta(minutes=15)
REENTER_WITHIN = timedelta(minutes=30)
RESEND_EVERY = timedelta(minutes=1)
MAX_MESSAGES_PER_HOUR = 5  # to one number or email
MAX_EMAILS_PER_DAY = 30  # to everyone together, so nobody can misuse the Gmail account
BOOK_AHEAD_DAYS = 7
MAX_PASSENGERS = 5
REFUND_PERCENT = 70

# Sample line: station name -> sample distance in km, in travel order.
STATIONS = {
    "Colombo Fort": 0, "Maradana": 2, "Kelaniya": 7, "Hunupitiya": 10,
    "Ragama": 15, "Gampaha": 27, "Veyangoda": 37, "Polgahawela": 73,
}
RATE = {"3rd Class": 2.5, "2nd Class": 5.0}  # sample rupees per km
# Fixed 3rd Class adult fares for routes that differ from the distance formula (either direction).
SPECIAL_FARES = {("Maradana", "Polgahawela"): 160}

BRAND = ("Sri Lanka Railways", "ශ්‍රී ලංකා දුම්රිය සේවය", "இலங்கை புகையிரத சேவை")

# English value -> (Sinhala, Tamil)
WORDS = {
    "Colombo Fort": ("කොළඹ කොටුව", "கொழும்பு கோட்டை"), "Maradana": ("මරදාන", "மருதானை"),
    "Kelaniya": ("කැලණිය", "களனி"), "Hunupitiya": ("හුණුපිටිය", "ஹுனுப்பிட்டிய"),
    "Ragama": ("රාගම", "ராகம"), "Gampaha": ("ගම්පහ", "கம்பஹா"),
    "Veyangoda": ("වේයන්ගොඩ", "வேயன்கொட"), "Polgahawela": ("පොල්ගහවෙල", "பொல்கஹவெல"),
    "3rd Class": ("තෙවන පන්තිය", "மூன்றாம் வகுப்பு"), "2nd Class": ("දෙවන පන්තිය", "இரண்டாம் வகுப்பு"),
    "Adult": ("වැඩිහිටි", "வயது வந்தோர்"), "Child": ("ළමා", "சிறுவர்"),
    "Outbound": ("පිටතට යන", "வெளியேறும் பயணம்"), "Return": ("ආපසු එන", "திரும்பும் பயணம்"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
  ref TEXT PRIMARY KEY, access_key TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
  origin TEXT NOT NULL, destination TEXT NOT NULL, travel_date TEXT NOT NULL, return_date TEXT,
  travel_class TEXT NOT NULL, adults INTEGER NOT NULL, children INTEGER NOT NULL,
  total INTEGER NOT NULL, email TEXT, mobile TEXT,
  status TEXT NOT NULL CHECK (status IN ('Pending','Paid')),
  created_at TEXT NOT NULL, paid_at TEXT);
CREATE TABLE IF NOT EXISTS tickets (
  id TEXT PRIMARY KEY, order_ref TEXT NOT NULL REFERENCES orders(ref),
  trip TEXT NOT NULL CHECK (trip IN ('Outbound','Return')),
  origin TEXT NOT NULL, destination TEXT NOT NULL, travel_date TEXT NOT NULL,
  passenger TEXT NOT NULL, price INTEGER NOT NULL, activates_at TEXT NOT NULL,
  entered_at TEXT, entry_station TEXT, left_at TEXT, exited_at TEXT,
  refunded_at TEXT, refund_amount INTEGER);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, order_ref TEXT NOT NULL REFERENCES orders(ref),
  channel TEXT NOT NULL CHECK (channel IN ('sms','email')),
  kind TEXT NOT NULL CHECK (kind IN ('booking','resend')), recipient TEXT NOT NULL,
  subject TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'saved');
"""

app = FastAPI(title="Commuter ticket API (practice project)", docs_url=None if ONLINE else "/docs", redoc_url=None,
              openapi_url=None if ONLINE else "/openapi.json")


# ---------- database and clock ----------
class Postgres:
    """Lets the same SQL run on Postgres: SQLite writes ? where Postgres needs %s."""
    def __init__(self, con):
        self.con = con

    def execute(self, sql, values=None):
        return self.con.execute(sql.replace("?", "%s"), values or None)


@contextmanager
def db():
    """One connection per request. Commits on success, rolls back on error."""
    if POSTGRES_URL:
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(POSTGRES_URL, row_factory=dict_row, prepare_threshold=None, connect_timeout=10) as con:
            yield Postgres(con)
        return
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def init_db():
    with db() as con:
        if POSTGRES_URL:
            con.execute("SELECT pg_advisory_xact_lock(8099)")  # two new servers must not create tables at once
            con.execute(SCHEMA.replace("id INTEGER PRIMARY KEY", "id BIGSERIAL PRIMARY KEY"))
        else:
            con.executescript(SCHEMA)
        for key, value in (("secret", secrets.token_hex(32)), ("skip_minutes", "0")):
            con.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT DO NOTHING", (key, value))


def meta(con, key):
    return con.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()["v"]


def now(con):
    """Sri Lanka time, plus any minutes skipped in the demo panel."""
    return datetime.now(SL_TIME) + timedelta(minutes=int(meta(con, "skip_minutes")))


init_db()


# ---------- business rules ----------
def fare(origin, destination, travel_class, passenger):
    km = abs(STATIONS[origin] - STATIONS[destination])
    special = SPECIAL_FARES.get(tuple(sorted((origin, destination)))) if travel_class == "3rd Class" else None
    adult = special if special is not None else max(20, int(km * RATE[travel_class] // 10 * 10))
    return adult if passenger == "Adult" else (adult // 2 + 9) // 10 * 10


def reenter_until(t):
    """Leaving the first station is allowed for 30 minutes after entering it."""
    return datetime.fromisoformat(t["entered_at"]) + REENTER_WITHIN


def can_refund(t, at):
    """Unused tickets can be refunded until the day before travel."""
    return (ticket_status(t, at) in ("Inactive", "Upcoming")
            and date.fromisoformat(t["travel_date"]) > at.date())


def refund_value(t):
    return t["price"] * REFUND_PERCENT // 100


def ticket_status(t, at):
    """The only place that decides a ticket's status.

    It is worked out from saved times, so no background timer can fail.
    """
    travel = date.fromisoformat(t["travel_date"])
    if t["refunded_at"]:
        return "Refunded"
    if t["exited_at"]:
        return "Used"
    if t["left_at"] and at >= reenter_until(t):
        return "Used"
    if travel < at.date():
        return "Expired"
    if t["left_at"]:
        return "SteppedOut"
    if t["entered_at"]:
        return "InUse"
    if ACTIVATE_AFTER and at < datetime.fromisoformat(t["activates_at"]):
        return "Inactive"
    return "Upcoming" if travel > at.date() else "Active"


QR_HEADER = bytes.fromhex("12b34a07dfb5b2db9ab9efd29bbe2f51")
QR_TRAILER = bytes.fromhex("ef162f48b46ae866f4c8e853014a243b43cf4ccdb36f4a62f9f9a4b7bfce16834742187f9d7c529c94bc1b5844318dc1")
TICKET_ID_PREFIX = "TKCMWEB1226"
TICKET_ID_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def sign(con, ticket_id):
    key = meta(con, "secret").encode()
    return hmac.new(key, ticket_id.encode(), hashlib.sha256).hexdigest()[:20]


def qr_image(text, version=None, error_correction=qrcode.constants.ERROR_CORRECT_M):
    """A real, scannable QR code as an SVG path."""
    q = qrcode.QRCode(version=version, border=0, error_correction=error_correction)
    q.add_data(text)
    q.make(fit=version is None)
    grid = q.get_matrix()
    path = "".join(f"M{x} {y}h1v1h-1z" for y, row in enumerate(grid) for x, on in enumerate(row) if on)
    return {"size": len(grid), "path": path}


def _make_middle(con, ticket_id):
    """The 48-byte per-ticket part of the QR token: 16-byte nonce + 32-byte encrypted record."""
    secret = meta(con, "secret").encode()
    tid = ticket_id.encode("ascii")
    nonce = hmac.new(secret, b"ticket-qr-nonce:" + tid, hashlib.sha256).digest()[:16]
    tag = hmac.new(secret, b"ticket-qr-tag:" + nonce + tid, hashlib.sha256).digest()[:8]
    plain = b"TKV2" + bytes([len(tid)]) + tid.ljust(19, b"\0") + tag
    stream = hashlib.shake_256(secret + b"ticket-qr-stream:" + nonce).digest(48)
    return nonce + bytes(a ^ b for a, b in zip(plain, stream))


def _read_middle(con, middle):
    secret = meta(con, "secret").encode()
    nonce, cipher = middle[:16], middle[16:]
    stream = hashlib.shake_256(secret + b"ticket-qr-stream:" + nonce).digest(48)
    plain = bytes(a ^ b for a, b in zip(cipher, stream))
    if len(plain) != 32 or plain[:4] != b"TKV2" or not 1 <= plain[4] <= 19:
        return None
    tid = plain[5:5 + plain[4]]
    tag = hmac.new(secret, b"ticket-qr-tag:" + nonce + tid, hashlib.sha256).digest()[:8]
    if not hmac.compare_digest(plain[24:32], tag):
        return None
    try:
        return tid.decode("ascii")
    except UnicodeDecodeError:
        return None


def ticket_qr(con, ticket_id):
    """224 lowercase hex chars (112 bytes): 16 B header + 48 B ticket part + 48 B trailer."""
    return (QR_HEADER + _make_middle(con, ticket_id) + QR_TRAILER).hex()


def ticket_from_qr(con, qr):
    """Returns the ticket ID from a genuine QR token, or None."""
    if len(qr) == 224 and all(c in "0123456789abcdef" for c in qr):
        raw = bytes.fromhex(qr)
        if raw[:16] != QR_HEADER or raw[64:] != QR_TRAILER:
            return None
        return _read_middle(con, raw[16:64])
    ticket_id, _, signature = qr.partition(".")  # older tickets
    if ticket_id and hmac.compare_digest(signature.encode(), sign(con, ticket_id).encode()):
        return ticket_id
    return None


def new_id(prefix):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return prefix + "".join(secrets.choice(alphabet) for _ in range(10))


def new_ticket_id():
    return TICKET_ID_PREFIX + "".join(secrets.choice(TICKET_ID_CHARS) for _ in range(8))


TICKET_ORDER = " ORDER BY trip, passenger, id"  # Outbound before Return, Adult before Child
TICKET_SQL = """SELECT t.*, o.travel_class, o.access_key
                FROM tickets t JOIN orders o ON o.ref = t.order_ref """


def ticket_out(con, t, at):
    qr = ticket_qr(con, t["id"])
    status = ticket_status(t, at)
    countdown = {"Inactive": t["activates_at"]}
    if status == "SteppedOut":
        countdown[status] = reenter_until(t).isoformat()
    return {
        "id": t["id"], "orderRef": t["order_ref"], "trip": t["trip"],
        "from": t["origin"], "to": t["destination"],
        "travelDate": t["travel_date"], "travelClass": t["travel_class"],
        "passenger": t["passenger"], "price": t["price"], "status": status,
        "countdownTo": countdown.get(status), "serverTime": at.isoformat(),
        "refundable": can_refund(t, at), "refundAmount": t["refund_amount"] or refund_value(t),
        "qr": qr, "qrImage": qr_image(qr, version=16, error_correction=qrcode.constants.ERROR_CORRECT_H),
    }


def load_order(con, ref, key):
    o = con.execute("SELECT * FROM orders WHERE ref=?", (ref,)).fetchone()
    # Same answer for a wrong ref and a wrong key, so nobody can guess refs.
    if not o or not hmac.compare_digest(o["access_key"].encode(), key.encode()):
        raise HTTPException(404, "Order not found")
    return o


def load_ticket(con, ticket_id, key):
    t = con.execute(TICKET_SQL + "WHERE t.id=?", (ticket_id,)).fetchone()
    if not t or not hmac.compare_digest(t["access_key"].encode(), key.encode()):
        raise HTTPException(404, "Ticket not found")
    return t


def order_out(con, o, at):
    rows = con.execute(TICKET_SQL + "WHERE t.order_ref=?" + TICKET_ORDER, (o["ref"],)).fetchall()
    sent = con.execute("""SELECT channel, recipient, subject, body, status FROM messages
                          WHERE order_ref=? AND kind='booking' ORDER BY id""", (o["ref"],)).fetchall()
    return {
        "ref": o["ref"], "key": o["access_key"], "from": o["origin"], "to": o["destination"],
        "travelDate": o["travel_date"], "returnDate": o["return_date"],
        "travelClass": o["travel_class"], "adults": o["adults"],
        "children": o["children"], "total": o["total"], "status": o["status"],
        "tickets": [ticket_out(con, t, at) for t in rows], "messages": [message_out(m) for m in sent],
    }


def message_out(m):
    """An SMS that was not sent gets a QR code, so it can be sent by hand from a phone."""
    by_hand = m["channel"] == "sms" and m["status"] in ("saved", "failed")
    return dict(m) | {"phoneQr": qr_image(f"SMSTO:{m['recipient']}:{m['body']}") if by_hand else None}


def read_settings(path, names):
    """Reads environment variables (Vercel) or a settings file (this computer) on every send."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    values = dict(x.split("=", 1) for x in lines if "=" in x and not x.lstrip().startswith("#"))
    found = [(os.environ.get(name) or values.get(name, "")).strip() for name in names]
    return found if all(found) else None


def link_base(request):
    """The address used in email links."""
    site = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL")
    return f"https://{site}/" if ONLINE and site else str(request.base_url)


def send_sms(settings, m):
    """Asks the Android phone to send from its own SIM (SMS Gateway for Android, local server)."""
    url, user, password = settings
    httpx.post(url.rstrip("/") + "/message", auth=(user, password), timeout=8, trust_env=False,
               json={"textMessage": {"text": m["body"]}, "phoneNumbers": [m["recipient"]]}).raise_for_status()


def send_email(settings, m):
    """Sends through Gmail, as plain text and as HTML with links to click."""
    sender, password = settings
    mail = EmailMessage()
    mail["From"] = f"{BRAND[0]} Ticketing <{sender}>"
    mail["To"] = m["recipient"]
    mail["Subject"] = f"Your commuter ticket, {m['subject']}"
    mail.set_content(m["body"])
    lines = re.sub(r"https?://\S+", lambda link: f'<a href="{link[0]}">{link[0]}</a>', html.escape(m["body"]))
    mail.add_alternative(f"""<div style="max-width:560px;font:16px/1.55 Arial,sans-serif;color:#1d2939;border:1px solid #d0d5dd">
        <div style="background:#eff8ff;color:#1570cd;padding:16px 24px;font-size:26px;font-weight:bold">{BRAND[0]}</div>
        <div style="padding:22px 24px">{lines.replace(chr(10), "<br>")}</div></div>""", subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as gmail:
        gmail.login(sender, password.replace(" ", ""))
        gmail.send_message(mail, to_addrs=[m["recipient"]])


def deliver(order_ref):
    """Sends this order's waiting SMS and email.

    Runs after the booking is saved, so a sending problem can never undo a booking.
    """
    for channel, settings, send in (
            ("sms", read_settings(SMS_SETTINGS, SMS_NAMES), send_sms),
            ("email", read_settings(EMAIL_SETTINGS, ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD")), send_email)):
        if not settings:
            continue
        with db() as con:
            m = con.execute("""SELECT * FROM messages WHERE order_ref=? AND channel=? AND status='saved'
                               ORDER BY id DESC""", (order_ref, channel)).fetchone()
            if not m:
                continue
            since = (datetime.fromisoformat(m["created_at"]) - timedelta(hours=1)).isoformat()
            recent = con.execute("""SELECT count(*) n FROM messages WHERE lower(recipient)=lower(?) AND created_at>=?
                                    AND status IN ('sending','sent')""", (m["recipient"], since)).fetchone()["n"]
            day_ago = (datetime.fromisoformat(m["created_at"]) - timedelta(days=1)).isoformat()
            if channel == "email" and con.execute(
                    """SELECT count(*) n FROM messages WHERE channel='email' AND created_at>=?
                       AND status IN ('sending','sent')""", (day_ago,)).fetchone()["n"] >= MAX_EMAILS_PER_DAY:
                continue
            # Only one request can claim the message, so it is never sent twice.
            if recent >= MAX_MESSAGES_PER_HOUR or not con.execute(
                    "UPDATE messages SET status='sending' WHERE id=? AND status='saved'", (m["id"],)).rowcount:
                continue
        try:
            send(settings, m)
            status = "sent"
        except (httpx.HTTPError, httpx.InvalidURL, smtplib.SMTPException, OSError, ValueError) as error:
            print(f"{channel} not sent:", type(error).__name__)  # never print settings
            status = "failed"
        with db() as con:
            con.execute("UPDATE messages SET status=? WHERE id=?", (status, m["id"]))


def clean_mobile(text):
    """Turns 0771234567, 94771234567 or +94 77 123 4567 into +94771234567."""
    m = re.fullmatch(r"(?:\+94|0094|94|0)?(7\d{8})", re.sub(r"[\s()-]", "", text or ""))
    return "+94" + m[1] if m else None


def save_messages(con, o, kind, base_url, at):
    """Saves an SMS, an email or both, as chosen at payment. deliver() sends them."""
    if o["mobile"]:
        tickets = con.execute("SELECT id FROM tickets WHERE order_ref=?" + TICKET_ORDER, (o["ref"],)).fetchall()
        day = date.fromisoformat(o["travel_date"]).strftime("%d %b %Y")
        more = f" and {len(tickets) - 1} more" if len(tickets) > 1 else ""
        body = (f"Train ticket booking, {o['origin']} to {o['destination']}, {day}. "
                f"Order {o['ref']}. Ticket {tickets[0]['id']}{more}.")
        add_message(con, o, "sms", kind, o["mobile"], body, at)
    if o["email"]:
        save_email(con, o, kind, base_url, at)


def add_message(con, o, channel, kind, recipient, body, at):
    con.execute("""INSERT INTO messages (order_ref,channel,kind,recipient,subject,body,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (o["ref"], channel, kind, recipient, f"{o['origin']} to {o['destination']}", body, at.isoformat()))


def save_email(con, o, kind, base_url, at):
    tickets = con.execute(TICKET_SQL + "WHERE t.order_ref=?" + TICKET_ORDER, (o["ref"],)).fetchall()
    day = date.fromisoformat(o["travel_date"]).strftime("%m/%d/%Y")
    lines = []
    for t in tickets:
        # The key sits after #, so browsers do not send it to the server or to other sites.
        lines += [f"Ticket ID: {t['id']}",
                  f"Type: {t['trip']} / {o['travel_class']} / {t['passenger']}", "",
                  "To access your e-ticket, please click on the following link:",
                  f"{base_url}#ticket={t['id']}&key={o['access_key']}", ""]
    body = "\n".join([
        "Dear Customer,", "", f"Warm regards from {BRAND[0]}!",
        f"You have successfully purchased Commuter Ticket from {o['origin'].upper()} to {o['destination'].upper()} on {day}.", "",
        f"Ref No: {o['ref']}", *lines,
        "Please, proceed to the Railway Station on time and be prepared to produce the ticket for verification purposes.", "",
        f"Thank you for choosing {BRAND[0]}.", f"{BRAND[0]} Ticketing System", at.strftime("%d-%b-%Y"), "",
        ])
    add_message(con, o, "email", kind, o["email"], body, at)


# ---------- request bodies ----------
class Trip(BaseModel):
    origin: str
    destination: str
    travel_date: date
    return_date: date | None = None
    travel_class: Literal["3rd Class", "2nd Class"]
    adults: int = Field(ge=0, le=5)
    children: int = Field(ge=0, le=5)


class NewOrder(Trip):
    email: str | None = Field(default=None, max_length=200)
    mobile: str | None = Field(default=None, max_length=30)
    request_id: str = Field(min_length=8, max_length=64)


class Payment(BaseModel):
    key: str
    outcome: Literal["success", "declined"]


class Resend(BaseModel):
    ticket_id: str = Field(max_length=40)
    contact: str = Field(max_length=200)


class Key(BaseModel):
    key: str


class Scan(BaseModel):
    qr: str
    station: str
    direction: Literal["in", "out"]


class Skip(BaseModel):
    minutes: int = Field(ge=0, le=60 * 24 * 40)


def price_trip(con, t: Trip):
    if t.origin not in STATIONS or t.destination not in STATIONS:
        raise HTTPException(422, "Choose a station from the list")
    if t.origin == t.destination:
        raise HTTPException(422, "Choose two different stations")
    today = now(con).date()
    if not today <= t.travel_date <= today + timedelta(days=BOOK_AHEAD_DAYS):
        raise HTTPException(422, f"Choose a date from today up to {BOOK_AHEAD_DAYS} days ahead")
    if t.return_date and not t.travel_date <= t.return_date <= today + timedelta(days=BOOK_AHEAD_DAYS):
        raise HTTPException(422, f"Choose a return date after departure, up to {BOOK_AHEAD_DAYS} days ahead")
    if not 1 <= t.adults + t.children <= MAX_PASSENGERS:
        raise HTTPException(422, f"Choose 1 to {MAX_PASSENGERS} passengers")
    adult = fare(t.origin, t.destination, t.travel_class, "Adult")
    child = fare(t.origin, t.destination, t.travel_class, "Child")
    return {"adultFare": adult, "childFare": child, 
            "total": (adult * t.adults + child * t.children) * (2 if t.return_date else 1)}


# ---------- API ----------
@app.get("/", include_in_schema=False)
def page():
    return FileResponse(HERE / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/logo.png", include_in_schema=False)
def logo():
    return FileResponse(HERE / "logo.png")


@app.get("/api/basic-data")
def basic_data():
    with db() as con:
        return {"stations": list(STATIONS), "classes": list(RATE),
                "today": now(con).date().isoformat(),
                "lastDay": (now(con).date() + timedelta(days=BOOK_AHEAD_DAYS)).isoformat(),
                "maxPassengers": MAX_PASSENGERS, "refundPercent": REFUND_PERCENT,
                "time": now(con).isoformat(), "tools": not ONLINE, "brand": BRAND,
                "sms": not ONLINE or bool(read_settings(SMS_SETTINGS, SMS_NAMES)), "words": WORDS}


@app.post("/api/quote")
def quote(trip: Trip):
    with db() as con:
        return price_trip(con, trip)


@app.post("/api/orders", status_code=201)
def create_order(body: NewOrder):
    if not body.email and not body.mobile:
        raise HTTPException(422, "Choose SMS or email for your ticket")
    if body.email and not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", body.email):
        raise HTTPException(422, "Enter a valid email address")
    mobile = clean_mobile(body.mobile)
    if body.mobile and not mobile:
        raise HTTPException(422, "Enter a valid Sri Lankan mobile number, such as 077 123 4567")
    with db() as con:
        total = price_trip(con, body)["total"]  # never trust a price from the browser
        # request_id is UNIQUE: a double click returns the first order again.
        con.execute(
            "INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'Pending',?,NULL) ON CONFLICT DO NOTHING",
            (new_id("ORD-"), secrets.token_urlsafe(24), body.request_id, body.origin,
             body.destination, body.travel_date.isoformat(),
             body.return_date.isoformat() if body.return_date else None, body.travel_class, body.adults,
             body.children, total, body.email or None, mobile, now(con).isoformat()))
        o = con.execute("SELECT * FROM orders WHERE request_id=?", (body.request_id,)).fetchone()
        return order_out(con, o, now(con))


@app.get("/api/orders/{ref}")
def get_order(ref: str, key: str):
    with db() as con:
        return order_out(con, load_order(con, ref, key), now(con))


@app.post("/api/orders/{ref}/pay")
def pay(ref: str, body: Payment, request: Request):
    with db() as con:
        o = load_order(con, ref, body.key)
        at = now(con)
        if o["status"] == "Paid":
            return order_out(con, o, at)  # paying twice never makes more tickets
        if at > datetime.fromisoformat(o["created_at"]) + PAY_WITHIN:
            raise HTTPException(409, "This booking timed out. Please book again.")
        if body.outcome == "declined":
            raise HTTPException(402, "Payment declined. You have not been charged.")
        # Only one request can change Pending to Paid.
        won = con.execute("UPDATE orders SET status='Paid', paid_at=? WHERE ref=? AND status='Pending'",
                          (at.isoformat(), ref)).rowcount
        if won:
            trips = [("Outbound", o["origin"], o["destination"], o["travel_date"])]
            if o["return_date"]:
                trips.append(("Return", o["destination"], o["origin"], o["return_date"]))
            # One ticket for each passenger on each trip.
            for trip, start, end, day in trips:
                for passenger in ["Adult"] * o["adults"] + ["Child"] * o["children"]:
                    con.execute(
                        """INSERT INTO tickets (id,order_ref,trip,origin,destination,travel_date,passenger,price,activates_at)
                           VALUES (?,?,?,?,?,?,?,?,?)""",
                        (new_ticket_id(), ref, trip, start, end, day, passenger,
                         fare(start, end, o["travel_class"], passenger), (at + ACTIVATE_AFTER).isoformat()))
            save_messages(con, o, "booking", link_base(request), at)
    deliver(ref)
    with db() as con:
        return order_out(con, load_order(con, ref, body.key), at)


@app.get("/api/tickets/{ticket_id}")
def get_ticket(ticket_id: str, key: str):
    with db() as con:
        return ticket_out(con, load_ticket(con, ticket_id, key), now(con))


@app.post("/api/tickets/{ticket_id}/refund")
def refund(ticket_id: str, body: Key):
    with db() as con:
        t, at = load_ticket(con, ticket_id, body.key), now(con)
        if not can_refund(t, at):
            raise HTTPException(409, "Refunds close the day before travel, or once a ticket is used")
        changed = con.execute(
            """UPDATE tickets SET refunded_at=?, refund_amount=?
               WHERE id=? AND entered_at IS NULL AND refunded_at IS NULL""",
            (at.isoformat(), refund_value(t), ticket_id)).rowcount
        if not changed:
            raise HTTPException(409, "This ticket can no longer be refunded")
        return ticket_out(con, load_ticket(con, ticket_id, body.key), at)


@app.post("/api/resend")
def resend(body: Resend, request: Request):
    """Always gives the same answer, so nobody can test which tickets or contacts exist.

    Messages only ever go to the mobile number or email used for the booking.
    """
    with db() as con:
        at = now(con)
        o = con.execute("""SELECT o.* FROM orders o JOIN tickets t ON t.order_ref = o.ref
                           WHERE t.id=? AND (lower(o.email)=lower(?) OR o.mobile=?)""",
                        (body.ticket_id.strip().upper(), body.contact.strip(),
                         clean_mobile(body.contact))).fetchone()
        if o:
            last = con.execute("SELECT max(created_at) v FROM messages WHERE order_ref=? AND kind='resend'",
                               (o["ref"],)).fetchone()["v"]
            if not last or abs(at - datetime.fromisoformat(last)) >= RESEND_EVERY:
                save_messages(con, o, "resend", link_base(request), at)
    if o:
        deliver(o["ref"])
    return {"message": "If the details match a booking, the tickets are on their way."}


def test_tools_only():
    """The clock, saved messages and gate are for this computer only, never for the public site."""
    if ONLINE:
        raise HTTPException(404, "Not found")


DENY = {
    "Inactive": "Ticket is not active yet", "Upcoming": "Ticket is for a later date",
    "Used": "Ticket already used", "Expired": "Ticket has expired", "Refunded": "Ticket was refunded",
}


@app.post("/api/gate/scan", dependencies=[Depends(test_tools_only)])
def scan(body: Scan):
    def deny(reason):
        return {"allowed": False, "message": reason}

    with db() as con:
        ticket_id = ticket_from_qr(con, body.qr)
        if not ticket_id:
            return deny("QR code is not genuine")
        t = con.execute(TICKET_SQL + "WHERE t.id=?", (ticket_id,)).fetchone()
        if not t or body.station not in STATIONS:
            return deny("Ticket or station not found")
        at = now(con)
        status = ticket_status(t, at)
        if status in DENY:
            return deny(DENY[status])
        a, b = STATIONS[t["origin"]], STATIONS[t["destination"]]

        def along(station):
            """0 at the start of the ticket, 1 at the end. Works in both directions."""
            return (STATIONS[station] - a) / (b - a)

        if body.direction == "in":
            if status == "InUse":
                return deny("Ticket already scanned at entry")
            if status == "SteppedOut":
                if body.station != t["entry_station"]:
                    return deny(f"Re-enter at {t['entry_station']}")
                ok = con.execute("UPDATE tickets SET left_at=NULL WHERE id=? AND left_at IS NOT NULL",
                                 (ticket_id,)).rowcount
                return {"allowed": True, "message": "Re-entry allowed"} if ok else deny("Ticket already scanned at entry")
            # Starting later on the route is fine. Starting before it is not.
            if not 0 <= along(body.station) < 1:
                return deny(f"Ticket is for {t['origin']} to {t['destination']}")
            ok = con.execute("""UPDATE tickets SET entered_at=?, entry_station=?
                                WHERE id=? AND entered_at IS NULL AND refunded_at IS NULL""",
                             (at.isoformat(), body.station, ticket_id)).rowcount
            return {"allowed": True, "message": "Entry allowed"} if ok else deny("Ticket already scanned at entry")

        if status != "InUse":
            return deny("Ticket was not scanned at entry")
        if body.station == t["entry_station"] and at < reenter_until(t):
            ok = con.execute("UPDATE tickets SET left_at=? WHERE id=? AND left_at IS NULL AND exited_at IS NULL",
                             (at.isoformat(), ticket_id)).rowcount
            message = f"Exit allowed. Re-enter here before {reenter_until(t).strftime('%H:%M')}"
            return {"allowed": True, "message": message} if ok else deny("Ticket already scanned at exit")
        # Leaving early is fine. Leaving past the destination is not.
        if not along(t["entry_station"]) <= along(body.station) <= 1:
            return deny(f"Ticket is only valid up to {t['destination']}")
        ok = con.execute("UPDATE tickets SET exited_at=? WHERE id=? AND exited_at IS NULL AND left_at IS NULL",
                         (at.isoformat(), ticket_id)).rowcount
        return {"allowed": True, "message": "Exit allowed"} if ok else deny("Ticket already used")


# ---------- demo only ----------
@app.post("/api/demo/clock", dependencies=[Depends(test_tools_only)])
def skip_time(body: Skip):
    """Moves the demo clock forward. 0 returns to the real time."""
    with db() as con:
        total = 0 if body.minutes == 0 else int(meta(con, "skip_minutes")) + body.minutes
        con.execute("UPDATE meta SET v=? WHERE k='skip_minutes'", (str(total),))
        return {"time": now(con).isoformat()}


@app.get("/api/demo/outbox", dependencies=[Depends(test_tools_only)])
def outbox():
    """Shows saved messages. A real system must never have this, since emails hold ticket links."""
    with db() as con:
        rows = con.execute("""SELECT channel, kind, recipient, subject, body, created_at, status
                              FROM messages ORDER BY id DESC LIMIT 5""").fetchall()
        return [message_out(r) for r in rows]
