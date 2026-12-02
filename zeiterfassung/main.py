# -*- coding: utf-8 -*-
from pathlib import Path
import calendar
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import date, datetime, timezone, timedelta
from typing import Optional
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request, Query, Body, Header
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data.db"
# Gemeinsames Geheimnis zwischen Server und Kartenleser-Terminal.
# Leer = keine Prüfung (nur für Tests).
TERMINAL_TOKEN = os.environ.get("ZEITERFASSUNG_TERMINAL_TOKEN", "")
WEEKDAY_COLUMNS = (
    "soll_monday",
    "soll_tuesday",
    "soll_wednesday",
    "soll_thursday",
    "soll_friday",
)

# ============================================================
# Pydantic-Modelle
# ============================================================

class EmployeeCreate(BaseModel):
    name: str
    badge_id: Optional[str] = None
    soll_monday: float = Field(default=8.0, ge=0, le=24)
    soll_tuesday: float = Field(default=8.0, ge=0, le=24)
    soll_wednesday: float = Field(default=8.0, ge=0, le=24)
    soll_thursday: float = Field(default=8.0, ge=0, le=24)
    soll_friday: float = Field(default=8.0, ge=0, le=24)


class EmployeeUpdate(EmployeeCreate):
    active: int = 1


class ScanPayload(BaseModel):
    action: str
    source: str = "manual"
    employee_id: int | None = None


class KioskBookPayload(BaseModel):
    employee_id: int
    action: str


class TerminalScanPayload(BaseModel):
    badge_id: str


class AbsenceCreate(BaseModel):
    absence_type: str
    start_date: str
    end_date: str
    note: Optional[str] = ""
    half_day: str = "full"


class BookingCreate(BaseModel):
    employee_id: int
    action: str
    source: str = "admin"
    created_at: Optional[str] = None
    note: Optional[str] = None


class BookingUpdate(BaseModel):
    action: str
    source: str = "admin"
    created_at: Optional[str] = None
    note: Optional[str] = None


class MobilePauseEdit(BaseModel):
    time: str  # "HH:MM", lokale Uhrzeit von heute
    confirm_long_pause: bool = False


class LoginPayload(BaseModel):
    username: str
    password: str


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


class AdminUserCreate(BaseModel):
    username: str
    password: str


class AdminPasswordSet(BaseModel):
    password: str


class EmployeeLoginSet(BaseModel):
    username: str
    password: Optional[str] = None


# ============================================================
# Admin-Anmeldung
# ============================================================

ADMIN_USER = "admin"
DEFAULT_ADMIN_PASSWORD = "00770077"
SESSION_COOKIE = "zt_session"
SESSION_MAX_AGE = 12 * 3600
EMPLOYEE_COOKIE = "zt_ma_session"
EMPLOYEE_SESSION_MAX_AGE = 30 * 24 * 3600
MIN_PASSWORD_LENGTH = 6
USERNAME_RE = re.compile(r"[A-Za-z0-9_-]{3,40}")
PBKDF2_ITERATIONS = 200_000

# Ohne Anmeldung erreichbar: Stempeluhr, Kartenleser-Terminal, Handyseiten
PUBLIC_API_PATHS = {
    "/api/health",
    "/api/kiosk/status",
    "/api/kiosk/book",
    "/api/kiosk/reset",
    "/api/terminal/scan",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/status",
}
PUBLIC_API_PREFIXES = ("/api/kiosk/today/", "/api/mobile/")
PROTECTED_PAGES = ("/admin", "/docs", "/redoc", "/openapi.json")

# Fehlversuche je IP: (Anzahl, gesperrt bis)
_login_failures: dict[str, tuple[int, float]] = {}


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS
    ).hex()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt, digest = stored.split("$")
        check = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt), int(iterations)
        ).hex()
        return hmac.compare_digest(check, digest)
    except (ValueError, TypeError):
        return False


def get_setting(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _admin_hash(conn: sqlite3.Connection, username: str) -> Optional[str]:
    row = conn.execute(
        "SELECT password_hash FROM admin_users WHERE username = ? COLLATE NOCASE",
        (username,),
    ).fetchone()
    return row["password_hash"] if row else None


def _session_key(conn: sqlite3.Connection, pw_hash: str) -> bytes:
    # Passwort-Hash fließt mit ein: Passwortwechsel meldet alle Sitzungen dieses Kontos ab
    secret = get_setting(conn, "session_secret") or ""
    return (secret + pw_hash).encode()


def make_session_token(conn: sqlite3.Connection, username: str = ADMIN_USER) -> str:
    username = username.lower()
    expires = int(time.time()) + SESSION_MAX_AGE
    payload = f"{username}.{expires}"
    key = _session_key(conn, _admin_hash(conn, username) or "")
    sig = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def session_user(token: Optional[str]) -> Optional[str]:
    """Gibt den angemeldeten Admin-Benutzernamen zurück (oder None)."""
    if not token:
        return None
    try:
        user, expires, sig = token.split(".")
        if int(expires) < time.time():
            return None
    except ValueError:
        return None
    conn = get_connection()
    try:
        pw_hash = _admin_hash(conn, user)
        if pw_hash is None:
            return None
        expected = hmac.new(
            _session_key(conn, pw_hash), f"{user}.{expires}".encode(), hashlib.sha256
        ).hexdigest()
    finally:
        conn.close()
    return user if hmac.compare_digest(sig, expected) else None


def is_valid_session(token: Optional[str]) -> bool:
    return session_user(token) is not None


# ---------- Mitarbeiter-Sitzungen (Handyseiten)

def make_employee_token(conn: sqlite3.Connection, employee_id: int) -> str:
    row = conn.execute("SELECT password_hash FROM employees WHERE id = ?", (employee_id,)).fetchone()
    expires = int(time.time()) + EMPLOYEE_SESSION_MAX_AGE
    payload = f"{employee_id}.{expires}"
    key = _session_key(conn, "emp:" + ((row["password_hash"] if row else "") or ""))
    return f"{payload}.{hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()}"


def session_employee(token: Optional[str]) -> Optional[sqlite3.Row]:
    """Gibt den angemeldeten Mitarbeiter zurück (oder None)."""
    if not token:
        return None
    try:
        emp_id, expires, sig = token.split(".")
        if int(expires) < time.time():
            return None
        emp_id_int = int(emp_id)
    except ValueError:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, name, slug, active, username, password_hash FROM employees WHERE id = ?",
            (emp_id_int,),
        ).fetchone()
        if row is None or not row["active"] or not row["password_hash"]:
            return None
        expected = hmac.new(
            _session_key(conn, "emp:" + row["password_hash"]),
            f"{emp_id}.{expires}".encode(), hashlib.sha256,
        ).hexdigest()
    finally:
        conn.close()
    return row if hmac.compare_digest(sig, expected) else None


def username_taken(conn: sqlite3.Connection, username: str,
                   exclude_employee_id: Optional[int] = None) -> bool:
    """Benutzernamen sind über Admins und Mitarbeiter hinweg eindeutig (ein Login-Formular)."""
    if conn.execute("SELECT 1 FROM admin_users WHERE username = ? COLLATE NOCASE",
                    (username,)).fetchone():
        return True
    return conn.execute(
        "SELECT 1 FROM employees WHERE username = ? COLLATE NOCASE AND id != ?",
        (username, exclude_employee_id or -1),
    ).fetchone() is not None


def validate_username(username: str) -> None:
    if not USERNAME_RE.fullmatch(username or ""):
        raise HTTPException(
            status_code=400,
            detail="Benutzername: 3–40 Zeichen, nur Buchstaben, Ziffern, - und _.",
        )


def validate_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Passwort: mindestens {MIN_PASSWORD_LENGTH} Zeichen.",
        )


def is_public_path(path: str) -> bool:
    if path.startswith("/api/"):
        return path in PUBLIC_API_PATHS or path.startswith(PUBLIC_API_PREFIXES)
    return not any(path == p or path.startswith(p + "/") for p in PROTECTED_PAGES)


# ============================================================
# Hilfsfunktionen
# ============================================================

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_badge_id(badge_id: Optional[str]) -> Optional[str]:
    if not badge_id:
        return None
    value = "".join(badge_id.split()).upper()
    return value or None


def slugify(value: str) -> str:
    """Erzeugt aus einem Namen einen URL-tauglichen Slug."""
    value = (value or "").strip().lower()
    # Umlaute und ß ersetzen
    replacements = {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}
    for src, dst in replacements.items():
        value = value.replace(src, dst)
    # Alles außer a-z, 0-9 → Bindestrich
    value = re.sub(r"[^a-z0-9]+", "-", value)
    value = value.strip("-")
    return value or "mitarbeiter"


def unique_slug(conn: sqlite3.Connection, base: str, exclude_id: Optional[int] = None) -> str:
    """Findet einen Slug, der in der employees-Tabelle noch nicht vergeben ist."""
    slug = base
    suffix = 2
    while True:
        row = conn.execute(
            "SELECT id FROM employees WHERE slug = ?", (slug,)
        ).fetchone()
        if row is None or (exclude_id is not None and row["id"] == exclude_id):
            return slug
        slug = f"{base}-{suffix}"
        suffix += 1


