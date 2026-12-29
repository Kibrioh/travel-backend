"""Infinity Tours & Travel website and enquiry API."""

import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from flask import Flask, g, jsonify, request, send_file, session
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from psycopg.rows import dict_row
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# These read environment settings, so they are imported after .env is loaded.
import assistant  # noqa: E402
from pricing import DEFAULT_PRICES, PricingError, clean_price_updates, estimate_trip, trip_options  # noqa: E402

DATABASE = Path(os.environ.get("INFINITY_DATABASE", BASE_DIR / "inquiries.sqlite3"))
DATABASE_URL = (
    os.environ.get("DATABASE_URL_POOLED")
    or os.environ.get("database_url_pooled")
    or os.environ.get("DATABASE_URL")
    or os.environ.get("database_url")
    or ""
).strip()
USE_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))
if DATABASE_URL and not USE_POSTGRES:
    raise RuntimeError("DATABASE_URL must be a PostgreSQL connection string.")
FRONTEND_ORIGINS = {
    origin.strip().rstrip("/")
    for origin in os.environ.get("FRONTEND_ORIGIN", "").split(",")
    if origin.strip()
}
MAX_BODY_BYTES = 32_000
FINISHED_STATUSES = ("Completed", "Closed")
CONTACT_KINDS = ("whatsapp", "email", "call")
NAIROBI = timezone(timedelta(hours=3))
STATUSES = ("New", "Contacted", "Quotation Sent", "Confirmed", "Completed", "Closed")


class PostgresConnection:
    """Small adapter that lets the existing SQL use SQLite-style placeholders."""

    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return self.connection.__exit__(exc_type, exc_value, traceback)

    def execute(self, query, parameters=()):
        return self.connection.execute(query.replace("?", "%s"), parameters)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    MAX_CONTENT_LENGTH=MAX_BODY_BYTES,
    SESSION_COOKIE_HTTPONLY=True,
    # The frontend and API live on different sites (e.g. two *.onrender.com hosts), so the session
    # cookie must be SameSite=None to be sent on credentialed fetches. CSRF tokens + the CORS allowlist
    # protect the admin endpoints. Override with SESSION_COOKIE_SAMESITE=Lax if both share a site.
    SESSION_COOKIE_SAMESITE=os.environ.get(
        "SESSION_COOKIE_SAMESITE",
        "None" if os.environ.get("COOKIE_SECURE", "false").lower() == "true" else "Lax",
    ),
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)
if os.environ.get("APP_ENV") == "production" and not os.environ.get("SECRET_KEY"):
    raise RuntimeError("SECRET_KEY must be set in production.")

# Render forwards requests through one trusted proxy.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
limiter = Limiter(
    get_remote_address,
    app=app,
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
    headers_enabled=True,
)
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("infinity")


def connect_db():
    if USE_POSTGRES:
        return PostgresConnection(psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=30))
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


PRICES_TABLE = "CREATE TABLE IF NOT EXISTS prices (key TEXT PRIMARY KEY, amount DOUBLE PRECISION NOT NULL, updated_at TEXT NOT NULL)"


ACTIVITY_TABLE = """CREATE TABLE IF NOT EXISTS inquiry_activity (
    id {id_type}, inquiry_id BIGINT NOT NULL, created_at TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL
)"""
REVIEW_STATUSES = ("Pending", "Published", "Hidden")
REVIEWS_TABLE = """CREATE TABLE IF NOT EXISTS reviews (
    id {id_type}, created_at TEXT NOT NULL, name TEXT NOT NULL, email TEXT NOT NULL, country TEXT, trip TEXT,
    rating INTEGER NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Pending'
)"""
ACTIVITY_INDEX = "CREATE INDEX IF NOT EXISTS idx_inquiry_activity ON inquiry_activity(inquiry_id, id)"


def current_prices():
    prices = {key: item["default"] for key, item in DEFAULT_PRICES.items()}
    with connect_db() as connection:
        for row in connection.execute("SELECT key, amount FROM prices").fetchall():
            if row["key"] in prices:
                prices[row["key"]] = row["amount"]
    return prices


