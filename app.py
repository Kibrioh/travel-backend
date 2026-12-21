"""Infinity Tours & Travel website and enquiry API."""

import csv
import hmac
import io
import logging
import os
import re
import secrets
import smtplib
import sqlite3
from xml.sax.saxutils import escape
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path

import pyotp
import psycopg
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_file, send_from_directory, session
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from psycopg.rows import dict_row
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
STATIC_DIR = Path(os.environ.get("STATIC_DIR", BASE_DIR.parent / "frontend" / "dist"))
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
MAX_BODY_BYTES = 32_000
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

app = Flask(
    __name__,
    static_folder=str(STATIC_DIR / "assets"),
    static_url_path="/assets",
)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    MAX_CONTENT_LENGTH=MAX_BODY_BYTES,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)
if os.environ.get("APP_ENV") == "production" and not os.environ.get("SECRET_KEY"):
    raise RuntimeError("SECRET_KEY must be set in production.")

# Render and Caddy each forward requests through one trusted proxy.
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


def initialize_db():
    if USE_POSTGRES:
        with connect_db() as connection:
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
            connection.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_created ON inquiries(created_at DESC)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_status ON inquiries(status)")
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
        connection.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_created ON inquiries(created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_status ON inquiries(status)")


def clean(value, limit):
    if value is None:
        return ""
    return " ".join(str(value).strip().split())[:limit]


def admin_configured():
    return all(
        os.environ.get(key)
        for key in ("INFINITY_ADMIN_USERNAME", "INFINITY_ADMIN_PASSWORD_HASH", "INFINITY_ADMIN_TOTP_SECRET")
    )


if os.environ.get("APP_ENV") == "production":
    if not admin_configured():
        raise RuntimeError("Configure the staff username, password hash, and TOTP secret in production.")
    if os.environ.get("COOKIE_SECURE", "false").lower() != "true":
        raise RuntimeError("COOKIE_SECURE=true is required in production.")
    if os.environ.get("RATELIMIT_STORAGE_URI", "memory://").startswith("memory://"):
        raise RuntimeError("Configure Redis or another shared rate-limit store in production.")
    if os.environ.get("REQUIRE_DATABASE_URL", "false").lower() == "true" and not USE_POSTGRES:
        raise RuntimeError("DATABASE_URL must point to a PostgreSQL database in this deployment.")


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
    except (OSError, smtplib.SMTPException, ValueError):
        logger.warning("Inquiry notification delivery failed for inquiry id %s", inquiry["id"])


@app.after_request
def add_security_headers(response):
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

    send_inquiry_notifications(inquiry)
    return jsonify(
        {
            "message": "Enquiry received. The team will follow up to discuss availability and a tailored quote.",
            "inquiry_id": inquiry["id"],
            "booking_confirmed": False,
        }
    ), 201


@app.post("/api/admin/login")
@limiter.limit("5 per minute")
def admin_login():
    if not admin_configured():
        return jsonify({"error": "Staff access is not configured."}), 503
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username", ""))
    password = str(payload.get("password", ""))
    otp = re.sub(r"\s", "", str(payload.get("otp", "")))
    valid_user = hmac.compare_digest(username, os.environ["INFINITY_ADMIN_USERNAME"])
    try:
        valid_password = check_password_hash(os.environ["INFINITY_ADMIN_PASSWORD_HASH"], password)
        valid_otp = pyotp.TOTP(os.environ["INFINITY_ADMIN_TOTP_SECRET"]).verify(otp, valid_window=1)
    except (ValueError, TypeError):
        valid_password, valid_otp = False, False
    if not (valid_user and valid_password and valid_otp):
        return jsonify({"error": "Username, password, or verification code is incorrect."}), 401

    session.clear()
    session.permanent = True
    session["admin_user"] = username
    session["csrf_token"] = secrets.token_urlsafe(32)
    return jsonify({"authenticated": True, "username": username, "csrf_token": session["csrf_token"]})


@app.get("/api/admin/session")
def admin_session():
    if not admin_configured():
        return jsonify({"authenticated": False, "configured": False})
    username = session.get("admin_user")
    if not username:
        return jsonify({"authenticated": False, "configured": True})
    return jsonify({"authenticated": True, "configured": True, "username": username, "csrf_token": session.get("csrf_token")})


@app.post("/api/admin/logout")
@require_admin
def admin_logout():
    session.clear()
    return jsonify({"authenticated": False})


@app.get("/api/admin/inquiries")
@require_admin
def admin_inquiries():
    status = clean(request.args.get("status"), 30)
    page = max(1, min(request.args.get("page", default=1, type=int) or 1, 10_000))
    page_size = 50
    with connect_db() as connection:
        if status in STATUSES:
            total = connection.execute("SELECT COUNT(*) AS total FROM inquiries WHERE status = ?", (status,)).fetchone()["total"]
            rows = connection.execute(
                "SELECT * FROM inquiries WHERE status = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (status, page_size, (page - 1) * page_size),
            ).fetchall()
        else:
            total = connection.execute("SELECT COUNT(*) AS total FROM inquiries").fetchone()["total"]
            rows = connection.execute(
                "SELECT * FROM inquiries ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (page_size, (page - 1) * page_size),
            ).fetchall()
    return jsonify({"inquiries": [dict(row) for row in rows], "total": total, "page": page, "page_size": page_size, "statuses": STATUSES})


@app.patch("/api/admin/inquiries/<int:inquiry_id>")
@require_admin
def update_inquiry(inquiry_id):
    payload = request.get_json(silent=True) or {}
    status = clean(payload.get("status"), 30)
    assigned_to = clean(payload.get("assigned_to"), 120)
    if status not in STATUSES:
        return jsonify({"error": "Choose a valid lead status."}), 400
    with connect_db() as connection:
        cursor = connection.execute(
            "UPDATE inquiries SET status = ?, assigned_to = ? WHERE id = ?",
            (status, assigned_to or None, inquiry_id),
        )
        if cursor.rowcount == 0:
            return jsonify({"error": "Enquiry not found."}), 404
    return jsonify({"message": "Enquiry updated."})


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
    writer.writerow(("ID", "Created at", "Name", "Email", "Phone", "Destination", "Travel date", "Travellers", "Flexible", "Notes", "Status", "Assigned to"))
    for row in rows:
        writer.writerow(csv_safe(row[key]) for key in ("id", "created_at", "name", "email", "phone", "destination", "travel_date", "travellers", "date_flexible", "notes", "status", "assigned_to"))
    data = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(data, mimetype="text/csv; charset=utf-8", as_attachment=True, download_name="infinity-inquiries.csv")


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"error": "The request is too large."}), 413


