import os, sqlite3, secrets, csv, io, re, ssl, traceback
from datetime import datetime, date, timezone
from functools import wraps
import smtplib
from email.message import EmailMessage
from flask import Flask, request, jsonify, session, send_from_directory, Response
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

# Local development reads a .env file. On Render the values come from the service's
# Environment settings, and a missing .env file is not an error.
load_dotenv()

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("SALON_DB_PATH", os.path.join(BASE, "salon.db"))
BOOKING_STATUSES = ("Pending", "Confirmed", "Completed", "Cancelled", "No-show")
SLOT_HOLDING_STATUSES = ("Pending", "Confirmed")
RESENDABLE_STATUSES = ("Confirmed", "Cancelled")
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
# Kept well below the gunicorn --timeout in the deployment steps, so an unreachable
# mail server cannot kill a worker in the middle of a booking request.
SMTP_TIMEOUT = 10

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
if not os.environ.get("SECRET_KEY"):
    print("WARNING: SECRET_KEY is not set. Admin logins will end on every restart and can fail "
          "across gunicorn workers. Set SECRET_KEY in the Render environment.")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
                  MAX_CONTENT_LENGTH=2 * 1024 * 1024)


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def db_write():
    """Connection for check-then-write work. BEGIN IMMEDIATE takes the write lock up front, so two
    requests (or two gunicorn workers) cannot both pass a slot check or both change one booking."""
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    return conn


def utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_db():
    """Create missing tables and seed empty ones. Never drops, clears or resets existing data."""
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS admins (
          id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS services (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
          price REAL NOT NULL DEFAULT 0, duration INTEGER NOT NULL DEFAULT 30, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS bookings (
          id INTEGER PRIMARY KEY AUTOINCREMENT, reference TEXT UNIQUE NOT NULL,
          customer_name TEXT NOT NULL, email TEXT NOT NULL, phone TEXT NOT NULL,
          service_id INTEGER NOT NULL, appointment_date TEXT NOT NULL, appointment_time TEXT NOT NULL,
          notes TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'Pending',
          created_at TEXT NOT NULL, FOREIGN KEY(service_id) REFERENCES services(id)
        );
        CREATE TABLE IF NOT EXISTS leads (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, email TEXT NOT NULL DEFAULT '',
          phone TEXT NOT NULL DEFAULT '', service TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'Website',
          status TEXT NOT NULL DEFAULT 'New', notes TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL, follow_up TEXT NOT NULL DEFAULT ''
        );
        """)
    # Seeding runs under the write lock. When several gunicorn workers start together, only one
    # of them can insert the services or the admin row, so nothing is duplicated.
    with db_write() as c:
        # No sample leads, customers, appointments, or fictional salon records are inserted.
        if c.execute("SELECT COUNT(*) FROM services").fetchone()[0] == 0:
            c.executemany("INSERT INTO services(name,description,price,duration) VALUES(?,?,?,?)", [
                ("Haircut & Styling", "A considered cut and polished finish.", 45, 45),
                ("Hair Color", "Personalized color consultation and service.", 95, 90),
                ("Signature Facial", "A relaxing, skin-focused treatment.", 70, 60),
                ("Bridal Styling", "Event-ready styling tailored to your look.", 120, 90),
                ("Manicure", "A clean, refined nail-care experience.", 30, 30),
                ("Hair Treatment", "Targeted care for softer, healthier-looking hair.", 65, 60)
            ])
        admin = os.environ.get("SALON_ADMIN_USERNAME")
        password = os.environ.get("SALON_ADMIN_PASSWORD")
        if admin and password:
            found = c.execute("SELECT id FROM admins WHERE username=?", (admin,)).fetchone()
            if not found:
                if len(password) >= 12:
                    c.execute("INSERT INTO admins(username,password_hash) VALUES(?,?)",
                              (admin, generate_password_hash(password)))
                else:
                    print("Admin account not created: SALON_ADMIN_PASSWORD must be at least 12 characters.")


init_db()


def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("admin_id"):
            return jsonify({"error":"Authentication required"}), 401
        return fn(*args, **kwargs)
    return wrapped


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp


@app.errorhandler(500)
def server_error(err):
    # Full details go to the server log only. The browser gets a plain JSON message.
    original = getattr(err, "original_exception", None) or err
    traceback.print_exception(type(original), original, original.__traceback__)
    return jsonify({"error": "Something went wrong on the server. Please try again."}), 500


@app.get("/")
def home():
    return send_from_directory(BASE, "index.html")


@app.get("/admin")
def admin_page():
    return send_from_directory(BASE, "admin.html")


@app.get("/api/health")
def health():
    return jsonify({"status":"ok"})


@app.get("/api/services")
def services():
    with db() as c:
        rows = c.execute("SELECT id,name,description,price,duration FROM services WHERE active=1 ORDER BY id").fetchall()
    return jsonify([dict(r) for r in rows])


def mail_settings():
    username = os.environ.get("MAIL_USERNAME", "").strip()
    # Gmail shows app passwords with spaces. The spaces are not part of the password.
    password = os.environ.get("MAIL_PASSWORD", "").replace(" ", "").strip()
    receiver = os.environ.get("MAIL_RECEIVER", "").strip()
    return username, password, receiver


def _smtp_send(message):
    """Deliver one message through Gmail SMTP with verified TLS.

    Raises unless the server accepts the message, so a caller reports 'sent' only when SMTP
    really accepted it. Credentials come from the environment and are never sent to clients.
    """
    username, password, _ = mail_settings()
    context = ssl.create_default_context()  # verifies Gmail's certificate and host name
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as server:
        server.ehlo()
        server.starttls(context=context)
        server.ehlo()
        server.login(username, password)
        refused = server.send_message(message)
    if refused:
        raise smtplib.SMTPRecipientsRefused(refused)


def send_booking_email(ref, name, customer_email, phone, service_name, appointment_date, appointment_time, notes):
    """Notify the salon owner about a new request. The only recipient is MAIL_RECEIVER."""
    username, password, receiver = mail_settings()
    if not username or not password or not receiver:
        print("Owner notification skipped: MAIL_USERNAME, MAIL_PASSWORD or MAIL_RECEIVER is not set.")
        return False

    message = EmailMessage()
    message["Subject"] = f"New Salon Booking - {ref}"
    message["From"] = username
    message["To"] = receiver
    message.set_content(
        "A new appointment request has been received.\n\n"
        f"Reference: {ref}\n"
        f"Customer: {name}\n"
        f"Customer email: {customer_email}\n"
        f"Phone: {phone}\n"
        f"Service: {service_name}\n"
        f"Date: {appointment_date}\n"
        f"Time: {appointment_time}\n"
        f"Notes: {notes or 'None'}\n"
        "Status: Pending\n"
    )
    _smtp_send(message)
    return True


def send_customer_confirmation_email(ref, name, customer_email, service_name, appointment_date, appointment_time, notes):
    """Acknowledge a new request to the customer. The request is received but NOT confirmed yet."""
    username, password, _ = mail_settings()
    if not username or not password or not customer_email:
        print("Customer request email skipped: MAIL_USERNAME, MAIL_PASSWORD or customer address is missing.")
        return False

    message = EmailMessage()
    message["Subject"] = f"Booking Request Received - {ref}"
    message["From"] = username
    message["To"] = customer_email
    message.set_content(
        f"Hello {name},\n\n"
        "Thank you for your booking request. We have received it.\n\n"
        "Your appointment is NOT confirmed yet. The salon will review your request "
        "and contact you to confirm it.\n\n"
        f"Booking reference: {ref}\n"
        f"Service: {service_name}\n"
        f"Date: {appointment_date}\n"
        f"Time: {appointment_time}\n"
        "Status: Pending\n\n"
        f"Notes submitted: {notes or 'None'}\n\n"
        "Thank you,\n"
        "Salon Team\n"
    )
    _smtp_send(message)
    return True


def send_customer_status_email(ref, name, customer_email, service_name, appointment_date, appointment_time, status):
    """Tell the customer that the appointment was confirmed or cancelled."""
    username, password, _ = mail_settings()
    if not username or not password or not customer_email:
        print(f"Customer status email skipped for {ref}: email configuration or customer address is missing.")
        return False

    if status == "Confirmed":
        subject = f"Appointment Confirmed - {ref}"
        intro = "Good news! Your salon appointment has been confirmed."
    elif status == "Cancelled":
        subject = f"Appointment Cancelled - {ref}"
        intro = "Your salon appointment has been cancelled. Please contact the salon if you need help rebooking."
    else:
        return False

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = username
    message["To"] = customer_email
    message.set_content(
        f"Hello {name},\n\n"
        f"{intro}\n\n"
        f"Booking reference: {ref}\n"
        f"Service: {service_name}\n"
        f"Date: {appointment_date}\n"
        f"Time: {appointment_time}\n"
        f"Status: {status}\n\n"
        "Thank you,\nSalon Team"
    )
    _smtp_send(message)
    return True


def new_reference(c):
    while True:
        ref = "SAL-" + secrets.token_hex(4).upper()
        if not c.execute("SELECT 1 FROM bookings WHERE reference=?", (ref,)).fetchone():
            return ref


@app.post("/api/bookings")
def create_booking():
    data = request.get_json(silent=True) or {}
    required = ["customer_name", "email", "phone", "service_id", "appointment_date", "appointment_time"]
    if any(not str(data.get(k, "")).strip() for k in required):
        return jsonify({"error": "Please complete all required fields."}), 400

    try:
        day = date.fromisoformat(data["appointment_date"])
        appointment_time = str(data["appointment_time"]).strip()
        hour, minute = map(int, appointment_time.split(":"))
        if day < date.today() or hour < 9 or hour >= 18 or minute not in (0, 30):
            return jsonify({"error": "Please choose a future date and a listed appointment time."}), 400
        # Reject malformed times such as 9:0 or 09:30:00.
        if len(appointment_time) != 5 or appointment_time[2] != ":":
            return jsonify({"error": "Please check the selected service, date, and time."}), 400
        service_id = int(data["service_id"])
    except (ValueError, TypeError):
        return jsonify({"error": "Please check the selected service, date, and time."}), 400

    name = str(data["customer_name"]).strip()[:120]
    customer_email = str(data["email"]).strip()[:180]
    phone = str(data["phone"]).strip()[:40]
    notes = str(data.get("notes", "")).strip()[:1000]
    # Whitespace or line breaks are never valid in an address, and would break email headers.
    if "@" not in customer_email or re.search(r"\s", customer_email) or len(name) < 2:
        return jsonify({"error": "Enter a valid name and email address."}), 400

    with db_write() as c:
        svc = c.execute(
            "SELECT id, name FROM services WHERE id=? AND active=1", (service_id,)
        ).fetchone()
        if not svc:
            return jsonify({"error": "That service is no longer available."}), 400

        exists = c.execute(
            """SELECT id FROM bookings
               WHERE appointment_date=? AND appointment_time=?
               AND status IN ('Pending','Confirmed')""",
            (day.isoformat(), appointment_time),
        ).fetchone()
        if exists:
            return jsonify({"error": "That time was just taken. Please choose another slot."}), 409

        ref = new_reference(c)
        c.execute(
            """INSERT INTO bookings(reference, customer_name, email, phone, service_id,
               appointment_date, appointment_time, notes, status, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (ref, name, customer_email, phone, service_id, day.isoformat(), appointment_time,
             notes, "Pending", utc_now_iso()),
        )

    # The booking is committed above. Each email is attempted separately, and a failure is only logged.
    try:
        send_booking_email(
            ref, name, customer_email, phone, svc["name"], day.isoformat(), appointment_time, notes
        )
    except Exception as exc:
        print(f"Booking {ref} was saved, but the owner notification failed: {type(exc).__name__}: {exc}")

    try:
        send_customer_confirmation_email(
            ref, name, customer_email, svc["name"], day.isoformat(), appointment_time, notes
        )
    except Exception as exc:
        print(f"Booking {ref} was saved, but the customer request email failed: {type(exc).__name__}: {exc}")

    return jsonify({"message": "Your request has been received.", "reference": ref, "status": "Pending"}), 201


@app.post("/api/admin/login")
def login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username",""))[:120]
    password = str(data.get("password",""))
    with db() as c:
        row = c.execute("SELECT id,password_hash FROM admins WHERE username=?",(username,)).fetchone()
    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error":"Invalid username or password."}), 401
    session.clear()
    session["admin_id"] = row["id"]
    session["csrf"] = secrets.token_urlsafe(24)
    return jsonify({"ok":True,"csrf":session["csrf"]})


@app.post("/api/admin/logout")
@admin_required
def logout():
    session.clear()
    return jsonify({"ok":True})


@app.get("/api/admin/me")
@admin_required
def me():
    return jsonify({"authenticated":True,"csrf":session.get("csrf","")})


def check_csrf():
    return secrets.compare_digest(str(request.headers.get("X-CSRF-Token","")),
                                 str(session.get("csrf","")))


@app.get("/api/admin/summary")
@admin_required
def summary():
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
        pending = c.execute("SELECT COUNT(*) FROM bookings WHERE status='Pending'").fetchone()[0]
        today = c.execute("SELECT COUNT(*) FROM bookings WHERE appointment_date=? AND status IN ('Pending','Confirmed')",
                          (date.today().isoformat(),)).fetchone()[0]
        leads = c.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    return jsonify({"bookings":total,"pending":pending,"today":today,"leads":leads})


@app.get("/api/admin/bookings")
@admin_required
def list_bookings():
    q = "%" + request.args.get("q","").strip()[:100] + "%"
    status = request.args.get("status","").strip()
    with db() as c:
        rows = c.execute("""SELECT b.*,s.name AS service_name FROM bookings b JOIN services s ON s.id=b.service_id
          WHERE (b.customer_name LIKE ? OR b.email LIKE ? OR b.phone LIKE ? OR b.reference LIKE ?)
          AND (?='' OR b.status=?) ORDER BY b.appointment_date DESC,b.appointment_time DESC LIMIT 500""",
          (q,q,q,q,status,status)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.patch("/api/admin/bookings/<int:booking_id>")
@admin_required
def update_booking(booking_id):
    if not check_csrf():
        return jsonify({"error":"Invalid security token. Refresh and try again."}), 403

    data = request.get_json(silent=True) or {}
    requested = data.get("status")
    resend = data.get("resend") is True
    if requested is not None and requested not in BOOKING_STATUSES:
        return jsonify({"error":"Invalid status."}), 400
    if requested is None and not resend:
        return jsonify({"error":"Invalid status."}), 400

    with db_write() as c:
        booking = c.execute(
            """SELECT b.reference, b.customer_name, b.email, b.appointment_date,
                      b.appointment_time, b.status, s.name AS service_name
               FROM bookings b JOIN services s ON s.id=b.service_id WHERE b.id=?""",
            (booking_id,),
        ).fetchone()
        if not booking:
            return jsonify({"error":"Booking not found."}), 404

        old_status = booking["status"]
        if resend:
            # A resend never changes the status. If the page names a different status, it is out of date.
            if requested is not None and requested != old_status:
                return jsonify({"error": "This booking changed since the page loaded. Refresh and try again."}), 409
            if old_status not in RESENDABLE_STATUSES:
                return jsonify({"error": "Only confirmation and cancellation emails can be re-sent."}), 400
            status = old_status
        else:
            status = requested
            if status == old_status:
                return jsonify({"ok": True, "status": status, "email_sent": False,
                                "message": "Booking already has this status."})
            # Reopening a Cancelled, Completed or No-show booking must not double-book its slot.
            if status in SLOT_HOLDING_STATUSES and old_status not in SLOT_HOLDING_STATUSES:
                clash = c.execute(
                    """SELECT id FROM bookings
                       WHERE appointment_date=? AND appointment_time=?
                       AND status IN ('Pending','Confirmed') AND id<>?""",
                    (booking["appointment_date"], booking["appointment_time"], booking_id),
                ).fetchone()
                if clash:
                    return jsonify({"error": "Another appointment already holds this time slot."}), 409
            c.execute("UPDATE bookings SET status=? WHERE id=?", (status, booking_id))

    # Committed above. Email problems are logged and reported. They never undo the status.
    email_sent = False
    if status in RESENDABLE_STATUSES:
        try:
            email_sent = bool(send_customer_status_email(
                booking["reference"], booking["customer_name"], booking["email"],
                booking["service_name"], booking["appointment_date"],
                booking["appointment_time"], status,
            ))
        except Exception as exc:
            print(f"Booking {booking['reference']} is {status}, but the customer email failed: {type(exc).__name__}: {exc}")

    result = {"ok": True, "status": status, "email_sent": email_sent}
    if resend:
        result["message"] = ("Customer email re-sent." if email_sent
                             else "The customer email could not be sent. Check the server log and try again.")
    elif not email_sent and status in RESENDABLE_STATUSES:
        result["message"] = "Status saved, but the customer email was not sent. Use Resend email to try again."
    return jsonify(result)


@app.get("/api/admin/leads")
@admin_required
def list_leads():
    q = "%" + request.args.get("q","").strip()[:100] + "%"
    with db() as c:
        rows = c.execute("""SELECT * FROM leads WHERE name LIKE ? OR email LIKE ? OR phone LIKE ?
                            OR service LIKE ? ORDER BY id DESC LIMIT 500""",(q,q,q,q)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/admin/leads")
@admin_required
def add_lead():
    if not check_csrf(): return jsonify({"error":"Invalid security token."}), 403
    data = request.get_json(silent=True) or {}
    name = str(data.get("name","")).strip()[:120]
    if len(name) < 2: return jsonify({"error":"A valid customer name is required."}), 400
    with db() as c:
        c.execute("""INSERT INTO leads(name,email,phone,service,source,status,notes,created_at,follow_up)
          VALUES(?,?,?,?,?,?,?,?,?)""",(name,str(data.get("email",""))[:180],str(data.get("phone",""))[:40],
          str(data.get("service",""))[:120],str(data.get("source","Manual"))[:80],"New",
          str(data.get("notes",""))[:1000],utc_now_iso(),
          str(data.get("follow_up",""))[:30]))
    return jsonify({"ok":True}),201


@app.patch("/api/admin/leads/<int:lead_id>")
@admin_required
def update_lead(lead_id):
    if not check_csrf(): return jsonify({"error":"Invalid security token."}), 403
    data = request.get_json(silent=True) or {}
    status = data.get("status")
    if status not in {"New","Contacted","Interested","Booked","Closed","Lost"}:
        return jsonify({"error":"Invalid lead status."}),400
    with db() as c:
        cur=c.execute("UPDATE leads SET status=?,notes=? WHERE id=?",
                      (status,str(data.get("notes",""))[:1000],lead_id))
        if not cur.rowcount:return jsonify({"error":"Lead not found."}),404
    return jsonify({"ok":True})


@app.get("/api/admin/export.csv")
@admin_required
def export_csv():
    with db() as c:
        rows=c.execute("""SELECT b.reference,b.customer_name,b.email,b.phone,s.name AS service,
          b.appointment_date,b.appointment_time,b.status,b.created_at FROM bookings b
          JOIN services s ON s.id=b.service_id ORDER BY b.id DESC""").fetchall()
    output=io.StringIO()
    writer=csv.writer(output)
    writer.writerow(["Reference","Customer","Email","Phone","Service","Date","Time","Status","Created"])
    writer.writerows([tuple(r) for r in rows])
    return Response("\ufeff"+output.getvalue(),mimetype="text/csv",
                    headers={"Content-Disposition":"attachment; filename=salon-bookings.csv"})


if __name__ == "__main__":
    # Local run only. On Render, gunicorn runs the app instead: gunicorn app:app
    app.run(debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true",
            host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