def initialize_db():
    if USE_POSTGRES:
        with connect_db() as connection:
            # Several server processes start together; only one may change the tables at a time.
            connection.execute("SELECT pg_advisory_xact_lock(7270011)")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS inquiries (
                    id BIGSERIAL PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    travel_date TEXT,
                    travellers TEXT,
                    date_flexible SMALLINT NOT NULL DEFAULT 0,
                    contact_consent SMALLINT NOT NULL DEFAULT 0,
                    notes TEXT,
                    status TEXT NOT NULL DEFAULT 'New',
                    assigned_to TEXT
                )"""
            )
            connection.execute("ALTER TABLE inquiries ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'New'")
            connection.execute("ALTER TABLE inquiries ADD COLUMN IF NOT EXISTS assigned_to TEXT")
            connection.execute("ALTER TABLE inquiries ADD COLUMN IF NOT EXISTS follow_up_on TEXT")
            connection.execute("ALTER TABLE inquiries ADD COLUMN IF NOT EXISTS last_contacted_at TEXT")
            connection.execute(ACTIVITY_TABLE.format(id_type="BIGSERIAL PRIMARY KEY"))
            connection.execute(REVIEWS_TABLE.format(id_type="BIGSERIAL PRIMARY KEY"))
            connection.execute(ACTIVITY_INDEX)
            connection.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_created ON inquiries(created_at DESC)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_status ON inquiries(status)")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS admin_accounts (
                    username TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    password_code_hash TEXT,
                    password_code_expires_at TEXT,
                    password_code_attempts INTEGER NOT NULL DEFAULT 0,
                    login_code_hash TEXT,
                    login_code_expires_at TEXT,
                    login_code_attempts INTEGER NOT NULL DEFAULT 0
                )"""
            )
            connection.execute("ALTER TABLE admin_accounts ADD COLUMN IF NOT EXISTS login_code_hash TEXT")
            connection.execute("ALTER TABLE admin_accounts ADD COLUMN IF NOT EXISTS login_code_expires_at TEXT")
            connection.execute("ALTER TABLE admin_accounts ADD COLUMN IF NOT EXISTS login_code_attempts INTEGER NOT NULL DEFAULT 0")
            connection.execute(PRICES_TABLE)
            seed_admin_account(connection)
        return

    with connect_db() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS inquiries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                phone TEXT NOT NULL,
                destination TEXT NOT NULL,
                travel_date TEXT,
                travellers TEXT,
                date_flexible INTEGER NOT NULL DEFAULT 0,
                contact_consent INTEGER NOT NULL DEFAULT 0,
                notes TEXT,
                status TEXT NOT NULL DEFAULT 'New',
                assigned_to TEXT
            )"""
        )
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(inquiries)")}
        if "status" not in columns:
            connection.execute("ALTER TABLE inquiries ADD COLUMN status TEXT NOT NULL DEFAULT 'New'")
        if "assigned_to" not in columns:
            connection.execute("ALTER TABLE inquiries ADD COLUMN assigned_to TEXT")
        for column in ("follow_up_on", "last_contacted_at"):
            if column not in columns:
                connection.execute(f"ALTER TABLE inquiries ADD COLUMN {column} TEXT")
        connection.execute(ACTIVITY_TABLE.format(id_type="INTEGER PRIMARY KEY AUTOINCREMENT"))
        connection.execute(REVIEWS_TABLE.format(id_type="INTEGER PRIMARY KEY AUTOINCREMENT"))
        connection.execute(ACTIVITY_INDEX)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_created ON inquiries(created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_status ON inquiries(status)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS admin_accounts (
                username TEXT PRIMARY KEY,
                email TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                password_code_hash TEXT,
                password_code_expires_at TEXT,
                password_code_attempts INTEGER NOT NULL DEFAULT 0,
                login_code_hash TEXT,
                login_code_expires_at TEXT,
                login_code_attempts INTEGER NOT NULL DEFAULT 0
            )"""
        )
        admin_columns = {row["name"] for row in connection.execute("PRAGMA table_info(admin_accounts)")}
        if "login_code_hash" not in admin_columns:
            connection.execute("ALTER TABLE admin_accounts ADD COLUMN login_code_hash TEXT")
        if "login_code_expires_at" not in admin_columns:
            connection.execute("ALTER TABLE admin_accounts ADD COLUMN login_code_expires_at TEXT")
        if "login_code_attempts" not in admin_columns:
            connection.execute("ALTER TABLE admin_accounts ADD COLUMN login_code_attempts INTEGER NOT NULL DEFAULT 0")
        connection.execute(PRICES_TABLE)
        seed_admin_account(connection)


def seed_admin_account(connection):
    username = os.environ.get("INFINITY_ADMIN_USERNAME", "").strip()
    email = os.environ.get("INFINITY_ADMIN_EMAIL", "").strip().lower()
    password_hash = os.environ.get("INFINITY_ADMIN_PASSWORD_HASH", "").strip()
    initial_password = os.environ.get("INFINITY_ADMIN_INITIAL_PASSWORD", "")
    if initial_password:
        password_hash = generate_password_hash(initial_password)
    if not (username and email and password_hash):
        return
    connection.execute(
        """INSERT INTO admin_accounts (username, email, password_hash)
           VALUES (?, ?, ?) ON CONFLICT (username) DO NOTHING""",
        (username, email, password_hash),
    )


def admin_account(username=None):
    username = username or os.environ.get("INFINITY_ADMIN_USERNAME", "").strip()
    if not username:
        return None
    with connect_db() as connection:
        return connection.execute("SELECT * FROM admin_accounts WHERE username = ?", (username,)).fetchone()


def login_code_required():
    """Emailed sign-in codes stay on unless the setting is exactly "false"."""
    return os.environ.get("ADMIN_LOGIN_CODE_REQUIRED", "true").strip().lower() != "false"


def start_admin_session(username):
    session.clear()
    session.permanent = True
    session["admin_user"] = username
    session["csrf_token"] = secrets.token_urlsafe(32)
    return jsonify({"authenticated": True, "username": username, "csrf_token": session["csrf_token"]})


