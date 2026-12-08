import hashlib
import html
import http.server
import json
import os
import random
import re
import socket
import socketserver
import sqlite3
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.path.join(BASE_DIR, "data")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
DB_PATH = os.path.join(DATA_DIR, "smartprint_pro_v6.db")

os.makedirs(STATIC_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)

DB_LOCK = threading.Lock()
IST = timezone(timedelta(hours=5, minutes=30))


def now_ist_str():
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def today_ist_str():
    return datetime.now(IST).strftime("%Y-%m-%d")


def extract_google_verification_token(raw_val):
    val = (raw_val or "").strip()
    if not val:
        return ""
    m = re.search(r'content\s*=\s*["\']([^"\']+)["\']', val, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return re.sub(r"[^A-Za-z0-9._-]", "", val)


def parse_multipart_upload(content_type, body_bytes):
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
    if not m:
        return None, None
    boundary = (m.group(1) or m.group(2)).encode("latin-1")
    delimiter = b"--" + boundary
    for part in body_bytes.split(delimiter):
        if part.startswith(b"\r\n"):
            part = part[2:]
        if not part or part.startswith(b"--"):
            continue
        head_bytes, sep, data_bytes = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data_bytes.endswith(b"\r\n"):
            data_bytes = data_bytes[:-2]
        head_text = head_bytes.decode("utf-8", errors="replace")
        fn_match = re.search(r'filename="([^"]*)"', head_text, re.IGNORECASE)
        if fn_match:
            filename = os.path.basename(fn_match.group(1) or "document.pdf")
            return filename, data_bytes
        fn_star = re.search(r"filename\*=UTF-8''([^\r\n;]+)", head_text, re.IGNORECASE)
        if fn_star:
            filename = os.path.basename(urllib.parse.unquote(fn_star.group(1)) or "document.pdf")
            return filename, data_bytes
    return None, None


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def hash_pw(pw):
    return hashlib.sha256(("smartprint_salt_" + pw).encode("utf-8")).hexdigest()


def init_db():
    with DB_LOCK:
        conn = get_db()
        c = conn.cursor()
        c.execute(
            """CREATE TABLE IF NOT EXISTS students (
                usn TEXT PRIMARY KEY,
                full_name TEXT NOT NULL,
                email TEXT,
                phone TEXT,
                password_hash TEXT NOT NULL,
                role TEXT DEFAULT 'student',
                pending_dues REAL DEFAULT 0.0,
                created_at TEXT
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS otp_codes (
                usn TEXT PRIMARY KEY,
                otp TEXT NOT NULL,
                email TEXT,
                phone TEXT,
                created_at REAL
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS files (
                file_id TEXT PRIMARY KEY,
                filename TEXT,
                stored_path TEXT,
                detected_pages INTEGER DEFAULT 1,
                uploaded_at TEXT
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                token_num INTEGER,
                usn TEXT,
                student_name TEXT,
                role TEXT DEFAULT 'student',
                items_json TEXT,
                print_total REAL DEFAULT 0.0,
                finishing_total REAL DEFAULT 0.0,
                demand_fee REAL DEFAULT 0.0,
                demand_note TEXT DEFAULT '',
                is_urgent INTEGER DEFAULT 0,
                previous_dues_added REAL DEFAULT 0.0,
                grand_total REAL DEFAULT 0.0,
                payment_method TEXT DEFAULT 'cash_counter',
                payment_status TEXT DEFAULT 'unpaid',
                status TEXT DEFAULT 'pending',
                assigned_printer TEXT DEFAULT 'auto',
                printed_by TEXT DEFAULT '',
                feedback_rating INTEGER DEFAULT 0,
                feedback_comment TEXT DEFAULT '',
                created_at TEXT,
                updated_at TEXT
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS print_jobs (
                job_id TEXT PRIMARY KEY,
                order_id TEXT,
                token_num INTEGER,
                file_id TEXT,
                filename TEXT,
                color_mode TEXT DEFAULT 'bw',
                duplex INTEGER DEFAULT 0,
                copies INTEGER DEFAULT 1,
                page_range TEXT DEFAULT 'all',
                finishing TEXT DEFAULT 'none',
                target_printer TEXT DEFAULT 'auto',
                status TEXT DEFAULT 'queued',
                claimed_by TEXT DEFAULT '',
                created_at TEXT
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS agents (
                printer_slot TEXT PRIMARY KEY,
                pc_name TEXT,
                windows_printer TEXT,
                supported_modes TEXT,
                last_seen REAL
            )"""
        )

        defaults = {
            "shop_user": "admin",
            "shop_pass": "smartprint123",
            "google_verification_code": "",
            "bw_single_rate": "2.0",
            "bw_duplex_rate": "3.0",
            "color_single_rate": "10.0",
            "color_duplex_rate": "18.0",
            "spiral_rate": "30.0",
            "lamination_rate": "20.0",
            "demand_fee_rate": "15.0",
            "paper_stock": "2500",
            "cash_reset_at": "1970-01-01 00:00:00",
            "total_earned_reset_at": "1970-01-01 00:00:00",
            "printer_1_label": "Printer 1 • B&W Laser",
            "printer_1_mode": "bw",
            "printer_2_label": "Printer 2 • B&W Fast",
            "printer_2_mode": "bw",
            "printer_3_label": "Printer 3 • Colour InkTank",
            "printer_3_mode": "color",
            "printer_4_label": "Printer 4 • Colour HD",
            "printer_4_mode": "color",
        }
        for k, v in defaults.items():
            c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

        c.execute(
            """INSERT OR IGNORE INTO students (usn, full_name, email, phone, password_hash, role, pending_dues, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 0.0, ?)""",
            (
                "FAC001",
                "Prof. Campus Faculty",
                "faculty@college.edu",
                "9999999999",
                hash_pw("faculty123"),
                "faculty",
                now_ist_str(),
            ),
        )
        conn.commit()
        conn.close()


def get_settings_dict(conn):
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def detect_pdf_pages(file_path, filename):
    if not filename.lower().endswith(".pdf"):
        return 1
    try:
        with open(file_path, "rb") as f:
            raw = f.read()
        counts = re.findall(rb"/Type\s*/Pages\b[^>]*?/Count\s+(\d+)", raw, re.DOTALL)
        if counts:
            vals = [int(x) for x in counts if int(x) > 0]
            if vals:
                return max(vals)
        pages = re.findall(rb"/Type\s*/Page\b(?!s)", raw)
        if pages:
            return len(pages)
    except Exception:
        pass
    return 1


def parse_page_range(range_str, total_pages):
    total_pages = max(1, int(total_pages))
    raw = (range_str or "").strip().lower()
    if not raw or raw == "all":
        return total_pages, "all"

    selected = set()
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    for part in parts:
        if "-" in part:
            bounds = part.split("-", 1)
            try:
                start = max(1, min(total_pages, int(bounds[0].strip())))
                end = max(1, min(total_pages, int(bounds[1].strip())))
                if start > end:
                    start, end = end, start
                for p in range(start, end + 1):
                    selected.add(p)
            except ValueError:
                continue
        else:
            try:
                p = int(part)
                if 1 <= p <= total_pages:
                    selected.add(p)
            except ValueError:
                continue

    if not selected:
        return total_pages, "all"

    sorted_p = sorted(selected)
    ranges = []
    start = prev = sorted_p[0]
    for p in sorted_p[1:]:
        if p == prev + 1:
            prev = p
        else:
            ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
            start = prev = p
    ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
    return len(sorted_p), ",".join(ranges)


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class SmartPrintHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def get_public_base_url(self):
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "localhost:8000").strip()
        proto = (self.headers.get("X-Forwarded-Proto") or ("https" if "onrender.com" in host else "http")).strip()
        return f"{proto}://{host}"

    def send_text(self, text, content_type="text/plain; charset=utf-8", status=200):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def send_html_file(self, filepath, inject_google_tag=False, noindex=False):
        if not os.path.exists(filepath):
            self.send_error(404, "Page not found")
            return
        with open(filepath, "r", encoding="utf-8") as f:
            html_str = f.read()

        if inject_google_tag:
            with DB_LOCK:
                conn = get_db()
                st = get_settings_dict(conn)
                conn.close()
            gcode = extract_google_verification_token(st.get("google_verification_code", ""))
            if gcode:
                meta_tag = f'<meta name="google-site-verification" content="{html.escape(gcode, quote=True)}" />\n'
                html_str = html_str.replace("</head>", meta_tag + "</head>", 1)

        content = html_str.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        if noindex:
            self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.end_headers()
        self.wfile.write(content)

    def read_exact_bytes(self, length):
        chunks = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def read_json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        raw = self.read_exact_bytes(length).decode("utf-8")
        return json.loads(raw) if raw else {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # SEO & Google Search Console Support Endpoints
        if path == "/robots.txt":
            base_url = self.get_public_base_url()
            robots = (
                "User-agent: *\n"
                "Allow: /\n"
                "Disallow: /shopkeeper\n"
                "Disallow: /api/\n"
                f"Sitemap: {base_url}/sitemap.xml\n"
            )
            return self.send_text(robots, "text/plain; charset=utf-8")

        if path == "/sitemap.xml":
            base_url = self.get_public_base_url()
            today = today_ist_str()
            sitemap = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                "  <url>\n"
                f"    <loc>{html.escape(base_url)}/</loc>\n"
                f"    <lastmod>{today}</lastmod>\n"
                "    <changefreq>daily</changefreq>\n"
                "    <priority>1.0</priority>\n"
                "  </url>\n"
                "</urlset>\n"
            )
            return self.send_text(sitemap, "application/xml; charset=utf-8")

        if path == "/" or path == "/index.html":
            return self.send_html_file(os.path.join(STATIC_DIR, "student.html"), inject_google_tag=True)
        if path == "/shopkeeper":
            return self.send_html_file(os.path.join(STATIC_DIR, "shopkeeper.html"), noindex=True)

        if path == "/api/public-config":
            with DB_LOCK:
                conn = get_db()
                st = get_settings_dict(conn)
                conn.close()
            return self.send_json(
                {
                    "ok": True,
                    "rates": {
                        "bw_single": float(st.get("bw_single_rate", 2.0)),
                        "bw_duplex": float(st.get("bw_duplex_rate", 3.0)),
                        "color_single": float(st.get("color_single_rate", 10.0)),
                        "color_duplex": float(st.get("color_duplex_rate", 18.0)),
                        "spiral": float(st.get("spiral_rate", 30.0)),
                        "lamination": float(st.get("lamination_rate", 20.0)),
                        "demand_fee": float(st.get("demand_fee_rate", 15.0)),
                    },
                }
            )

        if path == "/api/student/state":
            usn = (qs.get("usn", [""])[0]).strip().upper()
            if not usn:
                return self.send_json({"ok": False, "error": "USN required"}, 400)
            with DB_LOCK:
                conn = get_db()
                stu = conn.execute("SELECT * FROM students WHERE usn = ?", (usn,)).fetchone()
                if not stu:
                    conn.close()
                    return self.send_json({"ok": False, "error": "Student not found", "session_expired": True}, 404)
                orders = conn.execute(
                    "SELECT * FROM orders WHERE usn = ? ORDER BY created_at DESC LIMIT 30",
                    (usn,),
                ).fetchall()
                st = get_settings_dict(conn)
                conn.close()
            order_list = []
            for o in orders:
                d = dict(o)
                d["items"] = json.loads(d.get("items_json") or "[]")
                order_list.append(d)
            return self.send_json(
                {
                    "ok": True,
                    "student": {
                        "usn": stu["usn"],
                        "full_name": stu["full_name"],
                        "email": stu["email"],
                        "phone": stu["phone"],
                        "role": stu["role"],
                        "pending_dues": round(float(stu["pending_dues"] or 0.0), 2),
                    },
                    "orders": order_list,
                    "rates": {
                        "bw_single": float(st.get("bw_single_rate", 2.0)),
                        "bw_duplex": float(st.get("bw_duplex_rate", 3.0)),
                        "color_single": float(st.get("color_single_rate", 10.0)),
                        "color_duplex": float(st.get("color_duplex_rate", 18.0)),
                        "spiral": float(st.get("spiral_rate", 30.0)),
                        "lamination": float(st.get("lamination_rate", 20.0)),
                        "demand_fee": float(st.get("demand_fee_rate", 15.0)),
                    },
                }
            )

        if path == "/api/shopkeeper/state":
            with DB_LOCK:
                conn = get_db()
                st = get_settings_dict(conn)
                orders = conn.execute(
                    "SELECT * FROM orders ORDER BY is_urgent DESC, created_at DESC LIMIT 150"
                ).fetchall()
                dues_students = conn.execute(
                    "SELECT usn, full_name, phone, pending_dues FROM students WHERE pending_dues > 0.01 ORDER BY pending_dues DESC"
                ).fetchall()
                agents_rows = conn.execute("SELECT * FROM agents").fetchall()
                conn.close()

            now_ts = time.time()
            agents_map = {}
            for a in agents_rows:
                online = (now_ts - float(a["last_seen"] or 0)) < 12.0
                agents_map[a["printer_slot"]] = {
                    "online": online,
                    "pc_name": a["pc_name"],
                    "windows_printer": a["windows_printer"],
                    "supported_modes": a["supported_modes"],
                }

            printers = []
            for idx in range(1, 5):
                slot = f"PRINTER-{idx}"
                ag = agents_map.get(slot, {"online": False, "pc_name": "", "windows_printer": ""})
                printers.append(
                    {
                        "slot": slot,
                        "num": idx,
                        "label": st.get(f"printer_{idx}_label", f"Printer {idx}"),
                        "mode": st.get(f"printer_{idx}_mode", "bw" if idx <= 2 else "color"),
                        "online": ag["online"],
                        "pc_name": ag.get("pc_name", ""),
                        "windows_printer": ag.get("windows_printer", ""),
                    }
                )

            order_list = []
            today_str = today_ist_str()
            cash_reset_at = st.get("cash_reset_at", "1970-01-01 00:00:00")
            total_reset_at = st.get("total_earned_reset_at", "1970-01-01 00:00:00")

            active_cash_collected = 0.0
            today_total_earned = 0.0
            private_total_earned = 0.0
            paid_orders_count = 0
            pending_count = 0
            printing_count = 0
            history_count = 0

            for o in orders:
                d = dict(o)
                d["items"] = json.loads(d.get("items_json") or "[]")
                order_list.append(d)
                if d["status"] == "pending":
                    pending_count += 1
                elif d["status"] == "printing":
                    printing_count += 1
                else:
                    history_count += 1

                if d["payment_status"] == "paid":
                    upd = d.get("updated_at") or ""
                    amt = float(d["grand_total"] or 0.0)
                    if upd > cash_reset_at:
                        active_cash_collected += amt
                    if upd.startswith(today_str):
                        today_total_earned += amt
                    if upd > total_reset_at:
                        private_total_earned += amt
                        paid_orders_count += 1

            total_unpaid_dues = sum(float(s["pending_dues"] or 0.0) for s in dues_students)

            return self.send_json(
                {
                    "ok": True,
                    "stats": {
                        "pending_count": pending_count,
                        "printing_count": printing_count,
                        "history_count": history_count,
                        "total_unpaid_dues": round(total_unpaid_dues, 2),
                        "paper_stock": int(float(st.get("paper_stock", 2500))),
                    },
                    "private_earnings": {
                        "active_cash_collected": round(active_cash_collected, 2),
                        "cash_reset_at": cash_reset_at,
                        "today_total_earned": round(today_total_earned, 2),
                        "private_total_earned": round(private_total_earned, 2),
                        "total_reset_at": total_reset_at,
                        "paid_orders_count": paid_orders_count,
                    },
                    "printers": printers,
                    "orders": order_list,
                    "dues_ledger": [dict(s) for s in dues_students],
                    "settings": {
                        "shop_user": st.get("shop_user", "admin"),
                        "google_verification_code": st.get("google_verification_code", ""),
                        "bw_single_rate": float(st.get("bw_single_rate", 2.0)),
                        "bw_duplex_rate": float(st.get("bw_duplex_rate", 3.0)),
                        "color_single_rate": float(st.get("color_single_rate", 10.0)),
                        "color_duplex_rate": float(st.get("color_duplex_rate", 18.0)),
                        "spiral_rate": float(st.get("spiral_rate", 30.0)),
                        "lamination_rate": float(st.get("lamination_rate", 20.0)),
                        "demand_fee_rate": float(st.get("demand_fee_rate", 15.0)),
                        "paper_stock": int(float(st.get("paper_stock", 2500))),
                        "printer_1_label": st.get("printer_1_label", "Printer 1 • B&W Laser"),
                        "printer_1_mode": st.get("printer_1_mode", "bw"),
                        "printer_2_label": st.get("printer_2_label", "Printer 2 • B&W Fast"),
                        "printer_2_mode": st.get("printer_2_mode", "bw"),
                        "printer_3_label": st.get("printer_3_label", "Printer 3 • Colour InkTank"),
                        "printer_3_mode": st.get("printer_3_mode", "color"),
                        "printer_4_label": st.get("printer_4_label", "Printer 4 • Colour HD"),
                        "printer_4_mode": st.get("printer_4_mode", "color"),
                    },
                }
            )

        if path.startswith("/api/files/"):
            file_id = path.split("/api/files/", 1)[1].strip()
            inline_mode = qs.get("inline", ["0"])[0] == "1"
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
                conn.close()
            if not row or not os.path.exists(row["stored_path"]):
                return self.send_error(404, "File not found")
            with open(row["stored_path"], "rb") as f:
                blob = f.read()
            fn_lower = row["filename"].lower()
            ctype = "application/pdf" if fn_lower.endswith(".pdf") else "application/octet-stream"
            disp = "inline" if inline_mode else "attachment"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'{disp}; filename="{row["filename"]}"')
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return

        self.send_error(404, "Not found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/upload":
            ctype = self.headers.get("Content-Type", "")
            if "multipart/form-data" not in ctype.lower():
                return self.send_json({"ok": False, "error": "Multipart form required"}, 400)
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len <= 0:
                return self.send_json({"ok": False, "error": "Empty upload"}, 400)
            raw_body = self.read_exact_bytes(content_len)
            orig_name, file_bytes = parse_multipart_upload(ctype, raw_body)
            if not orig_name or file_bytes is None:
                return self.send_json({"ok": False, "error": "Could not read uploaded file"}, 400)
            file_id = uuid.uuid4().hex[:12]
            stored_path = os.path.join(UPLOAD_DIR, f"{file_id}_{orig_name}")
            with open(stored_path, "wb") as out:
                out.write(file_bytes)

            detected_pages = detect_pdf_pages(stored_path, orig_name)
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT INTO files (file_id, filename, stored_path, detected_pages, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                    (file_id, orig_name, stored_path, detected_pages, now_ist_str()),
                )
                conn.commit()
                conn.close()

            return self.send_json(
                {
                    "ok": True,
                    "file_id": file_id,
                    "filename": orig_name,
                    "detected_pages": detected_pages,
                }
            )

        data = self.read_json_body()

        if path == "/api/auth/send-otp":
            usn = (data.get("usn") or "").strip().upper()
            email = (data.get("email") or "").strip()
            phone = (data.get("phone") or "").strip()
            if not usn or not email or not phone:
                return self.send_json({"ok": False, "error": "Enter USN, Gmail, and Phone number"}, 400)
            with DB_LOCK:
                conn = get_db()
                exists = conn.execute("SELECT usn FROM students WHERE usn = ?", (usn,)).fetchone()
                if exists:
                    conn.close()
                    return self.send_json({"ok": False, "error": "USN already registered. Please sign in with your password."}, 400)
                otp = f"{random.randint(100000, 999999)}"
                conn.execute(
                    "INSERT OR REPLACE INTO otp_codes (usn, otp, email, phone, created_at) VALUES (?, ?, ?, ?, ?)",
                    (usn, otp, email, phone, time.time()),
                )
                conn.commit()
                conn.close()
            return self.send_json(
                {
                    "ok": True,
                    "message": f"One-time verification code generated for {email} & {phone}",
                    "demo_otp": otp,
                }
            )

        if path == "/api/auth/register":
            usn = (data.get("usn") or "").strip().upper()
            full_name = (data.get("full_name") or "").strip()
            email = (data.get("email") or "").strip()
            phone = (data.get("phone") or "").strip()
            otp = (data.get("otp") or "").strip()
            password = (data.get("password") or "").strip()
            if not (usn and full_name and otp and password):
                return self.send_json({"ok": False, "error": "All fields are required"}, 400)
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT * FROM otp_codes WHERE usn = ?", (usn,)).fetchone()
                if not row or row["otp"] != otp:
                    conn.close()
                    return self.send_json({"ok": False, "error": "Invalid verification OTP"}, 400)
                conn.execute(
                    """INSERT INTO students (usn, full_name, email, phone, password_hash, role, pending_dues, created_at)
                       VALUES (?, ?, ?, ?, ?, 'student', 0.0, ?)""",
                    (usn, full_name, email, phone, hash_pw(password), now_ist_str()),
                )
                conn.execute("DELETE FROM otp_codes WHERE usn = ?", (usn,))
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/auth/login":
            usn = (data.get("usn") or "").strip().upper()
            password = (data.get("password") or "").strip()
            with DB_LOCK:
                conn = get_db()
                stu = conn.execute("SELECT * FROM students WHERE usn = ?", (usn,)).fetchone()
                conn.close()
            if not stu or stu["password_hash"] != hash_pw(password):
                return self.send_json({"ok": False, "error": "Invalid USN or Password"}, 401)
            return self.send_json(
                {
                    "ok": True,
                    "student": {
                        "usn": stu["usn"],
                        "full_name": stu["full_name"],
                        "role": stu["role"],
                        "pending_dues": round(float(stu["pending_dues"] or 0.0), 2),
                    },
                }
            )

        if path == "/api/shopkeeper/login":
            user = (data.get("username") or "").strip()
            pw = (data.get("password") or "").strip()
            with DB_LOCK:
                conn = get_db()
                st = get_settings_dict(conn)
                conn.close()
            if user == st.get("shop_user", "admin") and pw == st.get("shop_pass", "smartprint123"):
                return self.send_json({"ok": True})
            return self.send_json({"ok": False, "error": "Invalid shopkeeper credentials"}, 401)

        if path == "/api/shopkeeper/verify-privacy":
            pw = (data.get("password") or "").strip()
            with DB_LOCK:
                conn = get_db()
                st = get_settings_dict(conn)
                conn.close()
            if pw == st.get("shop_pass", "smartprint123"):
                return self.send_json({"ok": True})
            return self.send_json({"ok": False, "error": "Incorrect shopkeeper password"}, 401)

        if path == "/api/shopkeeper/reset-cash":
            scope = (data.get("scope") or "active_cash").strip()
            now_str = now_ist_str()
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('cash_reset_at', ?)",
                    (now_str,),
                )
                if scope == "all_earnings":
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES ('total_earned_reset_at', ?)",
                        (now_str,),
                    )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True, "reset_at": now_str})

        if path == "/api/orders/add-demand-fee":
            order_id = (data.get("order_id") or "").strip()
            extra_fee = max(0.0, float(data.get("demand_fee") or 0.0))
            note = (data.get("demand_note") or "On-Demand Service Fee").strip()
            with DB_LOCK:
                conn = get_db()
                ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if not ord_row:
                    conn.close()
                    return self.send_json({"ok": False, "error": "Order not found"}, 404)
                old_fee = float(ord_row["demand_fee"] or 0.0)
                diff = round(extra_fee - old_fee, 2)
                new_grand = round(max(0.0, float(ord_row["grand_total"] or 0.0) + diff), 2)
                now_str = now_ist_str()
                conn.execute(
                    """UPDATE orders
                       SET demand_fee = ?, demand_note = ?, is_urgent = ?, grand_total = ?, updated_at = ?
                       WHERE order_id = ?""",
                    (round(extra_fee, 2), note, 1 if extra_fee > 0 else 0, new_grand, now_str, order_id),
                )
                if ord_row["payment_status"] == "unpaid" and ord_row["role"] != "faculty":
                    stu = conn.execute("SELECT pending_dues FROM students WHERE usn = ?", (ord_row["usn"],)).fetchone()
                    if stu:
                        new_dues = round(max(0.0, float(stu["pending_dues"] or 0.0) + diff), 2)
                        conn.execute("UPDATE students SET pending_dues = ? WHERE usn = ?", (new_dues, ord_row["usn"]))
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/orders/create":
            usn = (data.get("usn") or "").strip().upper()
            items = data.get("items") or []
            pay_method = data.get("payment_method") or "cash_counter"
            is_urgent = bool(data.get("is_urgent", False))
            if not usn or not items:
                return self.send_json({"ok": False, "error": "Please upload at least one document"}, 400)

            with DB_LOCK:
                conn = get_db()
                stu = conn.execute("SELECT * FROM students WHERE usn = ?", (usn,)).fetchone()
                if not stu:
                    conn.close()
                    return self.send_json(
                        {"ok": False, "error": "Session expired after server restart. Please sign in again.", "session_expired": True},
                        404,
                    )

                st = get_settings_dict(conn)
                bw_s = float(st.get("bw_single_rate", 2.0))
                bw_d = float(st.get("bw_duplex_rate", 3.0))
                col_s = float(st.get("color_single_rate", 10.0))
                col_d = float(st.get("color_duplex_rate", 18.0))
                spiral_rate = float(st.get("spiral_rate", 30.0))
                lam_rate = float(st.get("lamination_rate", 20.0))
                demand_rate = float(st.get("demand_fee_rate", 15.0))

                is_faculty = stu["role"] == "faculty"
                print_total = 0.0
                finishing_total = 0.0
                processed_items = []

                for it in items:
                    fid = it.get("file_id")
                    frow = conn.execute("SELECT * FROM files WHERE file_id = ?", (fid,)).fetchone()
                    if not frow:
                        continue
                    det_pages = max(1, int(it.get("detected_pages") or frow["detected_pages"] or 1))
                    range_mode = it.get("page_range_mode", "all")
                    raw_range = it.get("page_range", "all") if range_mode == "custom" else "all"
                    sel_pages, norm_range = parse_page_range(raw_range, det_pages)

                    color_mode = "color" if it.get("color_mode") == "color" else "bw"
                    duplex = bool(it.get("duplex", False))
                    copies = max(1, min(200, int(it.get("copies", 1))))
                    finishing = it.get("finishing", "none")

                    if is_faculty:
                        p_cost = 0.0
                        f_cost = 0.0
                    else:
                        if color_mode == "bw":
                            if duplex:
                                sheets = (sel_pages + 1) // 2
                                p_cost = sheets * bw_d * copies
                            else:
                                p_cost = sel_pages * bw_s * copies
                        else:
                            if duplex:
                                sheets = (sel_pages + 1) // 2
                                p_cost = sheets * col_d * copies
                            else:
                                p_cost = sel_pages * col_s * copies

                        if finishing == "spiral":
                            f_cost = spiral_rate * copies
                        elif finishing == "lamination":
                            f_cost = lam_rate * copies
                        else:
                            f_cost = 0.0

                    print_total += p_cost
                    finishing_total += f_cost
                    processed_items.append(
                        {
                            "file_id": fid,
                            "filename": frow["filename"],
                            "detected_pages": det_pages,
                            "page_range_mode": range_mode,
                            "page_range": norm_range,
                            "selected_pages": sel_pages,
                            "color_mode": color_mode,
                            "duplex": duplex,
                            "copies": copies,
                            "finishing": finishing,
                            "item_price": round(p_cost + f_cost, 2),
                        }
                    )

                if not processed_items:
                    conn.close()
                    return self.send_json({"ok": False, "error": "Uploaded file expired — please re-upload your PDF and click Place Print Order."}, 400)

                demand_fee = 0.0 if is_faculty else (round(demand_rate, 2) if is_urgent else 0.0)
                demand_note = "On-Demand Urgent Priority" if is_urgent else ""
                prev_dues = 0.0 if is_faculty else round(float(stu["pending_dues"] or 0.0), 2)
                grand_total = round(print_total + finishing_total + demand_fee + prev_dues, 2)

                today_prefix = today_ist_str()
                cnt_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM orders WHERE created_at LIKE ?",
                    (f"{today_prefix}%",),
                ).fetchone()
                token_num = int(cnt_row["cnt"] or 0) + 1
                order_id = f"ORD-{random.randint(10000, 99999)}"
                now_str = now_ist_str()

                if not is_faculty:
                    conn.execute(
                        "UPDATE students SET pending_dues = ? WHERE usn = ?",
                        (grand_total, usn),
                    )

                conn.execute(
                    """INSERT INTO orders (
                        order_id, token_num, usn, student_name, role, items_json,
                        print_total, finishing_total, demand_fee, demand_note, is_urgent,
                        previous_dues_added, grand_total,
                        payment_method, payment_status, status, assigned_printer,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'auto', ?, ?)""",
                    (
                        order_id,
                        token_num,
                        usn,
                        stu["full_name"],
                        stu["role"],
                        json.dumps(processed_items),
                        round(print_total, 2),
                        round(finishing_total, 2),
                        demand_fee,
                        demand_note,
                        1 if is_urgent else 0,
                        prev_dues,
                        grand_total,
                        pay_method,
                        "paid" if is_faculty else "unpaid",
                        now_str,
                        now_str,
                    ),
                )
                conn.commit()
                conn.close()

            return self.send_json(
                {
                    "ok": True,
                    "order_id": order_id,
                    "token_num": token_num,
                    "grand_total": grand_total,
                }
            )

        if path == "/api/orders/cancel":
            order_id = (data.get("order_id") or "").strip()
            usn = (data.get("usn") or "").strip().upper()
            with DB_LOCK:
                conn = get_db()
                ord_row = conn.execute(
                    "SELECT * FROM orders WHERE order_id = ? AND usn = ?", (order_id, usn)
                ).fetchone()
                if not ord_row or ord_row["status"] != "pending":
                    conn.close()
                    return self.send_json({"ok": False, "error": "Only pending orders can be cancelled"}, 400)
                now_str = now_ist_str()
                conn.execute(
                    "UPDATE orders SET status = 'cancelled', updated_at = ? WHERE order_id = ?",
                    (now_str, order_id),
                )
                if ord_row["payment_status"] == "unpaid" and ord_row["role"] != "faculty":
                    conn.execute(
                        "UPDATE students SET pending_dues = ? WHERE usn = ?",
                        (float(ord_row["previous_dues_added"] or 0.0), usn),
                    )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/orders/feedback":
            order_id = (data.get("order_id") or "").strip()
            rating = max(1, min(5, int(data.get("rating") or 5)))
            comment = (data.get("comment") or "").strip()
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "UPDATE orders SET feedback_rating = ?, feedback_comment = ? WHERE order_id = ?",
                    (rating, comment, order_id),
                )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/orders/approve":
            order_id = (data.get("order_id") or "").strip()
            target_printer = (data.get("target_printer") or "auto").strip()
            with DB_LOCK:
                conn = get_db()
                ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if not ord_row:
                    conn.close()
                    return self.send_json({"ok": False, "error": "Order not found"}, 404)

                items = json.loads(ord_row["items_json"] or "[]")
                now_str = now_ist_str()
                sheets_used = 0

                for it in items:
                    job_id = f"JOB-{uuid.uuid4().hex[:8].upper()}"
                    sel_p = int(it.get("selected_pages", 1))
                    cps = int(it.get("copies", 1))
                    dup = 1 if it.get("duplex") else 0
                    sheets_used += ((sel_p + 1) // 2 if dup else sel_p) * cps

                    conn.execute(
                        """INSERT INTO print_jobs (
                            job_id, order_id, token_num, file_id, filename,
                            color_mode, duplex, copies, page_range, finishing,
                            target_printer, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)""",
                        (
                            job_id,
                            order_id,
                            ord_row["token_num"],
                            it["file_id"],
                            it["filename"],
                            it.get("color_mode", "bw"),
                            dup,
                            cps,
                            it.get("page_range", "all"),
                            it.get("finishing", "none"),
                            target_printer,
                            now_str,
                        ),
                    )

                st = get_settings_dict(conn)
                new_stock = max(0, int(float(st.get("paper_stock", 2500))) - sheets_used)
                conn.execute("UPDATE settings SET value = ? WHERE key = 'paper_stock'", (str(new_stock),))

                conn.execute(
                    """UPDATE orders SET status = 'printing', assigned_printer = ?, updated_at = ?
                       WHERE order_id = ?""",
                    (target_printer, now_str, order_id),
                )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/orders/complete":
            order_id = (data.get("order_id") or "").strip()
            with DB_LOCK:
                conn = get_db()
                ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if not ord_row:
                    conn.close()
                    return self.send_json({"ok": False, "error": "Order not found"}, 404)

                if ord_row["status"] == "pending":
                    items = json.loads(ord_row["items_json"] or "[]")
                    sheets_used = 0
                    for it in items:
                        sel_p = int(it.get("selected_pages", 1))
                        cps = int(it.get("copies", 1))
                        dup = 1 if it.get("duplex") else 0
                        sheets_used += ((sel_p + 1) // 2 if dup else sel_p) * cps
                    st = get_settings_dict(conn)
                    new_stock = max(0, int(float(st.get("paper_stock", 2500))) - sheets_used)
                    conn.execute("UPDATE settings SET value = ? WHERE key = 'paper_stock'", (str(new_stock),))

                now_str = now_ist_str()
                printed_label = ord_row["printed_by"] or "Counter Manual"
                conn.execute(
                    "UPDATE print_jobs SET status = 'done' WHERE order_id = ? AND status != 'done'",
                    (order_id,),
                )
                conn.execute(
                    """UPDATE orders SET status = 'completed', printed_by = ?, updated_at = ?
                       WHERE order_id = ?""",
                    (printed_label, now_str, order_id),
                )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/orders/reopen":
            order_id = (data.get("order_id") or "").strip()
            with DB_LOCK:
                conn = get_db()
                now_str = now_ist_str()
                conn.execute(
                    "UPDATE orders SET status = 'pending', updated_at = ? WHERE order_id = ?",
                    (now_str, order_id),
                )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/orders/mark-paid":
            order_id = (data.get("order_id") or "").strip()
            with DB_LOCK:
                conn = get_db()
                ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if not ord_row:
                    conn.close()
                    return self.send_json({"ok": False, "error": "Order not found"}, 404)
                now_str = now_ist_str()
                conn.execute(
                    "UPDATE orders SET payment_status = 'paid', updated_at = ? WHERE order_id = ?",
                    (now_str, order_id),
                )
                conn.execute(
                    "UPDATE students SET pending_dues = 0.0 WHERE usn = ?",
                    (ord_row["usn"],),
                )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/dues/clear":
            usn = (data.get("usn") or "").strip().upper()
            with DB_LOCK:
                conn = get_db()
                now_str = now_ist_str()
                conn.execute("UPDATE students SET pending_dues = 0.0 WHERE usn = ?", (usn,))
                conn.execute(
                    "UPDATE orders SET payment_status = 'paid', updated_at = ? WHERE usn = ? AND payment_status = 'unpaid'",
                    (now_str, usn),
                )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/shopkeeper/settings":
            with DB_LOCK:
                conn = get_db()
                allowed_keys = [
                    "bw_single_rate",
                    "bw_duplex_rate",
                    "color_single_rate",
                    "color_duplex_rate",
                    "spiral_rate",
                    "lamination_rate",
                    "demand_fee_rate",
                    "paper_stock",
                    "printer_1_label",
                    "printer_1_mode",
                    "printer_2_label",
                    "printer_2_mode",
                    "printer_3_label",
                    "printer_3_mode",
                    "printer_4_label",
                    "printer_4_mode",
                    "shop_user",
                ]
                for k in allowed_keys:
                    if k in data and str(data[k]).strip() != "":
                        conn.execute(
                            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                            (k, str(data[k]).strip()),
                        )
                if "google_verification_code" in data:
                    clean_gcode = extract_google_verification_token(data.get("google_verification_code", ""))
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES ('google_verification_code', ?)",
                        (clean_gcode,),
                    )
                if data.get("shop_pass") and str(data["shop_pass"]).strip():
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES ('shop_pass', ?)",
                        (str(data["shop_pass"]).strip(),),
                    )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        if path == "/api/print-jobs/claim":
            slot = (data.get("printer_slot") or "PRINTER-1").strip().upper()
            pc_name = (data.get("pc_name") or "PC-1").strip()
            win_printer = (data.get("windows_printer") or "Default").strip()
            modes = [m.strip().lower() for m in (data.get("supported_color_modes") or ["bw", "color"])]

            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    """INSERT OR REPLACE INTO agents (printer_slot, pc_name, windows_printer, supported_modes, last_seen)
                       VALUES (?, ?, ?, ?, ?)""",
                    (slot, pc_name, win_printer, ",".join(modes), time.time()),
                )

                job = conn.execute(
                    """SELECT * FROM print_jobs
                       WHERE status = 'queued' AND UPPER(target_printer) = ?
                       ORDER BY created_at ASC LIMIT 1""",
                    (slot,),
                ).fetchone()

                if not job and modes:
                    placeholders = ",".join("?" for _ in modes)
                    job = conn.execute(
                        f"""SELECT * FROM print_jobs
                            WHERE status = 'queued' AND LOWER(target_printer) = 'auto'
                              AND LOWER(color_mode) IN ({placeholders})
                            ORDER BY created_at ASC LIMIT 1""",
                        tuple(modes),
                    ).fetchone()

                if job:
                    conn.execute(
                        "UPDATE print_jobs SET status = 'claimed', claimed_by = ? WHERE job_id = ?",
                        (slot, job["job_id"]),
                    )
                    conn.execute(
                        "UPDATE orders SET printed_by = ? WHERE order_id = ?",
                        (slot, job["order_id"]),
                    )
                    conn.commit()
                    job_dict = dict(job)
                    conn.close()
                    return self.send_json({"ok": True, "job": job_dict})

                conn.commit()
                conn.close()
            return self.send_json({"ok": True, "job": None})

        if path == "/api/print-jobs/complete":
            job_id = (data.get("job_id") or "").strip()
            slot = (data.get("printer_slot") or "").strip()
            with DB_LOCK:
                conn = get_db()
                jrow = conn.execute("SELECT * FROM print_jobs WHERE job_id = ?", (job_id,)).fetchone()
                if jrow:
                    conn.execute("UPDATE print_jobs SET status = 'done' WHERE job_id = ?", (job_id,))
                    rem = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM print_jobs WHERE order_id = ? AND status != 'done'",
                        (jrow["order_id"],),
                    ).fetchone()
                    if int(rem["cnt"] or 0) == 0:
                        now_str = now_ist_str()
                        conn.execute(
                            "UPDATE orders SET status = 'completed', printed_by = ?, updated_at = ? WHERE order_id = ?",
                            (slot, now_str, jrow["order_id"]),
                        )
                conn.commit()
                conn.close()
            return self.send_json({"ok": True})

        self.send_error(404, "Endpoint not found")


if __name__ == "__main__":
    init_db()
    port = int(os.getenv("PORT", "8000"))
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        local_ip = "127.0.0.1"

    print("=" * 72)
    print("  SMARTPRINT PRO V6 IS RUNNING! (Google Search Ready • Complete->History)")
    print(f"  Student / Faculty Portal : http://{local_ip}:{port}/")
    print(f"  Shopkeeper Private Link  : http://{local_ip}:{port}/shopkeeper")
    print("=" * 72)
    server = ThreadedHTTPServer(("0.0.0.0", port), SmartPrintHandler)
    server.serve_forever()