def get_connection() -> sqlite3.Connection:
    # timeout: bei gleichzeitigen Zugriffen kurz warten statt "database is locked"
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def add_column_if_missing(cur, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in cur.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in columns:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def log_change(conn: sqlite3.Connection, *, employee_id, employee_name,
               action: str, target_table: str, target_id,
               old_value=None, new_value=None, note: Optional[str] = None) -> None:
    conn.execute(
        """
        INSERT INTO change_log
        (employee_id, employee_name, action, target_table, target_id,
         old_value, new_value, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            employee_id,
            employee_name,
            action,
            target_table,
            target_id,
            json.dumps(old_value, ensure_ascii=False) if old_value is not None else None,
            json.dumps(new_value, ensure_ascii=False) if new_value is not None else None,
            note,
            now_iso(),
        ),
    )


def init_db() -> None:
    conn = get_connection()
    # WAL: Lesen und Schreiben blockieren sich nicht gegenseitig (Kiosk pollt laufend)
    conn.execute("PRAGMA journal_mode = WAL")
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS employees (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            badge_id TEXT UNIQUE,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            soll_hours REAL NOT NULL DEFAULT 8.0,
            soll_monday REAL NOT NULL DEFAULT 8.0,
            soll_tuesday REAL NOT NULL DEFAULT 8.0,
            soll_wednesday REAL NOT NULL DEFAULT 8.0,
            soll_thursday REAL NOT NULL DEFAULT 8.0,
            soll_friday REAL NOT NULL DEFAULT 8.0
        )
        """
    )
    add_column_if_missing(cur, "employees", "soll_hours", "REAL NOT NULL DEFAULT 8.0")
    for column in WEEKDAY_COLUMNS:
        add_column_if_missing(cur, "employees", column, "REAL NOT NULL DEFAULT 8.0")
    # NEU: Slug-Spalte für mobile Mitarbeiterseiten
    add_column_if_missing(cur, "employees", "slug", "TEXT")

    # Eindeutiger Index (falls noch nicht vorhanden)
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_employees_slug ON employees(slug)"
    )

    cur.execute(
        """
        UPDATE employees
        SET soll_monday    = COALESCE(soll_monday, soll_hours, 8.0),
            soll_tuesday   = COALESCE(soll_tuesday, soll_hours, 8.0),
            soll_wednesday = COALESCE(soll_wednesday, soll_hours, 8.0),
            soll_thursday  = COALESCE(soll_thursday, soll_hours, 8.0),
            soll_friday    = COALESCE(soll_friday, soll_hours, 8.0)
        WHERE soll_monday IS NULL OR soll_tuesday IS NULL
           OR soll_wednesday IS NULL OR soll_thursday IS NULL
           OR soll_friday IS NULL
        """
    )

    # Backfill: alle Mitarbeiter ohne Slug bekommen einen aus dem Namen
    existing = cur.execute(
        "SELECT id, name FROM employees WHERE slug IS NULL OR slug = ''"
    ).fetchall()
    used_slugs: set[str] = set()
    for row in existing:
        base = slugify(row["name"])
        slug = base
        suffix = 2
        while slug in used_slugs or cur.execute(
            "SELECT 1 FROM employees WHERE slug = ? AND id != ?",
            (slug, row["id"]),
        ).fetchone():
            slug = f"{base}-{suffix}"
            suffix += 1
        used_slugs.add(slug)
        cur.execute("UPDATE employees SET slug = ? WHERE id = ?", (slug, row["id"]))

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER,
            action TEXT NOT NULL,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL,
            note TEXT,
            FOREIGN KEY(employee_id) REFERENCES employees(id)
        )
        """
    )
    add_column_if_missing(cur, "bookings", "note", "TEXT")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS kiosk_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL,
            employee_id INTEGER,
            employee_name TEXT,
            badge_id TEXT,
            updated_at TEXT NOT NULL,
            refresh_requested INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    add_column_if_missing(cur, "kiosk_state", "refresh_requested", "INTEGER NOT NULL DEFAULT 0")
    cur.execute(
        """
        INSERT OR IGNORE INTO kiosk_state
        (id, state, updated_at)
        VALUES (1, 'idle', ?)
        """,
        (now_iso(),),
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS absences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER NOT NULL,
            absence_type TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            note TEXT,
            half_day TEXT NOT NULL DEFAULT 'full',
            created_at TEXT NOT NULL,
            FOREIGN KEY(employee_id) REFERENCES employees(id)
        )
        """
    )
    add_column_if_missing(cur, "absences", "half_day", "TEXT NOT NULL DEFAULT 'full'")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS time_corrections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER NOT NULL,
            work_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            break_minutes INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(employee_id) REFERENCES employees(id)
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS change_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER,
            employee_name TEXT,
            action TEXT NOT NULL,
            target_table TEXT,
            target_id INTEGER,
            old_value TEXT,
            new_value TEXT,
            note TEXT,
            created_at TEXT NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    if not get_setting(conn, "session_secret"):
        set_setting(conn, "session_secret", secrets.token_hex(32))
    if not get_setting(conn, "admin_password_hash"):
        set_setting(conn, "admin_password_hash", hash_password(DEFAULT_ADMIN_PASSWORD))

    # Mehrere Admin-Konten. Beim ersten Start wird das bisherige Konto "admin"
    # mit seinem bisherigen Passwort übernommen (bestehende Anmeldungen bleiben gültig).
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_login_at TEXT
        )
        """
    )
    if cur.execute("SELECT COUNT(*) FROM admin_users").fetchone()[0] == 0:
        cur.execute(
            "INSERT INTO admin_users (username, password_hash, created_at) VALUES (?, ?, ?)",
            (ADMIN_USER, get_setting(conn, "admin_password_hash"), now_iso()),
        )

    # Mitarbeiter-Login für die Handyseiten
    add_column_if_missing(cur, "employees", "username", "TEXT")
    add_column_if_missing(cur, "employees", "password_hash", "TEXT")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_employees_username "
        "ON employees(username COLLATE NOCASE) WHERE username IS NOT NULL"
    )

    conn.commit()
    conn.close()


def parse_timestamp(value: str) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_date(value: str) -> Optional[date]:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def parse_time(value: str) -> Optional[datetime]:
    try:
        return datetime.strptime(value, "%H:%M")
    except (TypeError, ValueError):
        return None


def round_to_5_minutes(minutes: float) -> int:
    return int((minutes + 2.5) // 5) * 5


def format_minutes(minutes: int) -> str:
    sign = "-" if minutes < 0 else ""
    minutes = abs(int(minutes))
    return f"{sign}{minutes // 60}:{minutes % 60:02d} h"


def format_hhmm(dt: Optional[datetime]) -> str:
    if dt is None:
        return ""
    return dt.astimezone().strftime("%H:%M")


def summarize_day(bookings: list[dict]) -> dict:
    work_minutes = 0.0
    break_minutes = 0.0
    work_start: Optional[datetime] = None
    break_start: Optional[datetime] = None
    anomalies: list[str] = []

    first_kommen: Optional[datetime] = None
    last_gehen: Optional[datetime] = None

    for booking in bookings:
        timestamp = parse_timestamp(booking.get("created_at", ""))
        action = booking.get("action")

        if timestamp is None:
            anomalies.append("Ungültiger Zeitstempel")
            continue

        if action == "Kommen":
            if first_kommen is None:
                first_kommen = timestamp
            if work_start is not None:
                anomalies.append("Kommen ohne vorheriges Gehen")
            elif break_start is not None:
                anomalies.append("Kommen während einer offenen Pause")
            else:
                work_start = timestamp

        elif action == "Pause Beginn":
            if work_start is None:
                anomalies.append("Pause Beginn ohne Kommen")
            else:
                work_minutes += max(0.0, (timestamp - work_start).total_seconds() / 60.0)
                work_start = None
                break_start = timestamp

        elif action == "Pause Ende":
            if break_start is None:
                anomalies.append("Pause Ende ohne Pause Beginn")
            else:
                break_minutes += max(0.0, (timestamp - break_start).total_seconds() / 60.0)
                break_start = None
                work_start = timestamp

        elif action == "Gehen":
            last_gehen = timestamp
            if work_start is not None:
                work_minutes += max(0.0, (timestamp - work_start).total_seconds() / 60.0)
                work_start = None
            elif break_start is not None:
                anomalies.append("Gehen während offener Pause")
                break_start = None
            else:
                anomalies.append("Gehen ohne Kommen")

        else:
            anomalies.append(f"Unbekannte Aktion: {action}")

    open_booking = work_start is not None or break_start is not None
    if work_start is not None:
        anomalies.append("Offene Arbeitszeit: Kommen ohne Gehen")
    if break_start is not None:
        anomalies.append("Offene Pause")

    work_rounded = round_to_5_minutes(work_minutes)
    break_rounded = round_to_5_minutes(break_minutes)

    return {
        "work_minutes": work_rounded,
        "break_minutes": break_rounded,
        "work_formatted": format_minutes(work_rounded),
        "break_formatted": format_minutes(break_rounded),
        "open_booking": open_booking,
        "anomalies": anomalies,
        "start_time": format_hhmm(first_kommen),
        "end_time": format_hhmm(last_gehen),
    }


def employee_weekly_soll(employee: sqlite3.Row) -> float:
    return sum(float(employee[column] or 0.0) for column in WEEKDAY_COLUMNS)


def month_soll_minutes(employee: sqlite3.Row, year: int, month: int) -> int:
    total = 0.0
    _, last_day = calendar.monthrange(year, month)
    for day_number in range(1, last_day + 1):
        weekday = date(year, month, day_number).weekday()
        if 0 <= weekday <= 4:
            total += float(employee[WEEKDAY_COLUMNS[weekday]] or 0.0) * 60.0
    return round_to_5_minutes(total)


def get_day_soll_minutes(employee: sqlite3.Row, day_date: date) -> int:
    weekday = day_date.weekday()
    if 0 <= weekday <= 4:
        return round_to_5_minutes(float(employee[WEEKDAY_COLUMNS[weekday]] or 0.0) * 60.0)
    return 0


def get_month_report(year: int, month: int) -> dict:
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise HTTPException(status_code=400, detail="Ungültiges Jahr oder ungültiger Monat.")

    conn = get_connection()
    try:
        employees = conn.execute(
            """
            SELECT id, name, badge_id, active,
                   soll_monday, soll_tuesday, soll_wednesday,
                   soll_thursday, soll_friday
            FROM employees
            ORDER BY name
            """
        ).fetchall()

        start_date = f"{year:04d}-{month:02d}-01"
        _, last_day = calendar.monthrange(year, month)
        end_date = f"{year:04d}-{month:02d}-{last_day:02d}"

        change_rows = conn.execute(
            """
            SELECT employee_id, target_table, target_id, action, note, created_at
            FROM change_log
            WHERE date(created_at, 'localtime') BETWEEN ? AND ?
            ORDER BY created_at
            """,
            (start_date, end_date),
        ).fetchall()

        changes_by_day: dict[tuple, list[str]] = {}
        for ch in change_rows:
            ts = parse_timestamp(ch["created_at"])
            if ts is None:
                continue
            local_day = ts.astimezone().date().isoformat()
            key = (ch["employee_id"], local_day)
            note = ch["note"] or ch["action"] or "geändert"
            changes_by_day.setdefault(key, []).append(note)

        booking_changes_by_day: dict[tuple, list[str]] = {}
        bchange_rows = conn.execute(
            """
            SELECT cl.employee_id, cl.note, cl.action, cl.created_at,
                   b.created_at AS booking_created_at
            FROM change_log cl
            LEFT JOIN bookings b
              ON cl.target_table = 'bookings' AND cl.target_id = b.id
            WHERE cl.target_table = 'bookings'
              AND date(cl.created_at, 'localtime') BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchall()
        for ch in bchange_rows:
            ts = parse_timestamp(ch["booking_created_at"] or ch["created_at"])
            if ts is None:
                continue
            local_day = ts.astimezone().date().isoformat()
            key = (ch["employee_id"], local_day)
            note = ch["note"] or ch["action"] or "geändert"
            booking_changes_by_day.setdefault(key, []).append(note)

        result_employees = []
        for employee in employees:
            rows = conn.execute(
                """
                SELECT id, action, source, created_at, note
                FROM bookings
                WHERE employee_id = ?
                AND date(created_at, 'localtime') BETWEEN ? AND ?
                ORDER BY created_at ASC
                """,
                (employee["id"], start_date, end_date),
            ).fetchall()

            bookings_by_date: dict[str, list[dict]] = {}
            for row in rows:
                booking = dict(row)
                timestamp = parse_timestamp(booking["created_at"])
                if timestamp is None:
                    continue
                local_day = timestamp.astimezone().date().isoformat()
                bookings_by_date.setdefault(local_day, []).append(booking)

            absences_rows = conn.execute(
                """
                SELECT id, absence_type, start_date, end_date, note, half_day
                FROM absences
                WHERE employee_id = ?
                AND (date(start_date) <= ? AND date(end_date) >= ?)
                ORDER BY start_date
                """,
                (employee["id"], end_date, start_date),
            ).fetchall()

            correction_rows = conn.execute(
                """
                SELECT id, work_date, start_time, end_time, break_minutes, note
                FROM time_corrections
                WHERE employee_id = ?
                AND work_date BETWEEN ? AND ?
                ORDER BY work_date
                """,
                (employee["id"], start_date, end_date),
            ).fetchall()

            absence_by_date: dict[str, dict] = {}
            for ab in absences_rows:
                ab_start = parse_date(ab["start_date"])
                ab_end = parse_date(ab["end_date"])
                if ab_start is None or ab_end is None:
                    continue
                half = ab["half_day"] or "full"
                d = ab_start
                while d <= ab_end:
                    if d.year == year and d.month == month:
                        iso = d.isoformat()
                        entry = {
                            "type": ab["absence_type"],
                            "half_day": half,
                        }
                        if ab["absence_type"] == "sick":
                            absence_by_date[iso] = entry
                        elif iso not in absence_by_date:
                            absence_by_date[iso] = entry
                    d += timedelta(days=1)

            correction_by_date: dict[str, dict] = {}
            for corr in correction_rows:
                corr_date = parse_date(corr["work_date"])
                if corr_date is None:
                    continue
                if corr_date.year == year and corr_date.month == month:
                    correction_by_date[corr_date.isoformat()] = dict(corr)

            worked_minutes = 0
            break_minutes = 0
            open_days: list[str] = []
            anomaly_days: list[dict] = []
            daily_rows = []

            for day_number in range(1, last_day + 1):
                day_date = date(year, month, day_number)
                iso = day_date.isoformat()
                weekday_index = day_date.weekday()

                daily_soll_minutes = get_day_soll_minutes(employee, day_date)

                status = "normal"
                status_detail = None
                day_summary: Optional[dict] = None
                start_time = ""
                end_time = ""
                changed_notes: list[str] = []

                changed_notes.extend(changes_by_day.get((employee["id"], iso), []))
                changed_notes.extend(booking_changes_by_day.get((employee["id"], iso), []))

                if iso in correction_by_date:
                    status = "correction"
                    status_detail = correction_by_date[iso]
                elif iso in absence_by_date:
                    status = absence_by_date[iso]["type"]

                if status == "correction":
                    corr = status_detail
                    st = parse_time(corr["start_time"])
                    et = parse_time(corr["end_time"])
                    if st and et:
                        delta = (et - st).total_seconds() / 60.0
                        work = max(0.0, delta - float(corr["break_minutes"]))
                        daily_work = round_to_5_minutes(work)
                        daily_break = round_to_5_minutes(float(corr["break_minutes"]))
                        start_time = corr["start_time"]
                        end_time = corr["end_time"]
                    else:
                        daily_work = 0
                        daily_break = 0
                        anomaly_days.append({
                            "date": iso,
                            "messages": ["Ungültige Uhrzeit in Korrektur"],
                        })

                elif status in ("vacation", "sick"):
                    half = absence_by_date[iso]["half_day"]
                    if half == "full":
                        daily_work = daily_soll_minutes
                    else:
                        daily_work = round_to_5_minutes(daily_soll_minutes / 2)
                    daily_break = 0

                else:
                    day_bookings = bookings_by_date.get(iso, [])
                    day_summary = summarize_day(day_bookings)
                    daily_work = day_summary["work_minutes"]
                    daily_break = day_summary["break_minutes"]
                    start_time = day_summary["start_time"]
                    end_time = day_summary["end_time"]

                    if day_summary["open_booking"]:
                        open_days.append(iso)
                    if day_summary["anomalies"]:
                        anomaly_days.append({
                            "date": iso,
                            "messages": day_summary["anomalies"],
                        })

                worked_minutes += daily_work
                break_minutes += daily_break

                delta_minutes = daily_work - daily_soll_minutes

                status_label = {
                    "normal": None,
                    "correction": "Korrektur",
                    "vacation": "Urlaub",
                    "sick": "Krankheit",
                }.get(status)

                daily_rows.append(
                    {
                        "date": iso,
                        "weekday": [
                            "Montag", "Dienstag", "Mittwoch", "Donnerstag",
                            "Freitag", "Samstag", "Sonntag",
                        ][weekday_index],
                        "soll_minutes": daily_soll_minutes,
                        "soll_formatted": format_minutes(daily_soll_minutes),
                        "work_minutes": daily_work,
                        "work_formatted": format_minutes(daily_work),
                        "break_minutes": daily_break,
                        "break_formatted": format_minutes(daily_break),
                        "delta_minutes": delta_minutes,
                        "delta_formatted": format_minutes(delta_minutes),
                        "status": status_label,
                        "open_booking": status == "normal" and iso in open_days,
                        "anomalies": (
                            day_summary["anomalies"] if day_summary is not None else []
                        ),
                        "start_time": start_time,
                        "end_time": end_time,
                        "changed": bool(changed_notes),
                        "changed_note": "; ".join(changed_notes) if changed_notes else "",
                    }
                )

            worked_minutes = round_to_5_minutes(worked_minutes)
            break_minutes = round_to_5_minutes(break_minutes)
            soll_minutes = month_soll_minutes(employee, year, month)
            overtime_minutes = worked_minutes - soll_minutes

            result_employees.append(
                {
                    "employee_id": employee["id"],
                    "name": employee["name"],
                    "active": employee["active"],
                    "weekly_soll_hours": employee_weekly_soll(employee),
                    "soll_minutes": soll_minutes,
                    "soll_formatted": format_minutes(soll_minutes),
                    "work_minutes": worked_minutes,
                    "work_formatted": format_minutes(worked_minutes),
                    "break_minutes": break_minutes,
                    "break_formatted": format_minutes(break_minutes),
                    "overtime_minutes": overtime_minutes,
                    "overtime_formatted": format_minutes(overtime_minutes),
                    "open_days": open_days,
                    "anomaly_days": anomaly_days,
                    "days": daily_rows,
                }
            )

        return {
            "year": year,
            "month": month,
            "month_name": [
                "", "Januar", "Februar", "März", "April", "Mai", "Juni",
                "Juli", "August", "September", "Oktober", "November", "Dezember",
            ][month],
            "employees": result_employees,
        }
    finally:
        conn.close()