def admin_email_code_digest(purpose, username, code):
    return hmac.new(
        app.secret_key.encode("utf-8"),
        f"admin-email-code:{purpose}:{username}:{code}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def clean(value, limit):
    if value is None:
        return ""
    return " ".join(str(value).strip().split())[:limit]


def admin_configured():
    has_identity = bool(
        os.environ.get("INFINITY_ADMIN_USERNAME")
        and os.environ.get("INFINITY_ADMIN_EMAIL")
    )
    if not has_identity:
        return False
    try:
        if admin_account():
            return True
    except (sqlite3.Error, psycopg.Error):
        pass
    return bool(os.environ.get("INFINITY_ADMIN_PASSWORD_HASH") or os.environ.get("INFINITY_ADMIN_INITIAL_PASSWORD"))


if os.environ.get("APP_ENV") == "production":
    if not all(os.environ.get(key) for key in ("INFINITY_ADMIN_USERNAME", "INFINITY_ADMIN_EMAIL")):
        raise RuntimeError("Configure the staff username and email in production.")
    if os.environ.get("COOKIE_SECURE", "false").lower() != "true":
        raise RuntimeError("COOKIE_SECURE=true is required in production.")
    if os.environ.get("RATELIMIT_STORAGE_URI", "memory://").startswith("memory://"):
        raise RuntimeError("Configure Redis or another shared rate-limit store in production.")
    if os.environ.get("REQUIRE_DATABASE_URL", "false").lower() == "true" and not USE_POSTGRES:
        raise RuntimeError("DATABASE_URL must point to a PostgreSQL database in this deployment.")
    if not FRONTEND_ORIGINS:
        raise RuntimeError("Set FRONTEND_ORIGIN to the public frontend origin in production.")


def require_admin(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        if not admin_configured():
            return jsonify({"error": "Staff access is not configured."}), 503
        if not session.get("admin_user"):
            return jsonify({"error": "Sign in to continue."}), 401
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            sent_token = request.headers.get("X-CSRF-Token", "")
            saved_token = session.get("csrf_token", "")
            if not saved_token or not hmac.compare_digest(sent_token, saved_token):
                return jsonify({"error": "Your session token expired. Refresh and try again."}), 403
        return handler(*args, **kwargs)

    return wrapped


def mail_error_summary(error):
    """Describe a mail failure for the logs without addresses, credentials or server text."""
    code = getattr(error, "smtp_code", None) or getattr(error, "errno", None)
    return f"{type(error).__name__}, code {code}" if code else type(error).__name__


def whatsapp_text(value, fallback):
    """WhatsApp rejects template values that are empty or contain line breaks or long runs of spaces."""
    return " ".join(str(value or "").split())[:120] or fallback


def send_whatsapp_alert(inquiry):
    """Alert staff through Meta's WhatsApp Cloud API. Contact details stay in the dashboard."""
    token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
    phone_number_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    recipient = re.sub(r"\D", "", os.environ.get("WHATSAPP_NOTIFY_TO", ""))
    if not all((token, phone_number_id, recipient)):
        return False

    values = (
        str(inquiry["id"]),
        whatsapp_text(inquiry["name"], "Not provided"),
        whatsapp_text(inquiry["destination"], "Not provided"),
        whatsapp_text(inquiry["travel_date"], "Flexible"),
        whatsapp_text(inquiry["travellers"], "Not provided"),
    )
    body = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "template",
        "template": {
            "name": os.environ.get("WHATSAPP_TEMPLATE_NAME") or "new_trip_enquiry",
            "language": {"code": os.environ.get("WHATSAPP_TEMPLATE_LANGUAGE") or "en"},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": value} for value in values]}],
        },
    }
    version = os.environ.get("WHATSAPP_API_VERSION") or "v26.0"
    try:
        api_request = urllib.request.Request(
            f"https://graph.facebook.com/{version}/{phone_number_id}/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(api_request, timeout=10):
            return True
    except urllib.error.HTTPError as error:
        try:
            meta_code = json.loads(error.read())["error"]["code"]
        except (OSError, ValueError, KeyError, TypeError):
            meta_code = "unknown"
        logger.warning("WhatsApp alert failed for inquiry id %s (HTTP %s, Meta code %s)", inquiry["id"], error.code, meta_code)
    except (OSError, ValueError) as error:
        logger.warning("WhatsApp alert failed for inquiry id %s (%s)", inquiry["id"], type(error).__name__)
    return False


def notify_new_inquiry(inquiry):
    """Runs after the enquiry is saved, so a slow or failed notice never affects the visitor."""
    for send in (send_whatsapp_alert, send_inquiry_notifications):
        try:
            send(inquiry)
        except Exception as error:  # One failed channel must not stop the other.
            logger.error("%s failed for inquiry id %s (%s)", send.__name__, inquiry["id"], type(error).__name__)


def send_inquiry_notifications(inquiry):
    """Send customer and staff notices when SMTP is configured; never lose a saved lead on mail failure."""
    host = os.environ.get("SMTP_HOST")
    sender = os.environ.get("MAIL_FROM")
    team_address = os.environ.get("INQUIRY_NOTIFY_TO")
    if not all((host, sender, team_address)):
        return

    messages = []
    customer_message = EmailMessage()
    customer_message["Subject"] = "We received your Infinity Tours trip enquiry"
    customer_message["From"] = sender
    customer_message["To"] = inquiry["email"]
    customer_message.set_content(
        "Thank you for contacting Infinity Tours and Travel Agency. We received your trip enquiry "
        "and will follow up to discuss availability and a tailored quotation. This is not a confirmed booking.\n\n"
        f"Destination or trip: {inquiry['destination']}\nTravel date: {inquiry['travel_date'] or 'Flexible / not provided'}\n"
        f"Travellers: {inquiry['travellers'] or 'Not provided'}\n\n"
        "Please do not send payment card details by email."
    )
    messages.append(customer_message)

    staff_message = EmailMessage()
    staff_message["Subject"] = "New website trip enquiry"
    staff_message["From"] = sender
    staff_message["To"] = team_address
    staff_message.set_content(
        f"New trip enquiry #{inquiry['id']}\n\nName: {inquiry['name']}\nEmail: {inquiry['email']}\n"
        f"Phone: {inquiry['phone']}\nDestination or trip: {inquiry['destination']}\n"
        f"Travel date: {inquiry['travel_date'] or 'Flexible / not provided'}\nTravellers: {inquiry['travellers'] or 'Not provided'}\n"
        f"Notes: {inquiry['notes'] or 'None'}\n"
    )
    messages.append(staff_message)

    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=12) as client:
            client.ehlo()
            client.starttls()
            client.ehlo()
            username = os.environ.get("SMTP_USERNAME")
            password = os.environ.get("SMTP_PASSWORD")
            if username and password:
                client.login(username, password)
            for message in messages:
                client.send_message(message)
    except (OSError, smtplib.SMTPException, ValueError) as error:
        logger.warning("Inquiry notification delivery failed for inquiry id %s (%s)", inquiry["id"], mail_error_summary(error))


def send_admin_email_code(recipient, code, purpose):
    host = os.environ.get("SMTP_HOST")
    sender = os.environ.get("MAIL_FROM")
    if not host or not sender or not recipient:
        return False

    is_login = purpose == "login"
    purpose_label = "admin sign-in" if is_login else "password change"
    message = EmailMessage()
    message["Subject"] = f"Your Infinity Tours {purpose_label} code"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        f"A {purpose_label} was requested for the Infinity Tours admin account.\n\n"
        f"Your verification code is: {code}\n\n"
        "The code expires in 10 minutes and can be used once. If you did not request this, "
        "you can ignore this email."
    )
    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=12) as client:
            client.ehlo()
            client.starttls()
            client.ehlo()
            username = os.environ.get("SMTP_USERNAME")
            password = os.environ.get("SMTP_PASSWORD")
            if username and password:
                client.login(username, password)
            client.send_message(message)
        return True
    except (OSError, smtplib.SMTPException, ValueError) as error:
        logger.warning("Admin %s verification email delivery failed (%s)", purpose_label, mail_error_summary(error))
        return False


