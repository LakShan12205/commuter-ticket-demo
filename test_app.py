from pathlib import Path
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

os.environ["TICKET_DEMO_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")

import pytest
from fastapi.testclient import TestClient

import app as m

m.SMS_SETTINGS = m.Path(tempfile.mkdtemp()) / "sms.env"  # never use the real phone in tests
m.EMAIL_SETTINGS = m.SMS_SETTINGS.with_name("email.env")
c = TestClient(m.app)
APP_ACTIVATE_AFTER = m.ACTIVATE_AFTER
m.ACTIVATE_AFTER = timedelta(minutes=30)  # the live site's rule, still tested here
count = 0


@pytest.fixture(autouse=True)
def noon():
    """Start each test at noon, so skipping minutes never crosses midnight."""
    with m.db() as con:
        real = m.datetime.now(m.SL_TIME)
        con.execute("UPDATE meta SET v=? WHERE k='skip_minutes'", (str(1440 + 720 - real.hour * 60 - real.minute),))


def today():
    return date.fromisoformat(c.get("/api/basic-data").json()["today"])


def book(**change):
    global count
    count += 1
    body = dict(origin="Hunupitiya", destination="Kelaniya", travel_date=today().isoformat(),
                travel_class="3rd Class", adults=1, children=0, email="demo@example.com",
                request_id=f"request-{count}") | change
    return c.post("/api/orders", json=body)


def pay(o, outcome="success"):
    return c.post(f"/api/orders/{o['ref']}/pay", json={"key": o["key"], "outcome": outcome})


def buy(**change):
    return pay(book(**change).json()).json()


def skip(minutes):
    c.post("/api/demo/clock", json={"minutes": minutes})


def status(o, i=0):
    return c.get(f"/api/tickets/{o['tickets'][i]['id']}", params={"key": o["key"]}).json()["status"]


def gate(o, station, direction, qr=None):
    return c.post("/api/gate/scan", json={"qr": qr or o["tickets"][0]["qr"], "station": station, "direction": direction}).json()


def refund(o):
    return c.post(f"/api/tickets/{o['tickets'][0]['id']}/refund", json={"key": o["key"]})


def test_full_journey():
    o = buy()
    assert o["total"] == 20 and status(o) == "Inactive"
    assert gate(o, "Hunupitiya", "in")["allowed"] is False
    skip(29)
    assert status(o) == "Inactive"
    skip(1)
    assert status(o) == "Active"
    assert gate(o, "Hunupitiya", "in")["allowed"] and status(o) == "InUse"
    assert gate(o, "Hunupitiya", "in")["message"] == "Ticket already scanned at entry"
    assert gate(o, "Kelaniya", "out")["allowed"] and status(o) == "Used"
    assert gate(o, "Kelaniya", "out")["message"] == "Ticket already used"


def test_tickets_are_valid_at_once(monkeypatch):
    waiting = buy()
    assert status(waiting) == "Inactive"
    monkeypatch.setattr(m, "ACTIVATE_AFTER", APP_ACTIVATE_AFTER)
    o, later = buy(), buy(travel_date=(today() + timedelta(days=2)).isoformat())
    assert status(waiting) == status(o) == "Active" and status(later) == "Upcoming"
    assert gate(later, "Hunupitiya", "in")["message"] == "Ticket is for a later date"
    assert gate(o, "Hunupitiya", "in")["allowed"]


def test_prices_and_one_ticket_per_passenger():
    o = buy(origin="Colombo Fort", destination="Polgahawela", adults=2, children=1)
    assert [t["price"] for t in o["tickets"]] == [180, 180, 90] and o["total"] == 450


def test_maradana_polgahawela_third_class_fare_is_160():
    for origin, destination in (("Maradana", "Polgahawela"), ("Polgahawela", "Maradana")):
        o = buy(origin=origin, destination=destination, adults=1, children=1)
        assert [t["price"] for t in o["tickets"]] == [160, 80]
    second = buy(origin="Maradana", destination="Polgahawela", travel_class="2nd Class")
    assert second["tickets"][0]["price"] == 350


def test_email_has_every_field():
    o = buy()
    body = o["messages"][0]["body"]
    day = today()
    assert body.startswith("Dear Customer,\n\nWarm regards from Sri Lanka Railways!\n")
    assert f"from HUNUPITIYA to KELANIYA on {day:%m/%d/%Y}." in body
    assert f"Ref No: {o['ref']}\nTicket ID: {o['tickets'][0]['id']}\nType: Outbound / 3rd Class / Adult\n" in body
    assert f"#ticket={o['tickets'][0]['id']}&key={o['key']}" in body
    assert "Sample ticket. For demonstration only." not in body


