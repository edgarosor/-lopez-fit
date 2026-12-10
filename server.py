import base64
import binascii
from collections import defaultdict, deque
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
from io import BytesIO
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.error import URLError
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet
from PIL import Image, ImageOps

from athlete_stats import attendance_summary, exercise_name_key, training_stats, weekday, workout_progress

ROOT = Path(__file__).resolve().parent
DATABASE_URL = os.environ.get("DATABASE_URL")
STAFF_ROLES = {"coach", "owner"}
PUSH_URL = os.environ.get("PUSH_GATEWAY_URL", "").rstrip("/")
PUSH_TOKEN = os.environ.get("PUSH_GATEWAY_TOKEN", "")
PUSH_KEY = os.environ.get("PUSH_VAPID_PUBLIC_KEY", "")
PUSH_CONFIGURED = (
    os.environ.get("LOPEZ_FIT_NOTIFICATIONS", "").lower() == "on"
    and bool(PUSH_URL and PUSH_TOKEN and PUSH_KEY)
)

os.umask(0o077)

if DATABASE_URL:
    import psycopg
    from psycopg.rows import dict_row

    encryption_key = os.environ.get("LOPEZ_FIT_ENCRYPTION_KEY")
    if not encryption_key:
        raise SystemExit("Configura LOPEZ_FIT_ENCRYPTION_KEY en Render.")
    cipher = Fernet(encryption_key.encode())
    integrity_error = psycopg.IntegrityError
else:
    STATE = Path(os.environ.get("LOPEZ_FIT_STATE", ROOT / "state"))
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    keyfile = STATE / "encryption.key"
    if not keyfile.exists():
        keyfile.write_bytes(Fernet.generate_key())
    cipher = Fernet(keyfile.read_bytes())
    integrity_error = sqlite3.IntegrityError


class Database:
    connection = None

    def connect(self):
        if self.connection is None:
            if DATABASE_URL:
                self.connection = psycopg.connect(
                    DATABASE_URL, autocommit=True, row_factory=dict_row, connect_timeout=10
                )
            else:
                self.connection = sqlite3.connect(STATE / "lopez-fit.sqlite3")
                self.connection.row_factory = sqlite3.Row
                self.connection.execute("PRAGMA foreign_keys=ON")
        return self.connection

    def execute(self, query, values=()):
        if DATABASE_URL:
            query = query.replace("?", "%s")
        return self.connect().execute(query, values)

    def transaction(self):
        connection = self.connect()
        return connection.transaction() if DATABASE_URL else connection

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None


