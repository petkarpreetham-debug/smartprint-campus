import json
import os
import platform
import socket
import subprocess
import tempfile
import time
import urllib.request
import urllib.error

API_BASE = os.getenv("SMARTPRINT_API_BASE", "http://localhost:8000").rstrip("/")
PC_NAME = os.getenv("PC_NAME", socket.gethostname())
PRINTER_SLOT = os.getenv("PRINTER_SLOT", "PRINTER-1").strip().upper()
PRINTER_NAME = os.getenv("PRINTER_NAME", "").strip()
SUPPORTED_MODES = [
    m.strip().lower()
    for m in os.getenv("SUPPORTED_COLOR_MODES", "bw,color").split(",")
    if m.strip()
]
ENABLE_REAL_PRINT = os.getenv("ENABLE_REAL_WINDOWS_PRINT", "1") == "1"


def find_sumatra():
    custom = os.getenv("SUMATRA_PATH", "").strip()
    if custom and os.path.exists(custom):
        return custom
    candidates = [
        r"C:\Program Files\SumatraPDF\SumatraPDF.exe",
        r"C:\Program Files (x86)\SumatraPDF\SumatraPDF.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\SumatraPDF\SumatraPDF.exe"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return ""


SUMATRA_EXE = find_sumatra()


def post_json(path, payload):
    url = f"{API_BASE}{path}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(file_id, filename):
    url = f"{API_BASE}/api/files/{file_id}"
    safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in filename)
    out_path = os.path.join(tempfile.gettempdir(), f"smartprint_{file_id}_{safe_name}")
    urllib.request.urlretrieve(url, out_path)
    return out_path


def execute_windows_print(file_path, copies, duplex, page_range):
    copies = max(1, int(copies))
    duplex_str = "duplex" if duplex else "simplex"
    pr = (page_range or "").strip()

    # Use SumatraPDF if installed (supports exact printer name + custom page ranges!)
    if SUMATRA_EXE and file_path.lower().endswith(".pdf"):
        settings_parts = [duplex_str, f"{copies}x"]
        if pr and pr.lower() != "all":
            settings_parts.append(pr)
        settings = ",".join(settings_parts)
        cmd = [SUMATRA_EXE]
        if PRINTER_NAME:
            cmd.extend(["-print-to", PRINTER_NAME])
        else:
            cmd.append("-print-to-default")
        cmd.extend(["-print-settings", settings, "-silent", file_path])
        subprocess.run(cmd, check=True)
        return

    # Fallback: Built-in Windows print verb (uses default printer or temporarily sets target printer)
    if PRINTER_NAME:
        try:
            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f'(New-Object -ComObject WScript.Network).SetDefaultPrinter("{PRINTER_NAME}")',
                ],
                check=False,
            )
            time.sleep(0.4)
        except Exception:
            pass

    for _ in range(copies):
        os.startfile(file_path, "print")
        time.sleep(1.8)


def main():
    print("=" * 72)
    print(f"  SMARTPRINT PRO PRINTER AGENT — {PRINTER_SLOT}")
    print(f"  Cloud Server   : {API_BASE}")
    print(f"  Workstation    : {PC_NAME}")
    print(f"  Target Printer : {PRINTER_NAME or 'Windows Default Printer'}")
    print(f"  Color Modes    : {', '.join(SUPPORTED_MODES).upper()}")
    print(f"  SumatraPDF     : {'FOUND (Exact Printer + Page Range Ready)' if SUMATRA_EXE else 'Not installed (Using Windows Default Print)'}")
    print(f"  Direct Print   : {'ENABLED' if ENABLE_REAL_PRINT else 'SIMULATION'}")
    print("=" * 72)

    while True:
        try:
            res = post_json(
                "/api/print-jobs/claim",
                {
                    "printer_slot": PRINTER_SLOT,
                    "pc_name": PC_NAME,
                    "windows_printer": PRINTER_NAME or "Windows Default",
                    "supported_color_modes": SUPPORTED_MODES,
                },
            )
            job = res.get("job")
            if not job:
                time.sleep(1.5)
                continue

            jid = job["job_id"]
            fname = job["filename"]
            copies = job.get("copies", 1)
            duplex = bool(job.get("duplex", False))
            page_range = job.get("page_range", "all")
            finishing = job.get("finishing", "none")

            print(
                f"\n[PRINTING] Job {jid} | Token #{job.get('token_num', 0):02d} | {fname} | "
                f"Pages: {page_range} | {job.get('color_mode', 'bw').upper()} | "
                f"Copies: {copies} | Finishing: {finishing}"
            )

            local_path = download_file(job["file_id"], fname)
            if ENABLE_REAL_PRINT and platform.system() == "Windows":
                execute_windows_print(local_path, copies, duplex, page_range)
            else:
                time.sleep(1.0)

            post_json(
                "/api/print-jobs/complete",
                {"job_id": jid, "printer_slot": PRINTER_SLOT},
            )
            print(f"[COMPLETED] Job {jid} finished on {PRINTER_SLOT}!")

        except urllib.error.URLError as e:
            print(f"[WAITING] Reconnecting to server ({e.reason})...")
            time.sleep(3.0)
        except Exception as exc:
            print(f"[ERROR] {exc}")
            time.sleep(2.5)


if __name__ == "__main__":
    main()
