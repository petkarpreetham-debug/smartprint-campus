import json
import os
import platform
import socket
import subprocess
import time
from urllib.request import Request, urlopen

API_BASE = os.getenv("SMARTPRINT_API_BASE", "http://localhost:8000").rstrip("/")
AGENT_ID = os.getenv("AGENT_ID", socket.gethostname())
ENABLE_REAL_PRINT = os.getenv("ENABLE_REAL_WINDOWS_PRINT", "1") == "1"
DOWNLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spool_cache")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


def post(path, data):
    req = Request(
        f"{API_BASE}{path}",
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def download(file_id, filename):
    p = os.path.join(DOWNLOAD_DIR, f"{file_id}_{filename}")
    with urlopen(f"{API_BASE}/api/files/{file_id}/download", timeout=30) as r, open(p, "wb") as out:
        out.write(r.read())
    return p


print("=" * 60)
print(f"  SmartPrint Direct Print Agent [{AGENT_ID}]")
print(f"  Connected Server : {API_BASE}")
print(f"  Direct Printing  : {'ENABLED (Real USB Printer)' if ENABLE_REAL_PRINT else 'SIMULATION MODE'}")
print("=" * 60)

while True:
    try:
        res = post("/api/print-jobs/claim", {"agent_id": AGENT_ID, "supported_color_modes": ["bw", "color"]})
        job = res.get("job")
        if not job:
            time.sleep(1.2)
            continue
        jid = job["job_id"]
        path = download(job["file_id"], job["filename"])
        copies = max(1, int(job.get("copies", 1)))
        print(f"[{AGENT_ID}] Direct Printing '{job['filename']}' (Range: {job['page_range']}, Copies: {copies})")

        sys_name = platform.system()
        if ENABLE_REAL_PRINT and sys_name == "Windows":
            for _ in range(copies):
                os.startfile(path, "print")
                time.sleep(1.8)
        elif ENABLE_REAL_PRINT and sys_name in ("Linux", "Darwin"):
            subprocess.run(["lp", "-n", str(copies), path], check=True)
        else:
            time.sleep(1.5)

        post(f"/api/print-jobs/{jid}/status", {"agent_id": AGENT_ID, "status": "printed"})
        print(f"[{AGENT_ID}] Completed & marked done: {jid}")
    except Exception as exc:
        time.sleep(2.5)