@app.after_request
def add_security_headers(response):
    if request.path.startswith("/api/"):
        response.vary.add("Origin")
        origin = request.headers.get("Origin", "").rstrip("/")
        if origin in FRONTEND_ORIGINS:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-CSRF-Token"
            response.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
            response.headers["Access-Control-Max-Age"] = "600"

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: https://images.unsplash.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; script-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.get("/api/health")
def health():
    try:
        with connect_db() as connection:
            connection.execute("SELECT 1")
    except (sqlite3.Error, psycopg.Error):
        return jsonify({"status": "unavailable"}), 503
    return jsonify({"status": "ok", "service": "infinity-travel-api"})


@app.post("/api/inquiries")
@limiter.limit("12 per hour")
def create_inquiry():
    if not request.is_json:
        return jsonify({"error": "Send the enquiry as JSON."}), 415

    payload = request.get_json(silent=True) or {}
    if clean(payload.get("website"), 200):
        return jsonify({"message": "Enquiry received."}), 201

    name = clean(payload.get("name"), 120)
    email = clean(payload.get("email"), 254).lower()
    phone = clean(payload.get("phone"), 40)
    destination = clean(payload.get("destination"), 120)
    travel_date = clean(payload.get("travel_date"), 10)
    travellers = clean(payload.get("travellers"), 30)
    notes = clean(payload.get("notes"), 2000)
    flexible = payload.get("date_flexible") == "yes"
    contact_consent = payload.get("contact_consent") == "yes"

    errors = {}
    if len(name) < 2:
        errors["name"] = "Enter your name."
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        errors["email"] = "Enter a valid email address."
    if len(re.sub(r"\D", "", phone)) < 7:
        errors["phone"] = "Enter a valid phone number."
    if not destination:
        errors["destination"] = "Choose a destination."
    if not contact_consent:
        errors["contact_consent"] = "Consent is required to respond to this enquiry."
    if travel_date:
        try:
            if date.fromisoformat(travel_date) < date.today():
                errors["travel_date"] = "Choose a future date or leave the date blank."
        except ValueError:
            errors["travel_date"] = "Use a valid travel date."
    if errors:
        return jsonify({"error": "Please check the submitted details.", "fields": errors}), 400

    with connect_db() as connection:
        insert_query = """INSERT INTO inquiries
               (created_at, name, email, phone, destination, travel_date, travellers, date_flexible, contact_consent, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
        if USE_POSTGRES:
            insert_query += " RETURNING id"
        cursor = connection.execute(
            insert_query,
            (
                datetime.now(timezone.utc).isoformat(), name, email, phone, destination,
                travel_date or None, travellers, int(flexible), int(contact_consent), notes or None,
            ),
        )
        inquiry_id = cursor.fetchone()["id"] if USE_POSTGRES else cursor.lastrowid
        inquiry = {
            "id": inquiry_id, "name": name, "email": email, "phone": phone,
            "destination": destination, "travel_date": travel_date, "travellers": travellers, "notes": notes,
        }

    threading.Thread(target=notify_new_inquiry, args=(inquiry,), daemon=True).start()
    return jsonify(
        {
            "message": "Enquiry received. The team will follow up to discuss availability and a tailored quote.",
            "inquiry_id": inquiry["id"],
            "booking_confirmed": False,
        }
    ), 201


@app.get("/api/trip-options")
def get_trip_options():
    return jsonify({**trip_options(), "chat_available": assistant.configured()})


@app.post("/api/estimate")
@limiter.limit("60 per minute")
def create_estimate():
    try:
        return jsonify(estimate_trip(request.get_json(silent=True), current_prices()))
    except PricingError as error:
        return jsonify({"error": str(error)}), 400


@app.post("/api/chat")
@limiter.limit("8 per minute; 60 per day")
@limiter.limit(lambda: f"{os.environ.get('CHAT_DAILY_LIMIT', '300')} per day", key_func=lambda: "all-visitors")
def chat():
    if not assistant.configured():
        return jsonify({"error": "The chat assistant is not available right now."}), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Send a message."}), 400
    try:
        return jsonify(assistant.reply_to(payload.get("messages"), current_prices()))
    except assistant.ChatError as error:
        return jsonify({"error": error.message}), error.status


@app.get("/api/admin/prices")
@require_admin
def admin_prices():
    prices = current_prices()
    return jsonify({"prices": [{**item, "amount": prices[key]} for key, item in DEFAULT_PRICES.items()]})


@app.patch("/api/admin/prices")
@require_admin
def update_prices():
    payload = request.get_json(silent=True)
    try:
        updates = clean_price_updates(payload.get("prices") if isinstance(payload, dict) else None)
    except PricingError as error:
        return jsonify({"error": str(error)}), 400
    now = datetime.now(timezone.utc).isoformat()
    with connect_db() as connection:
        for key, amount in updates.items():
            connection.execute(
                """INSERT INTO prices (key, amount, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT (key) DO UPDATE SET amount = excluded.amount, updated_at = excluded.updated_at""",
                (key, amount, now),
            )
    return admin_prices()


@app.post("/api/admin/login")
@limiter.limit("5 per minute")
# Pauses sign-in after repeated wrong passwords for the admin email, whichever address they come from.
@limiter.limit(
    "10 per 15 minutes",
    key_func=lambda: "admin-login-failures",
    deduct_when=lambda _response: g.get("wrong_admin_password", False),
)
def admin_login():
    if not admin_configured():
        return jsonify({"error": "Staff access is not configured."}), 503
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username", "")).strip().lower()
    password = str(payload.get("password", ""))
    account = admin_account()
    if not account:
        return jsonify({"error": "Staff access is not configured."}), 503
    valid_user = hmac.compare_digest(username, account["username"])
    try:
        valid_password = check_password_hash(account["password_hash"], password)
    except (ValueError, TypeError):
        valid_password = False
    if not (valid_user and valid_password):
        g.wrong_admin_password = valid_user
        return jsonify({"error": "Email or password is incorrect."}), 401
    if not login_code_required():
        return start_admin_session(username)

    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = admin_email_code_digest("login", username, code)
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    with connect_db() as connection:
        connection.execute(
            """UPDATE admin_accounts
               SET login_code_hash = ?, login_code_expires_at = ?, login_code_attempts = 0
               WHERE username = ?""",
            (code_hash, expires_at, username),
        )
    if not send_admin_email_code(account["email"], code, "login"):
        with connect_db() as connection:
            connection.execute(
                """UPDATE admin_accounts
                   SET login_code_hash = NULL, login_code_expires_at = NULL, login_code_attempts = 0
                   WHERE username = ?""",
                (username,),
            )
        return jsonify({"error": "We could not send a sign-in code. Check the email service and try again."}), 503

    local, _, domain = account["email"].partition("@")
    masked_email = f"{local[:1]}{'*' * max(2, len(local) - 1)}@{domain}"
    return jsonify({"code_sent": True, "email": masked_email, "expires_in_seconds": 600}), 202


@app.post("/api/admin/login/verify")
@limiter.limit("10 per hour")
def verify_admin_login():
    if not admin_configured():
        return jsonify({"error": "Staff access is not configured."}), 503
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username", "")).strip().lower()
    code = re.sub(r"\s", "", str(payload.get("code", "")))
    if not re.fullmatch(r"\d{6}", code):
        return jsonify({"error": "Enter the six-digit email code."}), 400

    account = admin_account(username)
    if not account or not account["login_code_hash"] or not account["login_code_expires_at"]:
        return jsonify({"error": "Request a new sign-in code by entering your password."}), 400

    try:
        expires_at = datetime.fromisoformat(account["login_code_expires_at"])
    except ValueError:
        expires_at = datetime.min.replace(tzinfo=timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) > expires_at:
        with connect_db() as connection:
            connection.execute(
                "UPDATE admin_accounts SET login_code_hash = NULL, login_code_expires_at = NULL, login_code_attempts = 0 WHERE username = ?",
                (username,),
            )
        return jsonify({"error": "That sign-in code has expired. Enter your password to request another."}), 400
    if account["login_code_attempts"] >= 5:
        with connect_db() as connection:
            connection.execute(
                "UPDATE admin_accounts SET login_code_hash = NULL, login_code_expires_at = NULL, login_code_attempts = 0 WHERE username = ?",
                (username,),
            )
        return jsonify({"error": "Too many incorrect codes. Enter your password to request a new one."}), 429
    expected_hash = admin_email_code_digest("login", username, code)
    if not hmac.compare_digest(expected_hash, account["login_code_hash"]):
        with connect_db() as connection:
            connection.execute(
                "UPDATE admin_accounts SET login_code_attempts = login_code_attempts + 1 WHERE username = ?",
                (username,),
            )
        return jsonify({"error": "That email code is incorrect."}), 401

    with connect_db() as connection:
        connection.execute(
            "UPDATE admin_accounts SET login_code_hash = NULL, login_code_expires_at = NULL, login_code_attempts = 0 WHERE username = ?",
            (username,),
        )

    return start_admin_session(username)


@app.get("/api/admin/session")
def admin_session():
    if not admin_configured():
        return jsonify({"authenticated": False, "configured": False})
    username = session.get("admin_user")
    if not username:
        return jsonify({"authenticated": False, "configured": True, "login_code_required": login_code_required()})
    return jsonify({
        "authenticated": True, "configured": True, "username": username, "csrf_token": session.get("csrf_token"),
        "login_code_required": login_code_required(),
    })


@app.post("/api/admin/logout")
@require_admin
def admin_logout():
    session.clear()
    return jsonify({"authenticated": False})


@app.post("/api/admin/password-change/request")
@limiter.limit("3 per hour")
@require_admin
def request_admin_password_change():
    payload = request.get_json(silent=True) or {}
    username = session.get("admin_user", "")
    account = admin_account(username)
    if not account:
        return jsonify({"error": "Staff account was not found."}), 404
    try:
        valid_password = check_password_hash(account["password_hash"], str(payload.get("current_password", "")))
    except (ValueError, TypeError):
        valid_password = False
    if not valid_password:
        return jsonify({"error": "Current password is incorrect."}), 401

    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = admin_email_code_digest("password-change", username, code)
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    with connect_db() as connection:
        connection.execute(
            """UPDATE admin_accounts
               SET password_code_hash = ?, password_code_expires_at = ?, password_code_attempts = 0
               WHERE username = ?""",
            (code_hash, expires_at, username),
        )

    if not send_admin_email_code(account["email"], code, "password-change"):
        with connect_db() as connection:
            connection.execute(
                """UPDATE admin_accounts
                   SET password_code_hash = NULL, password_code_expires_at = NULL, password_code_attempts = 0
                   WHERE username = ?""",
                (username,),
            )
        return jsonify({"error": "We could not send a verification email. Check the mail service configuration and try again."}), 503

    local, _, domain = account["email"].partition("@")
    masked_email = f"{local[:1]}{'*' * max(2, len(local) - 1)}@{domain}"
    return jsonify({"sent": True, "email": masked_email, "expires_in_seconds": 600})


@app.post("/api/admin/password-change/confirm")
@limiter.limit("10 per hour")
@require_admin
def confirm_admin_password_change():
    payload = request.get_json(silent=True) or {}
    username = session.get("admin_user", "")
    account = admin_account(username)
    if not account:
        return jsonify({"error": "Staff account was not found."}), 404

    code = re.sub(r"\s", "", str(payload.get("code", "")))
    new_password = str(payload.get("new_password", ""))
    if not re.fullmatch(r"\d{6}", code):
        return jsonify({"error": "Enter the six-digit email code."}), 400
    if len(new_password) < 12 or not re.search(r"[A-Za-z]", new_password) or not re.search(r"\d", new_password):
        return jsonify({"error": "Use at least 12 characters, including a letter and a number."}), 400

    with connect_db() as connection:
        account = connection.execute("SELECT * FROM admin_accounts WHERE username = ?", (username,)).fetchone()
        if not account or not account["password_code_hash"] or not account["password_code_expires_at"]:
            return jsonify({"error": "Request a new email verification code first."}), 400
        try:
            expires_at = datetime.fromisoformat(account["password_code_expires_at"])
        except ValueError:
            expires_at = datetime.min.replace(tzinfo=timezone.utc)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) > expires_at:
            connection.execute(
                "UPDATE admin_accounts SET password_code_hash = NULL, password_code_expires_at = NULL, password_code_attempts = 0 WHERE username = ?",
                (username,),
            )
            return jsonify({"error": "That code has expired. Request a new one."}), 400
        if account["password_code_attempts"] >= 5:
            connection.execute(
                "UPDATE admin_accounts SET password_code_hash = NULL, password_code_expires_at = NULL, password_code_attempts = 0 WHERE username = ?",
                (username,),
            )
            return jsonify({"error": "Too many incorrect codes. Request a new one."}), 429
        expected_hash = admin_email_code_digest("password-change", username, code)
        if not hmac.compare_digest(expected_hash, account["password_code_hash"]):
            connection.execute(
                "UPDATE admin_accounts SET password_code_attempts = password_code_attempts + 1 WHERE username = ?",
                (username,),
            )
            return jsonify({"error": "That email code is incorrect."}), 401
        connection.execute(
            """UPDATE admin_accounts
               SET password_hash = ?, password_code_hash = NULL, password_code_expires_at = NULL, password_code_attempts = 0
               WHERE username = ?""",
            (generate_password_hash(new_password), username),
        )

    session.clear()
    session.permanent = True
    session["admin_user"] = username
    session["csrf_token"] = secrets.token_urlsafe(32)
    return jsonify({"changed": True, "csrf_token": session["csrf_token"]})


def today_in_kenya():
    return datetime.now(NAIROBI).date()


def log_activity(connection, inquiry_id, kind, body):
    connection.execute(
        "INSERT INTO inquiry_activity (inquiry_id, created_at, kind, body) VALUES (?, ?, ?, ?)",
        (inquiry_id, datetime.now(timezone.utc).isoformat(), kind, body),
    )


def inquiry_with_activity(connection, inquiry_id):
    row = connection.execute("SELECT * FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()
    if not row:
        return None
    activity = connection.execute(
        "SELECT id, created_at, kind, body FROM inquiry_activity WHERE inquiry_id = ? ORDER BY id DESC LIMIT 200", (inquiry_id,)
    ).fetchall()
    return {"inquiry": dict(row), "activity": [dict(item) for item in activity]}


@app.get("/api/admin/summary")
@require_admin
def admin_summary():
    today = today_in_kenya()
    this_week = today - timedelta(days=today.weekday())
    weeks = [this_week - timedelta(weeks=offset) for offset in range(7, -1, -1)]
    since = datetime(weeks[0].year, weeks[0].month, weeks[0].day, tzinfo=NAIROBI).astimezone(timezone.utc).isoformat()
    due_filter = "follow_up_on IS NOT NULL AND follow_up_on <= ? AND status NOT IN (?, ?)"
    due_values = (today.isoformat(), *FINISHED_STATUSES)
    with connect_db() as connection:
        by_status = dict.fromkeys(STATUSES, 0)
        for row in connection.execute("SELECT status, COUNT(*) AS total FROM inquiries GROUP BY status").fetchall():
            by_status[row["status"]] = row["total"]
        due = connection.execute(f"SELECT COUNT(*) AS total FROM inquiries WHERE {due_filter}", due_values).fetchone()["total"]
        reviews_pending = connection.execute("SELECT COUNT(*) AS total FROM reviews WHERE status = 'Pending'").fetchone()["total"]
        recent = connection.execute("SELECT created_at FROM inquiries WHERE created_at >= ?", (since,)).fetchall()
        destinations = connection.execute(
            "SELECT destination, COUNT(*) AS total FROM inquiries GROUP BY destination ORDER BY total DESC, destination LIMIT 5"
        ).fetchall()
        attention = connection.execute(
            f"""SELECT id, name, destination, status, created_at, follow_up_on FROM inquiries
                WHERE status = 'New' OR ({due_filter})
                ORDER BY CASE WHEN status = 'New' THEN 0 ELSE 1 END, created_at LIMIT 8""",
            due_values,
        ).fetchall()
    per_week = dict.fromkeys(weeks, 0)
    for row in recent:
        day = datetime.fromisoformat(row["created_at"]).astimezone(NAIROBI).date()
        week = day - timedelta(days=day.weekday())
        if week in per_week:
            per_week[week] += 1
    return jsonify({
        "today": today.isoformat(),
        "total": sum(by_status.values()),
        "waiting": by_status["New"],
        "due": due,
        "reviews_pending": reviews_pending,
        "by_status": [{"status": status, "total": by_status[status]} for status in STATUSES],
        "per_week": [{"week": week.isoformat(), "total": total} for week, total in per_week.items()],
        "destinations": [dict(row) for row in destinations],
        "attention": [dict(row) for row in attention],
    })


@app.get("/api/admin/inquiries")
@require_admin
def admin_inquiries():
    status = clean(request.args.get("status"), 30)
    search = clean(request.args.get("q"), 100).lower()
    page = max(1, min(request.args.get("page", default=1, type=int) or 1, 10_000))
    page_size = 50
    conditions, values = [], []
    if status in STATUSES:
        conditions.append("status = ?")
        values.append(status)
    if request.args.get("due") == "yes":
        conditions.append("follow_up_on IS NOT NULL AND follow_up_on <= ? AND status NOT IN (?, ?)")
        values += [today_in_kenya().isoformat(), *FINISHED_STATUSES]
    if search:
        pattern = "%" + re.sub(r"([!%_])", r"!\1", search) + "%"
        fields = ("name", "email", "phone", "destination", "notes", "assigned_to")
        matches = [f"LOWER(COALESCE({field}, '')) LIKE ? ESCAPE '!'" for field in fields]
        values += [pattern] * len(fields)
        if re.fullmatch(r"#?\d{1,9}", search):
            matches.append("id = ?")
            values.append(int(search.lstrip("#")))
        conditions.append(f"({' OR '.join(matches)})")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with connect_db() as connection:
        total = connection.execute(f"SELECT COUNT(*) AS total FROM inquiries {where}", tuple(values)).fetchone()["total"]
        rows = connection.execute(
            f"SELECT * FROM inquiries {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*values, page_size, (page - 1) * page_size),
        ).fetchall()
    return jsonify({"inquiries": [dict(row) for row in rows], "total": total, "page": page, "page_size": page_size, "statuses": STATUSES})


@app.get("/api/admin/inquiries/<int:inquiry_id>")
@require_admin
def admin_inquiry(inquiry_id):
    with connect_db() as connection:
        result = inquiry_with_activity(connection, inquiry_id)
    return jsonify(result) if result else (jsonify({"error": "Enquiry not found."}), 404)


@app.patch("/api/admin/inquiries/<int:inquiry_id>")
@require_admin
def update_inquiry(inquiry_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Send the changes as JSON."}), 400
    updates = {}
    if "status" in payload:
        updates["status"] = clean(payload["status"], 30)
        if updates["status"] not in STATUSES:
            return jsonify({"error": "Choose a valid lead status."}), 400
    if "assigned_to" in payload:
        updates["assigned_to"] = clean(payload["assigned_to"], 120) or None
    if "follow_up_on" in payload:
        updates["follow_up_on"] = clean(payload["follow_up_on"], 10) or None
        if updates["follow_up_on"]:
            try:
                updates["follow_up_on"] = date.fromisoformat(updates["follow_up_on"]).isoformat()
            except ValueError:
                return jsonify({"error": "Choose a valid follow-up date."}), 400
    if not updates:
        return jsonify({"error": "There is nothing to update."}), 400

    messages = {
        "status": lambda old, new: f"Status changed from {old} to {new}",
        "assigned_to": lambda _old, new: f"Assigned to {new}" if new else "Assignment removed",
        "follow_up_on": lambda _old, new: f"Follow-up set for {new}" if new else "Follow-up cleared",
    }
    with connect_db() as connection:
        row = connection.execute("SELECT * FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()
        if not row:
            return jsonify({"error": "Enquiry not found."}), 404
        for column, value in updates.items():
            if (row[column] or None) == value:
                continue
            connection.execute(f"UPDATE inquiries SET {column} = ? WHERE id = ?", (value, inquiry_id))
            log_activity(connection, inquiry_id, "update", messages[column](row[column], value))
        result = inquiry_with_activity(connection, inquiry_id)
    return jsonify(result)


@app.post("/api/admin/inquiries/<int:inquiry_id>/activity")
@require_admin
def add_inquiry_activity(inquiry_id):
    """Record an internal note, or a reply that staff sent from their own WhatsApp, email or phone."""
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    kind = clean(payload.get("kind"), 20)
    body = str(payload.get("body") or "").replace("\x00", "").strip()[:4000]  # Keeps line breaks.
    if kind not in ("note", *CONTACT_KINDS):
        return jsonify({"error": "Choose a note, WhatsApp, email or call."}), 400
    if not body:
        return jsonify({"error": "Write something to save."}), 400
    with connect_db() as connection:
        row = connection.execute("SELECT status FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()
        if not row:
            return jsonify({"error": "Enquiry not found."}), 404
        log_activity(connection, inquiry_id, kind, body)
        if kind in CONTACT_KINDS:
            connection.execute(
                "UPDATE inquiries SET last_contacted_at = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(), inquiry_id)
            )
            if row["status"] == "New":
                connection.execute("UPDATE inquiries SET status = 'Contacted' WHERE id = ?", (inquiry_id,))
                log_activity(connection, inquiry_id, "update", "Status changed from New to Contacted")
        result = inquiry_with_activity(connection, inquiry_id)
    return jsonify(result), 201


def csv_safe(value):
    value = "" if value is None else str(value)
    if value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


@app.get("/api/admin/inquiries.csv")
@require_admin
def export_inquiries():
    with connect_db() as connection:
        rows = connection.execute("SELECT * FROM inquiries ORDER BY created_at DESC LIMIT 10000").fetchall()
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("ID", "Created at", "Name", "Email", "Phone", "Destination", "Travel date", "Travellers", "Flexible", "Notes", "Status", "Assigned to", "Follow up on", "Last contacted at"))
    for row in rows:
        writer.writerow(csv_safe(row[key]) for key in ("id", "created_at", "name", "email", "phone", "destination", "travel_date", "travellers", "date_flexible", "notes", "status", "assigned_to", "follow_up_on", "last_contacted_at"))
    data = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(data, mimetype="text/csv; charset=utf-8", as_attachment=True, download_name="infinity-inquiries.csv")


@app.get("/api/reviews")
def public_reviews():
    page = max(1, min(request.args.get("page", default=1, type=int) or 1, 10_000))
    page_size = 6
    with connect_db() as connection:
        totals = connection.execute("SELECT COUNT(*) AS total, AVG(rating) AS average FROM reviews WHERE status = 'Published'").fetchone()
        rows = connection.execute(
            """SELECT id, created_at, name, country, trip, rating, body FROM reviews
               WHERE status = 'Published' ORDER BY id DESC LIMIT ? OFFSET ?""",
            (page_size, (page - 1) * page_size),
        ).fetchall()
    average = round(float(totals["average"]), 1) if totals["total"] else None
    return jsonify({"reviews": [dict(row) for row in rows], "total": totals["total"], "average": average, "page": page})


@app.post("/api/reviews")
@limiter.limit("5 per hour")
def create_review():
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    received = {"message": "Thank you. Your review has been received and will appear once our team has checked it."}
    if clean(payload.get("website"), 200):
        return jsonify(received), 201

    name = clean(payload.get("name"), 60)
    email = clean(payload.get("email"), 254).lower()
    country = clean(payload.get("country"), 60)
    trip = clean(payload.get("trip"), 100)
    body = str(payload.get("body") or "").replace("\x00", "").replace("\r\n", "\n")
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    rating = str(payload.get("rating", ""))
    if len(name) < 2:
        return jsonify({"error": "Enter your name."}), 400
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        return jsonify({"error": "Enter a valid email address."}), 400
    if rating not in ("1", "2", "3", "4", "5"):
        return jsonify({"error": "Choose a rating from 1 to 5 stars."}), 400
    if not 20 <= len(body) <= 1500:
        return jsonify({"error": "Write a review of between 20 and 1,500 characters."}), 400
    if payload.get("publish_consent") != "yes":
        return jsonify({"error": "Agree to your review being published."}), 400
    with connect_db() as connection:
        connection.execute(
            "INSERT INTO reviews (created_at, name, email, country, trip, rating, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), name, email, country or None, trip or None, int(rating), body),
        )
    return jsonify(received), 201


@app.get("/api/admin/reviews")
@require_admin
def admin_reviews():
    status = clean(request.args.get("status"), 20)
    if status not in REVIEW_STATUSES:
        status = "Pending"
    page = max(1, min(request.args.get("page", default=1, type=int) or 1, 10_000))
    page_size = 30
    with connect_db() as connection:
        counts = dict.fromkeys(REVIEW_STATUSES, 0)
        for row in connection.execute("SELECT status, COUNT(*) AS total FROM reviews GROUP BY status").fetchall():
            counts[row["status"]] = row["total"]
        # A matching enquiry helps staff recognise a real client.
        rows = connection.execute(
            """SELECT reviews.*, (SELECT MAX(inquiries.id) FROM inquiries WHERE inquiries.email = reviews.email) AS inquiry_id
               FROM reviews WHERE status = ? ORDER BY id DESC LIMIT ? OFFSET ?""",
            (status, page_size, (page - 1) * page_size),
        ).fetchall()
    return jsonify({"reviews": [dict(row) for row in rows], "counts": counts, "page": page})


@app.patch("/api/admin/reviews/<int:review_id>")
@require_admin
def update_review(review_id):
    payload = request.get_json(silent=True)
    status = clean(payload.get("status"), 20) if isinstance(payload, dict) else ""
    if status not in REVIEW_STATUSES:
        return jsonify({"error": "Choose a valid review status."}), 400
    with connect_db() as connection:
        if connection.execute("UPDATE reviews SET status = ? WHERE id = ?", (status, review_id)).rowcount == 0:
            return jsonify({"error": "Review not found."}), 404
    return jsonify({"message": "Review updated."})


@app.delete("/api/admin/reviews/<int:review_id>")
@require_admin
def delete_review(review_id):
    with connect_db() as connection:
        if connection.execute("DELETE FROM reviews WHERE id = ?", (review_id,)).rowcount == 0:
            return jsonify({"error": "Review not found."}), 404
    return jsonify({"message": "Review deleted."})


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"error": "The request is too large."}), 413


@app.errorhandler(429)
def too_many_requests(_error):
    return jsonify({"error": "Too many requests. Please wait and try again."}), 429


@app.get("/")
def service_info():
    return jsonify({"service": "infinity-travel-api", "health": "/api/health"})


initialize_db()

if os.environ.get("APP_ENV") == "production":
    if not admin_configured():
        raise RuntimeError("Configure an initial admin password hash or password in production.")
    if not all(os.environ.get(key) for key in ("SMTP_HOST", "MAIL_FROM")):
        raise RuntimeError("Configure SMTP_HOST and MAIL_FROM for admin password verification emails.")

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)
