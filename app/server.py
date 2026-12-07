from typing import Optional
import hashlib
import json
import mimetypes
import os
import queue
import random
import re
import secrets
import socket
import sqlite3
import threading
import urllib.parse
import webbrowser
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
STATIC_DIR = os.path.join(BASE_DIR, "static")
DB_PATH = os.path.join(BASE_DIR, "smartprint_ultimate.db")

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)

db_lock = threading.Lock()
sse_lock = threading.Lock()
SSE_CLIENTS: list[queue.Queue] = []
OTP_STORE: dict[str, dict] = {}
SHOPKEEPER_SESSIONS: set[str] = set()


def hash_pw(password: str) -> str:
    return hashlib.sha256(f"smartprint_salt::{password}".encode("utf-8")).hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def detect_pdf_pages_pure_python(raw: bytes) -> tuple[int, Optional[str]]:
    if not raw.startswith(b"%PDF") and b"%PDF-" not in raw[:1024]:
        return 1, "Invalid PDF file header."

    if re.search(rb"/Encrypt\b", raw):
        return 0, "PDF is password-protected. Please upload an unlocked PDF."

    counts = []
    for m in re.finditer(rb"/Type\s*/Pages\b(.{0,300})", raw, re.DOTALL):
        c = re.search(rb"/Count\s+(\d+)", m.group(1))
        if c:
            counts.append(int(c.group(1)))
    for m in re.finditer(rb"/Count\s+(\d+)(.{0,200})/Type\s*/Pages\b", raw, re.DOTALL):
        counts.append(int(m.group(1)))
    if counts:
        return max(1, max(counts)), None

    direct_pages = len(re.findall(rb"/Type\s*/Page\b(?!s)", raw))
    if direct_pages > 0:
        return direct_pages, None

    stream_counts = []
    stream_pages = 0
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
        chunk = m.group(1)
        try:
            dec = zlib.decompress(chunk)
        except Exception:
            continue
        for pm in re.finditer(rb"/Type\s*/Pages\b(.{0,300})", dec, re.DOTALL):
            c = re.search(rb"/Count\s+(\d+)", pm.group(1))
            if c:
                stream_counts.append(int(c.group(1)))
        stream_pages += len(re.findall(rb"/Type\s*/Page\b(?!s)", dec))

    if stream_counts:
        return max(1, max(stream_counts)), None
    if stream_pages > 0:
        return stream_pages, None

    return 1, None