db = Database()
secret_type = "BYTEA" if DATABASE_URL else "BLOB"
with db.transaction():
    db.execute(f"""CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY, username TEXT, secret {secret_type}, verifier TEXT,
        legacy TEXT, profile TEXT, role TEXT NOT NULL
    )""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS accounts_username ON accounts (LOWER(username))")
    db.execute("""CREATE TABLE IF NOT EXISTS sessions (
        token TEXT PRIMARY KEY, account TEXT NOT NULL, expires BIGINT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS student_details (
        account TEXT PRIMARY KEY, full_name TEXT NOT NULL, email TEXT NOT NULL,
        phone TEXT NOT NULL, height INTEGER
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS athlete_registrations (
        account TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
        registered_on TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS body_weights (
        account TEXT NOT NULL, monday TEXT NOT NULL, weight INTEGER NOT NULL,
        PRIMARY KEY (account, monday)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS athlete_tracking (
        account TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
        goal_weight INTEGER, review_date TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS exercise_loads (
        account TEXT NOT NULL, exercise TEXT NOT NULL, training_date TEXT NOT NULL,
        name TEXT NOT NULL, weekday INTEGER NOT NULL, weight INTEGER, all_sets INTEGER, rating TEXT,
        repetitions INTEGER, repetitions_by_set TEXT, coach_weight INTEGER, athlete_recorded INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (account, exercise, training_date)
    )""")
    load_columns = {} if DATABASE_URL else {column["name"] for column in db.execute("PRAGMA table_info(exercise_loads)")}
    for column, definition in (("all_sets", "INTEGER"), ("rating", "TEXT"), ("repetitions", "INTEGER"),
                               ("repetitions_by_set", "TEXT"), ("coach_weight", "INTEGER"),
                               ("athlete_recorded", "INTEGER NOT NULL DEFAULT 1")):
        if column not in load_columns:
            condition = "IF NOT EXISTS " if DATABASE_URL else ""
            db.execute(f"ALTER TABLE exercise_loads ADD COLUMN {condition}{column} {definition}")
    db.execute("""CREATE INDEX IF NOT EXISTS exercise_loads_history
                  ON exercise_loads (account, training_date DESC, exercise)""")
    db.execute(f"""CREATE TABLE IF NOT EXISTS profile_photos (
        account TEXT PRIMARY KEY, jpeg {secret_type} NOT NULL, revision TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS training_schedules (
        account TEXT PRIMARY KEY, slots TEXT NOT NULL, revision TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS routine_templates (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, profile TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS disabled_athletes (
        account TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS disabled_coaches (
        account TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS athlete_billing (
        account TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
        plan TEXT NOT NULL, label TEXT NOT NULL, amount INTEGER NOT NULL,
        due_date TEXT NOT NULL, pending INTEGER NOT NULL, revision TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS athlete_payments (
        id TEXT PRIMARY KEY, account TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        label TEXT NOT NULL, amount INTEGER NOT NULL, paid_date TEXT NOT NULL, due_date TEXT,
        method TEXT
    )""")
    if DATABASE_URL:
        db.execute("ALTER TABLE athlete_payments ADD COLUMN IF NOT EXISTS method TEXT")
    elif not any(column["name"] == "method" for column in db.execute("PRAGMA table_info(athlete_payments)")):
        db.execute("ALTER TABLE athlete_payments ADD COLUMN method TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS athlete_onboarding (
        account TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS athlete_preferences (
        account TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
        birth_date TEXT, personal_objective TEXT, username_changed INTEGER NOT NULL DEFAULT 0
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS athlete_payments_history
                  ON athlete_payments (account, paid_date DESC, id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS notification_devices (
        account TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        device TEXT NOT NULL, session_token TEXT NOT NULL,
        PRIMARY KEY (account, device)
    )""")
YEAR = 365 * 86400
failed_logins = defaultdict(deque)


def verifier(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
    return salt + ":" + digest.hex()


def legacy_hash(value):
    mask = 0xffffffff
    h1, h2 = 0xdeadbeef, 0x41c6ce57
    data = value.encode("utf-16-le")
    for pos in range(0, len(data), 2):
        char = int.from_bytes(data[pos:pos+2], "little")
        h1 = ((h1 ^ char) * 2654435761) & mask
        h2 = ((h2 ^ char) * 1597334677) & mask
    h1 = (((h1 ^ (h1 >> 16)) * 2246822507) ^ ((h2 ^ (h2 >> 13)) * 3266489909)) & mask
    h2 = (((h2 ^ (h2 >> 16)) * 2246822507) ^ ((h1 ^ (h1 >> 13)) * 3266489909)) & mask
    return str(((h2 & 2097151) << 32) + h1)


def credentials(password, visible=True):
    return cipher.encrypt(password.encode()) if visible else None, verifier(password)


def password_matches(password, stored):
    return hmac.compare_digest(stored, verifier(password, stored.split(":")[0]))


WEEKDAYS = ("Domingo", "Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado")


def routine_text(value, limit, required=False):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("Revisa la longitud de los campos de la rutina.")
    value = value.strip()
    if required and not value:
        raise ValueError("Completa los campos obligatorios de la rutina.")
    return value


MADRID = ZoneInfo("Europe/Madrid")
HISTORY_PAGE_SIZE = 50
PAYMENT_PLANS = {
    "completo": ("Entrenamiento completo con gym incluido", 4500),
    "rutina-online": ("Creación de rutina y guía online", 2500),
    "sesion-individual": ("Sesión individual 1 a 1 (en vivo)", 1000),
}



def today():
    return datetime.now(MADRID).date()


def monday_for(day):
    return day - timedelta(days=day.weekday())


def numeric_measurement(value, minimum, maximum, optional=False):
    if optional and value in (None, ""):
        return None
    if not isinstance(value, (str, int, float)) or len(str(value)) > 20:
        raise ValueError(f"Introduce un valor entre {minimum} y {maximum}, con hasta dos decimales.")
    try:
        number = Decimal(str(value).strip().replace(",", "."))
        if number.is_finite() and minimum <= number <= maximum and number == number.quantize(Decimal("0.01")):
            return int(number * 100)
    except InvalidOperation:
        pass
    raise ValueError(f"Introduce un valor entre {minimum} y {maximum}, con hasta dos decimales.")


def measurement(value):
    return None if value is None else value / 100


def student_contact(data, previous=None):
    previous = previous or {"full_name": "", "email": "", "phone": "", "height": None}
    fields = {}
    for name, limit in (("full_name", 150), ("email", 254), ("phone", 40)):
        value = data.get(name, previous[name])
        if not isinstance(value, str) or len(value) > limit or any(ord(char) < 32 for char in value):
            raise ValueError("Revisa el nombre, el correo y el teléfono.")
        fields[name] = value.strip()
    if not fields["full_name"]:
        raise ValueError("Introduce el nombre completo.")
    email = fields["email"]
    if email and ("@" not in email or any(c.isspace() for c in email)):
        raise ValueError("Introduce un correo electrónico válido.")
    try:
        fields["height"] = numeric_measurement(data.get("height", measurement(previous["height"])), 30, 300, optional=True)
    except ValueError as error:
        raise ValueError(f"Estatura en cm. {error}") from None
    return fields


def exercise_ids(day):
    return day.get("idsEjercicios") or [f"inicial-{day['w']}-{index}" for index in range(len(day["e"]))]


def coach_training_date(value):
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value and day <= today():
            return value
    except (TypeError, ValueError):
        pass
    raise ValueError("Elige la fecha de hoy o un día anterior.")


def load_details(row):
    per_set = row["repetitions_by_set"]
    return {"all_sets": None if row["all_sets"] is None else bool(row["all_sets"]),
            "rating": row["rating"], "repetitions": row["repetitions"],
            "repetitions_by_set": json.loads(per_set) if per_set else None,
            "athlete_recorded": bool(row["athlete_recorded"])}


def update_routine(profile, data):
    objective = routine_text(data.get("objetivo"), 180, required=True)
    cardio = routine_text(data.get("cardio"), 500)
    days = data.get("dias")
    if not isinstance(days, list) or len(days) > 7:
        raise ValueError("Puedes añadir hasta siete días.")

    previous = {d["w"]: d for d in profile["dias"]}
    previous_ids = {exercise_id for day in profile["dias"] for exercise_id in exercise_ids(day)}
    assigned_ids = set()
    seen = set()
    updated = []
    for day in days:
        if not isinstance(day, dict):
            raise ValueError("Revisa los días de la rutina.")
        weekday = day.get("w")
        if type(weekday) is not int or weekday not in range(7) or weekday in seen:
            raise ValueError("Selecciona un día de la semana distinto para cada bloque.")
        seen.add(weekday)
        name = WEEKDAYS[weekday]
        title = routine_text(day.get("t"), 100, required=True)
        summary = routine_text(day.get("s"), 500)
        warmup = routine_text(day.get("calentamiento"), 600)
        if warmup:
            link = urlsplit(warmup)
            if link.scheme != "https" or not link.hostname or link.username or link.password:
                raise ValueError("Usa un enlace https:// válido para el calentamiento.")
        exercises = day.get("e")
        if not isinstance(exercises, list) or not 1 <= len(exercises) <= 30:
            raise ValueError(f"{name} debe tener entre 1 y 30 ejercicios.")
        entries = []
        for exercise in exercises:
            if not isinstance(exercise, list) or len(exercise) != 5:
                raise ValueError(f"Revisa los ejercicios de {name}.")
            exercise_name, note, sets, reps, rest = exercise
            if type(sets) is not int or not 1 <= sets <= 99:
                raise ValueError("Las series deben ser un número entre 1 y 99.")
            entries.append([
                routine_text(exercise_name, 160, required=True),
                routine_text(note, 500),
                sets,
                routine_text(reps, 60, required=True),
                routine_text(rest, 60, required=True),
            ])
        item = {"w": weekday, "n": name, "c": name[:3], "t": title, "s": summary, "e": entries}
        if warmup:
            item["calentamiento"] = warmup
        old = previous.get(weekday)
        requested_ids = day.get("idsEjercicios")
        if requested_ids is None:
            old_ids = exercise_ids(old) if old else []
            requested_ids = [old_ids[i] if i < len(old_ids) and entry == old["e"][i] else None
                             for i, entry in enumerate(entries)]
        if not isinstance(requested_ids, list) or len(requested_ids) != len(entries):
            raise ValueError("Revisa los ejercicios de la rutina.")
        item["idsEjercicios"] = []
        for requested_id in requested_ids:
            if requested_id is None:
                exercise_id = uuid.uuid4().hex
            elif (isinstance(requested_id, str) and requested_id in previous_ids
                  and requested_id not in assigned_ids):
                exercise_id = requested_id
            else:
                raise ValueError("Vuelve a abrir la rutina antes de guardar sus ejercicios.")
            assigned_ids.add(exercise_id)
            item["idsEjercicios"].append(exercise_id)
        updated.append(item)
    return {**profile, "objetivo": objective, "cardio": cardio, "dias": updated,
            "revisionRutina": uuid.uuid4().hex}


if not db.execute("SELECT 1 FROM accounts WHERE role='coach'").fetchone():
    admin_password = os.environ.get("LOPEZ_FIT_COACH_PASSWORD")
    if DATABASE_URL and not admin_password:
        raise SystemExit("Configura LOPEZ_FIT_COACH_PASSWORD en el primer arranque.")
    admin_password = admin_password or secrets.token_urlsafe(12)
    if len(admin_password) < 12:
        raise SystemExit("LOPEZ_FIT_COACH_PASSWORD debe tener al menos 12 caracteres.")
    if "LOPEZ_FIT_COACH_PASSWORD" not in os.environ:
        (STATE / "coach-login.txt").write_text("Entrenador01\n" + admin_password + "\n")
    with db.transaction():
        db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
                   ("coach", "Entrenador01", *credentials(admin_password, False), None, None, "coach"))
        for student in json.loads((ROOT / "alumnos-iniciales.json").read_text()):
            db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
                       (student["id"], None, None, None, student["legacy"],
                        json.dumps(student["profile"], ensure_ascii=False), "student"))


owner_password = os.environ.get("LOPEZ_FIT_OWNER_PASSWORD")
if owner_password and not db.execute("SELECT 1 FROM accounts WHERE role='owner'").fetchone():
    if not 12 <= len(owner_password) <= 128:
        raise SystemExit("LOPEZ_FIT_OWNER_PASSWORD debe tener entre 12 y 128 caracteres.")
    with db.transaction():
        db.execute("""INSERT INTO accounts VALUES (?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING""",
                   ("owner", "Programador01", *credentials(owner_password, False), None, None, "owner"))

db.close()


class PushUnavailable(Exception):
    pass


def push_gateway(action, account, *, expect_result=False, **fields):
    payload = json.dumps({"account": account, **fields}).encode()
    request = Request(f"{PUSH_URL}/{action}", data=payload, headers={
        "Authorization": f"Bearer {PUSH_TOKEN}",
        "Content-Type": "application/json",
        "User-Agent": "LopezFit-Notifications/1.0",
    })
    try:
        with urlopen(request, timeout=12 if expect_result else 6) as response:
            if response.status != 200:
                raise PushUnavailable("No se pudieron sincronizar las notificaciones. Inténtalo de nuevo.")
            if expect_result:
                return json.load(response)
    except (URLError, OSError, ValueError):
        raise PushUnavailable("No se pudieron sincronizar las notificaciones. Inténtalo de nuevo.") from None


def pause_existing_notifications():
    if PUSH_CONFIGURED or not PUSH_URL or not PUSH_TOKEN:
        return

    accounts = [row["account"] for row in db.execute("SELECT DISTINCT account FROM notification_devices")]
    db.close()
    if not accounts:
        return

    def pause():
        pending = accounts
        for delay in (0, 3, 10):
            if delay:
                time.sleep(delay)
            failed = []
            for account in pending:
                try:
                    push_gateway("enable", account, enabled=False)
                except PushUnavailable:
                    failed.append(account)
            if not failed:
                return
            pending = failed
        print(f"No se pudieron pausar los avisos de {len(pending)} cuentas.", flush=True)

    threading.Thread(target=pause, daemon=True).start()


def read_push_subscription(value):
    if not isinstance(value, dict) or not isinstance(value.get("keys"), dict):
        raise ValueError("La suscripción a notificaciones no es válida.")
    endpoint = value.get("endpoint")
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        raise ValueError("El servicio de notificaciones no es compatible.")
    address = urlsplit(endpoint)
    host = address.hostname or ""
    if (address.scheme != "https" or address.username or address.password or address.port not in (443, None)
        or not (host in {"fcm.googleapis.com", "android.googleapis.com"}
                or host.endswith((".push.apple.com", ".push.services.mozilla.com", ".notify.windows.com")))):
        raise ValueError("El servicio de notificaciones no es compatible.")
    keys = value["keys"]
    for name, length in (("p256dh", 87), ("auth", 22)):
        if not isinstance(keys.get(name), str) or not re.fullmatch(r"[a-zA-Z0-9_-]{" + str(length) + "}", keys[name]):
            raise ValueError("Las claves de la suscripción no son válidas.")
    device = hashlib.sha256(endpoint.encode()).hexdigest()
    return device, {"endpoint": endpoint, "expirationTime": None, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}}


class Handler(BaseHTTPRequestHandler):
    def handle_one_request(self):
        try:
            super().handle_one_request()
        finally:
            db.close()

    def reply(self, status, value, cookie=None):
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        if cookie is not None:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            lifetime = YEAR if cookie else 0
            self.send_header("Set-Cookie", f"lopez_session={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age={lifetime}{secure}")
        self.end_headers()
        self.wfile.write(data)

    def account(self):
        cookies = SimpleCookie(self.headers.get("Cookie", ""))
        token = cookies.get("lopez_session")
        if not token:
            return None, None
        digest = hashlib.sha256(token.value.encode()).hexdigest()
        row = db.execute("""SELECT accounts.* FROM accounts JOIN sessions ON accounts.id=sessions.account
                            WHERE sessions.token=? AND sessions.expires>?
                            AND NOT EXISTS (SELECT 1 FROM disabled_athletes WHERE account=accounts.id)
                            AND NOT EXISTS (SELECT 1 FROM disabled_coaches WHERE account=accounts.id)
                         """, (digest, int(time.time()))).fetchone()
        return row, digest

    def current(self, row):
        return {"id": row["id"], "role": row["role"],
                "username": row["username"],
                "profile": json.loads(row["profile"]) if row["profile"] else None}

    def session_info(self, row):
        info = self.current(row)
        if row["role"] == "student":
            identity = self.athlete_identity(row["id"])
            info["photo_revision"] = identity["revision"]
            info["full_name"] = identity["full_name"] or info["profile"]["corto"]
            info["schedule"] = self.training_schedule(row["id"])["slots"]
            info["billing"] = self.billing_info(row["id"])
            completed = db.execute("SELECT 1 FROM athlete_onboarding WHERE account=?", (row["id"],)).fetchone()
            info["first_access"] = completed is None
        if row["role"] in {"student", "coach"}:
            info["push_public_key"] = PUSH_KEY if PUSH_CONFIGURED else None
        if row["role"] in STAFF_ROLES:
            info["display_name"] = self.staff_name(row)
        return info

    def students(self):
        week = monday_for(today()).isoformat()
        rows = db.execute("""SELECT accounts.*, student_details.full_name, body_weights.weight AS weekly_weight,
                                    profile_photos.revision AS photo_revision,
                                    disabled_athletes.account AS disabled_account,
                                    athlete_billing.pending AS payment_pending, athlete_billing.due_date AS payment_due
                             FROM accounts
                             LEFT JOIN student_details ON student_details.account=accounts.id
                             LEFT JOIN body_weights ON body_weights.account=accounts.id AND body_weights.monday=?
                             LEFT JOIN profile_photos ON profile_photos.account=accounts.id
                             LEFT JOIN disabled_athletes ON disabled_athletes.account=accounts.id
                             LEFT JOIN athlete_billing ON athlete_billing.account=accounts.id
                             WHERE role='student' ORDER BY id""", (week,)).fetchall()
        students = [
            {**self.current(row), "full_name": row["full_name"],
             "weekly_weight": measurement(row["weekly_weight"]),
             "photo_revision": row["photo_revision"],
             "enabled": row["disabled_account"] is None,
             "payment_due": row["payment_due"], "payment_pending": bool(row["payment_pending"]),
             "password": cipher.decrypt(row["secret"]).decode() if row["secret"] else None}
            for row in rows
        ]
        return sorted(students, key=lambda student: (student["full_name"] or student["profile"]["corto"]).casefold())

    def coach_dashboard(self):
        current_date = today()
        current = current_date.isoformat()
        week = monday_for(current_date).isoformat()
        start = (current_date - timedelta(days=29)).isoformat()
        athletes = db.execute("""SELECT accounts.id, accounts.profile, slots, review_date, registered_on,
                                        disabled_athletes.account AS disabled
                                 FROM accounts
                                 LEFT JOIN training_schedules ON training_schedules.account=accounts.id
                                 LEFT JOIN athlete_tracking ON athlete_tracking.account=accounts.id
                                 LEFT JOIN athlete_registrations ON athlete_registrations.account=accounts.id
                                 LEFT JOIN disabled_athletes ON disabled_athletes.account=accounts.id
                                 WHERE role='student'""").fetchall()
        weights = defaultdict(list)
        for row in db.execute("""SELECT account, monday, weight FROM (
                                     SELECT account, monday, weight, ROW_NUMBER() OVER (PARTITION BY account ORDER BY monday DESC) AS position
                                     FROM body_weights WHERE monday<=?
                                 ) AS history WHERE position<=6 ORDER BY monday""", (current,)):
            weights[row["account"]].append({"date": row["monday"], "kg": measurement(row["weight"])})

        sessions = defaultdict(set)
        first_days = {}
        for row in db.execute("""SELECT account, MIN(training_date) AS first_day,
                                         CASE WHEN training_date>=? THEN training_date ELSE NULL END AS training_day
                                  FROM exercise_loads WHERE athlete_recorded=1 AND training_date<=?
                                  GROUP BY account, training_day""", (start, current)):
            account, first = row["account"], row["first_day"]
            if row["training_day"]:
                sessions[account].add(row["training_day"])
            first_days[account] = min(first_days.get(account, first), first)

        entries = defaultdict(list)
        for row in db.execute("""SELECT account, exercise, weekday, all_sets FROM exercise_loads
                                  WHERE athlete_recorded=1 AND training_date=?""", (current,)):
            entries[row["account"]].append(row)
        volume = {row["account"]: measurement(row["total"]) for row in db.execute(
            """SELECT account, CAST(SUM(CAST(weight AS BIGINT) * repetitions) AS BIGINT) AS total FROM exercise_loads
               WHERE athlete_recorded=1 AND training_date BETWEEN ? AND ?
               AND weight IS NOT NULL AND repetitions IS NOT NULL GROUP BY account""", (week, current))}

        completed, planned, summaries = set(), set(), {}
        for athlete in athletes:
            account = athlete["id"]
            slots = json.loads(athlete["slots"]) if athlete["slots"] else []
            profile = json.loads(athlete["profile"])
            routine = {day["w"]: {"title": day["t"], "exercises": exercise_ids(day)} for day in profile["dias"]}
            scheduled = {slot["weekday"] for slot in slots} or set(routine)
            attendance = attendance_summary(current_date, first_days.get(account), sessions.get(account, set()), scheduled)
            if athlete["disabled"] is None:
                if weekday(current_date) in scheduled:
                    planned.add(account)
                if entries[account] and workout_progress(entries[account], routine)["percent"] == 100:
                    completed.add(account)
            review = athlete["review_date"]
            history = weights[account]
            summaries[account] = {"weights": history, "weekly_volume": volume.get(account),
                                  "enabled": athlete["disabled"] is None,
                                  "weekly_weight": history[-1]["kg"] if history and history[-1]["date"] == week else None,
                                  "attendance": attendance["percent"], "review_pending": bool(review and review <= current)}
        return {"today": current, "new_this_week": sum(bool(row["registered_on"] and week <= row["registered_on"] <= current)
                                                      for row in athletes),
                "planned_today": len(planned), "completed_today": len(completed),
                "training_target": len(planned | completed), "athletes": summaries}

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        if path == "/api/health":
            return self.reply(200, {"ready": True})
        if path == "/api/session":
            row, _ = self.account()
            return self.reply(200, self.session_info(row) if row else None)
        if path == "/api/students":
            row, _ = self.account()
            if not row or row["role"] not in STAFF_ROLES:
                return self.reply(403, {"error": "Acceso reservado al entrenador."})
            return self.reply(200, self.students())
        if path == "/api/coach-dashboard":
            row, _ = self.account()
            if not row or row["role"] not in STAFF_ROLES:
                return self.reply(403, {"error": "Acceso reservado al entrenador."})
            return self.reply(200, self.coach_dashboard())
        if path == "/api/coaches":
            row, _ = self.account()
            if not row or row["role"] != "owner":
                return self.reply(403, {"error": "Acceso reservado al administrador."})
            return self.reply(200, self.coaches())
        if path == "/api/coach-notice":
            row, _ = self.account()
            if not row or row["role"] not in STAFF_ROLES:
                return self.reply(403, {"error": "Acceso reservado al entrenador."})
            account = parse_qs(url.query).get("id", [""])[0]
            recipient = db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()
            if not self.can_notify(row, recipient):
                return self.reply(404, {"error": "Cuenta no encontrada."})
            return self.reply(200, {"templates": self.notice_templates(recipient)})
        if path == "/api/billing":
            row, _ = self.account()
            target = parse_qs(url.query).get("id", [""])[0]
            if not row or (row["role"] == "student" and target and target != row["id"]):
                return self.reply(403, {"error": "Tu cuenta no tiene acceso a estos pagos."})
            if row["role"] == "student":
                return self.reply(200, self.billing_info(row["id"]))
            if not self.student_row(target):
                return self.reply(404, {"error": "Atleta no encontrado."})
            return self.reply(200, self.coach_billing(target))
        if path == "/api/routine-templates":
            row, _ = self.account()
            if not row or row["role"] not in STAFF_ROLES:
                return self.reply(403, {"error": "Acceso reservado al entrenador."})
            return self.reply(200, self.routine_templates())
        if path == "/api/training-schedule":
            row, _ = self.account()
            target = parse_qs(url.query).get("id", [""])[0]
            if not row or (row["role"] == "student" and target and target != row["id"]):
                return self.reply(403, {"error": "Tu cuenta no tiene acceso a este horario."})
            if row["role"] == "student":
                return self.reply(200, {"slots": self.training_schedule(row["id"])["slots"]})
            if not self.student_row(target):
                return self.reply(404, {"error": "Atleta no encontrado."})
            return self.reply(200, self.training_schedule(target))
        if path == "/api/profile-photo":
            row, _ = self.account()
            target = parse_qs(url.query).get("id", [""])[0]
            if not row or (row["role"] not in STAFF_ROLES and target != row["id"]):
                return self.reply(403, {"error": "Tu cuenta no tiene acceso a esta foto."})
            return self.profile_photo(target)
        if path == "/api/athlete-profile":
            row, _ = self.account()
            target = parse_qs(url.query).get("id", [""])[0]
            if not row or row["role"] != "student" or target not in {"", row["id"]}:
                return self.reply(403, {"error": "Tu cuenta no tiene acceso a este perfil."})
            return self.reply(200, self.athlete_profile(row))
        if path == "/api/athlete-stats":
            row, _ = self.account()
            target = parse_qs(url.query).get("id", [""])[0]
            if not row or (row["role"] not in STAFF_ROLES and (row["role"] != "student" or target not in {"", row["id"]})):
                return self.reply(403, {"error": "Tu cuenta no tiene acceso a estas estadísticas."})
            athlete = self.student_row(row["id"] if row["role"] == "student" else target)
            if not athlete:
                return self.reply(404, {"error": "Atleta no encontrado."})
            return self.reply(200, self.athlete_statistics(athlete))
        if path in {"/api/student-record", "/api/student-history", "/api/training-loads", "/api/coach-training-loads"}:
            row, _ = self.account()
            allowed_roles = {"student"} if path == "/api/training-loads" else STAFF_ROLES
            if not row or row["role"] not in allowed_roles:
                return self.reply(403, {"error": "Tu cuenta no tiene acceso a estos datos."})
            if path == "/api/training-loads":
                return self.reply(200, self.training_loads(row))
            query = parse_qs(url.query)
            account = query.get("id", [""])[0]
            student = self.student_row(account)
            if not student:
                return self.reply(404, {"error": "Atleta no encontrado."})
            if path == "/api/student-record":
                return self.reply(200, self.student_record(account))
            if path == "/api/coach-training-loads":
                try:
                    day = coach_training_date(query.get("date", [today().isoformat()])[0])
                except ValueError as error:
                    return self.reply(400, {"error": str(error)})
                return self.reply(200, self.coach_training_loads(student, day))
            try:
                offset = int(query.get("offset", ["0"])[0])
                if not 0 <= offset <= 2_147_483_647:
                    raise ValueError
            except ValueError:
                return self.reply(400, {"error": "Página de historial inválida."})
            exercise = query.get("exercise", [""])[0]
            if len(exercise) > 160 or "\x00" in exercise:
                return self.reply(400, {"error": "Selecciona un ejercicio válido."})
            return self.reply(200, self.student_history(account, offset, exercise))
        files = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/cargando.html": ("cargando.html", "text/html; charset=utf-8"),
            "/coach.css": ("coach.css", "text/css; charset=utf-8"),
            "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
            "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
            **{f"/uniformes/{name}.webp": (f"uniformes/{name}.webp", "image/webp")
               for name in ("tirantes", "manga-corta", "sudadera")},
            **{f"/icon-{size}.png": (f"icon-{size}.png", "image/png") for size in (180,192,512)},
        }
        if path not in files:
            return self.send_error(404)
        name, kind = files[path]
        data = (ROOT / "public" / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-cache")
        if path in {"/", "/cargando.html"}:
            self.send_header("X-Lopez-Fit-Page", "app" if path == "/" else "loading")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        try:
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "Formato no admitido."})
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 1_048_576:
                return self.reply(400, {"error": "Solicitud inválida."})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            return self.reply(400, {"error": "Solicitud inválida."})
        path = urlsplit(self.path).path
        if path == "/api/login":
            return self.login(data)
        row, digest = self.account()
        if path == "/api/logout":
            if row and row["role"] in {"student", "coach"}:
                self.logout_notifications(row["id"], digest)
            with db.transaction():
                db.execute("DELETE FROM sessions WHERE token=?", (digest,))
            return self.reply(200, {}, "")
        if path.startswith("/api/notifications/"):
            action = path.removeprefix("/api/notifications/")
            if not row or (row["role"] != "student" and not (row["role"] == "coach" and action in {"subscribe", "unsubscribe"})):
                return self.reply(403, {"error": "Tu cuenta no tiene acceso a esta acción."})
            return self.notification_action(action, row, digest, data)
        if path == "/api/onboarding":
            if not row or row["role"] != "student":
                return self.reply(403, {"error": "Solo el atleta puede preparar su cuenta."})
            return self.complete_onboarding(row["id"], digest, data)
        if path == "/api/profile-photo":
            if not row or row["role"] != "student":
                return self.reply(403, {"error": "Solo el atleta puede cambiar su foto de perfil."})
            return self.save_profile_photo(row["id"], data)
        if path == "/api/athlete-profile":
            if not row or row["role"] != "student" or data.get("id", row["id"]) != row["id"]:
                return self.reply(403, {"error": "Solo puedes editar tu propio perfil."})
            return self.save_athlete_profile(row["id"], digest, data)
        if path == "/api/training-load":
            if not row or row["role"] != "student":
                return self.reply(403, {"error": "Solo el atleta puede registrar sus ejercicios."})
            return self.save_training_load(row, data)
        coach_actions = {
            "/api/students": self.save_student,
            "/api/coach-notice": lambda values: self.send_coach_notice(row, values),
            "/api/student-record": self.save_student_record,
            "/api/athlete-tracking": self.save_athlete_tracking,
            "/api/body-weight": self.save_body_weight,
            "/api/coach-training-loads": self.save_coach_training_loads,
            "/api/routine": self.save_routine,
            "/api/routine-templates": self.save_routine_template,
            "/api/training-schedule": self.save_training_schedule,
            "/api/billing": self.save_billing,
            "/api/payments": self.record_payment,
            "/api/athlete-access": self.set_athlete_access,
            "/api/remove-athlete": self.remove_athlete,
            "/api/coach-account": lambda values: self.save_coach_account(row, values),
        }
        owner_actions = {"/api/coaches": self.save_managed_coach, "/api/coach-access": self.set_coach_access}
        if path in owner_actions:
            if not row or row["role"] != "owner":
                return self.reply(403, {"error": "Acceso reservado al administrador."})
            try:
                return owner_actions[path](data)
            except PushUnavailable as error:
                return self.reply(503, {"error": str(error)})
        if path in coach_actions:
            if not row or row["role"] not in STAFF_ROLES:
                return self.reply(403, {"error": "Acceso reservado al entrenador."})
            try:
                return coach_actions[path](data)
            except PushUnavailable as error:
                return self.reply(503, {"error": str(error)})
        return self.reply(404, {"error": "Página no encontrada."})

    def attempts_limited(self, address):
        now = time.monotonic()
        for address, attempts in list(failed_logins.items()):
            while attempts and attempts[0] <= now - 60:
                attempts.popleft()
            if not attempts:
                del failed_logins[address]
        return len(failed_logins.get(address, ())) >= 20

    def login(self, data):
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        if not username or not password or len(username)>64 or len(password)>128:
            return self.reply(401, {"error": "Usuario o clave incorrectos."})
        address = self.client_address[0]
        if self.attempts_limited(address):
            return self.reply(429, {"error": "Demasiados intentos. Espera un minuto."})
        row = db.execute("SELECT * FROM accounts WHERE LOWER(username)=LOWER(?)", (username,)).fetchone()
        if row:
            valid = password_matches(password, row["verifier"])
        else:
            row = db.execute("SELECT * FROM accounts WHERE legacy=?",
                             (legacy_hash(username.lower() + "|" + password),)).fetchone()
            valid = bool(row)
        if not valid:
            failed_logins[address].append(time.monotonic())
            return self.reply(401, {"error": "Usuario o clave incorrectos."})
        token = secrets.token_urlsafe(32)
        with db.transaction():
            locked = self.lock_account(row["id"])
            if not locked or locked["verifier"] != row["verifier"] or locked["legacy"] != row["legacy"]:
                return self.reply(401, {"error": "La cuenta cambió. Vuelve a iniciar sesión."})
            if self.access_disabled(row):
                contact = "tu entrenador" if row["role"] == "student" else "el administrador"
                return self.reply(403, {"error": f"Tu cuenta está desactivada. Contacta con {contact}."})
            row = locked
            if row["legacy"]:
                db.execute("UPDATE accounts SET username=?, secret=?, verifier=?, legacy=NULL WHERE id=?",
                           (username, *credentials(password), row["id"]))
                row = db.execute("SELECT * FROM accounts WHERE id=?", (row["id"],)).fetchone()
            db.execute("DELETE FROM sessions WHERE expires<=?", (int(time.time()),))
            db.execute("INSERT INTO sessions VALUES (?,?,?)",
                       (hashlib.sha256(token.encode()).hexdigest(), row["id"], int(time.time())+YEAR))
        return self.reply(200, self.session_info(row), token)

    def save_coach_account(self, coach, data):
        username = data.get("username")
        current_password = data.get("currentPassword")
        new_password = data.get("newPassword", "")
        if not isinstance(username, str) or not 1 <= len(username.strip()) <= 64 or "\x00" in username:
            return self.reply(400, {"error": "Introduce un usuario válido (hasta 64 caracteres)."})
        username = username.strip()
        if not isinstance(new_password, str) or (new_password and not 12 <= len(new_password) <= 128):
            return self.reply(400, {"error": "La clave nueva debe tener entre 12 y 128 caracteres."})
        if not isinstance(current_password, str) or not 1 <= len(current_password) <= 128:
            return self.reply(400, {"error": "Introduce tu clave actual."})
        address = self.client_address[0]
        if self.attempts_limited(address):
            return self.reply(429, {"error": "Demasiados intentos. Espera un minuto."})
        if not password_matches(current_password, coach["verifier"]):
            failed_logins[address].append(time.monotonic())
            return self.reply(400, {"error": "La clave actual es incorrecta."})
        if username == coach["username"] and not new_password:
            return self.reply(400, {"error": "Cambia el usuario o escribe una clave nueva."})

        new_verifier = verifier(new_password or current_password)
        try:
            with db.transaction():
                result = db.execute(
                    "UPDATE accounts SET username=?, verifier=? WHERE id=? AND verifier=?",
                    (username, new_verifier, coach["id"], coach["verifier"]),
                )
                if result.rowcount == 0:
                    return self.reply(409, {"error": "La cuenta ya cambió. Vuelve a iniciar sesión."})
                self.revoke_staff_sessions(coach["id"])
        except integrity_error:
            return self.reply(409, {"error": "Ese usuario ya existe."})
        return self.reply(200, {"username": username}, "")

    def coaches(self):
        rows = db.execute("""SELECT accounts.id, accounts.username, accounts.profile,
                                    disabled_coaches.account AS disabled
                             FROM accounts LEFT JOIN disabled_coaches ON disabled_coaches.account=accounts.id
                             WHERE role='coach' ORDER BY LOWER(accounts.username), accounts.id""").fetchall()
        return [{"id": row["id"], "username": row["username"], "name": self.staff_name(row),
                 "enabled": row["disabled"] is None} for row in rows]

    def staff_name(self, row):
        profile = json.loads(row["profile"]) if row["profile"] else {}
        return profile.get("corto") or row["username"]

    def access_disabled(self, row):
        if row["role"] not in {"coach", "student"}:
            return False
        table = "disabled_coaches" if row["role"] == "coach" else "disabled_athletes"
        return db.execute(f"SELECT 1 FROM {table} WHERE account=?", (row["id"],)).fetchone() is not None

    def revoke_staff_sessions(self, account):
        if self.has_notification_devices(account):
            push_gateway("purge", account)
        db.execute("DELETE FROM notification_devices WHERE account=?", (account,))
        db.execute("DELETE FROM sessions WHERE account=?", (account,))

    def save_managed_coach(self, data):
        account = data.get("id", "")
        username, name, password = data.get("username"), data.get("name"), data.get("password", "")
        if not isinstance(account, str) or (account and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", account)):
            return self.reply(400, {"error": "Elige un entrenador."})
        if (not isinstance(username, str) or not 1 <= len(username.strip()) <= 64
                or any(ord(char) < 32 for char in username)
                or not isinstance(name, str) or not 1 <= len(name.strip()) <= 100 or "\x00" in name):
            return self.reply(400, {"error": "Revisa el nombre y el usuario del entrenador."})
        if not isinstance(password, str) or ((password or not account) and not 12 <= len(password) <= 128):
            return self.reply(400, {"error": "La clave debe tener entre 12 y 128 caracteres."})
        username = username.strip()
        profile = json.dumps({"corto": name.strip()}, ensure_ascii=False)
        try:
            with db.transaction():
                if account:
                    coach = self.lock_account(account)
                    if not coach or coach["role"] != "coach":
                        return self.reply(404, {"error": "Entrenador no encontrado."})
                    db.execute("UPDATE accounts SET username=?, profile=?, verifier=? WHERE id=?",
                               (username, profile, verifier(password) if password else coach["verifier"], account))
                    if password or username != coach["username"]:
                        self.revoke_staff_sessions(account)
                else:
                    db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
                               (uuid.uuid4().hex, username, *credentials(password, False), None, profile, "coach"))
        except integrity_error:
            return self.reply(409, {"error": "Ese usuario ya existe."})
        return self.reply(200, self.coaches())

    def set_coach_access(self, data):
        account, enabled = data.get("id"), data.get("enabled")
        if not isinstance(account, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", account) or type(enabled) is not bool:
            return self.reply(400, {"error": "Revisa el entrenador y el estado de acceso."})
        with db.transaction():
            coach = self.lock_account(account)
            if not coach or coach["role"] != "coach":
                return self.reply(404, {"error": "Entrenador no encontrado."})
            if enabled:
                db.execute("DELETE FROM disabled_coaches WHERE account=?", (account,))
            else:
                db.execute("INSERT INTO disabled_coaches (account) VALUES (?) ON CONFLICT (account) DO NOTHING", (account,))
                self.revoke_staff_sessions(account)
        return self.reply(200, self.coaches())

    def routine_templates(self):
        rows = db.execute("SELECT id, name, profile FROM routine_templates ORDER BY LOWER(name), id").fetchall()
        return [{"id": row["id"], "name": row["name"], "profile": json.loads(row["profile"])} for row in rows]

    def template_row(self, template_id):
        if not isinstance(template_id, str) or not re.fullmatch(r"[a-f0-9]{32}", template_id):
            return None
        return db.execute("SELECT id, name, profile FROM routine_templates WHERE id=?", (template_id,)).fetchone()

    def save_routine_template(self, data):
        template_id = data.get("id")
        existing = self.template_row(template_id)
        if template_id and not existing:
            return self.reply(404, {"error": "Rutina guardada no encontrada."})
        profile = json.loads(existing["profile"]) if existing else {"dias": []}
        conflict = {"error": "La rutina cambió en otra sesión. Vuelve a abrir el editor."}
        if data.get("revision") != profile.get("revisionRutina"):
            return self.reply(409, conflict)
        try:
            name = routine_text(data.get("name"), 100, required=True)
            profile = update_routine(profile, data)
            if not profile["dias"]:
                raise ValueError("Añade al menos un día con ejercicios.")
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        with db.transaction():
            if existing:
                saved = db.execute("UPDATE routine_templates SET name=?, profile=? WHERE id=? AND profile=?",
                                   (name, json.dumps(profile), existing["id"], existing["profile"]))
                if not saved.rowcount:
                    return self.reply(409, conflict)
            else:
                db.execute("INSERT INTO routine_templates (id,name,profile) VALUES (?,?,?)",
                           (uuid.uuid4().hex, name, json.dumps(profile)))
        return self.reply(200, self.routine_templates())

    def apply_routine_template(self, profile, template_id, template_revision=None):
        template = self.template_row(template_id)
        if not template:
            raise ValueError("La rutina guardada ya no está disponible.")
        source = json.loads(template["profile"])
        if source.get("revisionRutina") != template_revision:
            raise ValueError("La rutina guardada cambió. Vuelve a abrir su ficha.")
        days = [{**day, "idsEjercicios": None, "calentamiento": day.get("calentamiento", "")}
                for day in source["dias"]]
        return update_routine(profile, {**source, "dias": days})

    def save_routine(self, data):
        account_id = data.get("id")
        student = self.student_row(account_id)
        if not student:
            return self.reply(404, {"error": "Atleta no encontrado."})
        profile = json.loads(student["profile"])
        conflict = {"error": "La rutina cambió en otra sesión. Vuelve a abrir el editor."}
        if data.get("revision") != profile.get("revisionRutina"):
            return self.reply(409, conflict)
        try:
            if data.get("templateId"):
                if profile["dias"] and data.get("replace") is not True:
                    return self.reply(409, {"error": "Confirma que quieres sustituir la rutina actual."})
                profile = self.apply_routine_template(profile, data["templateId"], data.get("templateRevision"))
            else:
                profile = update_routine(profile, data)
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        with db.transaction():
            updated = db.execute("UPDATE accounts SET profile=? WHERE id=? AND profile=?",
                                 (json.dumps(profile), account_id, student["profile"]))
        if updated.rowcount == 0:
            return self.reply(409, conflict)
        return self.reply(200, profile)

    def training_schedule(self, account):
        schedule = db.execute("SELECT slots, revision FROM training_schedules WHERE account=?", (account,)).fetchone()
        if not schedule:
            return {"slots": [], "revision": None}
        return {"slots": json.loads(schedule["slots"]), "revision": schedule["revision"]}

    def save_training_schedule(self, data):
        athlete = self.student_row(data.get("id"))
        if not athlete:
            return self.reply(404, {"error": "Atleta no encontrado."})
        slots = data.get("slots")
        revision = data.get("revision")
        if not isinstance(slots, list) or len(slots) > 100 or (
            revision is not None and (not isinstance(revision, str) or len(revision) != 32)
        ):
            return self.reply(400, {"error": "Revisa los datos del horario."})
        normalized = []
        seen = set()
        clock = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
        for slot in slots:
            if not isinstance(slot, dict):
                return self.reply(400, {"error": "Revisa las sesiones del horario."})
            day, start, end = slot.get("weekday"), slot.get("start"), slot.get("end", "")
            if type(day) is not int or day not in range(7):
                return self.reply(400, {"error": "Selecciona un día de la semana."})
            if not isinstance(start, str) or not clock.fullmatch(start) or not isinstance(end, str) or (
                end and (not clock.fullmatch(end) or end <= start)
            ):
                return self.reply(400, {"error": f"Revisa las horas del {WEEKDAYS[day].lower()}. La hora de fin debe ser posterior al inicio."})
            if (day, start) in seen:
                return self.reply(400, {"error": "Hay dos sesiones que empiezan el mismo día a la misma hora."})
            seen.add((day, start))
            normalized.append({"weekday": day, "start": start, "end": end})
        normalized.sort(key=lambda slot: ((slot["weekday"] - 1) % 7, slot["start"]))

        account = athlete["id"]
        new_revision = uuid.uuid4().hex
        stored = json.dumps(normalized)
        with db.transaction():
            if not self.lock_account(account):
                return self.reply(404, {"error": "Atleta no encontrado."})
            if revision is None:
                saved = db.execute("""INSERT INTO training_schedules (account, slots, revision) VALUES (?,?,?)
                                      ON CONFLICT (account) DO NOTHING""", (account, stored, new_revision))
            else:
                saved = db.execute("""UPDATE training_schedules SET slots=?, revision=?
                                      WHERE account=? AND revision=?""", (stored, new_revision, account, revision))
            if not saved.rowcount:
                return self.reply(409, {"error": "El horario cambió en otra sesión. Cierra y vuelve a abrir el editor."})
            if self.has_notification_devices(account):
                push_gateway("schedule", account, slots=normalized)
        return self.reply(200, {"slots": normalized, "revision": new_revision})

    def profile_photo(self, account):
        if not isinstance(account, str) or not 1 <= len(account) <= 64 or "\x00" in account:
            return self.reply(404, {"error": "Foto no encontrada."})
        row = db.execute("SELECT jpeg FROM profile_photos WHERE account=?", (account,)).fetchone()
        if not row:
            return self.reply(404, {"error": "Foto no encontrada."})
        jpeg = row["jpeg"]
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(jpeg)))
        self.end_headers()
        self.wfile.write(jpeg)

    def photo_bytes(self, encoded):
        if not isinstance(encoded, str) or len(encoded) > 400_000:
            raise ValueError("La imagen es demasiado grande.")
        try:
            raw = base64.b64decode(encoded, validate=True)
            with Image.open(BytesIO(raw), formats=["JPEG"]) as source:
                if max(source.size) > 1024:
                    raise ValueError
                photo = ImageOps.fit(source.convert("RGB"), (512, 512))
                output = BytesIO()
                photo.save(output, format="JPEG", quality=86, optimize=True)
        except (ValueError, binascii.Error, OSError, Image.DecompressionBombError):
            raise ValueError("No se pudo leer la foto. Elige otra imagen.") from None
        return output.getvalue()

    def store_profile_photo(self, account, photo):
        revision = uuid.uuid4().hex
        db.execute("""INSERT INTO profile_photos (account, jpeg, revision) VALUES (?,?,?)
                      ON CONFLICT (account) DO UPDATE SET jpeg=excluded.jpeg, revision=excluded.revision""",
                   (account, photo, revision))
        return revision

    def save_profile_photo(self, account, data):
        if "jpeg" not in data:
            return self.reply(400, {"error": "Elige una imagen."})
        encoded = data["jpeg"]
        try:
            photo = self.photo_bytes(encoded) if encoded is not None else None
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        with db.transaction():
            if photo is not None:
                revision = self.store_profile_photo(account, photo)
            else:
                db.execute("DELETE FROM profile_photos WHERE account=?", (account,))
                revision = None
        return self.reply(200, {"photo_revision": revision})

    def athlete_identity(self, account):
        return db.execute("""SELECT full_name, revision FROM accounts
                             LEFT JOIN student_details ON student_details.account=accounts.id
                             LEFT JOIN profile_photos ON profile_photos.account=accounts.id WHERE accounts.id=?""",
                          (account,)).fetchone() or {"full_name": None, "revision": None}

    def athlete_preferences(self, account):
        row = db.execute("SELECT * FROM athlete_preferences WHERE account=?", (account,)).fetchone()
        return row or {"birth_date": None, "personal_objective": None, "username_changed": 0}

    def athlete_contact(self, account, profile):
        return db.execute("SELECT full_name, email, phone, height FROM student_details WHERE account=?", (account,)).fetchone() or {
            "full_name": profile["corto"], "email": "", "phone": "", "height": None}

    def store_student_contact(self, account, fields):
        db.execute("""INSERT INTO student_details (account, full_name, email, phone, height)
                      VALUES (?,?,?,?,?) ON CONFLICT (account) DO UPDATE SET
                      full_name=excluded.full_name, email=excluded.email,
                      phone=excluded.phone, height=excluded.height""",
                   (account, fields["full_name"], fields["email"], fields["phone"], fields["height"]))

    def athlete_profile(self, athlete):
        account = athlete["id"]
        profile = json.loads(athlete["profile"])
        contact = self.athlete_contact(account, profile)
        preferences = self.athlete_preferences(account)
        revision = self.athlete_identity(account)["revision"]
        current_date = today().isoformat()
        weight = db.execute("SELECT weight FROM body_weights WHERE account=? AND monday<=? ORDER BY monday DESC LIMIT 1",
                            (account, current_date)).fetchone()
        return {**dict(contact), "height": measurement(contact["height"]),
                "username": athlete["username"], "username_available": not preferences["username_changed"],
                "birth_date": preferences["birth_date"], "personal_objective": preferences["personal_objective"],
                "objective": profile["objetivo"], "weight": measurement(weight["weight"]) if weight else None,
                "photo_revision": revision, "today": current_date}

    def verify_athlete_credentials(self, row, current_password):
        if not isinstance(current_password, str) or not 1 <= len(current_password) <= 128:
            return 400, {"error": "Introduce tu clave actual para confirmar el cambio."}
        address = self.client_address[0]
        if self.attempts_limited(address):
            return 429, {"error": "Demasiados intentos. Espera un minuto."}
        if not password_matches(current_password, row["verifier"]):
            failed_logins[address].append(time.monotonic())
            return 400, {"error": "La clave actual es incorrecta."}
        return None

    def save_athlete_profile(self, account, digest, data):
        username = data.get("username")
        new_password = data.get("newPassword", "")
        current_password = data.get("currentPassword", "")
        if "username" in data and (not isinstance(username, str) or not 1 <= len(username.strip()) <= 64
                                   or any(ord(char) < 32 for char in username)):
            return self.reply(400, {"error": "Introduce un usuario válido (hasta 64 caracteres)."})
        if not isinstance(new_password, str) or (new_password and not 4 <= len(new_password) <= 128):
            return self.reply(400, {"error": "La clave nueva debe tener entre 4 y 128 caracteres."})
        try:
            encoded = data.get("jpeg")
            photo = self.photo_bytes(encoded) if encoded is not None else None
            update_birth = "birth_date" in data
            birth_date = data.get("birth_date")
            if update_birth and birth_date not in (None, ""):
                try:
                    birth = date.fromisoformat(birth_date)
                    if birth.isoformat() != birth_date or not date(1900, 1, 1) <= birth <= today():
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError("Introduce una fecha de nacimiento válida.") from None
            update_goal = "personal_objective" in data
            objective = routine_text(data["personal_objective"], 180) if update_goal else None
            with db.transaction():
                row = self.lock_account(account)
                if not row or not self.account()[0]:
                    return self.reply(403, {"error": "Tu sesión ya no está activa."})
                preferences = self.athlete_preferences(account)
                username = username.strip() if username is not None else row["username"]
                changing_username = username != row["username"]
                if changing_username and preferences["username_changed"]:
                    return self.reply(409, {"error": "Ya utilizaste tu cambio de nombre de usuario."})
                if changing_username or new_password:
                    failure = self.verify_athlete_credentials(row, current_password)
                    if failure:
                        return self.reply(*failure)
                if data.keys() & {"full_name", "email", "phone", "height"}:
                    contact = student_contact(data, self.athlete_contact(account, json.loads(row["profile"])))
                    self.store_student_contact(account, contact)
                if update_birth or update_goal or changing_username:
                    db.execute("""INSERT INTO athlete_preferences (account, birth_date, personal_objective, username_changed)
                                  VALUES (?,?,?,?) ON CONFLICT (account) DO UPDATE SET birth_date=excluded.birth_date,
                                  personal_objective=excluded.personal_objective, username_changed=excluded.username_changed""",
                               (account, (birth_date or None) if update_birth else preferences["birth_date"],
                                (objective or None) if update_goal else preferences["personal_objective"],
                                int(changing_username or preferences["username_changed"])))
                if changing_username or new_password:
                    db.execute("UPDATE accounts SET username=?, secret=?, verifier=? WHERE id=?",
                               (username, *credentials(new_password or current_password), account))
                    db.execute("DELETE FROM sessions WHERE account=? AND token<>?", (account, digest))
                if photo is not None:
                    self.store_profile_photo(account, photo)
                elif "jpeg" in data:
                    db.execute("DELETE FROM profile_photos WHERE account=?", (account,))
                row = db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        except integrity_error:
            return self.reply(409, {"error": "Ese usuario ya existe."})
        return self.reply(200, self.athlete_profile(row))

    def complete_onboarding(self, account, digest, data):
        username = data.get("username")
        new_password = data.get("newPassword", "")
        current_password = data.get("currentPassword", "")
        if username is not None and (not isinstance(username, str) or not 1 <= len(username.strip()) <= 64
                                     or any(ord(char) < 32 for char in username)):
            return self.reply(400, {"error": "Introduce un usuario válido (hasta 64 caracteres)."})
        if not isinstance(new_password, str) or (new_password and not 4 <= len(new_password) <= 128):
            return self.reply(400, {"error": "La clave nueva debe tener entre 4 y 128 caracteres."})
        try:
            photo = self.photo_bytes(data["jpeg"]) if data.get("jpeg") is not None else None
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        try:
            with db.transaction():
                row = self.lock_account(account)
                if not row or not self.account()[0]:
                    return self.reply(403, {"error": "Tu sesión ya no está activa."})
                if db.execute("SELECT 1 FROM athlete_onboarding WHERE account=?", (account,)).fetchone():
                    return self.reply(200, self.session_info(row))
                username = username.strip() if username is not None else row["username"]
                changing_username = username != row["username"]
                if changing_username and self.athlete_preferences(account)["username_changed"]:
                    return self.reply(409, {"error": "Ya utilizaste tu cambio de nombre de usuario."})
                if changing_username or new_password:
                    failure = self.verify_athlete_credentials(row, current_password)
                    if failure:
                        return self.reply(*failure)
                    db.execute("UPDATE accounts SET username=?, secret=?, verifier=? WHERE id=?",
                               (username, *credentials(new_password or current_password), account))
                    db.execute("DELETE FROM sessions WHERE account=? AND token<>?", (account, digest))
                if changing_username:
                    db.execute("""INSERT INTO athlete_preferences (account, username_changed) VALUES (?,1)
                                  ON CONFLICT (account) DO UPDATE SET username_changed=1""", (account,))
                if photo is not None:
                    self.store_profile_photo(account, photo)
                db.execute("INSERT INTO athlete_onboarding (account) VALUES (?)", (account,))
                row = db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()
        except integrity_error:
            return self.reply(409, {"error": "Ese usuario ya existe."})
        return self.reply(200, self.session_info(row))

    def has_notification_devices(self, account):
        return PUSH_CONFIGURED and db.execute("SELECT 1 FROM notification_devices WHERE account=? LIMIT 1",
                                              (account,)).fetchone() is not None

    def can_notify(self, sender, recipient):
        return recipient and (recipient["role"] == "student" or
                              (sender["role"] == "owner" and recipient["role"] == "coach"))

    def notice_templates(self, recipient):
        account = recipient["id"]
        if recipient["role"] == "coach":
            name = self.staff_name(recipient)
            return {"coach": {"title": "Aviso del administrador", "body": f"Hola, {name}. Cuando puedas, revisa tu panel de López Fit."}}
        details = db.execute("SELECT full_name FROM student_details WHERE account=?", (account,)).fetchone()
        name = details["full_name"] if details and details["full_name"] else json.loads(recipient["profile"])["corto"]
        payment = db.execute("SELECT due_date FROM athlete_billing WHERE account=? AND pending=1", (account,)).fetchone()
        templates = {}
        if payment:
            due = date.fromisoformat(payment["due_date"]).strftime("%d/%m/%Y")
            templates["payment"] = {"title": "Aviso de pago", "body": f"Hola, {name}. Tienes un pago pendiente en López Fit con fecha del {due}."}
        templates["training"] = {"title": "Recordatorio de entrenamiento",
                                 "body": f"Hola, {name}. Acuérdate de tu entrenamiento. ¡Te espero a tu hora!"}
        templates["progress"] = {"title": "Seguimiento de tu rutina",
                                 "body": f"Hola, {name}. Cuando termines tu entrenamiento, guarda tus pesos y repeticiones en López Fit. ¡Vamos!"}
        return templates

    def send_coach_notice(self, sender, data):
        account, request = data.get("id"), data.get("request")
        template, body = data.get("template"), data.get("body")
        if not isinstance(account, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", account):
            return self.reply(400, {"error": "Elige un destinatario."})
        if not isinstance(request, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", request):
            return self.reply(400, {"error": "Vuelve a preparar el aviso."})
        if not isinstance(template, str) or not isinstance(body, str) or not 1 <= len(body.strip()) <= 500 or "\x00" in body:
            return self.reply(400, {"error": "Escribe un mensaje de 1 a 500 caracteres."})
        if not PUSH_CONFIGURED:
            return self.reply(503, {"error": "Las notificaciones todavía no están configuradas."})
        body = body.strip()
        with db.transaction():
            recipient = self.lock_account(account)
            if not self.can_notify(sender, recipient):
                return self.reply(404, {"error": "Cuenta no encontrada."})
            if self.access_disabled(recipient):
                return self.reply(409, {"error": "La cuenta del destinatario está desactivada."})
            if template == "custom":
                title = "Mensaje del administrador" if recipient["role"] == "coach" else "Mensaje de tu entrenador"
            else:
                selected = self.notice_templates(recipient).get(template)
                if not selected or selected["body"] != body:
                    return self.reply(409, {"error": "El aviso cambió. Vuelve a seleccionar la cuenta para revisar el mensaje."})
                title = selected["title"]
            if not self.has_notification_devices(account):
                return self.reply(200, {"devices": 0, "accepted": 0, "uncertain": False})
            result = push_gateway("coach-notice", account, expect_result=True, request=request, title=title, body=body)
        if (not isinstance(result, dict) or type(result.get("devices")) is not int
                or type(result.get("accepted")) is not int or type(result.get("uncertain")) is not bool
                or not 0 <= result["accepted"] <= result["devices"]):
            raise PushUnavailable("No se pudo confirmar el envío. Inténtalo de nuevo.")
        return self.reply(200, result)

    def logout_notifications(self, account, digest):
        if not PUSH_CONFIGURED:
            return
        try:
            with db.transaction():
                if not self.lock_account(account):
                    return
                devices = db.execute("SELECT device FROM notification_devices WHERE account=? AND session_token=?",
                                     (account, digest)).fetchall()
                for device in devices:
                    push_gateway("unsubscribe", account, device=device["device"])
                db.execute("DELETE FROM notification_devices WHERE account=? AND session_token=?", (account, digest))
        except PushUnavailable:
            self.log_error("Could not remove push subscription during logout")

    def notification_action(self, action, row, digest, data):
        if not PUSH_CONFIGURED:
            return self.reply(503, {"error": "Las notificaciones todavía no están configuradas."})
        account = row["id"]
        received_at = int(time.time() * 1000)
        try:
            with db.transaction():
                if not self.lock_account(account) or not self.account()[0]:
                    return self.reply(403, {"error": "Tu sesión ya no está activa."})
                if action == "subscribe":
                    device, subscription = read_push_subscription(data.get("subscription"))
                    push_gateway("enable", account, enabled=True)
                    slots = self.training_schedule(account)["slots"] if row["role"] == "student" else []
                    push_gateway("subscribe", account, device=device, subscription=subscription,
                                 slots=slots)
                    db.execute("""INSERT INTO notification_devices (account, device, session_token)
                                  VALUES (?,?,?) ON CONFLICT (account, device) DO UPDATE SET
                                  session_token=excluded.session_token""", (account, device, digest))
                    return self.reply(200, {"device": device})
                device = data.get("device")
                if not isinstance(device, str) or not re.fullmatch(r"[a-f0-9]{64}", device):
                    return self.reply(400, {"error": "Activa las notificaciones en este dispositivo."})
                owned = db.execute("""SELECT 1 FROM notification_devices
                                    WHERE account=? AND device=? AND session_token=?""", (account, device, digest)).fetchone()
                if not owned:
                    return self.reply(403, {"error": "Activa de nuevo las notificaciones en este dispositivo."})
                if action == "unsubscribe":
                    push_gateway("unsubscribe", account, device=device)
                    db.execute("DELETE FROM notification_devices WHERE account=? AND device=?", (account, device))
                elif action in {"rest", "cancel-rest"}:
                    timer = data.get("timer")
                    if not isinstance(timer, str) or not re.fullmatch(r"[a-f0-9-]{36}", timer):
                        return self.reply(400, {"error": "Temporizador inválido."})
                    if action == "rest":
                        delay = data.get("delay")
                        if type(delay) is not int or not 1 <= delay <= 120_000:
                            return self.reply(400, {"error": "Tiempo de descanso inválido."})
                        ends_at = received_at + delay
                        client_deadline = data.get("ends_at")
                        if (type(client_deadline) is int and received_at - 1000 <= client_deadline <= ends_at
                                and ends_at - client_deadline <= 5000):
                            ends_at = client_deadline
                        push_gateway(action, account, device=device, timer=timer, delay=delay, ends_at=ends_at)
                    else:
                        push_gateway(action, account, device=device, timer=timer)
                else:
                    return self.reply(404, {"error": "Página no encontrada."})
            return self.reply(200, {})
        except PushUnavailable as error:
            return self.reply(503, {"error": str(error)})
        except ValueError as error:
            return self.reply(400, {"error": str(error)})

    def lock_account(self, account):
        db.execute("UPDATE accounts SET id=id WHERE id=?", (account,))
        return db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()

    def set_athlete_access(self, data):
        athlete = self.student_row(data.get("id"))
        enabled = data.get("enabled")
        if not athlete:
            return self.reply(404, {"error": "Atleta no encontrado."})
        if type(enabled) is not bool:
            return self.reply(400, {"error": "Elige el estado de la cuenta."})
        account = athlete["id"]
        with db.transaction():
            if not self.lock_account(account):
                return self.reply(404, {"error": "Atleta no encontrado."})
            if enabled:
                db.execute("DELETE FROM disabled_athletes WHERE account=?", (account,))
            else:
                db.execute("INSERT INTO disabled_athletes (account) VALUES (?) ON CONFLICT (account) DO NOTHING",
                           (account,))
                db.execute("DELETE FROM sessions WHERE account=?", (account,))
            if self.has_notification_devices(account):
                push_gateway("enable", account, enabled=enabled)
        return self.reply(200, self.students())

    def remove_athlete(self, data):
        athlete = self.student_row(data.get("id"))
        if not athlete:
            return self.reply(404, {"error": "Atleta no encontrado."})
        account = athlete["id"]
        with db.transaction():
            latest = self.lock_account(account)
            if not latest or latest["role"] != "student":
                return self.reply(404, {"error": "Atleta no encontrado."})
            details = db.execute("SELECT full_name FROM student_details WHERE account=?", (account,)).fetchone()
            expected = details["full_name"] if details and details["full_name"] else json.loads(latest["profile"])["corto"]
            if data.get("confirm") != expected:
                return self.reply(400, {"error": "Escribe el nombre del atleta para confirmar."})
            if self.has_notification_devices(account):
                push_gateway("purge", account)
            for table in ("sessions", "student_details", "body_weights", "exercise_loads",
                          "training_schedules", "profile_photos"):
                db.execute(f"DELETE FROM {table} WHERE account=?", (account,))
            db.execute("DELETE FROM accounts WHERE id=? AND role='student'", (account,))
        return self.reply(200, self.students())

    def billing_info(self, account):
        current = db.execute("SELECT plan, label, amount, due_date, pending, revision FROM athlete_billing "
                             "WHERE account=?", (account,)).fetchone()
        history = db.execute("""SELECT label, amount, paid_date, due_date, method FROM athlete_payments
                                WHERE account=? ORDER BY paid_date DESC, id""", (account,)).fetchall()
        return {
            "current": {**dict(current), "pending": bool(current["pending"])} if current else None,
            "history": [dict(row) for row in history],
        }

    def coach_billing(self, account):
        return {
            **self.billing_info(account),
            "today": today().isoformat(),
            "plans": [{"id": key, "label": value[0], "amount": value[1]} for key, value in PAYMENT_PLANS.items()],
        }

    def payment_terms(self, data):
        plan = data.get("plan")
        if not isinstance(plan, str):
            raise ValueError("Elige un plan de pago.")
        if plan == "custom":
            label = routine_text(data.get("label"), 120, required=True)
        elif plan in PAYMENT_PLANS:
            label = PAYMENT_PLANS[plan][0]
        else:
            raise ValueError("Elige un plan de pago.")
        try:
            amount = numeric_measurement(data.get("amount"), Decimal("0.01"), 100000)
        except ValueError:
            raise ValueError("Introduce un importe en euros mayor que cero, con hasta dos decimales.") from None
        return plan, label, amount

    def payment_date(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("Elige una fecha válida.")
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise ValueError("Elige una fecha válida.") from None

    def save_billing(self, data):
        athlete = self.student_row(data.get("id"))
        if not athlete:
            return self.reply(404, {"error": "Atleta no encontrado."})
        try:
            plan, label, amount = self.payment_terms(data)
            due_date = self.payment_date(data.get("dueDate")).isoformat()
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        account = athlete["id"]
        revision = uuid.uuid4().hex
        conflict = {"error": "Este pago cambió en otra sesión. Vuelve a abrir la ficha de pagos."}
        with db.transaction():
            if not self.lock_account(account):
                return self.reply(404, {"error": "Atleta no encontrado."})
            current = db.execute("SELECT revision, due_date, pending FROM athlete_billing WHERE account=?",
                                 (account,)).fetchone()
            if data.get("revision") != (current["revision"] if current else None):
                return self.reply(409, conflict)
            pending = int(current is None or current["due_date"] != due_date or current["pending"])
            db.execute("""INSERT INTO athlete_billing (account, plan, label, amount, due_date, pending, revision)
                          VALUES (?,?,?,?,?,?,?) ON CONFLICT (account) DO UPDATE SET
                          plan=excluded.plan, label=excluded.label, amount=excluded.amount,
                          due_date=excluded.due_date, pending=excluded.pending, revision=excluded.revision""",
                       (account, plan, label, amount, due_date, pending, revision))
        return self.reply(200, self.coach_billing(account))

    def record_payment(self, data):
        athlete = self.student_row(data.get("id"))
        if not athlete:
            return self.reply(404, {"error": "Atleta no encontrado."})
        operation = data.get("operation")
        settle = data.get("settle")
        method = data.get("method")
        if method not in ("cash", "card"):
            return self.reply(400, {"error": "Selecciona efectivo o tarjeta."})
        if not isinstance(operation, str) or not re.fullmatch(r"[0-9a-f-]{36}", operation) or type(settle) is not bool:
            return self.reply(400, {"error": "Revisa los datos del pago."})
        try:
            paid_date = self.payment_date(data.get("paidDate"))
            if paid_date > today():
                raise ValueError("La fecha del pago no puede estar en el futuro.")
            if not settle:
                _, label, amount = self.payment_terms(data)
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        account = athlete["id"]
        with db.transaction():
            if not self.lock_account(account):
                return self.reply(404, {"error": "Atleta no encontrado."})
            existing = db.execute("SELECT account FROM athlete_payments WHERE id=?", (operation,)).fetchone()
            if existing and existing["account"] != account:
                return self.reply(409, {"error": "El registro ya existe."})
            if not existing:
                due_date = None
                if settle:
                    current = db.execute("SELECT label, amount, due_date, revision, pending FROM athlete_billing WHERE account=?",
                                         (account,)).fetchone()
                    if not current or not current["pending"] or current["revision"] != data.get("revision"):
                        return self.reply(409, {"error": "El pago pendiente cambió. Vuelve a abrir la ficha de pagos."})
                    label, amount, due_date = current["label"], current["amount"], current["due_date"]
                    db.execute("UPDATE athlete_billing SET pending=0, revision=? WHERE account=?",
                               (uuid.uuid4().hex, account))
                db.execute("""INSERT INTO athlete_payments (id,account,label,amount,paid_date,due_date,method)
                              VALUES (?,?,?,?,?,?,?)""",
                           (operation, account, label, amount, paid_date.isoformat(), due_date, method))
        return self.reply(200, self.coach_billing(account))

    def student_row(self, account):
        if not isinstance(account, str) or not 1 <= len(account) <= 64 or "\x00" in account:
            return None
        return db.execute("SELECT id, username, profile FROM accounts WHERE id=? AND role='student'", (account,)).fetchone()

    def athlete_tracking(self, account):
        row = db.execute("SELECT goal_weight, review_date FROM athlete_tracking WHERE account=?", (account,)).fetchone()
        return {"goal_kg": measurement(row["goal_weight"]), "review_date": row["review_date"]} if row else {
            "goal_kg": None, "review_date": None}

    def save_athlete_tracking(self, data):
        athlete = self.student_row(data.get("id"))
        if not athlete:
            return self.reply(404, {"error": "Atleta no encontrado."})
        try:
            goal = numeric_measurement(data.get("goal_kg"), 1, 1000, optional=True)
        except ValueError as error:
            return self.reply(400, {"error": f"Meta de peso en kg. {error}"})
        review = data.get("review_date")
        if review not in (None, ""):
            try:
                if date.fromisoformat(review).isoformat() != review:
                    raise ValueError
            except (TypeError, ValueError):
                return self.reply(400, {"error": "Introduce una fecha de revisión válida."})
        account = athlete["id"]
        with db.transaction():
            if not self.lock_account(account):
                return self.reply(404, {"error": "Atleta no encontrado."})
            db.execute("""INSERT INTO athlete_tracking (account, goal_weight, review_date) VALUES (?,?,?)
                          ON CONFLICT (account) DO UPDATE SET goal_weight=excluded.goal_weight,
                          review_date=excluded.review_date""", (account, goal, review or None))
        return self.reply(200, self.student_record(account))

    def athlete_statistics(self, athlete):
        account = athlete["id"]
        profile = json.loads(athlete["profile"])
        current_date = today()
        iso_date = current_date.isoformat()
        profile_display = self.athlete_identity(account)
        weights = db.execute("""SELECT monday, weight FROM body_weights WHERE account=? AND monday<=?
                                ORDER BY monday DESC LIMIT 8""", (account, iso_date)).fetchall()
        dates = db.execute("""SELECT MIN(training_date) AS first_day, MAX(training_date) AS last_day
                              FROM exercise_loads WHERE account=? AND athlete_recorded=1 AND training_date<=?""",
                           (account, iso_date)).fetchone()
        loads = db.execute("""SELECT exercise, training_date, name, weekday, weight, all_sets, repetitions_by_set, athlete_recorded
                              FROM exercise_loads WHERE account=? AND training_date<=?
                              AND (training_date>=? OR training_date=?)""",
                           (account, iso_date, (current_date - timedelta(days=179)).isoformat(), dates["last_day"])).fetchall()
        routine = {day["w"]: {"title": day["t"], "exercises": exercise_ids(day)} for day in profile["dias"]}
        stats = training_stats(current_date, dates["first_day"], loads, self.training_schedule(account)["slots"], routine)
        return {"name": profile_display["full_name"] or profile["corto"], "username": athlete["username"],
                "objective": profile["objetivo"], "photo_revision": profile_display["revision"],
                "today": iso_date, "week": monday_for(current_date).isoformat(),
                "weights": [{"date": item["monday"], "kg": measurement(item["weight"])} for item in reversed(weights)],
                "tracking": self.athlete_tracking(account), **stats}

    def student_record(self, account):
        details = db.execute("SELECT full_name, email, phone, height FROM student_details WHERE account=?",
                             (account,)).fetchone()
        weights = db.execute("SELECT monday, weight FROM body_weights WHERE account=? ORDER BY monday DESC",
                             (account,)).fetchall()
        current_date = today()
        return {
            "details": {**dict(details), "height": measurement(details["height"])} if details else None,
            "weights": [{"monday": item["monday"], "kg": measurement(item["weight"])} for item in weights],
            "tracking": self.athlete_tracking(account),
            "week": monday_for(current_date).isoformat(),
            "today": current_date.isoformat(),
        }

    def save_student_record(self, data):
        account = data.get("id")
        if not self.student_row(account):
            return self.reply(404, {"error": "Atleta no encontrado."})
        try:
            fields = student_contact(data)
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        with db.transaction():
            if not self.lock_account(account):
                return self.reply(404, {"error": "Atleta no encontrado."})
            self.store_student_contact(account, fields)
        return self.reply(200, self.student_record(account))

    def save_body_weight(self, data):
        account = data.get("id")
        if not self.student_row(account):
            return self.reply(404, {"error": "Atleta no encontrado."})
        try:
            monday = date.fromisoformat(data.get("monday", ""))
            if monday.weekday() != 0 or monday > today():
                raise ValueError
        except (TypeError, ValueError):
            return self.reply(400, {"error": "Elige un lunes de esta semana o de una semana anterior."})
        try:
            kg = numeric_measurement(data.get("kg"), 1, 1000)
        except ValueError as error:
            return self.reply(400, {"error": f"Peso corporal en kg. {error}"})
        with db.transaction():
            db.execute("""INSERT INTO body_weights (account, monday, weight) VALUES (?,?,?)
                          ON CONFLICT (account, monday) DO UPDATE SET weight=excluded.weight""",
                       (account, monday.isoformat(), kg))
        return self.reply(200, self.student_record(account))

    def student_history(self, account, offset, exercise=""):
        groups = defaultdict(list)
        if exercise or offset == 0:
            names = db.execute("SELECT DISTINCT name FROM exercise_loads WHERE account=? ORDER BY name", (account,))
            for row in names:
                groups[exercise_name_key(row["name"])].append(row["name"])

        result = {"loads": [], "next": None}
        if not exercise and offset == 0:
            result["exercises"] = sorted((names[0] for names in groups.values()), key=exercise_name_key)

        where, values = "account=?", (account,)
        if exercise:
            matches = groups.get(exercise_name_key(exercise))
            if not matches:
                return {**result, "progress": None}
            where += f" AND name IN ({','.join('?' for _ in matches)})"
            values += tuple(matches)
            if offset == 0:
                result["progress"] = self.exercise_history_progress(where, values)

        rows = db.execute(f"""SELECT exercise, training_date, name, weekday, weight, all_sets, rating,
                                    repetitions, repetitions_by_set, athlete_recorded
                             FROM exercise_loads
                             WHERE {where} ORDER BY training_date DESC, exercise LIMIT ? OFFSET ?""",
                          (*values, HISTORY_PAGE_SIZE + 1, offset)).fetchall()
        result["loads"] = [{**dict(row), "weight": measurement(row["weight"]), **load_details(row)}
                           for row in rows[:HISTORY_PAGE_SIZE]]
        result["next"] = offset + HISTORY_PAGE_SIZE if len(rows) > HISTORY_PAGE_SIZE else None
        return result

    def exercise_history_progress(self, where, values):
        base = f"""SELECT training_date, MAX(weight) AS weight FROM exercise_loads
                   WHERE {where} AND weight IS NOT NULL GROUP BY training_date"""
        latest = db.execute(base + " ORDER BY training_date DESC LIMIT 8", values).fetchall()
        if not latest:
            return None
        first = db.execute(base + " ORDER BY training_date LIMIT 1", values).fetchone()
        return {"first": {"date": first["training_date"], "kg": measurement(first["weight"])},
                "recent": [{"date": row["training_date"], "kg": measurement(row["weight"])} for row in reversed(latest)]}

    def training_loads(self, student, training_date=None):
        day = training_date or today().isoformat()
        loads = db.execute("""SELECT exercise, training_date, weight, all_sets, rating,
                                     repetitions, repetitions_by_set, athlete_recorded FROM exercise_loads
                             WHERE account=? AND training_date=?
                             UNION ALL
                             SELECT exercise, training_date, weight, all_sets, rating, repetitions, repetitions_by_set,
                                    athlete_recorded FROM (
                                 SELECT exercise, training_date, weight, all_sets, rating, repetitions, repetitions_by_set,
                                     athlete_recorded, ROW_NUMBER() OVER (
                                     PARTITION BY exercise ORDER BY training_date DESC
                                 ) AS rank_in_history
                                 FROM exercise_loads WHERE account=? AND training_date<?
                             ) AS previous WHERE rank_in_history=1""",
                           (student["id"], day, student["id"], day)).fetchall()
        current, previous = {}, {}
        for row in loads:
            target = current if row["training_date"] == day else previous
            target[row["exercise"]] = {"date": row["training_date"], "kg": measurement(row["weight"]),
                                       **load_details(row)}
        return {"date": day, "current": current, "previous": previous}

    def coach_training_loads(self, student, training_date):
        days = json.loads(student["profile"])["dias"]
        return {**self.training_loads(student, training_date), "today": today().isoformat(),
                "days": [{"weekday": day["w"], "title": day["t"],
                          "exercises": [{"id": exercise_id, "name": entry[0], "note": entry[1]}
                                        for exercise_id, entry in zip(exercise_ids(day), day["e"])]}
                         for day in days]}

    def save_coach_training_loads(self, data):
        student = self.student_row(data.get("id"))
        if not student:
            return self.reply(404, {"error": "Atleta no encontrado."})
        try:
            training_date = coach_training_date(data.get("date"))
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        weekday = data.get("weekday")
        weights = data.get("weights")
        if type(weekday) is not int or not isinstance(weights, dict) or not 1 <= len(weights) <= 30:
            return self.reply(400, {"error": "Elige un día de rutina y añade al menos un peso."})
        day = next((day for day in json.loads(student["profile"])["dias"] if day["w"] == weekday), None)
        exercises = dict(zip(exercise_ids(day), day["e"])) if day else {}
        if not weights.keys() <= exercises.keys():
            return self.reply(409, {"error": "La rutina cambió. Vuelve a abrir el registro de pesos."})
        try:
            loads = {exercise: numeric_measurement(kg, 0, 10000) for exercise, kg in weights.items()}
        except ValueError as error:
            return self.reply(400, {"error": f"Carga en kg. {error}"})
        with db.transaction():
            for exercise, weight in loads.items():
                db.execute("""INSERT INTO exercise_loads
                              (account, exercise, training_date, name, weekday, weight, coach_weight, athlete_recorded)
                              VALUES (?,?,?,?,?,?,?,0) ON CONFLICT (account, exercise, training_date)
                              DO UPDATE SET weight=excluded.weight, coach_weight=excluded.coach_weight""",
                           (student["id"], exercise, training_date, exercises[exercise][0], weekday, weight, weight))
        return self.reply(200, self.coach_training_loads(student, training_date))

    def save_training_load(self, student, data):
        training_date = today().isoformat()
        if data.get("date") != training_date:
            return self.reply(409, {"error": "Ha cambiado la fecha. Vuelve a abrir la rutina."})
        exercise = data.get("exercise")
        match = next(((day, entry) for day in json.loads(student["profile"])["dias"]
                      for exercise_id, entry in zip(exercise_ids(day), day["e"]) if exercise_id == exercise), None)
        if not match:
            return self.reply(404, {"error": "El ejercicio cambió. Vuelve a abrir la rutina."})
        done = data.get("done")
        if type(done) is not bool:
            return self.reply(400, {"error": "Confirma si completaste el ejercicio."})
        all_sets, rating = None, None
        if done and ("all_sets" in data or "rating" in data):
            all_sets, rating = data.get("all_sets"), data.get("rating")
            if type(all_sets) is not bool or not isinstance(rating, str) or rating not in {"good", "fair", "poor"}:
                return self.reply(400, {"error": "Indica si hiciste todas las series y cómo te fue."})
            all_sets = int(all_sets)
        repetitions = data.get("repetitions")
        by_set, update_sets = None, "repetitions_by_set" in data
        if done and update_sets:
            values = data["repetitions_by_set"]
            if (not isinstance(values, list) or len(values) != 3 or
                    any(value is not None and (type(value) is not int or not 0 <= value <= 33_333) for value in values)):
                return self.reply(400, {"error": "Introduce entre 0 y 33.333 repeticiones por serie."})
            recorded = [value for value in values if value is not None]
            repetitions = sum(recorded) if recorded else None
            by_set = json.dumps(values) if recorded else None
        elif done and repetitions is not None and (type(repetitions) is not int or not 0 <= repetitions <= 99_999):
            return self.reply(400, {"error": "Introduce un total de repeticiones entre 0 y 99.999."})
        update_total = update_sets or "repetitions" in data
        try:
            kg = numeric_measurement(data.get("kg"), 0, 10000, optional=True) if done else None
        except ValueError as error:
            return self.reply(400, {"error": f"Carga en kg. {error}"})
        day, entry = match
        with db.transaction():
            if done:
                db.execute("""INSERT INTO exercise_loads
                              (account, exercise, training_date, name, weekday, weight, all_sets, rating,
                               repetitions, repetitions_by_set)
                              VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT (account, exercise, training_date)
                              DO UPDATE SET name=excluded.name, weekday=excluded.weekday, athlete_recorded=1,
                                  weight=COALESCE(excluded.weight, exercise_loads.coach_weight),
                                  all_sets=COALESCE(excluded.all_sets, exercise_loads.all_sets),
                                  rating=COALESCE(excluded.rating, exercise_loads.rating),
                                  repetitions=CASE WHEN ? THEN excluded.repetitions ELSE exercise_loads.repetitions END,
                                  repetitions_by_set=CASE
                                      WHEN ? THEN excluded.repetitions_by_set
                                      WHEN ? AND COALESCE(excluded.repetitions,-1) != COALESCE(exercise_loads.repetitions,-1)
                                          THEN NULL
                                      ELSE exercise_loads.repetitions_by_set END""",
                           (student["id"], exercise, training_date, entry[0], day["w"], kg, all_sets, rating,
                            repetitions, by_set, update_total, update_sets, update_total))
            else:
                key = (student["id"], exercise, training_date)
                db.execute("""DELETE FROM exercise_loads WHERE account=? AND exercise=? AND training_date=?
                              AND coach_weight IS NULL""", key)
                db.execute("""UPDATE exercise_loads SET weight=coach_weight, athlete_recorded=0,
                                  all_sets=NULL, rating=NULL, repetitions=NULL, repetitions_by_set=NULL
                              WHERE account=? AND exercise=? AND training_date=? AND coach_weight IS NOT NULL""", key)
        return self.reply(200, self.training_loads(student, training_date))

    def save_student(self, data):
        username = str(data.get("username","")).strip()
        password = str(data.get("password",""))
        name = str(data.get("name","")).strip()
        account_id = str(data.get("id",""))
        if not username or len(username)>64 or not password or len(password)>128 or not name or len(name)>100:
            return self.reply(400, {"error": "Revisa el nombre, el usuario y la clave."})
        existing = db.execute("SELECT * FROM accounts WHERE id=? AND role='student'", (account_id,)).fetchone()
        if account_id and not existing:
            return self.reply(404, {"error": "Atleta no encontrado."})
        profile = json.loads(existing["profile"]) if existing else {"objetivo": "Rutina pendiente", "dias": []}
        if not existing:
            try:
                if data.get("routine") is not None:
                    if not isinstance(data["routine"], dict):
                        raise ValueError("Revisa los datos de la rutina.")
                    profile = update_routine(profile, data["routine"])
                    if not profile["dias"]:
                        raise ValueError("Añade al menos un día con ejercicios.")
                elif data.get("templateId"):
                    profile = self.apply_routine_template(profile, data["templateId"], data.get("templateRevision"))
                elif data.get("template"):
                    source = self.student_row(data["template"])
                    if not source:
                        raise ValueError("El atleta elegido ya no está disponible.")
                    profile = json.loads(source["profile"])
            except ValueError as error:
                return self.reply(400, {"error": str(error)})
        profile["corto"] = name
        try:
            with db.transaction():
                if existing:
                    saved = db.execute("""UPDATE accounts SET username=?,secret=?,verifier=?,legacy=NULL,profile=?
                                          WHERE id=? AND profile=? AND COALESCE(verifier,'')=? AND COALESCE(username,'')=?""",
                                       (username,*credentials(password),json.dumps(profile),account_id,
                                        existing["profile"],existing["verifier"] or "",existing["username"] or ""))
                    if not saved.rowcount:
                        return self.reply(409, {"error": "La cuenta cambió en otra sesión. Vuelve a abrir su ficha."})
                    db.execute("DELETE FROM sessions WHERE account=?", (account_id,))
                else:
                    new_id = uuid.uuid4().hex
                    db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
                               (new_id,username,*credentials(password),None,json.dumps(profile),"student"))
                    db.execute("INSERT INTO athlete_registrations VALUES (?,?)", (new_id, today().isoformat()))
        except integrity_error:
            return self.reply(409, {"error": "Ese usuario ya existe."})
        return self.reply(200, self.students())


if __name__ == "__main__":
    pause_existing_notifications()
    HTTPServer((os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "3000"))), Handler).serve_forever()
