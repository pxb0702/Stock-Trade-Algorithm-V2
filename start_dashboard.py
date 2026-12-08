"""
One-Click Launcher for 中频突破做T (midfreq_t0) Dashboard
Runs on http://127.0.0.1:5002 (different from swing_daily's 127.0.0.1:5000).
Usage:
    python midfreq_t0/start_dashboard.py
"""

import os
import sys
import threading
import time
import webbrowser

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from config import SERVER_HOST, SERVER_PORT
from web.app import app


def open_browser(port: int):
    time.sleep(1.2)
    url = f"http://127.0.0.1:{port}"
    print(f"[Dashboard V2] Opening web browser at {url} ...")
    webbrowser.open(url)


if __name__ == "__main__":
    print("=" * 68)
    print("🚀 Starting 中频突破做T (midfreq_t0) Dashboard...")
    print(f"📊 Access URL: http://127.0.0.1:{SERVER_PORT}  (swing_daily stays at http://127.0.0.1:5000)")
    print("=" * 68)

    threading.Thread(target=open_browser, args=(SERVER_PORT,), daemon=True).start()
    app.run(host=SERVER_HOST, port=SERVER_PORT, debug=False)