def get_week_report(year: int, week: int) -> dict:
    try:
        start = date.fromisocalendar(year, week, 1)
    except ValueError:
        raise HTTPException(status_code=400, detail="Ungültige Woche.")
    end = start + timedelta(days=6)

    conn = get_connection()
    try:
        employees = conn.execute(
            """
            SELECT id, name, active,
                   soll_monday, soll_tuesday, soll_wednesday,
                   soll_thursday, soll_friday
            FROM employees
            ORDER BY name
            """
        ).fetchall()

        # Jeden betroffenen Monat nur einmal berechnen (vorher 7x pro Mitarbeiter)
        month_reports: dict[tuple[int, int], dict] = {}
        for offset in range(7):
            d = start + timedelta(days=offset)
            if (d.year, d.month) not in month_reports:
                month_reports[(d.year, d.month)] = get_month_report(d.year, d.month)

        result_employees = []
        for emp in employees:
            days = []
            for offset in range(7):
                d = start + timedelta(days=offset)
                month_report = month_reports[(d.year, d.month)]
                emp_report = next(
                    (e for e in month_report["employees"]
                     if e["employee_id"] == emp["id"]),
                    None,
                )
                day_row = None
                if emp_report:
                    day_row = next(
                        (r for r in emp_report["days"] if r["date"] == d.isoformat()),
                        None,
                    )
                if day_row:
                    days.append(day_row)
                else:
                    days.append({
                        "date": d.isoformat(),
                        "weekday": ["Montag","Dienstag","Mittwoch","Donnerstag",
                                    "Freitag","Samstag","Sonntag"][d.weekday()],
                        "soll_minutes": 0, "soll_formatted": "0:00 h",
                        "work_minutes": 0, "work_formatted": "0:00 h",
                        "break_minutes": 0, "break_formatted": "0:00 h",
                        "delta_minutes": 0, "delta_formatted": "0:00 h",
                        "status": None, "open_booking": False,
                        "anomalies": [], "start_time": "", "end_time": "",
                        "changed": False, "changed_note": "",
                    })

            total_work = sum(d["work_minutes"] for d in days)
            total_soll = sum(d["soll_minutes"] for d in days)
            total_break = sum(d["break_minutes"] for d in days)
            total_delta = total_work - total_soll

            result_employees.append({
                "employee_id": emp["id"],
                "name": emp["name"],
                "active": emp["active"],
                "days": days,
                "soll_minutes": total_soll,
                "soll_formatted": format_minutes(total_soll),
                "work_minutes": total_work,
                "work_formatted": format_minutes(total_work),
                "break_minutes": total_break,
                "break_formatted": format_minutes(total_break),
                "overtime_minutes": total_delta,
                "overtime_formatted": format_minutes(total_delta),
            })

        return {
            "year": year,
            "week": week,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "employees": result_employees,
        }
    finally:
        conn.close()