def count_pages_from_range(page_range: str, max_pages: int) -> int:
    pr = (page_range or "all").strip().lower()
    if pr in ("", "all"):
        return max(1, max_pages)
    pages: set[int] = set()
    for part in pr.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            if len(bounds) == 2 and bounds[0].strip().isdigit() and bounds[1].strip().isdigit():
                start = max(1, int(bounds[0].strip()))
                end = min(max_pages, int(bounds[1].strip()))
                if start <= end:
                    for p in range(start, end + 1):
                        pages.add(p)
        elif part.isdigit():
            p = int(part)
            if 1 <= p <= max_pages:
                pages.add(p)
    return len(pages) if pages else max(1, max_pages)


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_db()
    with conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                usn TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                phone TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL,
                phone_verified INTEGER NOT NULL DEFAULT 1,
                due_balance INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS shop_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS uploaded_files (
                file_id TEXT PRIMARY KEY,
                original_filename TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                extension TEXT NOT NULL,
                page_count INTEGER NOT NULL,
                uploaded_by_usn TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS shared_notes (
                note_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                subject TEXT NOT NULL,
                uploaded_by TEXT NOT NULL,
                file_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                page_count INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                token_no INTEGER NOT NULL,
                order_date TEXT NOT NULL,
                user_id TEXT NOT NULL,
                usn TEXT NOT NULL,
                user_name TEXT NOT NULL,
                role TEXT NOT NULL,
                priority_rank INTEGER NOT NULL,
                priority_label TEXT NOT NULL,
                urgent_fee INTEGER NOT NULL,
                print_total INTEGER NOT NULL,
                previous_due_snapshot INTEGER NOT NULL DEFAULT 0,
                total_sheets INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                payment_method TEXT NOT NULL,
                payment_status TEXT NOT NULL,
                claimed_by TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS print_jobs (
                job_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                file_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                total_doc_pages INTEGER NOT NULL,
                page_range TEXT NOT NULL,
                selected_pages INTEGER NOT NULL,
                color_mode TEXT NOT NULL,
                duplex INTEGER NOT NULL,
                pages_per_sheet INTEGER NOT NULL,
                copies INTEGER NOT NULL,
                sheets_needed INTEGER NOT NULL,
                binding TEXT NOT NULL,
                binding_copies INTEGER NOT NULL,
                subtotal INTEGER NOT NULL,
                print_status TEXT NOT NULL,
                claimed_by TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(order_id) REFERENCES orders(order_id)
            );

            CREATE TABLE IF NOT EXISTS due_transactions (
                tx_id TEXT PRIMARY KEY,
                usn TEXT NOT NULL,
                user_name TEXT NOT NULL,
                tx_type TEXT NOT NULL,
                amount INTEGER NOT NULL,
                note TEXT NOT NULL,
                tx_date TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS feedbacks (
                feedback_id TEXT PRIMARY KEY,
                order_id TEXT UNIQUE NOT NULL,
                usn TEXT NOT NULL,
                user_name TEXT NOT NULL,
                rating INTEGER NOT NULL,
                tags TEXT NOT NULL,
                comment TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

        defaults = {
            "shop_status": "OPEN",
            "credit_limit": "100",
            "paper_sheets_left": "500",
            "shopkeeper_user": "admin",
            "shopkeeper_pass_hash": hash_pw("smartprint123"),
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO shop_settings (key, value) VALUES (?, ?)", (k, v))

        conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, usn, name, email, phone, password_hash, role, phone_verified, due_balance, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "FAC-DEMO-1",
                "FAC001",
                "Prof. Sharma",
                "prof.sharma@college.edu",
                "9999900001",
                hash_pw("faculty123"),
                "faculty",
                1,
                0,
                1,
                now_iso(),
            ),
        )
    conn.close()


init_db()


def get_settings_sync() -> dict:
    conn = get_db()
    rows = conn.execute("SELECT key, value FROM shop_settings").fetchall()
    conn.close()
    d = {r["key"]: r["value"] for r in rows}
    return {
        "shop_status": d.get("shop_status", "OPEN"),
        "credit_limit": int(d.get("credit_limit", "100")),
        "paper_sheets_left": int(d.get("paper_sheets_left", "500")),
    }


def fetch_full_state_sync() -> dict:
    conn = get_db()
    orders = conn.execute(
        "SELECT * FROM orders ORDER BY priority_rank ASC, created_at ASC"
    ).fetchall()
    jobs = conn.execute("SELECT * FROM print_jobs ORDER BY rowid ASC").fetchall()
    notes = conn.execute("SELECT * FROM shared_notes ORDER BY created_at DESC").fetchall()
    feedbacks = conn.execute("SELECT * FROM feedbacks ORDER BY created_at DESC").fetchall()
    all_users = conn.execute("SELECT usn, due_balance FROM users").fetchall()
    defaulters = conn.execute(
        "SELECT user_id, usn, name, email, phone, due_balance FROM users WHERE due_balance > 0 ORDER BY due_balance DESC"
    ).fetchall()
    faculty_list = conn.execute(
        "SELECT user_id, usn, name, email, phone, is_active FROM users WHERE role = 'faculty' ORDER BY name ASC"
    ).fetchall()

    tday = today_str()
    cash_orders = conn.execute(
        "SELECT COALESCE(SUM(print_total + urgent_fee), 0) AS s FROM orders WHERE order_date = ? AND payment_status = 'paid_cash'",
        (tday,),
    ).fetchone()["s"]
    dues_added = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM due_transactions WHERE tx_date = ? AND tx_type IN ('unpaid_order', 'unclaimed_penalty')",
        (tday,),
    ).fetchone()["s"]
    dues_recovered = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM due_transactions WHERE tx_date = ? AND tx_type = 'due_payment'",
        (tday,),
    ).fetchone()["s"]
    completed_today = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(total_sheets), 0) AS sh FROM orders WHERE order_date = ? AND status = 'completed'",
        (tday,),
    ).fetchone()
    conn.close()

    user_dues_map = {u["usn"]: int(u["due_balance"]) for u in all_users}

    by_order: dict[str, list[dict]] = {}
    for j in jobs:
        jd = dict(j)
        jd["duplex"] = bool(jd["duplex"])
        by_order.setdefault(jd["order_id"], []).append(jd)

    fb_by_order = {f["order_id"]: dict(f) for f in feedbacks}

    order_list = []
    for o in orders:
        od = dict(o)
        od["files"] = by_order.get(od["order_id"], [])
        od["feedback"] = fb_by_order.get(od["order_id"])
        od["current_user_due"] = user_dues_map.get(od["usn"], 0)
        order_list.append(od)

    fb_list = [dict(f) for f in feedbacks]
    avg_rating = round(sum(f["rating"] for f in fb_list) / len(fb_list), 1) if fb_list else 0.0

    return {
        "settings": get_settings_sync(),
        "orders": order_list,
        "user_dues": user_dues_map,
        "shared_notes": [dict(n) for n in notes],
        "defaulters": [dict(d) for d in defaulters],
        "faculty": [dict(f) for f in faculty_list],
        "feedbacks": fb_list,
        "avg_rating": avg_rating,
        "daily_report": {
            "date": tday,
            "cash_collected": int(cash_orders) + int(dues_recovered),
            "order_cash": int(cash_orders),
            "dues_recovered": int(dues_recovered),
            "new_dues_added": int(dues_added),
            "orders_completed": int(completed_today["c"]),
            "sheets_printed_today": int(completed_today["sh"]),
        },
    }


def broadcast_state() -> None:
    payload = json.dumps({"event": "state_update", "data": fetch_full_state_sync()})
    with sse_lock:
        for q in list(SSE_CLIENTS):
            try:
                q.put_nowait(payload)
            except Exception:
                pass