def test_pdf_words_exist_for_every_choice():
    assert {*m.STATIONS, *m.RATE, "Adult", "Child", "Outbound", "Return"} <= m.WORDS.keys()


def test_online_site_has_no_test_tools(monkeypatch):
    o = buy()
    monkeypatch.setattr(m, "ONLINE", True)
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "my-demo.vercel.app")
    assert c.get("/api/demo/outbox").status_code == 404
    assert c.post("/api/demo/clock", json={"minutes": 5}).status_code == 404
    assert c.post("/api/gate/scan", json={"qr": o["tickets"][0]["qr"], "station": "Hunupitiya", "direction": "in"}).status_code == 404
    assert c.get("/api/basic-data").json()["tools"] is False
    assert c.get("/api/basic-data").json()["sms"] is False  # SMS is only offered when it can be sent
    assert "https://my-demo.vercel.app/#ticket=" in buy()["messages"][0]["body"]


def test_double_click_and_double_payment():
    a, b = book(request_id="same-request").json(), book(request_id="same-request").json()
    assert a["ref"] == b["ref"]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: pay(a), range(8)))
    assert all(r.status_code == 200 for r in results)
    assert {len(r.json()["tickets"]) for r in results} == {1}


def test_declined_then_retry():
    o = book().json()
    assert pay(o, "declined").status_code == 402
    assert len(pay(o).json()["tickets"]) == 1


def test_payment_timeout():
    o = book().json()
    skip(16)
    assert pay(o).status_code == 409


def test_expired_and_upcoming():
    o = buy(travel_date=(today() + timedelta(days=1)).isoformat())
    skip(30)
    assert status(o) == "Upcoming" and gate(o, "Hunupitiya", "in")["message"] == "Ticket is for a later date"
    skip(1440)
    assert status(o) == "Active"
    skip(1440)
    assert status(o) == "Expired" and refund(o).status_code == 409


def day(n):
    return (today() + timedelta(days=n)).isoformat()


def test_refund_is_70_percent_until_the_day_before():
    assert refund(buy()).status_code == 409  # travels today
    o = buy(origin="Colombo Fort", destination="Polgahawela", travel_date=day(1))
    r = refund(o).json()
    assert r["status"] == "Refunded" and r["refundAmount"] == 126 and refund(o).status_code == 409
    late = buy(travel_date=day(1))
    skip(1440)
    assert refund(late).status_code == 409
    assert gate(o, "Colombo Fort", "in")["message"] == "Ticket was refunded"


def test_round_trip_makes_separate_tickets():
    o = buy(return_date=day(2), adults=2, children=1)
    assert [t["trip"] for t in o["tickets"]] == ["Outbound"] * 3 + ["Return"] * 3
    assert o["total"] == sum(t["price"] for t in o["tickets"]) == 100
    back = o["tickets"][3]
    assert (back["from"], back["to"], back["travelDate"]) == ("Kelaniya", "Hunupitiya", day(2))
    skip(30)
    assert status(o, 0) == "Active" and status(o, 3) == "Upcoming"
    skip(2 * 1440)
    assert status(o, 0) == "Expired" and status(o, 3) == "Active"
    assert gate(o, "Kelaniya", "in", qr=back["qr"])["allowed"]
    assert gate(o, "Hunupitiya", "out", qr=back["qr"])["allowed"]


def test_enter_and_leave_along_the_route():
    o = buy(origin="Maradana", destination="Ragama")
    skip(30)
    assert not gate(o, "Colombo Fort", "in")["allowed"]
    assert not gate(o, "Ragama", "in")["allowed"]
    assert gate(o, "Kelaniya", "in")["allowed"]
    assert not gate(o, "Maradana", "out")["allowed"]
    assert not gate(o, "Gampaha", "out")["allowed"]
    assert gate(o, "Hunupitiya", "out")["allowed"] and status(o) == "Used"


def test_step_out_and_return_within_30_minutes():
    o = buy()
    skip(30)
    gate(o, "Hunupitiya", "in")
    skip(10)
    assert gate(o, "Hunupitiya", "out")["allowed"] and status(o) == "SteppedOut"
    assert gate(o, "Kelaniya", "in")["message"] == "Re-enter at Hunupitiya"
    assert gate(o, "Hunupitiya", "in")["message"] == "Re-entry allowed" and status(o) == "InUse"
    gate(o, "Hunupitiya", "out")
    skip(20)
    assert status(o) == "Used" and not gate(o, "Hunupitiya", "in")["allowed"]


def test_first_station_exit_after_30_minutes_uses_ticket():
    o = buy()
    skip(30)
    gate(o, "Hunupitiya", "in")
    skip(30)
    assert gate(o, "Hunupitiya", "out")["allowed"] and status(o) == "Used"