def _excel_sheet_title(employee_id: int, name: str) -> str:
    invalid = set("[]:*?/\\")
    cleaned = "".join("_" if char in invalid else char for char in name).strip()
    return f"{employee_id}_{cleaned}"[:31] or f"Mitarbeiter_{employee_id}"


def _style_excel_sheet(ws):
    header_fill = PatternFill("solid", fgColor="1F4E78")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for column_cells in ws.columns:
        width = min(max(max(len(str(cell.value or "")) for cell in column_cells) + 2, 10), 45)
        ws.column_dimensions[get_column_letter(column_cells[0].column)].width = width


# ============================================================
# App
# ============================================================

app = FastAPI(title="Zeiterfassung")

_static_dir = BASE_DIR / "app" / "static"
_templates_dir = BASE_DIR / "app" / "templates"
if _static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")
templates = Jinja2Templates(directory=str(_templates_dir)) if _templates_dir.exists() else None


@app.on_event("startup")
def startup():
    init_db()


@app.middleware("http")
async def admin_guard(request: Request, call_next):
    path = request.url.path
    method = request.method.upper()

    # Ändernde Anfragen von fremden Webseiten abweisen (CSRF-Schutz)
    if method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
            return JSONResponse({"detail": "Fremde Herkunft nicht erlaubt."}, status_code=403)

    if is_public_path(path) or is_valid_session(request.cookies.get(SESSION_COOKIE)):
        return await call_next(request)

    if path.startswith("/api/"):
        return JSONResponse({"detail": "Bitte als Admin anmelden."}, status_code=401)
    return RedirectResponse(f"/login?next={quote(path)}", status_code=303)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    if templates is None:
        return HTMLResponse("<h1>Zeiterfassung API läuft</h1>")
    return templates.TemplateResponse(request=request, name="index.html", context={})


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request):
    if templates is None:
        return HTMLResponse("<h1>Admin-Template nicht gefunden</h1>")
    return templates.TemplateResponse(request=request, name="admin.html", context={})


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/admin"):
    if not next.startswith("/") or next.startswith("//"):
        next = "/admin"
    if is_valid_session(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse(next, status_code=303)
    return templates.TemplateResponse(
        request=request, name="login.html", context={"next": next}
    )


@app.post("/api/auth/login")
def auth_login(payload: LoginPayload, request: Request):
    ip = request.client.host if request.client else "?"
    fails, locked_until = _login_failures.get(ip, (0, 0.0))
    wait = int(locked_until - time.time())
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail=f"Zu viele Fehlversuche. Bitte {wait} Sekunden warten.",
        )

    username = payload.username.strip()
    conn = get_connection()
    try:
        role, token, target = None, None, None
        admin_hash = _admin_hash(conn, username)
        if admin_hash and verify_password(payload.password, admin_hash):
            role = "admin"
            token = make_session_token(conn, username)
            conn.execute("UPDATE admin_users SET last_login_at = ? WHERE username = ? COLLATE NOCASE",
                         (now_iso(), username))
            conn.commit()
            target = "/admin"
        else:
            emp = conn.execute(
                "SELECT id, slug, active, password_hash FROM employees "
                "WHERE username = ? COLLATE NOCASE",
                (username,),
            ).fetchone()
            if (emp and emp["active"] and emp["password_hash"]
                    and verify_password(payload.password, emp["password_hash"])):
                role = "employee"
                token = make_employee_token(conn, emp["id"])
                target = f"/{emp['slug']}"

        if role is None:
            fails += 1
            # ab dem 5. Fehlversuch wachsende Sperre (30 s, 60 s, ... max. 15 min)
            lock = min(900, 30 * 2 ** (fails - 5)) if fails >= 5 else 0
            _login_failures[ip] = (fails, time.time() + lock)
            raise HTTPException(status_code=401, detail="Benutzer oder Passwort falsch.")

        _login_failures.pop(ip, None)
    finally:
        conn.close()

    response = JSONResponse({"ok": True, "role": role, "redirect": target})
    if role == "admin":
        response.set_cookie(
            SESSION_COOKIE, token, max_age=SESSION_MAX_AGE,
            httponly=True, samesite="lax", path="/",
        )
    else:
        response.set_cookie(
            EMPLOYEE_COOKIE, token, max_age=EMPLOYEE_SESSION_MAX_AGE,
            httponly=True, samesite="lax", path="/",
        )
    return response


@app.post("/api/auth/logout")
def auth_logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(EMPLOYEE_COOKIE, path="/")
    return response


@app.get("/logout")
def logout_page():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(EMPLOYEE_COOKIE, path="/")
    return response


@app.get("/api/auth/status")
def auth_status(request: Request):
    user = session_user(request.cookies.get(SESSION_COOKIE))
    return {"logged_in": user is not None, "username": user}


@app.post("/api/auth/password")
def auth_change_password(payload: PasswordChange, request: Request):
    if len(payload.new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail="Neues Passwort: mindestens 6 Zeichen.")
    user = session_user(request.cookies.get(SESSION_COOKIE))
    if user is None:
        raise HTTPException(status_code=401, detail="Bitte als Admin anmelden.")
    conn = get_connection()
    try:
        if not verify_password(payload.current_password, _admin_hash(conn, user) or ""):
            raise HTTPException(status_code=400, detail="Aktuelles Passwort ist falsch.")
        conn.execute("UPDATE admin_users SET password_hash = ? WHERE username = ? COLLATE NOCASE",
                     (hash_password(payload.new_password), user))
        log_change(conn, employee_id=None, employee_name=None, action="updated",
                   target_table="admin_users", target_id=None,
                   note=f"Admin-Passwort von {user} geändert")
        conn.commit()
        token = make_session_token(conn, user)
    finally:
        conn.close()
    # Neues Cookie, da der Passwortwechsel alte Sitzungen ungültig macht
    response = JSONResponse({"ok": True})
    response.set_cookie(
        SESSION_COOKIE, token, max_age=SESSION_MAX_AGE,
        httponly=True, samesite="lax", path="/",
    )
    return response


# ============================================================
# Admin-Benutzerverwaltung
# ============================================================

@app.get("/api/admin/users")
def list_admin_users(request: Request):
    me = (session_user(request.cookies.get(SESSION_COOKIE)) or "").lower()
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, username, created_at, last_login_at FROM admin_users "
            "ORDER BY username COLLATE NOCASE"
        ).fetchall()
        return {"users": [dict(r) | {"is_me": r["username"].lower() == me} for r in rows]}
    finally:
        conn.close()


@app.post("/api/admin/users")
def create_admin_user(payload: AdminUserCreate, request: Request):
    username = payload.username.strip()
    validate_username(username)
    validate_password(payload.password)
    conn = get_connection()
    try:
        if username_taken(conn, username):
            raise HTTPException(status_code=400, detail="Dieser Benutzername ist schon vergeben.")
        cur = conn.execute(
            "INSERT INTO admin_users (username, password_hash, created_at) VALUES (?, ?, ?)",
            (username, hash_password(payload.password), now_iso()),
        )
        log_change(conn, employee_id=None, employee_name=None, action="created",
                   target_table="admin_users", target_id=cur.lastrowid,
                   note=f"Admin {username} angelegt von "
                        f"{session_user(request.cookies.get(SESSION_COOKIE))}")
        conn.commit()
        return {"ok": True, "id": cur.lastrowid}
    finally:
        conn.close()


@app.put("/api/admin/users/{user_id}/password")
def set_admin_user_password(user_id: int, payload: AdminPasswordSet, request: Request):
    validate_password(payload.password)
    me = session_user(request.cookies.get(SESSION_COOKIE))
    conn = get_connection()
    try:
        row = conn.execute("SELECT username FROM admin_users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Benutzer nicht gefunden.")
        conn.execute("UPDATE admin_users SET password_hash = ? WHERE id = ?",
                     (hash_password(payload.password), user_id))
        log_change(conn, employee_id=None, employee_name=None, action="updated",
                   target_table="admin_users", target_id=user_id,
                   note=f"Passwort von {row['username']} gesetzt von {me}")
        conn.commit()
        is_me = row["username"].lower() == (me or "").lower()
        token = make_session_token(conn, row["username"]) if is_me else None
    finally:
        conn.close()
    response = JSONResponse({"ok": True})
    if token:  # eigenes Passwort: angemeldet bleiben
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_MAX_AGE,
                            httponly=True, samesite="lax", path="/")
    return response


@app.delete("/api/admin/users/{user_id}")
def delete_admin_user(user_id: int, request: Request):
    me = (session_user(request.cookies.get(SESSION_COOKIE)) or "").lower()
    conn = get_connection()
    try:
        row = conn.execute("SELECT username FROM admin_users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Benutzer nicht gefunden.")
        if row["username"].lower() == me:
            raise HTTPException(status_code=400, detail="Du kannst dich nicht selbst löschen.")
        if conn.execute("SELECT COUNT(*) FROM admin_users").fetchone()[0] <= 1:
            raise HTTPException(status_code=400, detail="Der letzte Admin kann nicht gelöscht werden.")
        conn.execute("DELETE FROM admin_users WHERE id = ?", (user_id,))
        log_change(conn, employee_id=None, employee_name=None, action="deleted",
                   target_table="admin_users", target_id=user_id,
                   note=f"Admin {row['username']} gelöscht von {me}")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ============================================================
# Handy-Login für Mitarbeiter (vom Admin vergeben)
# ============================================================