def compute_file_item(spec: dict) -> dict:
    total_doc_pages = max(1, int(spec.get("total_doc_pages", 1)))
    page_range = (str(spec.get("page_range", "all")) or "all").strip() or "all"
    selected_pages = count_pages_from_range(page_range, total_doc_pages)
    pps = int(spec.get("pages_per_sheet", 1))
    if pps not in (1, 2, 4, 6, 8):
        pps = 1
    duplex = bool(spec.get("duplex", True))
    copies = max(1, int(spec.get("copies", 1)))
    color_mode = "color" if spec.get("color_mode") == "color" else "bw"
    binding = spec.get("binding", "none")
    if binding not in ("none", "spiral", "assignment"):
        binding = "none"
    b_copies = max(0, int(spec.get("binding_copies", 0))) if binding != "none" else 0

    eff_pages = (selected_pages + pps - 1) // pps
    sheets_per_copy = (eff_pages + 1) // 2 if duplex else eff_pages
    total_sheets = sheets_per_copy * copies
    rate = 5 if color_mode == "color" else 1
    print_cost = total_sheets * rate
    b_rate = {"none": 0, "spiral": 30, "assignment": 10}[binding]
    b_cost = b_copies * b_rate

    return {
        "file_id": str(spec.get("file_id", "")),
        "filename": str(spec.get("filename", "file")),
        "total_doc_pages": total_doc_pages,
        "page_range": page_range,
        "selected_pages": selected_pages,
        "color_mode": color_mode,
        "duplex": duplex,
        "pages_per_sheet": pps,
        "copies": copies,
        "sheets_needed": total_sheets,
        "binding": binding,
        "binding_copies": b_copies,
        "subtotal": print_cost + b_cost,
    }


def estimate_order_logic(usn: str, urgent: bool, files: list[dict]) -> dict:
    conn = get_db()
    user = conn.execute("SELECT role, due_balance FROM users WHERE usn=?", (usn.upper(),)).fetchone()
    conn.close()
    role = user["role"] if user else "student"
    due_balance = int(user["due_balance"]) if user else 0

    items = [compute_file_item(f) for f in files]
    print_total = sum(x["subtotal"] for x in items)
    total_sheets = sum(x["sheets_needed"] for x in items)

    if role == "faculty":
        rank, label, urgent_fee = 1, "Faculty Priority", 0
    elif urgent:
        rank, label, urgent_fee = 2, "Urgent Student", 10
    else:
        rank, label, urgent_fee = 3, "Normal Student", 0

    return {
        "priority_rank": rank,
        "priority_label": label,
        "urgent_fee": urgent_fee,
        "print_total": print_total,
        "previous_due": due_balance,
        "grand_total_with_due": print_total + urgent_fee + due_balance,
        "total_sheets": total_sheets,
        "files": items,
    }


def save_uploaded_bytes(raw: bytes, filename: str, usn: str) -> tuple[dict, Optional[str]]:
    if not raw:
        return {}, "Uploaded file is empty."
    filename = os.path.basename(filename or "document.pdf")
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    page_count = 1
    if ext == "pdf":
        page_count, err = detect_pdf_pages_pure_python(raw)
        if err:
            return {}, err

    file_id = str(uuid4())
    stored_path = os.path.join(UPLOAD_DIR, f"{file_id}.{ext}")
    with open(stored_path, "wb") as out:
        out.write(raw)

    with db_lock:
        conn = get_db()
        with conn:
            conn.execute(
                "INSERT INTO uploaded_files VALUES (?, ?, ?, ?, ?, ?, ?)",
                (file_id, filename, stored_path, ext, page_count, usn.upper(), now_iso()),
            )
        conn.close()

    return {"file_id": file_id, "filename": filename, "total_doc_pages": page_count}, None


class SmartPrintHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Shopkeeper-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, filepath: str) -> None:
        with open(filepath, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> dict:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _check_shopkeeper(self) -> bool:
        token = self.headers.get("X-Shopkeeper-Token", "")
        if not token or token not in SHOPKEEPER_SESSIONS:
            self._send_json({"detail": "Shopkeeper login required."}, 401)
            return False
        return True

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Shopkeeper-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            return self._send_html(os.path.join(STATIC_DIR, "student.html"))

        if path == "/shopkeeper":
            return self._send_html(os.path.join(STATIC_DIR, "shopkeeper.html"))

        if path == "/health":
            return self._send_json({"status": "ok"})

        if path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

            q: queue.Queue = queue.Queue()
            with sse_lock:
                SSE_CLIENTS.append(q)
            try:
                initial = json.dumps({"event": "state_update", "data": fetch_full_state_sync()})
                self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15.0)
                        self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except Exception:
                pass
            finally:
                with sse_lock:
                    if q in SSE_CLIENTS:
                        SSE_CLIENTS.remove(q)
            return

        if path == "/api/shopkeeper/info":
            if not self._check_shopkeeper():
                return
            host_hdr = self.headers.get("Host", "")
            proto = "https" if self.headers.get("X-Forwarded-Proto") == "https" else "http"
            if host_hdr and not host_hdr.startswith("localhost") and not host_hdr.startswith("127.0.0.1"):
                base_url = f"{proto}://{host_hdr}"
            else:
                ip = get_lan_ip()
                port = os.getenv("PORT", "8000")
                base_url = f"http://{ip}:{port}"
            return self._send_json({
                "student_url": f"{base_url}/",
                "shopkeeper_url": f"{base_url}/shopkeeper",
                "connected_clients": len(SSE_CLIENTS),
            })

        m_user = re.fullmatch(r"/api/users/([^/]+)", path)
        if m_user:
            usn = urllib.parse.unquote(m_user.group(1)).strip().upper()
            conn = get_db()
            row = conn.execute(
                "SELECT user_id, usn, name, email, phone, role, due_balance, is_active FROM users WHERE usn = ?",
                (usn,),
            ).fetchone()
            conn.close()
            if not row:
                return self._send_json({"detail": "User not found."}, 404)
            return self._send_json({"user": dict(row)})

        m_dl = re.fullmatch(r"/api/files/([^/]+)/download", path)
        if m_dl:
            file_id = m_dl.group(1)
            conn = get_db()
            row = conn.execute(
                "SELECT original_filename, stored_path FROM uploaded_files WHERE file_id=?", (file_id,)
            ).fetchone()
            conn.close()
            if not row or not os.path.exists(row["stored_path"]):
                return self._send_json({"detail": "File not found."}, 404)
            with open(row["stored_path"], "rb") as f:
                data = f.read()
            ctype, _ = mimetypes.guess_type(row["original_filename"])
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Disposition", f'inline; filename="{row["original_filename"]}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._send_json({"detail": "Not found"}, 404)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        m_note = re.fullmatch(r"/api/shared-notes/([^/]+)", parsed.path)
        if m_note:
            if not self._check_shopkeeper():
                return
            note_id = m_note.group(1)
            with db_lock:
                conn = get_db()
                with conn:
                    conn.execute("DELETE FROM shared_notes WHERE note_id=?", (note_id,))
                conn.close()
            broadcast_state()
            return self._send_json({"ok": True})
        self._send_json({"detail": "Not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/files/inspect":
            raw = self._read_body()
            filename = qs.get("filename", ["document.pdf"])[0]
            usn = qs.get("usn", [""])[0]
            info, err = save_uploaded_bytes(raw, filename, usn)
            if err:
                return self._send_json({"detail": err}, 400)
            return self._send_json(info)

        if path == "/api/shared-notes":
            raw = self._read_body()
            filename = qs.get("filename", ["notes.pdf"])[0]
            title = qs.get("title", ["Shared Notes"])[0].strip()
            subject = qs.get("subject", ["General"])[0].strip()
            uploaded_by = qs.get("uploaded_by", ["Faculty"])[0].strip()
            info, err = save_uploaded_bytes(raw, filename, uploaded_by)
            if err:
                return self._send_json({"detail": err}, 400)
            note_id = f"NOTE-{uuid4().hex[:8].upper()}"
            with db_lock:
                conn = get_db()
                with conn:
                    conn.execute(
                        "INSERT INTO shared_notes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (note_id, title, subject, uploaded_by, info["file_id"], info["filename"], info["total_doc_pages"], now_iso()),
                    )
                conn.close()
            broadcast_state()
            return self._send_json({"note_id": note_id})

        body = self._read_json()

        # Auth: Send OTP
        if path == "/api/auth/send-otp":
            email = str(body.get("email", "")).strip().lower()
            phone = re.sub(r"\D", "", str(body.get("phone", "")))
            if not email.endswith("@gmail.com"):
                return self._send_json({"detail": "Please enter a valid @gmail.com address."}, 400)
            if len(phone) < 10:
                return self._send_json({"detail": "Please enter a valid 10-digit phone number."}, 400)
            otp = str(random.randint(100000, 999999))
            OTP_STORE[phone] = {"otp": otp, "email": email}
            print(f"[SMARTPRINT OTP] Phone={phone} | Email={email} | OTP={otp}")
            return self._send_json({"message": "OTP sent!", "demo_otp": otp})

        # Auth: Register
        if path == "/api/auth/register":
            usn = str(body.get("usn", "")).strip().upper()
            name = str(body.get("name", "")).strip()
            email = str(body.get("email", "")).strip().lower()
            phone = re.sub(r"\D", "", str(body.get("phone", "")))
            otp = str(body.get("otp", "")).strip()
            password = str(body.get("password", ""))
            if len(usn) < 3 or not name or len(password) < 4:
                return self._send_json({"detail": "Enter valid USN, Name, and Password (min 4 chars)."}, 400)
            if not email.endswith("@gmail.com"):
                return self._send_json({"detail": "Student registration requires a valid @gmail.com email."}, 400)
            saved = OTP_STORE.get(phone)
            if not saved or saved["otp"] != otp:
                return self._send_json({"detail": "Invalid or expired OTP. Please request a new OTP."}, 400)

            with db_lock:
                conn = get_db()
                if conn.execute("SELECT 1 FROM users WHERE usn=? OR email=?", (usn, email)).fetchone():
                    conn.close()
                    return self._send_json({"detail": "USN or Gmail is already registered. Please log in."}, 400)
                uid = f"USR-{uuid4().hex[:8].upper()}"
                with conn:
                    conn.execute(
                        "INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 0, 1, ?)",
                        (uid, usn, name, email, phone, hash_pw(password), now_iso()),
                    )
                conn.close()
            OTP_STORE.pop(phone, None)
            broadcast_state()
            return self._send_json({
                "user": {"user_id": uid, "usn": usn, "name": name, "email": email, "phone": phone, "role": "student", "due_balance": 0}
            })

        # Auth: Login
        if path == "/api/auth/login":
            usn = str(body.get("usn", "")).strip().upper()
            name = str(body.get("name", "")).strip()
            password = str(body.get("password", ""))
            conn = get_db()
            row = conn.execute("SELECT * FROM users WHERE usn=?", (usn,)).fetchone()
            conn.close()
            if not row:
                return self._send_json({"detail": "Account not found. Please register once with Gmail & OTP."}, 401)
            if not row["is_active"]:
                return self._send_json({"detail": "This account has been deactivated by the shopkeeper."}, 403)
            if row["password_hash"] != hash_pw(password):
                return self._send_json({"detail": "Incorrect password."}, 401)
            if name:
                if name.lower() != row["name"].strip().lower() and name.lower() not in row["name"].strip().lower():
                    return self._send_json({"detail": "Name does not match the registered USN."}, 401)
            return self._send_json({
                "user": {
                    "user_id": row["user_id"], "usn": row["usn"], "name": row["name"],
                    "email": row["email"], "phone": row["phone"], "role": row["role"], "due_balance": row["due_balance"]
                }
            })

        # Shopkeeper Auth
        if path == "/api/shopkeeper/login":
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            conn = get_db()
            u = conn.execute("SELECT value FROM shop_settings WHERE key='shopkeeper_user'").fetchone()["value"]
            p = conn.execute("SELECT value FROM shop_settings WHERE key='shopkeeper_pass_hash'").fetchone()["value"]
            conn.close()
            if username != u or hash_pw(password) != p:
                return self._send_json({"detail": "Invalid shopkeeper username or password."}, 401)
            token = secrets.token_hex(24)
            SHOPKEEPER_SESSIONS.add(token)
            return self._send_json({"authenticated": True, "username": u, "token": token})

        if path == "/api/shopkeeper/logout":
            token = self.headers.get("X-Shopkeeper-Token", "")
            SHOPKEEPER_SESSIONS.discard(token)
            return self._send_json({"ok": True})

        if path == "/api/shopkeeper/credentials":
            if not self._check_shopkeeper():
                return
            cur_pw = str(body.get("current_password", ""))
            new_u = str(body.get("new_username", "")).strip()
            new_p = str(body.get("new_password", ""))
            if len(new_u) < 3 or len(new_p) < 4:
                return self._send_json({"detail": "Username (min 3 chars) and password (min 4 chars) required."}, 400)
            with db_lock:
                conn = get_db()
                cur_hash = conn.execute("SELECT value FROM shop_settings WHERE key='shopkeeper_pass_hash'").fetchone()["value"]
                if hash_pw(cur_pw) != cur_hash:
                    conn.close()
                    return self._send_json({"detail": "Current password is incorrect."}, 401)
                with conn:
                    conn.execute("UPDATE shop_settings SET value=? WHERE key='shopkeeper_user'", (new_u,))
                    conn.execute("UPDATE shop_settings SET value=? WHERE key='shopkeeper_pass_hash'", (hash_pw(new_p),))
                conn.close()
            return self._send_json({"ok": True, "username": new_u})

        if path == "/api/shopkeeper/faculty":
            if not self._check_shopkeeper():
                return
            usn = str(body.get("usn", "")).strip().upper()
            name = str(body.get("name", "")).strip()
            email = str(body.get("email", "")).strip().lower()
            phone = str(body.get("phone", "")).strip()
            password = str(body.get("password", ""))
            if not usn or not name or not email or len(password) < 4:
                return self._send_json({"detail": "Fill all faculty fields (password min 4 chars)."}, 400)
            with db_lock:
                conn = get_db()
                if conn.execute("SELECT 1 FROM users WHERE usn=? OR email=?", (usn, email)).fetchone():
                    conn.close()
                    return self._send_json({"detail": "Faculty ID or Email already exists."}, 400)
                with conn:
                    conn.execute(
                        "INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, 'faculty', 1, 0, 1, ?)",
                        (f"FAC-{uuid4().hex[:8].upper()}", usn, name, email, phone, hash_pw(password), now_iso()),
                    )
                conn.close()
            broadcast_state()
            return self._send_json({"ok": True})

        m_ftog = re.fullmatch(r"/api/shopkeeper/faculty/([^/]+)/toggle", path)
        if m_ftog:
            if not self._check_shopkeeper():
                return
            usn = urllib.parse.unquote(m_ftog.group(1)).upper()
            with db_lock:
                conn = get_db()
                with conn:
                    conn.execute(
                        "UPDATE users SET is_active = CASE WHEN is_active=1 THEN 0 ELSE 1 END WHERE usn=? AND role='faculty'",
                        (usn,),
                    )
                conn.close()
            broadcast_state()
            return self._send_json({"ok": True})

        if path == "/api/shopkeeper/settings":
            if not self._check_shopkeeper():
                return
            with db_lock:
                conn = get_db()
                with conn:
                    if body.get("shop_status") in ("OPEN", "BREAK", "CLOSED"):
                        conn.execute("UPDATE shop_settings SET value=? WHERE key='shop_status'", (body["shop_status"],))
                    if body.get("credit_limit") is not None:
                        conn.execute("UPDATE shop_settings SET value=? WHERE key='credit_limit'", (str(max(0, int(body["credit_limit"]))),))
                    if body.get("add_reams"):
                        cur = int(conn.execute("SELECT value FROM shop_settings WHERE key='paper_sheets_left'").fetchone()["value"])
                        conn.execute("UPDATE shop_settings SET value=? WHERE key='paper_sheets_left'", (str(cur + int(body["add_reams"]) * 500),))
                conn.close()
            broadcast_state()
            return self._send_json({"ok": True})

        # Order Estimation & Creation
        if path == "/api/orders/estimate":
            usn = str(body.get("usn", ""))
            urgent = bool(body.get("urgent", False))
            files = body.get("files", [])
            return self._send_json(estimate_order_logic(usn, urgent, files))

        if path == "/api/orders":
            files = body.get("files", [])
            if not files:
                return self._send_json({"detail": "Please upload at least one file."}, 400)
            settings = get_settings_sync()
            if settings["shop_status"] == "CLOSED":
                return self._send_json({"detail": "Shop is currently CLOSED. Please try again later."}, 400)
            usn = str(body.get("usn", "")).strip().upper()
            urgent = bool(body.get("urgent", False))
            pay_method = "online_demo" if body.get("payment_method") == "online_demo" else "cash"

            conn = get_db()
            user = conn.execute("SELECT * FROM users WHERE usn=?", (usn,)).fetchone()
            conn.close()
            if not user:
                return self._send_json({"detail": "Account not found."}, 404)
            if user["role"] == "student" and int(user["due_balance"]) > settings["credit_limit"]:
                return self._send_json({
                    "detail": f"Order blocked: Your unpaid due (₹{user['due_balance']}) exceeds the shop limit (₹{settings['credit_limit']}). Please clear dues at the counter."
                }, 403)

            est = estimate_order_logic(usn, urgent, files)
            order_id = f"SP-{uuid4().hex[:6].upper()}"
            tday = today_str()
            ts = now_iso()
            pay_status = "paid_demo" if pay_method == "online_demo" else "pending_cash"

            with db_lock:
                conn = get_db()
                max_tok = conn.execute("SELECT COALESCE(MAX(token_no), 0) AS m FROM orders WHERE order_date=?", (tday,)).fetchone()["m"]
                token_no = int(max_tok) + 1
                with conn:
                    conn.execute(
                        "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            order_id, token_no, tday, user["user_id"], usn, user["name"], user["role"],
                            est["priority_rank"], est["priority_label"], est["urgent_fee"], est["print_total"],
                            int(user["due_balance"]), est["total_sheets"], "pending_approval", pay_method, pay_status, None, ts
                        ),
                    )
                    for f in est["files"]:
                        conn.execute(
                            "INSERT INTO print_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                f"JOB-{uuid4().hex[:8].upper()}", order_id, f["file_id"], f["filename"],
                                f["total_doc_pages"], f["page_range"], f["selected_pages"], f["color_mode"],
                                1 if f["duplex"] else 0, f["pages_per_sheet"], f["copies"], f["sheets_needed"],
                                f["binding"], f["binding_copies"], f["subtotal"], "awaiting_approval", None, ts
                            ),
                        )
                conn.close()
            broadcast_state()
            return self._send_json({"order_id": order_id, "token_no": token_no})

        # Order Actions
        m_ord = re.fullmatch(r"/api/orders/([^/]+)/(cancel|approve-print|reject|complete|mark-paid|add-to-due)", path)
        if m_ord:
            order_id, action = m_ord.group(1), m_ord.group(2)

            if action == "cancel":
                with db_lock:
                    conn = get_db()
                    row = conn.execute("SELECT status FROM orders WHERE order_id=?", (order_id,)).fetchone()
                    if not row:
                        conn.close()
                        return self._send_json({"detail": "Order not found."}, 404)
                    if row["status"] not in ("pending_approval", "queued"):
                        conn.close()
                        return self._send_json({"detail": "Printing has already started — order cannot be cancelled."}, 400)
                    with conn:
                        conn.execute("UPDATE orders SET status='cancelled_by_student' WHERE order_id=?", (order_id,))
                        conn.execute("UPDATE print_jobs SET print_status='cancelled', updated_at=? WHERE order_id=?", (now_iso(), order_id))
                    conn.close()
                broadcast_state()
                return self._send_json({"ok": True})

            if not self._check_shopkeeper():
                return

            # ONE-CLICK APPROVE & DIRECT PRINT!
            if action == "approve-print":
                pc_id = str(body.get("pc_id", "PC-1"))
                with db_lock:
                    conn = get_db()
                    row = conn.execute("SELECT status FROM orders WHERE order_id=?", (order_id,)).fetchone()
                    if not row or row["status"] != "pending_approval":
                        conn.close()
                        return self._send_json({"detail": "Order is not pending approval."}, 400)
                    with conn:
                        # Immediately dispatch to the Print Agent queue AND mark claimed by this PC
                        conn.execute(
                            "UPDATE orders SET status='printing', claimed_by=? WHERE order_id=?",
                            (pc_id, order_id),
                        )
                        conn.execute(
                            "UPDATE print_jobs SET print_status='queued', claimed_by=?, updated_at=? WHERE order_id=? AND print_status='awaiting_approval'",
                            (pc_id, now_iso(), order_id),
                        )
                    conn.close()
                broadcast_state()
                return self._send_json({"ok": True})

            if action == "reject":
                with db_lock:
                    conn = get_db()
                    with conn:
                        conn.execute("UPDATE orders SET status='rejected' WHERE order_id=?", (order_id,))
                        conn.execute("UPDATE print_jobs SET print_status='cancelled', updated_at=? WHERE order_id=?", (now_iso(), order_id))
                    conn.close()
                broadcast_state()
                return self._send_json({"ok": True})

            if action == "complete":
                with db_lock:
                    conn = get_db()
                    row = conn.execute("SELECT total_sheets, status FROM orders WHERE order_id=?", (order_id,)).fetchone()
                    if not row:
                        conn.close()
                        return self._send_json({"detail": "Order not found."}, 404)
                    if row["status"] != "completed":
                        cur_sh = int(conn.execute("SELECT value FROM shop_settings WHERE key='paper_sheets_left'").fetchone()["value"])
                        with conn:
                            conn.execute("UPDATE orders SET status='completed' WHERE order_id=?", (order_id,))
                            conn.execute("UPDATE print_jobs SET print_status='printed', updated_at=? WHERE order_id=?", (now_iso(), order_id))
                            conn.execute("UPDATE shop_settings SET value=? WHERE key='paper_sheets_left'", (str(max(0, cur_sh - int(row["total_sheets"]))),))
                    conn.close()
                broadcast_state()
                return self._send_json({"ok": True})

            # FIXED: Mark Paid also clears due_balance if order was previously added_to_due OR if clear_due=true!
            if action == "mark-paid":
                clear_all_dues = bool(body.get("clear_all_dues", False))
                with db_lock:
                    conn = get_db()
                    row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
                    if not row:
                        conn.close()
                        return self._send_json({"detail": "Order not found."}, 404)
                    user = conn.execute("SELECT name, due_balance FROM users WHERE usn=?", (row["usn"],)).fetchone()
                    cur_due = int(user["due_balance"]) if user else 0
                    bill_amt = int(row["print_total"]) + int(row["urgent_fee"])

                    with conn:
                        # Case 1: This specific order was previously added to due -> deduct its amount from due_balance
                        if row["payment_status"] in ("added_to_due", "unclaimed_due") and cur_due > 0:
                            deduct = min(cur_due, bill_amt)
                            conn.execute("UPDATE users SET due_balance = due_balance - ? WHERE usn=?", (deduct, row["usn"]))
                            conn.execute(
                                "INSERT INTO due_transactions VALUES (?, ?, ?, 'due_payment', ?, ?, ?, ?)",
                                (f"TX-{uuid4().hex[:8].upper()}", row["usn"], row["user_name"], deduct, f"Settled due for order #{row['token_no']}", today_str(), now_iso()),
                            )
                            cur_due -= deduct

                        # Case 2: Shopkeeper clicked "Pay Bill + Clear All Due" -> clear remaining due_balance too!
                        if clear_all_dues and cur_due > 0:
                            conn.execute("UPDATE users SET due_balance = 0 WHERE usn=?", (row["usn"],))
                            conn.execute(
                                "INSERT INTO due_transactions VALUES (?, ?, ?, 'due_payment', ?, ?, ?, ?)",
                                (f"TX-{uuid4().hex[:8].upper()}", row["usn"], row["user_name"], cur_due, f"Cleared previous due with order #{row['token_no']}", today_str(), now_iso()),
                            )
                            # Also mark any older unpaid/due orders of this student as paid_cash
                            conn.execute(
                                "UPDATE orders SET payment_status='paid_cash' WHERE usn=? AND payment_status IN ('added_to_due', 'unclaimed_due')",
                                (row["usn"],),
                            )

                        conn.execute("UPDATE orders SET payment_status='paid_cash' WHERE order_id=?", (order_id,))
                    conn.close()
                broadcast_state()
                return self._send_json({"ok": True})

            if action == "add-to-due":
                reason = qs.get("reason", ["unpaid_order"])[0]
                with db_lock:
                    conn = get_db()
                    row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
                    if not row:
                        conn.close()
                        return self._send_json({"detail": "Order not found."}, 404)
                    if row["payment_status"] in ("paid_cash", "added_to_due", "unclaimed_due"):
                        conn.close()
                        return self._send_json({"detail": "Already settled or added to due."}, 400)
                    amt = int(row["print_total"]) + int(row["urgent_fee"])
                    new_ps = "unclaimed_due" if reason == "unclaimed_penalty" else "added_to_due"
                    note = f"Unclaimed printout (#{row['token_no']})" if reason == "unclaimed_penalty" else f"Unpaid counter bill (#{row['token_no']})"
                    with conn:
                        conn.execute("UPDATE orders SET payment_status=? WHERE order_id=?", (new_ps, order_id))
                        conn.execute("UPDATE users SET due_balance = due_balance + ? WHERE usn=?", (amt, row["usn"]))
                        conn.execute(
                            "INSERT INTO due_transactions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (f"TX-{uuid4().hex[:8].upper()}", row["usn"], row["user_name"], reason, amt, note, today_str(), now_iso()),
                        )
                    conn.close()
                broadcast_state()
                return self._send_json({"ok": True, "added_amount": amt})

        # Dues payment (Partial or Full) — FIXED to also update order payment_status when fully paid!
        if path == "/api/dues/pay":
            if not self._check_shopkeeper():
                return
            usn = str(body.get("usn", "")).strip().upper()
            amt = max(0, int(body.get("amount", 0)))
            with db_lock:
                conn = get_db()
                user = conn.execute("SELECT name, due_balance FROM users WHERE usn=?", (usn,)).fetchone()
                if not user:
                    conn.close()
                    return self._send_json({"detail": "Student not found."}, 404)
                paid = min(int(user["due_balance"]), amt)
                if paid <= 0:
                    conn.close()
                    return self._send_json({"detail": "Student has ₹0 due."}, 400)
                new_bal = int(user["due_balance"]) - paid
                with conn:
                    conn.execute("UPDATE users SET due_balance = ? WHERE usn=?", (new_bal, usn))
                    conn.execute(
                        "INSERT INTO due_transactions VALUES (?, ?, ?, 'due_payment', ?, 'Counter due payment', ?, ?)",
                        (f"TX-{uuid4().hex[:8].upper()}", usn, user["name"], paid, today_str(), now_iso()),
                    )
                    if new_bal == 0:
                        conn.execute(
                            "UPDATE orders SET payment_status='paid_cash' WHERE usn=? AND payment_status IN ('added_to_due', 'unclaimed_due')",
                            (usn,),
                        )
                conn.close()
            broadcast_state()
            return self._send_json({"ok": True, "paid": paid, "remaining_due": new_bal})

        # Feedback
        if path == "/api/feedback":
            order_id = str(body.get("order_id", ""))
            usn = str(body.get("usn", "")).upper()
            rating = min(5, max(1, int(body.get("rating", 5))))
            tags = ",".join(body.get("tags", []))
            comment = str(body.get("comment", "")).strip()
            with db_lock:
                conn = get_db()
                order = conn.execute("SELECT user_name, status FROM orders WHERE order_id=?", (order_id,)).fetchone()
                if not order or order["status"] != "completed":
                    conn.close()
                    return self._send_json({"detail": "Feedback allowed only for completed prints."}, 400)
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO feedbacks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (f"FB-{uuid4().hex[:8].upper()}", order_id, usn, order["user_name"], rating, tags, comment, now_iso()),
                    )
                conn.close()
            broadcast_state()
            return self._send_json({"ok": True})

        # Print Agent endpoints (Direct Auto-Printing on PC-1 & PC-2)
        if path == "/api/print-jobs/claim":
            agent_id = str(body.get("agent_id", "PC-1"))
            modes = body.get("supported_color_modes", ["bw", "color"])
            if not modes:
                return self._send_json({"job": None})
            placeholders = ",".join("?" for _ in modes)
            # Claim jobs approved for direct printing (matching this PC or unassigned)
            q = (
                f"SELECT pj.*, o.priority_rank FROM print_jobs pj "
                f"JOIN orders o ON pj.order_id = o.order_id "
                f"WHERE pj.print_status = 'queued' AND o.status IN ('queued', 'printing') "
                f"AND (pj.claimed_by IS NULL OR pj.claimed_by = '' OR pj.claimed_by = ?) "
                f"AND pj.color_mode IN ({placeholders}) "
                f"ORDER BY o.priority_rank ASC, o.created_at ASC, pj.rowid ASC LIMIT 1"
            )
            with db_lock:
                conn = get_db()
                row = conn.execute(q, (agent_id, *modes)).fetchone()
                if not row:
                    # Also allow any free PC to pick up queued jobs if the assigned PC didn't pick it up
                    q_any = (
                        f"SELECT pj.*, o.priority_rank FROM print_jobs pj "
                        f"JOIN orders o ON pj.order_id = o.order_id "
                        f"WHERE pj.print_status = 'queued' AND o.status IN ('queued', 'printing') "
                        f"AND pj.color_mode IN ({placeholders}) "
                        f"ORDER BY o.priority_rank ASC, o.created_at ASC, pj.rowid ASC LIMIT 1"
                    )
                    row = conn.execute(q_any, tuple(modes)).fetchone()
                if not row:
                    conn.close()
                    return self._send_json({"job": None})
                with conn:
                    cur = conn.execute(
                        "UPDATE print_jobs SET print_status='printing', claimed_by=?, updated_at=? WHERE job_id=? AND print_status='queued'",
                        (agent_id, now_iso(), row["job_id"]),
                    )
                    if cur.rowcount > 0:
                        conn.execute(
                            "UPDATE orders SET status='printing', claimed_by=? WHERE order_id=?",
                            (agent_id, row["order_id"]),
                        )
                conn.close()
                if cur.rowcount == 0:
                    return self._send_json({"job": None})
                job = dict(row)
                job["duplex"] = bool(job["duplex"])
            broadcast_state()
            return self._send_json({"job": job})

        m_jstat = re.fullmatch(r"/api/print-jobs/([^/]+)/status", path)
        if m_jstat:
            job_id = m_jstat.group(1)
            agent_id = str(body.get("agent_id", "PC-1"))
            st = str(body.get("status", "printed"))
            with db_lock:
                conn = get_db()
                row = conn.execute("SELECT order_id FROM print_jobs WHERE job_id=?", (job_id,)).fetchone()
                if row:
                    with conn:
                        conn.execute(
                            "UPDATE print_jobs SET print_status=?, claimed_by=?, updated_at=? WHERE job_id=?",
                            (st, agent_id, now_iso(), job_id),
                        )
                        rem = conn.execute(
                            "SELECT COUNT(*) AS c FROM print_jobs WHERE order_id=? AND print_status!='printed'",
                            (row["order_id"],),
                        ).fetchone()["c"]
                        if rem == 0:
                            order_row = conn.execute("SELECT total_sheets, status FROM orders WHERE order_id=?", (row["order_id"],)).fetchone()
                            if order_row and order_row["status"] != "completed":
                                cur_sh = int(conn.execute("SELECT value FROM shop_settings WHERE key='paper_sheets_left'").fetchone()["value"])
                                conn.execute("UPDATE orders SET status='completed' WHERE order_id=?", (row["order_id"],))
                                conn.execute(
                                    "UPDATE shop_settings SET value=? WHERE key='paper_sheets_left'",
                                    (str(max(0, cur_sh - int(order_row["total_sheets"]))),),
                                )
                conn.close()
            broadcast_state()
            return self._send_json({"ok": True})

        self._send_json({"detail": "Not found"}, 404)


def run_server(port: int = 8000):
    ip = get_lan_ip()
    is_cloud = bool(os.getenv("RENDER") or os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("NO_BROWSER"))
    server = ThreadingHTTPServer(("0.0.0.0", port), SmartPrintHandler)
    print("=" * 68)
    print("  SMARTPRINT ULTIMATE IS RUNNING! (Zero Dependencies • 24/7 Ready)")
    if is_cloud:
        print(f"  Listening on cloud port {port}")
    else:
        print(f"  Student / Faculty Portal : http://{ip}:{port}/")
        print(f"  Shopkeeper Private Link  : http://{ip}:{port}/shopkeeper")
    print("=" * 68)
    if not is_cloud:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{port}/shopkeeper")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down SmartPrint...")
        server.server_close()


if __name__ == "__main__":
    run_server(int(os.getenv("PORT", "8000")))
