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


def post_json(api_base, path, payload):
    url = f"{api_base.rstrip('/')}{path}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(api_base, file_id, filename):
    url = f"{api_base.rstrip('/')}/api/files/{file_id}"
    safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in filename)
    out_path = os.path.join(tempfile.gettempdir(), f"smartprint_{file_id}_{safe_name}")
    urllib.request.urlretrieve(url, out_path)
    return out_path


def execute_windows_print(file_path, copies, duplex, page_range, printer_name=""):
    copies = max(1, int(copies))
    duplex_str = "duplex" if duplex else "simplex"
    pr = (page_range or "").strip()

    if SUMATRA_EXE and file_path.lower().endswith(".pdf"):
        settings_parts = [duplex_str, f"{copies}x"]
        if pr and pr.lower() != "all":
            settings_parts.append(pr)
        settings = ",".join(settings_parts)
        cmd = [SUMATRA_EXE]
        if printer_name:
            cmd.extend(["-print-to", printer_name])
        else:
            cmd.append("-print-to-default")
        cmd.extend(["-print-settings", settings, "-silent", file_path])
        subprocess.run(cmd, check=True)
        return

    if printer_name:
        try:
            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f'(New-Object -ComObject WScript.Network).SetDefaultPrinter("{printer_name}")',
                ],
                check=False,
            )
            time.sleep(0.4)
        except Exception:
            pass

    for _ in range(copies):
        os.startfile(file_path, "print")
        time.sleep(1.8)


def run_agent_loop(
    api_base=API_BASE,
    pc_name=PC_NAME,
    printer_slot=PRINTER_SLOT,
    printer_name=PRINTER_NAME,
    supported_modes=SUPPORTED_MODES,
    enable_real_print=ENABLE_REAL_PRINT,
    stop_event=None,
    log_fn=print,
):
    slot = printer_slot.strip().upper()
    modes = [m.strip().lower() for m in supported_modes if m.strip()]
    log_fn(f"[{slot}] Connected to {api_base} | Target: {printer_name or 'Windows Default'} | Modes: {','.join(modes).upper()}")

    while True:
        if stop_event is not None and stop_event.is_set():
            log_fn(f"[{slot}] Stopped.")
            break
        try:
            res = post_json(
                api_base,
                "/api/print-jobs/claim",
                {
                    "printer_slot": slot,
                    "pc_name": pc_name,
                    "windows_printer": printer_name or "Windows Default",
                    "supported_color_modes": modes,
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

            log_fn(
                f"[{slot}] Printing Token #{job.get('token_num', 0):02d} • {fname} "
                f"(Pages: {page_range}, {job.get('color_mode', 'bw').upper()}, {copies}x)"
            )

            local_path = download_file(api_base, job["file_id"], fname)
            if enable_real_print and platform.system() == "Windows":
                execute_windows_print(local_path, copies, duplex, page_range, printer_name)
            else:
                time.sleep(1.0)

            post_json(
                api_base,
                "/api/print-jobs/complete",
                {"job_id": jid, "printer_slot": slot},
            )
            log_fn(f"[{slot}] Completed Job {jid} -> Moved to History!")

        except urllib.error.URLError as e:
            log_fn(f"[{slot}] Reconnecting ({e.reason})...")
            time.sleep(3.0)
        except Exception as exc:
            log_fn(f"[{slot}] Error: {exc}")
            time.sleep(2.5)


if __name__ == "__main__":
    run_agent_loop()