@app.errorhandler(429)
def too_many_requests(_error):
    return jsonify({"error": "Too many requests. Please wait and try again."}), 429


@app.get("/robots.txt")
def robots():
    domain = (os.environ.get("SITE_DOMAIN") or os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")).strip().rstrip("/")
    sitemap_line = f"Sitemap: https://{domain}/sitemap.xml\n" if domain else ""
    return f"User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /api/admin/\n{sitemap_line}", 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.get("/sitemap.xml")
def sitemap():
    domain = (os.environ.get("SITE_DOMAIN") or os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")).strip().rstrip("/")
    if not domain:
        return "Sitemap unavailable until SITE_DOMAIN is configured.\n", 404, {"Content-Type": "text/plain; charset=utf-8"}
    if not domain.startswith(("https://", "http://")):
        domain = f"https://{domain}"
    pages = ["/", "/destinations", "/tours", "/travel-styles", "/about", "/contact", "/travel-guide", "/faq", "/privacy", "/booking-information"]
    pages.extend(f"/destinations/{slug}" for slug in ("maasai-mara", "amboseli", "diani-beach", "mount-kenya", "tsavo", "samburu"))
    pages.extend(f"/tours/{slug}" for slug in ("maasai-mara-safari", "amboseli-tsavo", "kenya-coast-escape", "kenya-safari-adventure"))
    page_urls = "".join(f"<url><loc>{escape(domain + path)}</loc></url>" for path in pages)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{page_urls}</urlset>\n',
            200, {"Content-Type": "application/xml; charset=utf-8"})


@app.get("/")
def homepage():
    if not (STATIC_DIR / "index.html").is_file():
        return jsonify({"service": "infinity-travel-api", "message": "Build the React frontend to serve the website."}), 503
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/<path:path>")
def frontend_routes(path):
    if path.startswith("api/"):
        return jsonify({"error": "Not found."}), 404
    candidate = STATIC_DIR / path
    if candidate.is_file():
        return send_from_directory(STATIC_DIR, path)
    if path.startswith("assets/") or Path(path).suffix or not (STATIC_DIR / "index.html").is_file():
        return jsonify({"error": "Not found."}), 404
    if path == "admin" or path.startswith("admin/"):
        response = send_from_directory(STATIC_DIR, "index.html")
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response
    return send_from_directory(STATIC_DIR, "index.html")


initialize_db()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)