@app.put("/api/employees/{employee_id}/login")
def set_employee_login(employee_id: int, payload: EmployeeLoginSet):
    username = payload.username.strip()
    validate_username(username)
    if payload.password:
        validate_password(payload.password)
    conn = get_connection()
    try:
        row = conn.execute("SELECT id, name, password_hash FROM employees WHERE id = ?",
                           (employee_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")
        if not payload.password and not row["password_hash"]:
            raise HTTPException(status_code=400, detail="Bitte ein Startpasswort vergeben.")
        if username_taken(conn, username, exclude_employee_id=employee_id):
            raise HTTPException(status_code=400, detail="Dieser Benutzername ist schon vergeben.")
        if payload.password:
            conn.execute("UPDATE employees SET username = ?, password_hash = ? WHERE id = ?",
                         (username, hash_password(payload.password), employee_id))
        else:
            conn.execute("UPDATE employees SET username = ? WHERE id = ?", (username, employee_id))
        log_change(conn, employee_id=employee_id, employee_name=row["name"], action="updated",
                   target_table="employees", target_id=employee_id,
                   note=f"Handy-Login gesetzt: {username}"
                        + (" (neues Passwort)" if payload.password else ""))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.delete("/api/employees/{employee_id}/login")
def remove_employee_login(employee_id: int):
    conn = get_connection()
    try:
        row = conn.execute("SELECT name FROM employees WHERE id = ?", (employee_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")
        conn.execute("UPDATE employees SET username = NULL, password_hash = NULL WHERE id = ?",
                     (employee_id,))
        log_change(conn, employee_id=employee_id, employee_name=row["name"], action="updated",
                   target_table="employees", target_id=employee_id, note="Handy-Login entfernt")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ============================================================
# Mitarbeiter
# ============================================================

@app.get("/api/employees")
def list_employees():
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, name, badge_id, active, created_at,
                   soll_monday, soll_tuesday, soll_wednesday,
                   soll_thursday, soll_friday, slug, username,
                   (password_hash IS NOT NULL) AS has_login
            FROM employees
            ORDER BY active DESC, name
            """
        ).fetchall()
        return {"employees": [dict(row) for row in rows]}
    finally:
        conn.close()


@app.post("/api/employees")
def create_employee(employee: EmployeeCreate):
    name = employee.name.strip()
    badge_id = normalize_badge_id(employee.badge_id)
    if not name:
        raise HTTPException(status_code=400, detail="Name ist erforderlich.")

    conn = get_connection()
    try:
        created_at = now_iso()
        slug = unique_slug(conn, slugify(name))
        cur = conn.execute(
            """
            INSERT INTO employees (
                name, badge_id, active, created_at,
                soll_hours, soll_monday, soll_tuesday, soll_wednesday,
                soll_thursday, soll_friday, slug
            ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name, badge_id, created_at,
                employee.soll_monday, employee.soll_monday,
                employee.soll_tuesday, employee.soll_wednesday,
                employee.soll_thursday, employee.soll_friday,
                slug,
            ),
        )
        new_id = cur.lastrowid
        log_change(conn, employee_id=new_id, employee_name=name,
                   action="created", target_table="employees", target_id=new_id,
                   new_value={"name": name, "badge_id": badge_id, "slug": slug},
                   note="Mitarbeiter angelegt")
        conn.commit()
        return {"ok": True, "id": new_id, "slug": slug}
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise HTTPException(
            status_code=409,
            detail="Name oder NFC-Badge-ID ist bereits vorhanden.",
        ) from exc
    finally:
        conn.close()


@app.put("/api/employees/{employee_id}")
def update_employee(employee_id: int, employee: EmployeeUpdate):
    name = employee.name.strip()
    badge_id = normalize_badge_id(employee.badge_id)
    active = 1 if employee.active else 0

    if not name:
        raise HTTPException(status_code=400, detail="Name ist erforderlich.")

    conn = get_connection()
    try:
        old = conn.execute(
            "SELECT * FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
        if old is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")

        # Slug nur anpassen, wenn er noch nicht existiert
        current_slug = old["slug"] if "slug" in old.keys() else None
        new_slug = current_slug or unique_slug(conn, slugify(name), exclude_id=employee_id)

        conn.execute(
            """
            UPDATE employees
            SET name = ?, badge_id = ?, active = ?,
                soll_hours = ?, soll_monday = ?, soll_tuesday = ?,
                soll_wednesday = ?, soll_thursday = ?, soll_friday = ?,
                slug = ?
            WHERE id = ?
            """,
            (
                name, badge_id, active,
                employee.soll_monday, employee.soll_monday,
                employee.soll_tuesday, employee.soll_wednesday,
                employee.soll_thursday, employee.soll_friday,
                new_slug,
                employee_id,
            ),
        )
        log_change(conn, employee_id=employee_id, employee_name=name,
                   action="updated", target_table="employees", target_id=employee_id,
                   old_value=dict(old),
                   new_value={"name": name, "badge_id": badge_id, "active": active,
                              "slug": new_slug},
                   note="Mitarbeiter bearbeitet")
        conn.commit()
        return {"ok": True, "id": employee_id, "slug": new_slug}
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise HTTPException(
            status_code=409,
            detail="Name oder NFC-Badge-ID ist bereits vorhanden.",
        ) from exc
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.delete("/api/employees/{employee_id}")
def delete_employee(employee_id: int):
    conn = get_connection()
    try:
        employee = conn.execute(
            "SELECT id, name, active FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
        if employee is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")

        conn.execute("UPDATE employees SET active = 0 WHERE id = ?", (employee_id,))
        log_change(conn, employee_id=employee_id, employee_name=employee["name"],
                   action="deactivated", target_table="employees", target_id=employee_id,
                   note="Mitarbeiter deaktiviert")
        conn.commit()
        return {
            "ok": True, "id": employee_id, "name": employee["name"],
            "deactivated": True,
            "message": "Mitarbeiter wurde deaktiviert. Buchungen bleiben erhalten.",
        }
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.get("/api/employees/{employee_id}/details")
def employee_details(
    employee_id: int,
    year: Optional[int] = Query(default=None),
    month: Optional[int] = Query(default=None),
):
    conn = get_connection()
    try:
        emp = conn.execute(
            """
            SELECT id, name, badge_id, active, created_at,
                   soll_monday, soll_tuesday, soll_wednesday,
                   soll_thursday, soll_friday, slug
            FROM employees WHERE id = ?
            """,
            (employee_id,),
        ).fetchone()
        if emp is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")

        absences = conn.execute(
            """
            SELECT id, absence_type, start_date, end_date, note, half_day, created_at
            FROM absences WHERE employee_id = ?
            ORDER BY start_date DESC
            """,
            (employee_id,),
        ).fetchall()

        result = {
            "employee": dict(emp),
            "absences": [dict(a) for a in absences],
        }

        if year is not None and month is not None:
            report = get_month_report(year, month)
            emp_report = next(
                (e for e in report["employees"] if e["employee_id"] == employee_id),
                None,
            )
            result["month_report"] = emp_report

        return result
    finally:
        conn.close()


# ============================================================
# Abwesenheiten
# ============================================================

@app.post("/api/employees/{employee_id}/absences")
def create_absence(employee_id: int, absence: AbsenceCreate):
    conn = get_connection()
    try:
        emp = conn.execute(
            "SELECT id, name FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
        if emp is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")

        if absence.absence_type not in ("vacation", "sick"):
            raise HTTPException(status_code=400, detail="absence_type muss 'vacation' oder 'sick' sein.")
        if absence.half_day not in ("full", "morning", "afternoon"):
            raise HTTPException(status_code=400, detail="half_day ungültig.")

        start = parse_date(absence.start_date)
        end = parse_date(absence.end_date)
        if start is None or end is None:
            raise HTTPException(status_code=400, detail="Ungültiges Datum.")
        if start > end:
            raise HTTPException(status_code=400, detail="start_date muss vor end_date liegen.")

        created_at = now_iso()
        cur = conn.execute(
            """
            INSERT INTO absences
            (employee_id, absence_type, start_date, end_date, note, half_day, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (employee_id, absence.absence_type, absence.start_date, absence.end_date,
             absence.note or "", absence.half_day, created_at),
        )
        new_id = cur.lastrowid
        log_change(conn, employee_id=employee_id, employee_name=emp["name"],
                   action="created", target_table="absences", target_id=new_id,
                   new_value={"absence_type": absence.absence_type,
                              "start_date": absence.start_date,
                              "end_date": absence.end_date,
                              "half_day": absence.half_day},
                   note=("Urlaub" if absence.absence_type == "vacation" else "Krankheit") + " eingetragen")
        conn.commit()
        return {"ok": True, "id": new_id}
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.delete("/api/absences/{absence_id}")
def delete_absence(absence_id: int):
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM absences WHERE id = ?", (absence_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Abwesenheit nicht gefunden.")

        emp = conn.execute(
            "SELECT name FROM employees WHERE id = ?", (row["employee_id"],)
        ).fetchone()
        emp_name = emp["name"] if emp else None

        conn.execute("DELETE FROM absences WHERE id = ?", (absence_id,))
        log_change(conn, employee_id=row["employee_id"], employee_name=emp_name,
                   action="deleted", target_table="absences", target_id=absence_id,
                   old_value=dict(row),
                   note="Abwesenheit gelöscht")
        conn.commit()
        return {"ok": True, "id": absence_id}
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


# ============================================================
# Buchungen
# ============================================================

@app.get("/api/bookings")
def list_bookings():
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT b.id, b.employee_id, e.name AS employee_name,
                   b.action, b.source, b.created_at, b.note
            FROM bookings b
            LEFT JOIN employees e ON b.employee_id = e.id
            ORDER BY b.created_at DESC
            LIMIT 500
            """
        ).fetchall()
        return {"bookings": [dict(row) for row in rows]}
    finally:
        conn.close()


@app.post("/api/bookings")
def create_booking(payload: BookingCreate):
    if payload.action not in {"Kommen", "Gehen", "Pause Beginn", "Pause Ende"}:
        raise HTTPException(status_code=400, detail="Ungültige Aktion.")

    conn = get_connection()
    try:
        emp = conn.execute(
            "SELECT id, name FROM employees WHERE id = ?", (payload.employee_id,)
        ).fetchone()
        if emp is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")

        created_at = payload.created_at or now_iso()
        if parse_timestamp(created_at) is None:
            raise HTTPException(status_code=400, detail="Ungültiger Zeitstempel.")

        cur = conn.execute(
            """
            INSERT INTO bookings (employee_id, action, source, created_at, note)
            VALUES (?, ?, ?, ?, ?)
            """,
            (payload.employee_id, payload.action, payload.source or "admin",
             created_at, payload.note or ""),
        )
        new_id = cur.lastrowid
        log_change(conn, employee_id=payload.employee_id, employee_name=emp["name"],
                   action="created", target_table="bookings", target_id=new_id,
                   new_value={"action": payload.action, "created_at": created_at,
                              "source": payload.source},
                   note=payload.note or "Buchung manuell angelegt")
        conn.commit()
        return {"ok": True, "id": new_id}
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.put("/api/bookings/{booking_id}")
def update_booking(booking_id: int, payload: BookingUpdate):
    if payload.action not in {"Kommen", "Gehen", "Pause Beginn", "Pause Ende"}:
        raise HTTPException(status_code=400, detail="Ungültige Aktion.")

    conn = get_connection()
    try:
        old = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        if old is None:
            raise HTTPException(status_code=404, detail="Buchung nicht gefunden.")

        emp = conn.execute(
            "SELECT name FROM employees WHERE id = ?", (old["employee_id"],)
        ).fetchone()
        emp_name = emp["name"] if emp else None

        created_at = payload.created_at or old["created_at"]
        if parse_timestamp(created_at) is None:
            raise HTTPException(status_code=400, detail="Ungültiger Zeitstempel.")

        conn.execute(
            """
            UPDATE bookings
            SET action = ?, source = ?, created_at = ?, note = ?
            WHERE id = ?
            """,
            (payload.action, payload.source, created_at,
             payload.note if payload.note is not None else old["note"],
             booking_id),
        )
        log_change(conn, employee_id=old["employee_id"], employee_name=emp_name,
                   action="updated", target_table="bookings", target_id=booking_id,
                   old_value=dict(old),
                   new_value={"action": payload.action, "created_at": created_at,
                              "source": payload.source, "note": payload.note},
                   note=payload.note or "Buchung geändert")
        conn.commit()
        return {"ok": True, "id": booking_id}
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.delete("/api/bookings/{booking_id}")
def delete_booking(booking_id: int):
    conn = get_connection()
    try:
        old = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        if old is None:
            raise HTTPException(status_code=404, detail="Buchung nicht gefunden.")

        emp = conn.execute(
            "SELECT name FROM employees WHERE id = ?", (old["employee_id"],)
        ).fetchone()
        emp_name = emp["name"] if emp else None

        conn.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
        log_change(conn, employee_id=old["employee_id"], employee_name=emp_name,
                   action="deleted", target_table="bookings", target_id=booking_id,
                   old_value=dict(old),
                   note="Buchung gelöscht")
        conn.commit()
        return {"ok": True, "id": booking_id}
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


# ============================================================
# NFC / Kiosk
# ============================================================

@app.get("/api/admin/nfc/latest")
def admin_nfc_latest():
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT state, employee_id, employee_name, badge_id, updated_at
            FROM kiosk_state WHERE id = 1
            """
        ).fetchone()
        if row is None:
            return {"state": "idle", "badge_id": None, "updated_at": None}
        return dict(row)
    finally:
        conn.close()


@app.post("/api/admin/nfc/reset")
def admin_nfc_reset():
    conn = get_connection()
    try:
        conn.execute(
            """
            UPDATE kiosk_state
            SET state = 'idle', employee_id = NULL, employee_name = NULL,
                badge_id = NULL, updated_at = ?
            WHERE id = 1
            """,
            (now_iso(),),
        )
        conn.commit()
        return {"ok": True, "state": "idle"}
    finally:
        conn.close()


@app.post("/api/kiosk/refresh")
def kiosk_refresh():
    """Signalisiert der Kiosk-Seite, dass sie sich neu laden soll."""
    conn = get_connection()
    try:
        conn.execute(
            """
            UPDATE kiosk_state
            SET refresh_requested = 1, updated_at = ?
            WHERE id = 1
            """,
            (now_iso(),),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/kiosk/status")
def kiosk_status():
    """
    Liefert den Kiosk-Status.

    WICHTIG: Das refresh_requested-Flag wird beim Lesen konsumiert
    (Reset-on-Read), damit der Kiosk nicht in eine Reload-Schleife
    gerät, wenn er nach dem Reload sofort wieder den Status abfragt.
    """
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT state, employee_id, employee_name, badge_id, updated_at,
                   refresh_requested
            FROM kiosk_state WHERE id = 1
            """
        ).fetchone()
        if row is None:
            return {
                "state": "idle", "employee_id": None, "employee_name": None,
                "badge_id": None, "updated_at": now_iso(), "refresh_requested": 0,
            }
        data = dict(row)

        if data.get("refresh_requested"):
            conn.execute(
                "UPDATE kiosk_state SET refresh_requested = 0 WHERE id = 1"
            )
            conn.commit()

        return data
    finally:
        conn.close()


def work_state(last_action: Optional[str]) -> str:
    """Zustand nach der letzten Buchung des Tages."""
    if last_action in ("Kommen", "Pause Ende"):
        return "working"
    if last_action == "Pause Beginn":
        return "pause"
    if last_action == "Gehen":
        return "left"
    return "out"


# Welche Knöpfe in welchem Zustand sinnvoll sind
ALLOWED_ACTIONS = {
    "out": ["Kommen"],
    "left": ["Kommen"],
    "working": ["Pause", "Gehen"],
    "pause": ["Pause", "Gehen"],
}


def absence_on(conn: sqlite3.Connection, employee_id: int, day: date) -> Optional[dict]:
    row = conn.execute(
        """
        SELECT absence_type, half_day FROM absences
        WHERE employee_id = ? AND date(start_date) <= ? AND date(end_date) >= ?
        ORDER BY CASE absence_type WHEN 'sick' THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (employee_id, day.isoformat(), day.isoformat()),
    ).fetchone()
    return dict(row) if row else None


def today_bookings(conn: sqlite3.Connection, employee_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT id, action, source, created_at, note
        FROM bookings
        WHERE employee_id = ?
        AND date(created_at, 'localtime') = date('now', 'localtime')
        ORDER BY created_at ASC
        """,
        (employee_id,),
    ).fetchall()
    return [dict(row) for row in rows]


@app.get("/api/kiosk/today/{employee_id}")
def kiosk_today(employee_id: int):
    conn = get_connection()
    try:
        employee = conn.execute(
            "SELECT * FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
        if employee is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")
        bookings = today_bookings(conn, employee_id)
        state = work_state(bookings[-1]["action"] if bookings else None)
        today = date.today()
        absence = absence_on(conn, employee_id, today)
        soll = get_day_soll_minutes(employee, today)
        if absence:
            soll = 0 if absence["half_day"] == "full" else round_to_5_minutes(soll / 2)
        return {
            "bookings": bookings,
            "state": state,
            "allowed_actions": ALLOWED_ACTIONS[state],
            "soll_minutes": soll,
            "absence": absence,
        }
    finally:
        conn.close()


@app.post("/api/kiosk/book")
def kiosk_book(payload: KioskBookPayload):
    if payload.action not in {"Kommen", "Pause", "Gehen"}:
        raise HTTPException(status_code=400, detail="Ungültige Aktion.")

    conn = get_connection()
    try:
        employee = conn.execute(
            "SELECT id, name, badge_id FROM employees WHERE id = ? AND active = 1",
            (payload.employee_id,),
        ).fetchone()
        if employee is None:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")

        last_booking = conn.execute(
            """
            SELECT action FROM bookings
            WHERE employee_id = ?
            AND date(created_at, 'localtime') = date('now', 'localtime')
            ORDER BY created_at DESC LIMIT 1
            """,
            (payload.employee_id,),
        ).fetchone()
        action = payload.action
        last_action = last_booking["action"] if last_booking else None

        if action == "Pause":
            action = "Pause Ende" if last_action == "Pause Beginn" else "Pause Beginn"

        if action == "Kommen" and last_action not in {None, "Gehen"}:
            raise HTTPException(status_code=400, detail="Kommen ist aktuell nicht möglich.")
        if action == "Pause Beginn" and last_action not in {"Kommen", "Pause Ende"}:
            raise HTTPException(status_code=400, detail="Pause kann nur während der Arbeitszeit beginnen.")
        if action == "Pause Ende" and last_action != "Pause Beginn":
            raise HTTPException(status_code=400, detail="Es läuft aktuell keine Pause.")
        if action == "Gehen" and last_action not in {"Kommen", "Pause Ende", "Pause Beginn"}:
            raise HTTPException(status_code=400, detail="Gehen ist aktuell nicht möglich.")

        now = datetime.now(timezone.utc)
        if action == "Gehen" and last_action == "Pause Beginn":
            # Gehen aus der Pause: Pause automatisch beenden, damit der Tag sauber bleibt
            conn.execute(
                """
                INSERT INTO bookings (employee_id, action, source, created_at, note)
                VALUES (?, 'Pause Ende', 'kiosk', ?, 'automatisch beim Gehen')
                """,
                (payload.employee_id, now.isoformat()),
            )
            now += timedelta(seconds=1)

        created_at = now.isoformat()
        conn.execute(
            """
            INSERT INTO bookings (employee_id, action, source, created_at, note)
            VALUES (?, ?, 'kiosk', ?, NULL)
            """,
            (payload.employee_id, action, created_at),
        )
        conn.execute(
            """
            UPDATE kiosk_state
            SET state = 'booked', employee_id = ?, employee_name = ?,
                badge_id = ?, updated_at = ?
            WHERE id = 1
            """,
            (employee["id"], employee["name"], employee["badge_id"], created_at),
        )
        conn.commit()
        return {
            "ok": True, "action": action,
            "employee_id": employee["id"], "employee_name": employee["name"],
            "created_at": created_at,
        }
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.post("/api/kiosk/reset")
def kiosk_reset():
    return admin_nfc_reset()


@app.post("/api/terminal/scan")
def terminal_scan(
    payload: TerminalScanPayload,
    x_terminal_token: Optional[str] = Header(default=None),
):
    """
    Wird vom Kartenleser-Terminal (Raspberry Pi) bei jedem Kartenkontakt
    aufgerufen. Ersetzt das frühere direkte Schreiben von nfc_service.py
    in die Datenbank.
    """
    if TERMINAL_TOKEN and not hmac.compare_digest(x_terminal_token or "", TERMINAL_TOKEN):
        raise HTTPException(status_code=401, detail="Terminal nicht berechtigt.")

    badge_id = normalize_badge_id(payload.badge_id)
    if not badge_id:
        raise HTTPException(status_code=400, detail="badge_id fehlt.")

    conn = get_connection()
    try:
        employee = conn.execute(
            "SELECT id, name FROM employees WHERE badge_id = ? AND active = 1",
            (badge_id,),
        ).fetchone()
        if employee is None:
            state, employee_id, employee_name = "unknown", None, None
        else:
            state, employee_id, employee_name = (
                "employee_detected", employee["id"], employee["name"],
            )
        conn.execute(
            """
            UPDATE kiosk_state
            SET state = ?, employee_id = ?, employee_name = ?,
                badge_id = ?, updated_at = ?
            WHERE id = 1
            """,
            (state, employee_id, employee_name, badge_id, now_iso()),
        )
        conn.commit()
        return {"ok": True, "state": state, "employee_name": employee_name}
    finally:
        conn.close()


# ============================================================
# Mobile Mitarbeiterseiten
# ============================================================

def _get_employee_by_slug(conn: sqlite3.Connection, slug: str):
    return conn.execute(
        "SELECT id, name, active, slug FROM employees WHERE slug = ?",
        (slug.lower(),),
    ).fetchone()


def mobile_access(request: Request, slug: str) -> Optional[sqlite3.Row]:
    """Mitarbeiter darf nur seine eigene Seite sehen; Admins dürfen alle sehen."""
    conn = get_connection()
    try:
        emp = _get_employee_by_slug(conn, slug)
    finally:
        conn.close()
    if emp is None or not emp["active"]:
        return None
    if is_valid_session(request.cookies.get(SESSION_COOKIE)):
        return emp
    me = session_employee(request.cookies.get(EMPLOYEE_COOKIE))
    if me is not None and me["id"] == emp["id"]:
        return emp
    return None


def require_mobile_api(request: Request, slug: str) -> sqlite3.Row:
    emp = mobile_access(request, slug)
    if emp is None:
        raise HTTPException(status_code=401, detail="Bitte anmelden.")
    return emp


def _mobile_page(request: Request, slug: str, template: str):
    if templates is None:
        return HTMLResponse("<h1>Template-Verzeichnis fehlt</h1>", status_code=500)
    emp = mobile_access(request, slug)
    if emp is None:
        me = session_employee(request.cookies.get(EMPLOYEE_COOKIE))
        if me is not None and me["slug"]:
            return RedirectResponse(f"/{me['slug']}", status_code=303)  # eigene Seite
        return RedirectResponse(f"/login?next={quote('/' + slug)}", status_code=303)
    return templates.TemplateResponse(
        request=request, name=template, context=_mobile_ctx(request, emp),
    )


@app.get("/api/mobile/{slug}/today")
def mobile_today(slug: str, request: Request):
    emp = require_mobile_api(request, slug)
    return kiosk_today(emp["id"])


@app.post("/api/mobile/{slug}/book")
def mobile_book(slug: str, payload: KioskBookPayload, request: Request):
    emp = require_mobile_api(request, slug)
    payload.employee_id = emp["id"]
    return kiosk_book(payload)


@app.post("/api/mobile/{slug}/password")
def mobile_password(slug: str, payload: PasswordChange, request: Request):
    me = session_employee(request.cookies.get(EMPLOYEE_COOKIE))
    if me is None or me["slug"] != slug.lower():
        raise HTTPException(status_code=401, detail="Bitte anmelden.")
    if len(payload.new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail="Neues Passwort: mindestens 6 Zeichen.")
    if not verify_password(payload.current_password, me["password_hash"]):
        raise HTTPException(status_code=400, detail="Aktuelles Passwort ist falsch.")
    conn = get_connection()
    try:
        conn.execute("UPDATE employees SET password_hash = ? WHERE id = ?",
                     (hash_password(payload.new_password), me["id"]))
        log_change(conn, employee_id=me["id"], employee_name=me["name"], action="updated",
                   target_table="employees", target_id=me["id"],
                   note="Handy-Passwort vom Mitarbeiter geändert")
        conn.commit()
        token = make_employee_token(conn, me["id"])
    finally:
        conn.close()
    response = JSONResponse({"ok": True})
    response.set_cookie(EMPLOYEE_COOKIE, token, max_age=EMPLOYEE_SESSION_MAX_AGE,
                        httponly=True, samesite="lax", path="/")
    return response


def _mobile_ctx(request: Request, employee_row) -> dict:
    return {
        "request": request,
        "employee_id": employee_row["id"],
        "employee_name": employee_row["name"],
        "employee_slug": employee_row["slug"],
    }


@app.get("/api/mobile/{slug}/month")
def mobile_month_data(slug: str, request: Request, year: Optional[int] = None,
                      month: Optional[int] = None):
    """Monatsdaten nur für diesen einen Mitarbeiter (Handyseite)."""
    emp = require_mobile_api(request, slug)
    today = date.today()
    report = get_month_report(year or today.year, month or today.month)
    emp_report = next(
        (e for e in report["employees"] if e["employee_id"] == emp["id"]), None
    )
    return {
        "year": report["year"],
        "month": report["month"],
        "month_name": report["month_name"],
        "employee": emp_report,
    }


PAUSE_WARN_MINUTES = 30


def pause_minutes(bookings: list[dict]) -> float:
    total, start = 0.0, None
    now = datetime.now(timezone.utc)
    for b in bookings:
        ts = parse_timestamp(b["created_at"])
        if b["action"] == "Pause Beginn":
            start = ts
        elif b["action"] in ("Pause Ende", "Gehen") and start is not None:
            total += (ts - start).total_seconds() / 60.0
            start = None
    if start is not None:
        total += (now - start).total_seconds() / 60.0
    return total


@app.put("/api/mobile/{slug}/bookings/{booking_id}")
def mobile_edit_pause(slug: str, booking_id: int, payload: MobilePauseEdit, request: Request):
    """Mitarbeiter korrigiert eine heutige Pausenbuchung selbst (ohne Begründung)."""
    require_mobile_api(request, slug)
    new_time = parse_time(payload.time)
    if new_time is None:
        raise HTTPException(status_code=400, detail="Ungültige Uhrzeit.")

    conn = get_connection()
    try:
        emp = _get_employee_by_slug(conn, slug)
        if emp is None or not emp["active"]:
            raise HTTPException(status_code=404, detail="Mitarbeiter nicht gefunden.")

        bookings = today_bookings(conn, emp["id"])
        index = next((i for i, b in enumerate(bookings) if b["id"] == booking_id), None)
        if index is None:
            raise HTTPException(status_code=404, detail="Nur heutige eigene Buchungen sind änderbar.")
        old = bookings[index]
        if old["action"] not in ("Pause Beginn", "Pause Ende"):
            raise HTTPException(status_code=400, detail="Nur Pausenbuchungen sind änderbar.")

        local_now = datetime.now().astimezone()
        new_dt = local_now.replace(hour=new_time.hour, minute=new_time.minute,
                                   second=0, microsecond=0)
        if new_dt > local_now:
            raise HTTPException(status_code=400, detail="Die Uhrzeit liegt in der Zukunft.")

        # Reihenfolge der Buchungen muss erhalten bleiben
        new_utc = new_dt.astimezone(timezone.utc)
        prev_b = bookings[index - 1] if index > 0 else None
        next_b = bookings[index + 1] if index + 1 < len(bookings) else None
        if prev_b and new_utc <= parse_timestamp(prev_b["created_at"]):
            raise HTTPException(
                status_code=400,
                detail=f"Muss nach {format_hhmm(parse_timestamp(prev_b['created_at']))} "
                       f"({prev_b['action']}) liegen.",
            )
        if next_b and new_utc >= parse_timestamp(next_b["created_at"]):
            raise HTTPException(
                status_code=400,
                detail=f"Muss vor {format_hhmm(parse_timestamp(next_b['created_at']))} "
                       f"({next_b['action']}) liegen.",
            )

        changed = [dict(b) for b in bookings]
        changed[index]["created_at"] = new_utc.isoformat()
        total = pause_minutes(changed)
        if total > PAUSE_WARN_MINUTES and not payload.confirm_long_pause:
            return JSONResponse(
                {
                    "needs_confirmation": True,
                    "pause_minutes": round(total),
                    "detail": f"Deine Pause beträgt heute insgesamt {round(total)} Minuten "
                              f"(mehr als {PAUSE_WARN_MINUTES}). Stimmt das?",
                },
                status_code=409,
            )

        conn.execute(
            "UPDATE bookings SET created_at = ? WHERE id = ?",
            (new_utc.isoformat(), booking_id),
        )
        note = (f"{old['action']} vom Mitarbeiter selbst korrigiert: "
                f"{format_hhmm(parse_timestamp(old['created_at']))} → {payload.time}")
        if total > PAUSE_WARN_MINUTES:
            note += f" (Pause gesamt {round(total)} min bestätigt)"
        log_change(conn, employee_id=emp["id"], employee_name=emp["name"],
                   action="updated", target_table="bookings", target_id=booking_id,
                   old_value={"created_at": old["created_at"]},
                   new_value={"created_at": new_utc.isoformat()},
                   note=note)
        conn.commit()
        return {"ok": True, "pause_minutes": round(total)}
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


# ============================================================
# Admin-Übersichten
# ============================================================

@app.get("/api/admin/presence")
def admin_presence():
    """Wer ist gerade da, in Pause, gegangen, im Urlaub oder krank?"""
    conn = get_connection()
    try:
        employees = conn.execute(
            "SELECT * FROM employees WHERE active = 1 ORDER BY name"
        ).fetchall()
        today = date.today()
        result = []
        for emp in employees:
            bookings = today_bookings(conn, emp["id"])
            state = work_state(bookings[-1]["action"] if bookings else None)
            absence = absence_on(conn, emp["id"], today)
            summary = summarize_day(bookings)
            first = next((b for b in bookings if b["action"] == "Kommen"), None)
            result.append({
                "employee_id": emp["id"],
                "name": emp["name"],
                "slug": emp["slug"],
                "state": state,
                "absence": absence,
                "since": bookings[-1]["created_at"] if bookings else None,
                "first_in": first["created_at"] if first else None,
                "work_minutes": summary["work_minutes"],
                "soll_minutes": get_day_soll_minutes(emp, today),
                "bookings": bookings,
            })
        return {"date": today.isoformat(), "employees": result}
    finally:
        conn.close()


@app.get("/api/admin/attention")
def admin_attention():
    """Tage mit offenen oder unstimmigen Buchungen (laufender und letzter Monat)."""
    today = date.today()
    first_this = today.replace(day=1)
    last_prev = first_this - timedelta(days=1)
    items = []
    for y, m in ((last_prev.year, last_prev.month), (today.year, today.month)):
        report = get_month_report(y, m)
        for emp in report["employees"]:
            if not emp["active"]:
                continue
            for day in emp["anomaly_days"]:
                # Heute ist eine offene Buchung normal (Mitarbeiter ist noch da)
                messages = [
                    msg for msg in day["messages"]
                    if not (day["date"] == today.isoformat()
                            and msg in ("Offene Arbeitszeit: Kommen ohne Gehen", "Offene Pause"))
                ]
                if day["date"] > today.isoformat() or not messages:
                    continue
                items.append({
                    "employee_id": emp["employee_id"],
                    "name": emp["name"],
                    "date": day["date"],
                    "messages": messages,
                })
    items.sort(key=lambda item: (item["date"], item["name"]), reverse=True)
    return {"items": items}


@app.get("/{slug}", response_class=HTMLResponse)
def mobile_home(request: Request, slug: str):
    return _mobile_page(request, slug, "mobile_home.html")


@app.get("/{slug}/tag", response_class=HTMLResponse)
def mobile_tag(request: Request, slug: str):
    return _mobile_page(request, slug, "mobile_tag.html")


@app.get("/{slug}/monat", response_class=HTMLResponse)
def mobile_monat(request: Request, slug: str):
    return _mobile_page(request, slug, "mobile_monat.html")


@app.get("/{slug}/konto", response_class=HTMLResponse)
def mobile_konto(request: Request, slug: str):
    return _mobile_page(request, slug, "mobile_konto.html")


# ============================================================
# Reports
# ============================================================

@app.get("/api/reports/month")
def report_month(year: Optional[int] = None, month: Optional[int] = None):
    today = date.today()
    return get_month_report(
        year if year is not None else today.year,
        month if month is not None else today.month,
    )


@app.get("/api/reports/week")
def report_week(year: Optional[int] = None, week: Optional[int] = None):
    today = date.today()
    iso_year, iso_week, _ = today.isocalendar()
    return get_week_report(
        year if year is not None else iso_year,
        week if week is not None else iso_week,
    )


@app.get("/api/reports/month/excel")
def report_month_excel(year: Optional[int] = None, month: Optional[int] = None):
    today = date.today()
    selected_year = year if year is not None else today.year
    selected_month = month if month is not None else today.month
    report = get_month_report(selected_year, selected_month)

    workbook = Workbook()
    overview = workbook.active
    overview.title = "Übersicht"
    overview.append([
        "Mitarbeiter-ID", "Name", "Aktiv", "Soll", "Arbeitszeit",
        "Pause", "Überstunden", "Offene Tage", "Anomalie-Tage",
    ])
    for employee in report["employees"]:
        overview.append([
            employee["employee_id"], employee["name"],
            "Ja" if employee["active"] else "Nein",
            employee["soll_formatted"], employee["work_formatted"],
            employee["break_formatted"], employee["overtime_formatted"],
            ", ".join(employee["open_days"]),
            ", ".join(item["date"] for item in employee["anomaly_days"]),
        ])
    _style_excel_sheet(overview)

    used_titles = {overview.title}
    for employee in report["employees"]:
        base_title = _excel_sheet_title(employee["employee_id"], employee["name"])
        title = base_title
        suffix = 2
        while title in used_titles:
            title = f"{base_title[:28]}_{suffix}"
            suffix += 1
        used_titles.add(title)

        sheet = workbook.create_sheet(title=title)
        sheet.append([
            "Datum", "Wochentag", "Start", "Ende", "Soll", "Arbeitszeit",
            "Pause", "Δ Soll/Ist", "Status", "Offene Buchung",
            "Anomalien", "Geändert",
        ])
        for day in employee["days"]:
            sheet.append([
                day["date"], day["weekday"], day["start_time"], day["end_time"],
                day["soll_formatted"], day["work_formatted"], day["break_formatted"],
                day["delta_formatted"],
                day.get("status") or "",
                "Ja" if day["open_booking"] else "Nein",
                "; ".join(day["anomalies"]),
                day["changed_note"] or ("ja" if day["changed"] else ""),
            ])
        _style_excel_sheet(sheet)

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    filename = f"zeiterfassung_{selected_year}_{selected_month:02d}.xlsx"
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/reports/month/pdf")
def report_month_pdf(year: Optional[int] = None, month: Optional[int] = None):
    try:
        from weasyprint import HTML
    except ImportError:
        raise HTTPException(
            status_code=501,
            detail="PDF-Export benötigt 'weasyprint'. Installiere: pip install weasyprint",
        )

    today = date.today()
    selected_year = year if year is not None else today.year
    selected_month = month if month is not None else today.month
    report = get_month_report(selected_year, selected_month)

    def html_escape(s):
        return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;"))

    html = [
        "<html><head><meta charset='utf-8'>",
        "<style>",
        "body{font-family:Arial,sans-serif;font-size:11px;color:#111}",
        "h1{font-size:18px;margin-bottom:6px}",
        "h2{font-size:14px;margin-top:18px;margin-bottom:6px;border-bottom:1px solid #ccc;padding-bottom:2px}",
        "table{width:100%;border-collapse:collapse;margin-bottom:10px}",
        "th,td{border:1px solid #bbb;padding:4px 6px;text-align:left;vertical-align:top}",
        "th{background:#1F4E78;color:#fff;font-weight:bold}",
        ".neg{color:#b91c1c;font-weight:bold}",
        ".pos{color:#15803d;font-weight:bold}",
        "</style></head><body>",
        f"<h1>Zeiterfassung – {report['month_name']} {report['year']}</h1>",
        "<h2>Übersicht</h2>",
        "<table><thead><tr>",
        "<th>Mitarbeiter</th><th>Status</th><th>Soll</th><th>Ist</th>",
        "<th>Pause</th><th>Überstunden</th><th>Offene Tage</th>",
        "</tr></thead><tbody>",
    ]
    for e in report["employees"]:
        overtime_class = "neg" if e["overtime_minutes"] < 0 else "pos"
        html.append(
            f"<tr><td>{html_escape(e['name'])}</td>"
            f"<td>{'aktiv' if e['active'] else 'inaktiv'}</td>"
            f"<td>{e['soll_formatted']}</td>"
            f"<td>{e['work_formatted']}</td>"
            f"<td>{e['break_formatted']}</td>"
            f"<td class='{overtime_class}'>{e['overtime_formatted']}</td>"
            f"<td>{len(e['open_days'])}</td></tr>"
        )
    html.append("</tbody></table>")

    for e in report["employees"]:
        html.append(f"<h2>{html_escape(e['name'])} (ID {e['employee_id']})</h2>")
        html.append(
            "<table><thead><tr>"
            "<th>Datum</th><th>Tag</th><th>Start</th><th>Ende</th>"
            "<th>Soll</th><th>Ist</th><th>Pause</th><th>Δ</th>"
            "<th>Status</th><th>Geändert</th>"
            "</tr></thead><tbody>"
        )
        for d in e["days"]:
            delta_class = "neg" if d["delta_minutes"] < 0 else "pos"
            html.append(
                f"<tr><td>{d['date']}</td><td>{d['weekday']}</td>"
                f"<td>{d['start_time']}</td><td>{d['end_time']}</td>"
                f"<td>{d['soll_formatted']}</td><td>{d['work_formatted']}</td>"
                f"<td>{d['break_formatted']}</td>"
                f"<td class='{delta_class}'>{d['delta_formatted']}</td>"
                f"<td>{html_escape(d.get('status') or '')}</td>"
                f"<td>{html_escape(d.get('changed_note') or '')}</td></tr>"
            )
        html.append("</tbody></table>")

    html.append("</body></html>")
    pdf_bytes = HTML(string="".join(html)).write_pdf()
    return StreamingResponse(
        BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition":
                 f'attachment; filename="zeiterfassung_{selected_year}_{selected_month:02d}.pdf"'},
    )


# ============================================================
# Backup / Restore
# ============================================================

@app.get("/api/backup")
def backup():
    conn = get_connection()
    try:
        data = {
            "version": 1,
            "exported_at": now_iso(),
            "employees": [
                {k: v for k, v in dict(r).items() if k != "password_hash"}
                for r in conn.execute("SELECT * FROM employees").fetchall()
            ],
            "bookings": [dict(r) for r in conn.execute("SELECT * FROM bookings").fetchall()],
            "absences": [dict(r) for r in conn.execute("SELECT * FROM absences").fetchall()],
            "time_corrections": [dict(r) for r in conn.execute("SELECT * FROM time_corrections").fetchall()],
            "change_log": [dict(r) for r in conn.execute("SELECT * FROM change_log").fetchall()],
        }
        return JSONResponse(data)
    finally:
        conn.close()


@app.post("/api/restore")
def restore(payload: dict = Body(...)):
    employees = payload.get("employees") or []
    if not employees:
        raise HTTPException(status_code=400, detail="Keine Mitarbeiter in Datei.")

    conn = get_connection()
    try:
        ok, fail = 0, 0
        for e in employees:
            try:
                slug = unique_slug(conn, slugify(e.get("name") or "mitarbeiter"))
                conn.execute(
                    """
                    INSERT INTO employees (
                        name, badge_id, active, created_at,
                        soll_hours, soll_monday, soll_tuesday,
                        soll_wednesday, soll_thursday, soll_friday, slug
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        e.get("name"),
                        normalize_badge_id(e.get("badge_id")),
                        int(e.get("active", 1)),
                        e.get("created_at") or now_iso(),
                        e.get("soll_monday", 8.0),
                        e.get("soll_monday", 8.0),
                        e.get("soll_tuesday", 8.0),
                        e.get("soll_wednesday", 8.0),
                        e.get("soll_thursday", 8.0),
                        e.get("soll_friday", 8.0),
                        slug,
                    ),
                )
                ok += 1
            except sqlite3.IntegrityError:
                fail += 1
        conn.commit()
        return {"ok": True, "imported": ok, "skipped": fail}
    finally:
        conn.close()


# ============================================================
# Health
# ============================================================

@app.get("/api/health")
def health():
    return {"ok": True}