def test_resend_only_reaches_the_booking_email():
    o = buy(email="Owner@example.com")
    def send(ticket, email):
        before = m_count(o)
        r = c.post("/api/resend", json={"ticket_id": ticket, "contact": email})
        return r.json(), m_count(o) - before
    tid = o["tickets"][0]["id"]
    wrong, n1 = send(tid, "other@example.com")
    missing, n2 = send("DEMO-TK-NOTHING", "owner@example.com")
    good, n3 = send(tid.lower(), "owner@example.com")
    again, n4 = send(tid, "owner@example.com")
    assert wrong == missing == good == again and [n1, n2, n3, n4] == [0, 0, 1, 0]
    skip(1)
    assert send(tid, "owner@example.com")[1] == 1


def m_count(o):
    with m.db() as con:
        return con.execute("SELECT count(*) n FROM messages WHERE order_ref=?", (o["ref"],)).fetchone()["n"]


def test_ids_alone_open_nothing():
    o = buy()
    t = o["tickets"][0]
    assert c.get(f"/api/tickets/{t['id']}").status_code == 422
    assert c.get(f"/api/tickets/{t['id']}", params={"key": "wrong"}).status_code == 404
    assert c.get(f"/api/orders/{o['ref']}", params={"key": "wrong"}).status_code == 404
    assert gate(o, "Hunupitiya", "in", qr=t["id"] + ".fake")["message"] == "QR code is not genuine"


@pytest.mark.parametrize("bad", [
    {"destination": "Hunupitiya"}, {"origin": "Nowhere"}, {"adults": 0}, {"adults": 6},
    {"adults": 3, "children": 3}, {"travel_date": "2020-01-01"}, {"return_date": "2020-01-01"}, {"email": "nope"}, {"email": "a@example.com,b@example.com"}, {"email": "a@example.com\nBcc: b@example.com"}, {"email": None}, {"mobile": "12345"}, {"mobile": "0112345678"}, {"travel_class": "Gold"}])
def test_bad_input_is_refused(bad):
    assert book(**bad).status_code == 422


def test_book_up_to_7_days_ahead():
    assert book(travel_date=day(7)).status_code == 201
    assert book(travel_date=day(8)).status_code == 422
    assert book(return_date=day(8)).status_code == 422


@pytest.mark.parametrize("typed", ["0771234567", "077 123 4567", "+94771234567", "94771234567", "771234567"])
def test_mobile_formats(typed):
    assert m.clean_mobile(typed) == "+94771234567"


def test_sms_only_or_both():
    o = buy(email=None, mobile="077 123 4567")
    [sms] = o["messages"]
    assert (sms["channel"], sms["recipient"]) == ("sms", "+94771234567")
    assert o["tickets"][0]["id"] in sms["body"] and "Sample ticket. For demonstration only." not in sms["body"]
    assert o["key"] not in sms["body"]
    both = buy(mobile="0771234567")
    assert [x["channel"] for x in both["messages"]] == ["sms", "email"]


def test_resend_by_mobile():
    o = buy(email=None, mobile="0719876543")
    tid = o["tickets"][0]["id"]
    for contact, expected in [("0711111111", 1), ("nothing", 1), ("+94 71 987 6543", 2)]:
        c.post("/api/resend", json={"ticket_id": tid, "contact": contact})
        assert m_count(o) == expected


@pytest.fixture
def phone(monkeypatch, tmp_path):
    """A pretend Android gateway. Set calls.code to make it fail."""
    class Calls(list):
        code = 202
    calls = Calls()
    settings = tmp_path / "sms.env"
    settings.write_text("SMS_PHONE_URL=http://phone.test:8080\nSMS_USERNAME=u\nSMS_PASSWORD=p\n")
    monkeypatch.setattr(m, "SMS_SETTINGS", settings)

    def post(url, **kw):
        calls.append((url, kw))
        return m.httpx.Response(calls.code, request=m.httpx.Request("POST", url))
    monkeypatch.setattr(m.httpx, "post", post)
    return calls


def test_pay_now_sends_one_sms(phone):
    o = book(email=None, mobile="0761112223").json()
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: pay(o), range(8)))
    [(url, kw)] = phone
    assert url == "http://phone.test:8080/message" and kw["auth"] == ("u", "p")
    assert kw["json"]["phoneNumbers"] == ["+94761112223"]
    sms = pay(o).json()["messages"][0]
    assert sms["status"] == "sent" and sms["phoneQr"] is None


