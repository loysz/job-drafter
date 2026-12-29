"""Silent background launcher for the Job Drafter Streamlit dashboard.

Intended to be invoked by `Run Job Drafter (Silent).vbs` via `pythonw.exe`
so no black console window stays open on Windows.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PORT = 8501
URL = f"http://localhost:{PORT}"
HEALTH_URL = f"http://127.0.0.1:{PORT}/_stcore/health"
LOG_FILE = BASE_DIR / "app.log"


def _ensure_streamlit_credentials() -> None:
    """Create empty Streamlit credentials.toml so first-run prompt never blocks."""
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    creds_path = home / ".streamlit" / "credentials.toml"
    if creds_path.is_file():
        return
    try:
        creds_path.parent.mkdir(parents=True, exist_ok=True)
        creds_path.write_text('[general]\nemail = ""\n', encoding="utf-8")
    except OSError:
        pass


def _is_server_healthy(timeout: float = 1.5) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(HEALTH_URL, timeout=timeout) as resp:
            return resp.status == 200 and resp.read().decode("utf-8", "replace").strip() == "ok"
    except Exception:
        return False


def main() -> int:
    os.chdir(BASE_DIR)
    _ensure_streamlit_credentials()

    # Reuse the already-running dashboard instead of spawning duplicates.
    if _is_server_healthy():
        webbrowser.open(URL)
        return 0

    venv_python = BASE_DIR / ".venv" / "Scripts" / "python.exe"
    python_exe = str(venv_python) if venv_python.is_file() else sys.executable

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [
        python_exe,
        "-m",
        "streamlit",
        "run",
        str(BASE_DIR / "app.py"),
        "--server.port",
        str(PORT),
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
    ]

    with LOG_FILE.open("a", encoding="utf-8") as log_handle:
        subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdout=log_handle,
            stderr=log_handle,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=False,
        )

    for _ in range(40):
        time.sleep(0.5)
        if _is_server_healthy():
            break

    webbrowser.open(URL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
