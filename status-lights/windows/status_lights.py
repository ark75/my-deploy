#!/usr/bin/env python3
"""note-hp Status Lights — Proxy + Agent (tkinter)."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "status-lights"
PID_FILE = APP_DIR / "status-lights.pid"
STATUS_FILE = APP_DIR / "last-status.json"
LOG_FILE = Path(os.environ.get("TEMP", ".")) / "status-lights.log"

# pythonw has no console; a bare subprocess still pops a window for powershell/netstat/tasklist.
CREATE_NO_WINDOW = 0x08000000


def _hidden() -> dict:
    return {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}

PROXY_HOST = "192.168.0.54"
PROXY_PORT = 10809
PROXY_URL = f"http://{PROXY_HOST}:{PROXY_PORT}"
WORKER_NAME = "note-hp"
POLL_SECONDS = 3
HTTPS_TIMEOUT = 5

GREEN = "#2ecc71"
RED = "#e74c3c"
BG = "#2c2c2c"


def log(msg: str) -> None:
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def tcp_ok(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def https_via_proxy(url: str) -> tuple[bool, str]:
    proxy = urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL})
    opener = urllib.request.build_opener(proxy)
    try:
        with opener.open(url, timeout=HTTPS_TIMEOUT) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            return True, f"HTTP {code}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def check_proxy() -> dict:
    if not tcp_ok(PROXY_HOST, PROXY_PORT):
        return {"ok": False, "detail": f"TCP {PROXY_HOST}:{PROXY_PORT} fail"}
    detail = "proxy HTTPS fail"
    for url in ("https://cursor.com/", "https://api2.cursor.sh/"):
        ok, detail = https_via_proxy(url)
        if ok:
            return {"ok": True, "detail": f"via {PROXY_URL} → {url} {detail}"}
    return {"ok": False, "detail": f"proxy HTTPS fail ({detail})"}


def _node_cmdlines() -> list[tuple[int, str]]:
    helper = APP_DIR / "_list_node.ps1"
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        # Use ASCII unit separator to avoid PS quoting issues
        helper.write_text(
            "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
            "ForEach-Object { Write-Output (($_.ProcessId.ToString()) + [char]31 + [string]$_.CommandLine) }\n",
            encoding="utf-8",
        )
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(helper),
            ],
            text=True,
            timeout=8,
            errors="replace",
            **_hidden(),
        )
    except Exception:  # noqa: BLE001
        return []
    rows: list[tuple[int, str]] = []
    sep = chr(31)
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if sep in line:
            pid_s, cmd = line.split(sep, 1)
        elif "\t" in line:
            pid_s, cmd = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            pid_s, cmd = parts
        try:
            rows.append((int(pid_s), cmd or ""))
        except ValueError:
            continue
    return rows

def find_worker() -> tuple[int | None, str]:
    rows = _node_cmdlines()
    preferred: list[tuple[int, str]] = []
    fallback: list[tuple[int, str]] = []
    for pid, cmd in rows:
        low = cmd.lower()
        if "worker" not in low or "start" not in low:
            continue
        if "cursor-agent" not in low and "index.js" not in low:
            continue
        if f"--name {WORKER_NAME}" in cmd or f'--name "{WORKER_NAME}"' in cmd or f"--name={WORKER_NAME}" in cmd:
            preferred.append((pid, cmd))
        elif "--name" in cmd and WORKER_NAME in cmd:
            preferred.append((pid, cmd))
        else:
            fallback.append((pid, cmd))
    if preferred:
        return preferred[0][0], WORKER_NAME
    lock = Path(os.environ.get("LOCALAPPDATA", "")) / "cursor-agent" / "worker.lock"
    if fallback and lock.exists():
        return fallback[0][0], "worker"
    if lock.exists():
        for pid, cmd in rows:
            if "worker" in cmd.lower() and "start" in cmd.lower() and "cursor-agent" in cmd.lower():
                return pid, "worker"
    return None, ""


def established_to_proxy() -> bool:
    try:
        out = subprocess.check_output(
            ["netstat", "-ano"],
            text=True,
            timeout=8,
            errors="replace",
            **_hidden(),
        )
    except Exception:  # noqa: BLE001
        return False
    needle = f"{PROXY_HOST}:{PROXY_PORT}"
    for line in out.splitlines():
        if needle in line and "ESTABLISHED" in line.upper():
            return True
    return False


def check_agent(proxy_ok: bool) -> dict:
    pid, label = find_worker()
    if pid is None:
        return {"ok": False, "detail": f"no worker process --name {WORKER_NAME}", "pid": None}
    via = established_to_proxy()
    if via:
        return {
            "ok": True,
            "detail": f"pid {pid} ({label}) connected via {PROXY_HOST}:{PROXY_PORT}",
            "pid": pid,
        }
    if proxy_ok:
        return {
            "ok": True,
            "detail": f"pid {pid} ({label}) running; proxy path OK (no ESTABLISHED seen)",
            "pid": pid,
        }
    return {
        "ok": False,
        "detail": f"pid {pid} ({label}) without proxy path",
        "pid": pid,
    }


def collect_status() -> dict:
    proxy = check_proxy()
    agent = check_agent(proxy.get("ok", False))
    status = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "proxy": proxy,
        "agent": agent,
    }
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        STATUS_FILE.write_text(json.dumps(status, indent=2), encoding="utf-8")
    except OSError:
        pass
    return status


def format_status(status: dict) -> str:
    p = status["proxy"]
    a = status["agent"]
    return (
        f"proxy={'green' if p['ok'] else 'red'} {p['detail']}\n"
        f"agent={'green' if a['ok'] else 'red'} {a['detail']}"
    )


def write_pid(pid: int) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(pid), encoding="utf-8")


def read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except Exception:  # noqa: BLE001
        return None


def pid_alive(pid: int) -> bool:
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            text=True,
            timeout=5,
            errors="replace",
            **_hidden(),
        )
        return str(pid) in out and "INFO:" not in out
    except Exception:  # noqa: BLE001
        return False


def stop_ui() -> None:
    pid = read_pid()
    if pid and pid_alive(pid):
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, **_hidden())
        log(f"stopped pid {pid}")
    try:
        PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def run_ui() -> None:
    import tkinter as tk

    write_pid(os.getpid())
    log(f"ui start pid={os.getpid()}")

    root = tk.Tk()
    root.title("Status Lights")
    root.attributes("-topmost", True)
    root.resizable(False, False)
    root.configure(bg=BG)
    root.overrideredirect(True)

    frame = tk.Frame(root, bg=BG, padx=10, pady=8)
    frame.pack()

    proxy_dot = tk.Canvas(frame, width=22, height=22, bg=BG, highlightthickness=0)
    proxy_dot.grid(row=0, column=0, padx=(0, 8))
    agent_dot = tk.Canvas(frame, width=22, height=22, bg=BG, highlightthickness=0)
    agent_dot.grid(row=0, column=1)

    proxy_oval = proxy_dot.create_oval(2, 2, 20, 20, fill=RED, outline="")
    agent_oval = agent_dot.create_oval(2, 2, 20, 20, fill=RED, outline="")

    drag = {"x": 0, "y": 0}

    def start_drag(e):
        drag["x"], drag["y"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()

    def on_drag(e):
        root.geometry(f"+{e.x_root - drag['x']}+{e.y_root - root.winfo_y()}")

    def quit_app(_=None):
        stop_ui()
        root.destroy()

    menu = tk.Menu(root, tearoff=0)
    menu.add_command(label="Quit", command=quit_app)

    for w in (root, frame, proxy_dot, agent_dot):
        w.bind("<Button-1>", start_drag)
        w.bind("<B1-Motion>", on_drag)
        w.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))

    state = {"status": None}

    def poller():
        while True:
            try:
                state["status"] = collect_status()
            except Exception as e:  # noqa: BLE001
                log(f"poll error: {e}")
            time.sleep(POLL_SECONDS)

    threading.Thread(target=poller, daemon=True).start()

    def refresh():
        st = state["status"]
        if st:
            proxy_dot.itemconfig(proxy_oval, fill=GREEN if st["proxy"]["ok"] else RED)
            agent_dot.itemconfig(agent_oval, fill=GREEN if st["agent"]["ok"] else RED)
        root.after(500, refresh)

    root.update_idletasks()
    sh = root.winfo_screenheight()
    root.geometry(f"+40+{max(40, sh - 120)}")
    refresh()
    root.mainloop()


def cmd_status() -> int:
    st = collect_status()
    print(format_status(st))
    return 0 if st["proxy"]["ok"] and st["agent"]["ok"] else 1


def cmd_start() -> int:
    existing = read_pid()
    if existing and pid_alive(existing):
        print(f"already running pid {existing}")
        return 0
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pythonw if pythonw.exists() else sys.executable)
    script = str(Path(__file__).resolve())
    proc = subprocess.Popen(
        [exe, script, "ui"],
        cwd=str(APP_DIR),
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.8)
    print(f"started pid {proc.pid}")
    return 0


def cmd_stop() -> int:
    stop_ui()
    print("stopped")
    return 0


def cmd_restart() -> int:
    cmd_stop()
    time.sleep(0.5)
    return cmd_start()


def main(argv: list[str]) -> int:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    action = (argv[1] if len(argv) > 1 else "status").lower()
    if action == "ui":
        run_ui()
        return 0
    if action == "status":
        return cmd_status()
    if action == "start":
        return cmd_start()
    if action == "stop":
        return cmd_stop()
    if action == "restart":
        return cmd_restart()
    print("usage: status_lights.py [status|start|stop|restart|ui]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