def test_phone_problem_keeps_the_booking(phone):
    phone.code = 401
    o = buy(email=None, mobile="0761112224")
    assert o["status"] == "Paid" and len(o["tickets"]) == 1
    assert o["messages"][0]["status"] == "failed" and o["messages"][0]["phoneQr"]


def test_sms_limit_for_one_number(phone):
    for _ in range(7):
        o = buy(email=None, mobile="0761112225")
    assert len(phone) == 5 and o["messages"][0]["status"] == "saved"


def test_without_a_phone_the_sms_is_only_saved():
    assert buy(email=None, mobile="0761112226")["messages"][0]["status"] == "saved"


@pytest.fixture
def gmail(monkeypatch, tmp_path):
    """A pretend Gmail. Set box.error to make it fail."""
    class Box(list):
        error = None
        login = None
    box = Box()
    settings = tmp_path / "email.env"
    settings.write_text("GMAIL_ADDRESS=sender@example.com\nGMAIL_APP_PASSWORD=aaaa bbbb cccc dddd\n")
    monkeypatch.setattr(m, "EMAIL_SETTINGS", settings)

    class Server:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def login(self, *a):
            box.login = a
            if box.error:
                raise box.error
        def send_message(self, mail, to_addrs):
            box.append((mail.as_bytes(), to_addrs))
    monkeypatch.setattr(m.smtplib, "SMTP_SSL", Server)
    return box


def test_pay_now_sends_one_email_with_links(gmail):
    import email
    from email import policy
    o = book(email="first@example.com", adults=2).json()
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: pay(o), range(8)))
    [(raw, to)] = gmail
    mail = email.message_from_bytes(raw, policy=policy.default)
    paid = pay(o).json()
    assert to == ["first@example.com"] and gmail.login == ("sender@example.com", "aaaabbbbccccdddd")
    page = mail.get_body(("html",)).get_content()
    assert all(f"#ticket={t['id']}&amp;key={o['key']}\">" in page for t in paid["tickets"])
    assert "Sample ticket. For demonstration only." not in page
    assert paid["messages"][0]["status"] == "sent"


@pytest.mark.parametrize("error", [m.smtplib.SMTPAuthenticationError(535, b"no"), TimeoutError()])
def test_email_problem_keeps_the_booking(gmail, error):
    gmail.error = error
    o = buy(email="third@example.com")
    assert o["status"] == "Paid" and o["messages"][0]["status"] == "failed"
    gmail.error = None
    c.post("/api/resend", json={"ticket_id": o["tickets"][0]["id"], "contact": "third@example.com"})
    assert len(gmail) == 1


def test_daily_email_limit_and_vercel_settings(gmail, monkeypatch):
    monkeypatch.setattr(m, "EMAIL_SETTINGS", m.Path("no-such-file"))
    monkeypatch.setenv("GMAIL_ADDRESS", "online@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "eeee ffff")
    skip(2 * 1440)  # emails from the other tests are more than a day old
    monkeypatch.setattr(m, "MAX_EMAILS_PER_DAY", 2)
    states = [buy(email=f"limit{i}@example.com")["messages"][0]["status"] for i in range(3)]
    assert states == ["sent", "sent", "saved"] and gmail.login == ("online@example.com", "eeeeffff")


def test_ticket_page_and_pdf_have_no_sample_notice():
    page = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
    assert "Sample ticket. For demonstration only." not in page
    assert "Tickets are samples only." not in page
    assert "Demonstration system." not in page


def test_ticket_and_qr_format_matches_test_01_and_test_02():
    import re
    o = buy()
    t = o["tickets"][0]
    assert re.fullmatch(r"TKCMWEB1226[A-Z0-9]{8}", t["id"])
    assert re.fullmatch(r"[0-9a-f]{224}", t["qr"])
    assert t["qrImage"]["size"] == 81  # QR version 16, error correction H
    assert t["qr"][:32] == "12b34a07dfb5b2db9ab9efd29bbe2f51"
    assert t["qr"][128:] == (
        "ef162f48b46ae866f4c8e853014a243b43cf4ccdb36f4a62f9f9a4b7bfce16834742187f9d7c529c94bc1b5844318dc1")
    other = buy()["tickets"][0]
    assert other["qr"][:32] == t["qr"][:32] and other["qr"][128:] == t["qr"][128:]
    assert other["qr"][32:128] != t["qr"][32:128]  # 48-byte middle differs per ticket
    skip(30)
    bad = t["qr"][:40] + ("0" if t["qr"][40] != "0" else "1") + t["qr"][41:]
    assert gate(o, "Hunupitiya", "in", qr=bad)["message"] == "QR code is not genuine"
    assert gate(o, "Hunupitiya", "in")["allowed"]
    assert gate(o, "Kelaniya", "out")["allowed"]
