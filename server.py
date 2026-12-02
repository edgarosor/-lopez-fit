from collections import defaultdict, deque
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parent
DATABASE_URL = os.environ.get("DATABASE_URL")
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


db.close()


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
                            WHERE sessions.token=? AND sessions.expires>?""", (digest, int(time.time()))).fetchone()
        return row, digest

    def current(self, row):
        return {"id": row["id"], "role": row["role"],
                "profile": json.loads(row["profile"]) if row["profile"] else None}

    def students(self):
        rows = db.execute("SELECT * FROM accounts WHERE role='student' ORDER BY id").fetchall()
        students = [
            {**self.current(row), "username": row["username"],
             "password": cipher.decrypt(row["secret"]).decode() if row["secret"] else None}
            for row in rows
        ]
        return sorted(students, key=lambda student: student["profile"]["corto"].casefold())

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/session":
            row, _ = self.account()
            return self.reply(200, self.current(row) if row else None)
        if path == "/api/students":
            row, _ = self.account()
            if not row or row["role"] != "coach":
                return self.reply(403, {"error": "Acceso reservado al entrenador."})
            return self.reply(200, self.students())
        files = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
            **{f"/icon-{size}.png": (f"icon-{size}.png", "image/png") for size in (180,192,512)},
        }
        if path not in files:
            return self.send_error(404)
        name, kind = files[path]
        data = (ROOT / "public" / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        try:
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "Formato no admitido."})
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 8192:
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
            with db.transaction():
                db.execute("DELETE FROM sessions WHERE token=?", (digest,))
            return self.reply(200, {}, "")
        if path == "/api/students":
            if not row or row["role"] != "coach":
                return self.reply(403, {"error": "Acceso reservado al entrenador."})
            return self.save_student(data)
        return self.reply(404, {"error": "Página no encontrada."})

    def login(self, data):
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        if not username or not password or len(username)>64 or len(password)>128:
            return self.reply(401, {"error": "Usuario o clave incorrectos."})
        now = time.monotonic()
        for address, attempts in list(failed_logins.items()):
            while attempts and attempts[0] <= now - 60:
                attempts.popleft()
            if not attempts:
                del failed_logins[address]
        address = self.client_address[0]
        if len(failed_logins.get(address, ())) >= 20:
            return self.reply(429, {"error": "Demasiados intentos. Espera un minuto."})
        row = db.execute("SELECT * FROM accounts WHERE LOWER(username)=LOWER(?)", (username,)).fetchone()
        if row:
            valid = hmac.compare_digest(row["verifier"], verifier(password, row["verifier"].split(":")[0]))
        else:
            row = db.execute("SELECT * FROM accounts WHERE legacy=?",
                             (legacy_hash(username.lower() + "|" + password),)).fetchone()
            valid = bool(row)
        if not valid:
            failed_logins[address].append(now)
            return self.reply(401, {"error": "Usuario o clave incorrectos."})
        token = secrets.token_urlsafe(32)
        with db.transaction():
            if row["legacy"]:
                db.execute("UPDATE accounts SET username=?, secret=?, verifier=?, legacy=NULL WHERE id=?",
                           (username, *credentials(password), row["id"]))
            db.execute("DELETE FROM sessions WHERE expires<=?", (int(time.time()),))
            db.execute("INSERT INTO sessions VALUES (?,?,?)",
                       (hashlib.sha256(token.encode()).hexdigest(), row["id"], int(time.time())+YEAR))
        return self.reply(200, self.current(row), token)

    def save_student(self, data):
        username = str(data.get("username","")).strip()
        password = str(data.get("password",""))
        name = str(data.get("name","")).strip()
        account_id = str(data.get("id",""))
        if not username or len(username)>64 or not password or len(password)>128 or not name or len(name)>100:
            return self.reply(400, {"error": "Revisa el nombre, el usuario y la clave."})
        existing = db.execute("SELECT * FROM accounts WHERE id=? AND role='student'", (account_id,)).fetchone()
        if account_id and not existing:
            return self.reply(404, {"error": "Alumno no encontrado."})
        profile = json.loads(existing["profile"]) if existing else {"objetivo": "Rutina pendiente", "dias": []}
        if not existing and data.get("template"):
            source = db.execute("SELECT profile FROM accounts WHERE id=? AND role='student'", (str(data["template"]),)).fetchone()
            if source:
                profile = json.loads(source["profile"])
        profile["corto"] = name
        try:
            with db.transaction():
                if existing:
                    db.execute("UPDATE accounts SET username=?,secret=?,verifier=?,legacy=NULL,profile=? WHERE id=?",
                               (username,*credentials(password),json.dumps(profile),account_id))
                    db.execute("DELETE FROM sessions WHERE account=?", (account_id,))
                else:
                    db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
                               (uuid.uuid4().hex,username,*credentials(password),None,json.dumps(profile),"student"))
        except integrity_error:
            return self.reply(409, {"error": "Ese usuario ya existe."})
        return self.reply(200, self.students())


if __name__ == "__main__":
    HTTPServer((os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "3000"))), Handler).serve_forever()
