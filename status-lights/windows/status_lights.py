#!/usr/bin/env python3
"""Always-on-top status lights for note-hp (Windows).

Desktop overlay (no tray, no taskbar). Autostarts via Scheduled Task /
Startup VBS like a user-level service.

Lights (polled every few seconds):
  Proxy — TCP 192.168.0.54:10809 every poll + HTTPS to cursor.com/api2 via that
          proxy at most every HTTPS_INTERVAL_SEC
  Agent — a local `agent worker start` process is running and usable
          (.running/<pid> markers confirmed by command line; never WMI — it hangs)
  Tickets (Б) — ticket-watch heartbeat (tickets.mos.ru → Telegram); click opens
          the tickets page in the default browser

Settings: STATUS_LIGHTS_* env vars or config.json next to this script.

Also: meeting record start/stop icon buttons + recording indicator
(WASAPI loopback via meeting-recorder).
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# --- config ---
# Precedence: STATUS_LIGHTS_* env var > config.json next to the script > default.
INSTALL_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "status-lights"
CONFIG_FILE = INSTALL_DIR / "config.json"


def _load_config() -> dict:
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


_CONFIG = _load_config()


def _setting(key: str, default: str) -> str:
    env = (os.environ.get(f"STATUS_LIGHTS_{key.upper()}") or "").strip()
    if env:
        return env
    value = _CONFIG.get(key)
    if value is not None and str(value).strip():
        return str(value).strip()
    return default


def _float_setting(key: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(_setting(key, str(default)))
    except ValueError:
        value = default
    return max(lo, min(hi, value))


PROXY_HOST = _setting("proxy_host", "192.168.0.54")
try:
    PROXY_PORT = int(_setting("proxy_port", "10809"))
except ValueError:
    PROXY_PORT = 10809
PROXY_URL = f"http://{PROXY_HOST}:{PROXY_PORT}"
HTTPS_TARGETS = (
    "https://cursor.com/",
    "https://api2.cursor.sh/",
)
# Empty = any `agent worker start` process counts; set to require `--name <WORKER_NAME>`.
WORKER_NAME = _setting("worker_name", "")
POLL_SECONDS = 3.0
TCP_TIMEOUT = 2.0
HTTPS_TIMEOUT = 5.0
# HTTPS through the proxy is probed at most this often; TCP is checked every poll.
HTTPS_INTERVAL_SEC = _float_setting("https_interval", 45.0, 30.0, 600.0)

PID_FILE = INSTALL_DIR / "status-lights.pid"
STATE_FILE = INSTALL_DIR / "last-status.json"
POS_FILE = INSTALL_DIR / "window-position.json"
LOG_FILE = Path(os.environ.get("TEMP", ".")) / "status-lights.log"
# Default = bottom-left above taskbar (work area), not under it
DEFAULT_POS_X = 20
DEFAULT_POS_Y = 980
MEETING_PY = Path(os.environ.get("LOCALAPPDATA", "")) / "meeting-recorder" / "meeting.py"
MEETING_RECORDINGS = Path(os.environ.get("LOCALAPPDATA", "")) / "meeting-recorder" / "recordings"
MEETING_SHARED_ROOT_FILE = (
    Path(os.environ.get("LOCALAPPDATA", "")) / "meeting-recorder" / "shared-root.txt"
)
DEFAULT_MEETING_SHARED = Path(r"\\192.168.0.54\user\data\meetings")
MEETING_STATE_FILE = Path(os.environ.get("LOCALAPPDATA", "")) / "meeting-recorder" / "current.json"
POSTPROCESS_PID_NAME = "postprocess.pid"
SPEAKERS_PY = Path(os.environ.get("LOCALAPPDATA", "")) / "meeting-speakers" / "speakers.py"
PYTHON_EXE = Path(
    _setting(
        "python",
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python312" / "python.exe"),
    )
)
STT_STALE_SEC = 12 * 60  # hide "running" if progress file not updated
PIPELINE_STALE_SEC = 15 * 60
STT_COLOR = "#f1c40f"
GIGA_COLOR = "#5dade2"
KB_COLOR = "#58d68d"
PIPE_COLOR = "#f5b041"
BADGE_DONE = "#8a8a8a"  # finished stage chip (still visible in the row)

GREEN = "#2ecc71"
RED = "#e74c3c"
AMBER = "#f39c12"  # ticket-watch: sales/seats available
DIM = "#2c2c2c"
LABEL = "#dddddd"
BTN_BG = "#3a3a3a"
BTN_FG = "#f0f0f0"
REC_ON = "#ff3b30"
REC_OFF = "#555555"

TICKET_WATCH_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "ticket-watch"
TICKET_PID_FILE = TICKET_WATCH_DIR / "ticket-watch.pid"
TICKET_HEARTBEAT_FILE = TICKET_WATCH_DIR / "heartbeat.json"
TICKET_STATE_FILE = TICKET_WATCH_DIR / "state.json"
TICKET_HB_STALE_SEC = 90.0  # heartbeat every ~30s while serve runs
TICKET_CONFIG_FILE = TICKET_WATCH_DIR / "config.json"
DEFAULT_TICKETS_URL = "https://tickets.mos.ru/widget/wv2/?eventId=96298&agentId=museum171_nonmos"
CLICK_SLOP_PX = 4  # press→release movement below this is a click, not a drag


def tickets_url() -> str:
    """Page opened by a click on the Б lamp: env/config, else ticket-watch's widget_url."""
    configured = _setting("tickets_url", "")
    if configured:
        return configured
    try:
        cfg = json.loads(TICKET_CONFIG_FILE.read_text(encoding="utf-8"))
        url = str(cfg.get("widget_url") or "").strip() if isinstance(cfg, dict) else ""
        if url.startswith(("https://", "http://")):
            return url
    except (OSError, json.JSONDecodeError):
        pass
    return DEFAULT_TICKETS_URL


def open_tickets_page() -> None:
    url = tickets_url()
    log(f"open tickets page {url}")
    try:
        webbrowser.open(url)
    except Exception as e:  # noqa: BLE001
        log(f"open tickets page failed: {e}")

# Win32: keep overlay above other windows (tk -topmost alone is not enough).
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_APPWINDOW = 0x00040000
TOPMOST_REASSERT_MS = 2000


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


@dataclass
class CheckResult:
    ok: bool
    detail: str
    color: Optional[str] = None  # optional lamp override (e.g. amber)


def tcp_ok(host: str, port: int, timeout: float = TCP_TIMEOUT) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def https_via_proxy(url: str, timeout: float = HTTPS_TIMEOUT) -> tuple[bool, str]:
    handlers = [urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL})]
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "status-lights/note-hp"},
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            if 200 <= int(code) < 500:
                return True, f"{url} HTTP {code}"
            return False, f"{url} HTTP {code}"
    except Exception as e:  # noqa: BLE001 — surface any probe failure as red
        return False, f"{url} {type(e).__name__}: {e}"


_https_cache: dict = {"at": None, "result": None}
_https_lock = threading.Lock()


def _probe_https() -> CheckResult:
    last_err = "no HTTPS target tried"
    for url in HTTPS_TARGETS:
        ok, detail = https_via_proxy(url)
        if ok:
            return CheckResult(True, f"via {PROXY_URL} → {detail}")
        last_err = detail
    return CheckResult(False, f"proxy HTTPS failed: {last_err}")


def check_proxy() -> CheckResult:
    """TCP every call; HTTPS via the proxy at most once per HTTPS_INTERVAL_SEC."""
    if not tcp_ok(PROXY_HOST, PROXY_PORT):
        return CheckResult(False, f"TCP {PROXY_HOST}:{PROXY_PORT} failed")
    with _https_lock:
        now = time.monotonic()
        at = _https_cache["at"]
        if at is None or now - at >= HTTPS_INTERVAL_SEC:
            result = _probe_https()
            _https_cache["at"] = time.monotonic()
            _https_cache["result"] = result
            log(f"https check ok={result.ok} {result.detail}")
            return result
        cached: CheckResult = _https_cache["result"]
    return CheckResult(cached.ok, f"{cached.detail} (https {now - at:.0f}s ago)")


def process_alive(pid: int) -> bool:
    """True if pid is still running. Uses Win32 OpenProcess — never WMI/tasklist."""
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    # PROCESS_QUERY_LIMITED_INFORMATION
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, 0, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) == 0:
            return False
        return int(code.value) == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


def process_cmdline(pid: int) -> Optional[str]:
    """Command line of pid via NtQueryInformationProcess (no WMI); None if unreadable."""
    if sys.platform != "win32" or pid <= 0:
        return None
    kernel32 = ctypes.windll.kernel32
    ntdll = ctypes.windll.ntdll
    handle = kernel32.OpenProcess(0x1000, 0, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        size = wintypes.ULONG(0)
        # ProcessCommandLineInformation = 60 (Windows 8.1+)
        ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(size))
        if size.value == 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        status = ntdll.NtQueryInformationProcess(
            handle, 60, buf, size.value, ctypes.byref(size)
        )
        if status != 0:
            return None
        us = _UNICODE_STRING.from_buffer(buf)
        if not us.Buffer or not us.Length:
            return ""
        return ctypes.wstring_at(us.Buffer, us.Length // 2)
    except Exception:  # noqa: BLE001
        return None
    finally:
        kernel32.CloseHandle(handle)


def process_image_name(pid: int) -> str:
    """Lower-case exe file name of pid ("" if unreadable)."""
    if sys.platform != "win32" or pid <= 0:
        return ""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, 0, int(pid))
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return Path(buf.value).name.lower()
    finally:
        kernel32.CloseHandle(handle)


def is_status_lights_process(pid: int) -> bool:
    """True only for python(w).exe running status_lights.py."""
    if process_image_name(pid) not in ("python.exe", "pythonw.exe"):
        return False
    cmd = (process_cmdline(pid) or "").lower()
    return "status_lights.py" in cmd


def is_worker_cmdline(cmd: str) -> bool:
    """`agent worker start ...` (optionally `--name WORKER_NAME`), not an interactive CLI."""
    if not re.search(r"(^|\s)worker\s+start(\s|$)", cmd):
        return False
    if not WORKER_NAME:
        return True
    m = re.search(r"--name(?:=|\s+)\"?([^\s\"]+)", cmd)
    return bool(m) and m.group(1) == WORKER_NAME


def worker_name_of(cmd: str) -> str:
    m = re.search(r"--name(?:=|\s+)\"?([^\s\"]+)", cmd or "")
    return m.group(1) if m else "?"


def _cursor_agent_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", "")) / "cursor-agent"


def _live_marker_pids() -> list[int]:
    """Live PIDs from cursor-agent versions/*/.running/<pid> markers (CLI and workers)."""
    pids: list[int] = []
    versions = _cursor_agent_dir() / "versions"
    try:
        if versions.is_dir():
            for running_dir in versions.glob("*/.running"):
                if not running_dir.is_dir():
                    continue
                for marker in running_dir.iterdir():
                    if not marker.name.isdigit():
                        continue
                    pid = int(marker.name)
                    if pid not in pids and process_alive(pid):
                        pids.append(pid)
    except OSError as e:
        log(f"cursor-agent markers: {e}")
    return pids


def _worker_lock_pid() -> Optional[int]:
    """PID written in cursor-agent/worker.lock, if any (the lock is often empty)."""
    try:
        text = (_cursor_agent_dir() / "worker.lock").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    m = re.search(r"\d+", text)
    return int(m.group(0)) if m else None


def find_worker_pids() -> tuple[list[int], list[int]]:
    """(worker pids, other live cursor-agent pids) without WMI.

    Get-CimInstance Win32_Process hangs on this machine, so candidates come from
    the .running markers cursor-agent writes plus a PID in worker.lock; each is
    confirmed by its command line (`worker start`).
    """
    candidates = _live_marker_pids()
    lock_pid = _worker_lock_pid()
    if lock_pid and lock_pid not in candidates and process_alive(lock_pid):
        candidates.append(lock_pid)
    workers: list[int] = []
    others: list[int] = []
    for pid in candidates:
        cmd = process_cmdline(pid)
        if cmd and is_worker_cmdline(cmd):
            workers.append(pid)
        else:
            others.append(pid)
    return workers, others


def worker_has_proxy_tcp(pids: list[int]) -> bool:
    """True if any worker pid has ESTABLISHED TCP to the Happ LAN proxy."""
    if not pids:
        return False
    want = {str(p) for p in pids}
    needle = f"{PROXY_HOST}:{PROXY_PORT}"
    try:
        r = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in (r.stdout or "").splitlines():
        if "ESTABLISHED" not in line.upper():
            continue
        if needle not in line:
            continue
        parts = line.split()
        if parts and parts[-1] in want:
            return True
    return False


def check_agent(proxy_ok: bool) -> CheckResult:
    """Green only when a real `agent worker start` process is alive and usable.

    Usable = Cursor via proxy OK, or the worker holds an ESTABLISHED TCP to the proxy.
    Interactive cursor-agent CLI sessions and a leftover worker.lock do not count.
    Avoid WMI — it can hang and freeze the Agent lamp.
    """
    workers, others = find_worker_pids()
    if not workers:
        parts = [f"no worker process{f' --name {WORKER_NAME}' if WORKER_NAME else ''}"]
        if others:
            parts.append(f"cursor-agent pid {','.join(map(str, others))} not a worker")
        lock_pid = _worker_lock_pid()
        if (_cursor_agent_dir() / "worker.lock").exists():
            parts.append(
                f"worker.lock pid {lock_pid} not a live worker" if lock_pid else "worker.lock has no pid"
            )
        return CheckResult(False, "; ".join(parts))

    pid_s = ",".join(str(p) for p in workers)
    names = ",".join(sorted({worker_name_of(process_cmdline(p) or "") for p in workers}))
    if proxy_ok:
        return CheckResult(True, f"worker pid {pid_s} ({names}) running; Cursor via proxy OK")
    if worker_has_proxy_tcp(workers):
        return CheckResult(
            True,
            f"worker pid {pid_s} ({names}) connected via {PROXY_HOST}:{PROXY_PORT}",
        )
    return CheckResult(False, f"worker pid {pid_s} ({names}) running but proxy path down")


def write_state(
    proxy: CheckResult,
    agent: CheckResult,
    meeting: Optional[dict] = None,
    tickets: Optional[CheckResult] = None,
) -> None:
    payload = {
        "ts": time.time(),
        "proxy": {"ok": proxy.ok, "detail": proxy.detail},
        "agent": {"ok": agent.ok, "detail": agent.detail},
        "meeting": meeting or {},
    }
    if tickets is not None:
        payload["tickets"] = {
            "ok": tickets.ok,
            "detail": tickets.detail,
            "color": tickets.color,
        }
    try:
        INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        pass


def _read_ticket_pid() -> Optional[int]:
    try:
        text = TICKET_PID_FILE.read_text(encoding="utf-8").strip()
        return int(text) if text else None
    except (OSError, ValueError):
        return None


def check_tickets() -> CheckResult:
    """Green while ticket-watch serve is alive (fresh heartbeat); amber if seats available."""
    pid = _read_ticket_pid()
    if not pid or not process_alive(pid):
        return CheckResult(False, "ticket-watch not running")

    hb: dict = {}
    hb_age: Optional[float] = None
    if not TICKET_HEARTBEAT_FILE.exists():
        return CheckResult(False, f"pid {pid} no heartbeat.json")
    try:
        hb = json.loads(TICKET_HEARTBEAT_FILE.read_text(encoding="utf-8"))
        ts = float(hb.get("ts") or 0)
        if ts > 0:
            hb_age = time.time() - ts
    except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError):
        hb = {}
    if hb_age is None:
        return CheckResult(False, f"pid {pid} heartbeat.json unreadable or without ts")

    if hb_age > TICKET_HB_STALE_SEC:
        return CheckResult(
            False,
            f"pid {pid} heartbeat stale {hb_age:.0f}s (>{TICKET_HB_STALE_SEC:.0f}s)",
        )

    status = str(hb.get("status") or "")
    name = str(hb.get("event_name") or "")
    detail_map = hb.get("detail") if isinstance(hb.get("detail"), dict) else {}
    if not status or not name:
        # Fallback to state.json (pre-heartbeat process still OK if pid live)
        try:
            if TICKET_STATE_FILE.exists():
                st = json.loads(TICKET_STATE_FILE.read_text(encoding="utf-8"))
                status = status or str(st.get("last_status") or "")
                det = st.get("last_detail") if isinstance(st.get("last_detail"), dict) else {}
                name = name or str(det.get("name") or "")
                detail_map = detail_map or det
        except (OSError, json.JSONDecodeError):
            pass

    free = detail_map.get("total_free")
    try:
        free_n = int(free or 0)
    except (TypeError, ValueError):
        free_n = 0
    label = name or "tickets.mos.ru"
    age_s = f", hb {hb_age:.0f}s"
    # Amber only when there are actual free seats — sales open with free=0 stays green
    if free_n > 0:
        return CheckResult(
            True,
            f"pid {pid} SEATS {label} free={free_n}{age_s}",
            color=AMBER,
        )
    return CheckResult(
        True,
        f"pid {pid} {status or 'running'} {label} free={free_n}{age_s}",
    )


def load_window_position() -> tuple[int, int]:
    """Return saved (x, y); fall back to default comfortable spot."""
    try:
        if POS_FILE.exists():
            data = json.loads(POS_FILE.read_text(encoding="utf-8"))
            x = int(data.get("x"))
            y = int(data.get("y"))
            return x, y
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return DEFAULT_POS_X, DEFAULT_POS_Y


def save_window_position(x: int, y: int) -> None:
    try:
        x, y = clamp_window_position(int(x), int(y))
        INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        POS_FILE.write_text(
            json.dumps({"x": int(x), "y": int(y)}, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def _work_area() -> tuple[int, int, int, int]:
    """Primary work area (excludes taskbar): left, top, right, bottom."""
    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    wa = RECT()
    # SPI_GETWORKAREA = 48
    if not ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(wa), 0):
        user32 = ctypes.windll.user32
        return 0, 0, int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
    return int(wa.left), int(wa.top), int(wa.right), int(wa.bottom)


def clamp_window_position(x: int, y: int, width: int = 260, height: int = 56) -> tuple[int, int]:
    """Keep the whole widget inside the work area (above the taskbar)."""
    try:
        left, top, right, bottom = _work_area()
        if right <= left or bottom <= top:
            return x, y
        margin = 4
        min_x = left + margin
        max_x = max(min_x, right - width - margin)
        min_y = top + margin
        max_y = max(min_y, bottom - height - margin)
        return max(min_x, min(x, max_x)), max(min_y, min(y, max_y))
    except Exception:  # noqa: BLE001
        return x, y


def _python() -> str:
    if PYTHON_EXE.exists():
        return str(PYTHON_EXE)
    return sys.executable


def _extract_json_object(text: str) -> Optional[dict]:
    """Parse JSON even when log lines precede the payload (meeting.py log→stdout)."""
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    # Prefer last complete {...} block
    end = raw.rfind("}")
    if end < 0:
        return None
    depth = 0
    start = -1
    for i in range(end, -1, -1):
        ch = raw[i]
        if ch == "}":
            depth += 1
        elif ch == "{":
            depth -= 1
            if depth == 0:
                start = i
                break
    if start < 0:
        return None
    try:
        data = json.loads(raw[start : end + 1])
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _run_py_cli(script: Path, *args: str, timeout: float = 60.0) -> tuple[int, dict | str]:
    if not script.exists():
        return 1, f"{script.name} not found"
    creation = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            [_python(), str(script), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creation,
        )
    except subprocess.TimeoutExpired:
        return 1, "timeout"
    except OSError as e:
        return 1, str(e)
    out = (proc.stdout or "").strip()
    data = _extract_json_object(out)
    if data is not None:
        return proc.returncode, data
    return proc.returncode, out or (proc.stderr or "").strip()


def meeting_cli(*args: str, timeout: float = 60.0) -> tuple[int, dict | str]:
    """Run meeting-recorder CLI; return (code, parsed JSON or raw text)."""
    return _run_py_cli(MEETING_PY, *args, timeout=timeout)


def speakers_cli(*args: str, timeout: float = 60.0) -> tuple[int, dict | str]:
    """Run meeting-speakers CLI; return (code, parsed JSON or raw text)."""
    return _run_py_cli(SPEAKERS_PY, *args, timeout=timeout)


def meeting_is_recording() -> tuple[bool, dict]:
    """Same answer as `meeting.py status`, read from its current.json (no subprocess per poll)."""
    try:
        data = json.loads(MEETING_STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, {"status": "idle"}
    except (OSError, json.JSONDecodeError):
        return False, {}
    if not isinstance(data, dict):
        return False, {}
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    alive = process_alive(pid)
    data["alive"] = alive
    data["status"] = "recording" if alive else data.get("status", "unknown")
    return alive, data


def _postprocess_pid(session_dir: Path) -> int:
    try:
        return int((session_dir / POSTPROCESS_PID_NAME).read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        return 0


def postprocess_alive(session_dir: Path) -> bool:
    pid = _postprocess_pid(session_dir)
    if not pid or not process_alive(pid):
        return False
    cmd = (process_cmdline(pid) or "").lower()
    return "meeting.py" in cmd and "postprocess" in cmd


def start_postprocess_detached(session_dir: Path) -> Optional[int]:
    """Run `meeting.py postprocess` outside the widget so a widget exit/restart can't cut it off."""
    if not MEETING_PY.exists():
        log("postprocess: meeting.py not found")
        return None
    flags = 0
    if sys.platform == "win32":
        flags = (
            0x00000008  # DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    try:
        with open(session_dir / "postprocess.log", "ab") as out:
            proc = subprocess.Popen(
                [
                    _python(),
                    str(MEETING_PY),
                    "postprocess",
                    "--session-dir",
                    str(session_dir),
                    "--model",
                    "medium",
                ],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=flags,
                close_fds=True,
            )
        (session_dir / POSTPROCESS_PID_NAME).write_text(str(proc.pid), encoding="utf-8")
    except OSError as e:
        log(f"postprocess start failed: {e}")
        return None
    log(f"postprocess started pid={proc.pid} session={session_dir.name}")
    return proc.pid


def reconcile_postprocess() -> None:
    """Pick up the final status of detached postprocess runs (also after a widget restart).

    A finished run leaves pipeline_progress.json at done/error; if the process died
    while the file still says running, record that as an error so the badge clears.
    """
    for d in _recent_session_dirs():
        if not (d / POSTPROCESS_PID_NAME).exists() or postprocess_alive(d):
            continue
        pipe = d / "pipeline_progress.json"
        status, phase = "", ""
        try:
            data = json.loads(pipe.read_text(encoding="utf-8"))
            status = str(data.get("status") or "")
            phase = str(data.get("phase") or "")
        except (OSError, json.JSONDecodeError):
            data = {}
        if status in ("", "running"):
            status = "error"
            try:
                pipe.write_text(
                    json.dumps(
                        {
                            **data,
                            "status": "error",
                            "phase": phase or "failed",
                            "error": "postprocess exited without final status",
                            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except OSError as e:
                log(f"postprocess reconcile write: {e}")
        log(f"postprocess finished session={d.name} status={status} phase={phase}")
        try:
            (d / POSTPROCESS_PID_NAME).unlink(missing_ok=True)
        except OSError:
            pass


def _meeting_shared_root() -> Optional[Path]:
    env = (os.environ.get("MEETING_SHARED") or "").strip()
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env))
    try:
        if MEETING_SHARED_ROOT_FILE.exists():
            line = MEETING_SHARED_ROOT_FILE.read_text(encoding="utf-8").strip().splitlines()
            if line:
                candidates.append(Path(line[0].strip()))
    except OSError:
        pass
    candidates.append(DEFAULT_MEETING_SHARED)
    for root in candidates:
        try:
            if root.exists() and (root / "sessions").exists():
                return root
        except OSError:
            continue
    return None


def _recent_session_dirs(limit: int = 12) -> list[Path]:
    if not MEETING_RECORDINGS.exists():
        return []
    try:
        return sorted(
            (p for p in MEETING_RECORDINGS.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:limit]
    except OSError:
        return []


def _progress_updated_ts(data: dict, fallback_mtime: float) -> float:
    ua = str(data.get("updated_at") or "")
    if ua:
        try:
            from datetime import datetime

            return datetime.fromisoformat(ua).timestamp()
        except ValueError:
            pass
    return fallback_mtime


def _merge_stt_progress(local_dir: Path) -> Optional[dict]:
    """Freshest *running* progress only (local or NAS). Never return done/error.

    If local already finished (or pipeline done), ignore a stuck NAS
    ``queued_remote``/running marker — that caused STT yellow + GIGA/KB ok.
    """
    local = local_dir / "transcribe_progress.json"
    local_done = False
    if local.exists():
        try:
            local_data = json.loads(local.read_text(encoding="utf-8"))
            st = str(local_data.get("status") or "")
            if st in ("done", "error"):
                local_done = True
        except (OSError, json.JSONDecodeError):
            local_data = {}
            local_done = False
    else:
        local_data = {}

    pipe = local_dir / "pipeline_progress.json"
    pipe_done = False
    if pipe.exists():
        try:
            pdata = json.loads(pipe.read_text(encoding="utf-8"))
            pipe_done = str(pdata.get("status") or "") == "done"
        except (OSError, json.JSONDecodeError):
            pass
    # Transcript on disk = STT finished even if progress JSON is messy
    has_transcript = (local_dir / "transcript.txt").exists() or (
        local_dir / "transcript.labeled.txt"
    ).exists()
    if local_done or pipe_done or (has_transcript and (local_dir / "summary.md").exists()):
        return None

    now = time.time()
    candidates: list[tuple[float, dict]] = []
    if local.exists():
        try:
            data = local_data if local_data else json.loads(local.read_text(encoding="utf-8"))
            if str(data.get("status") or "") == "running":
                ts = _progress_updated_ts(data, local.stat().st_mtime)
                if now - ts <= STT_STALE_SEC:
                    if not data.get("worker"):
                        note = str(data.get("note") or "").lower()
                        data = {
                            **data,
                            "worker": "note-hp"
                            if "local" in note or "faster-whisper" in note
                            else data.get("worker"),
                        }
                    candidates.append((ts, data))
        except (OSError, json.JSONDecodeError):
            pass
    shared = _meeting_shared_root()
    if shared is not None:
        remote = shared / "sessions" / local_dir.name / "transcribe_progress.json"
        if remote.exists():
            try:
                data = json.loads(remote.read_text(encoding="utf-8"))
                if str(data.get("status") or "") == "running":
                    ts = _progress_updated_ts(data, remote.stat().st_mtime)
                    if now - ts <= STT_STALE_SEC:
                        if not data.get("worker"):
                            data = {**data, "worker": "plex-host"}
                        candidates.append((ts, data))
            except (OSError, json.JSONDecodeError):
                pass
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def _stt_where(data: dict) -> str:
    """Return short location tag: plex | note."""
    worker = str(data.get("worker") or "").lower()
    note = str(data.get("note") or "").lower()
    phase = str(data.get("phase") or "")
    if phase in ("queued_remote", "queued") or "plex" in worker:
        return "plex"
    if worker in ("note-hp", "local") or "local" in note:
        return "note"
    if "faster-whisper" in note:
        return "note"
    if worker:
        return "plex" if "plex" in worker else "note"
    return "note"


def _stt_model_short(data: dict) -> str:
    model = str(data.get("model") or "").strip().lower()
    mapping = {
        "tiny": "tiny",
        "base": "base",
        "small": "sm",
        "medium": "med",
        "large": "lg",
        "large-v2": "lg",
        "large-v3": "lg",
    }
    if model in mapping:
        return mapping[model]
    return model[:4] if model else ""


def _label_from_stt(data: dict) -> str:
    """Human badge. ASCII only — Consolas often lacks Unicode ellipsis."""
    chunk = data.get("chunk")
    chunks = data.get("chunks")
    phase = str(data.get("phase") or "")
    where = _stt_where(data)
    model = _stt_model_short(data)
    device = str(data.get("device") or "").lower()
    suf = f" {model}" if model else ""
    if device == "cuda":
        suf += " gpu"
    if phase in ("queued_remote", "queued"):
        return f"STT>{where}{suf}"
    try:
        c_i, c_n = int(chunk or 0), int(chunks or 0)
    except (TypeError, ValueError):
        c_i, c_n = 0, 0
    if c_n > 1 and c_i > 0:
        return f"STT {where}{suf} {c_i}/{c_n}"
    if phase == "load_model":
        return f"STT {where}{suf} load"
    if phase.startswith("chunk"):
        return f"STT {where}{suf} {phase.replace('chunk ', '')}"
    if phase in ("transcribe",):
        return f"STT {where}{suf} run"
    return f"STT {where}{suf}"


def _label_from_giga(data: dict) -> str:
    phase = str(data.get("phase") or "")
    mapping = {
        "connect": "GIGA connect",
        "open_chat": "GIGA open",
        "upload": "GIGA up",
        "send": "GIGA send",
        "wait_answer": "GIGA wait",
        "done": "GIGA ok",
        "failed": "GIGA fail",
    }
    if phase in mapping:
        return mapping[phase]
    return "GIGA"


def _label_from_pipeline(data: dict) -> tuple[str, str]:
    phase = str(data.get("phase") or "")
    worker = str(data.get("worker") or "")
    if phase in ("start", "queued"):
        return "PIPE", "pipe"
    if phase == "speakers":
        return "SPK sync", "pipe"
    if phase in ("stt", "transcribe"):
        if "plex" in worker.lower():
            return "STT plex", "stt"
        return "STT note", "stt"
    if phase in ("giga", "analyze"):
        return "GIGA", "giga"
    if phase in ("kb", "kb-add", "telegram"):
        return "KB", "kb"
    if phase == "done":
        return "", ""
    return (phase[:8] if phase else "PIPE"), "pipe"


def read_active_pipeline() -> Optional[dict]:
    """Active post-meeting work: pipeline / STT / Giga for the badge."""
    now = time.time()
    best: Optional[dict] = None
    best_mtime = 0.0

    for d in _recent_session_dirs():
        pipe = d / "pipeline_progress.json"
        if pipe.exists():
            try:
                mtime = pipe.stat().st_mtime
                data = json.loads(pipe.read_text(encoding="utf-8"))
                status = str(data.get("status") or "")
                if status == "running" and (
                    now - mtime <= PIPELINE_STALE_SEC or postprocess_alive(d)
                ):
                    label, kind = _label_from_pipeline(data)
                    color = {
                        "stt": STT_COLOR,
                        "giga": GIGA_COLOR,
                        "kb": KB_COLOR,
                        "pipe": PIPE_COLOR,
                    }.get(kind, PIPE_COLOR)
                    giga_p = d / "giga_progress.json"
                    sd = _merge_stt_progress(d)
                    # Prefer live STT details; if pipeline still says stt but STT
                    # already finished, fall through to giga/kb instead of sticky STT.
                    if sd:
                        label = _label_from_stt(sd)
                        color = STT_COLOR
                        kind = "stt"
                        mtime = max(mtime, time.time() - 1)
                    elif kind == "stt":
                        gd_running = False
                        if giga_p.exists():
                            try:
                                gmt = giga_p.stat().st_mtime
                                gd = json.loads(giga_p.read_text(encoding="utf-8"))
                                if _giga_still_running(d, gd, gmt, now):
                                    label = _label_from_giga(gd)
                                    color = GIGA_COLOR
                                    kind = "giga"
                                    mtime = max(mtime, gmt)
                                    gd_running = True
                            except (OSError, json.JSONDecodeError):
                                pass
                        if not gd_running:
                            # STT done, waiting next phase — show speakers/giga/pipe
                            phase = str(data.get("phase") or "")
                            if phase in ("stt", "transcribe"):
                                label, kind = "SPK/GIGA", "pipe"
                                color = PIPE_COLOR
                    if kind != "stt" and giga_p.exists():
                        try:
                            gmt = giga_p.stat().st_mtime
                            gd = json.loads(giga_p.read_text(encoding="utf-8"))
                            if _giga_still_running(d, gd, gmt, now):
                                label = _label_from_giga(gd)
                                color = GIGA_COLOR
                                kind = "giga"
                                mtime = max(mtime, gmt)
                        except (OSError, json.JSONDecodeError):
                            pass
                    if label and mtime >= best_mtime:
                        best_mtime = mtime
                        best = {
                            "active": True,
                            "label": label,
                            "color": color,
                            "kind": kind,
                            "session": d.name,
                        }
                        continue
            except (OSError, json.JSONDecodeError):
                pass

        data = _merge_stt_progress(d)
        if data:
            mtime = now
            try:
                ua = str(data.get("updated_at") or "")
                if ua:
                    from datetime import datetime

                    mtime = datetime.fromisoformat(ua).timestamp()
            except ValueError:
                mtime = now
            if now - mtime <= STT_STALE_SEC and mtime >= best_mtime:
                best_mtime = mtime
                best = {
                    "active": True,
                    "label": _label_from_stt(data),
                    "color": STT_COLOR,
                    "kind": "stt",
                    "session": d.name,
                }

        giga = d / "giga_progress.json"
        if giga.exists():
            try:
                mtime = giga.stat().st_mtime
                data = json.loads(giga.read_text(encoding="utf-8"))
                if _giga_still_running(d, data, mtime, now) and mtime >= best_mtime:
                    best_mtime = mtime
                    best = {
                        "active": True,
                        "label": _label_from_giga(data),
                        "color": GIGA_COLOR,
                        "kind": "giga",
                        "session": d.name,
                    }
            except (OSError, json.JSONDecodeError):
                pass

    return best


def read_active_stt() -> Optional[dict]:
    """Back-compat alias for pipeline badge."""
    return read_active_pipeline()


def _file_status(path: Path) -> str:
    if not path.exists():
        return ""
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("status") or "")
    except (OSError, json.JSONDecodeError):
        return ""


def _giga_still_running(session_dir: Path, data: dict, mtime: float, now: float) -> bool:
    """True only while a live giga_analyze process owns this session."""
    if str(data.get("status") or "") != "running":
        return False
    age = now - mtime
    if age > PIPELINE_STALE_SEC:
        return False
    # Dead waiter left complete=true — don't sticky-badge forever
    if data.get("complete") and age > 90:
        return False
    pid_path = session_dir / "giga.pid"
    pid = 0
    try:
        if pid_path.exists():
            pid = int(pid_path.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        pid = 0
    if not pid:
        try:
            pid = int(data.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
    if pid > 0:
        return process_alive(pid)
    # No pid marker: trust fresh heartbeats only briefly
    return age <= 120


def build_pipeline_chips(session_dir: Path) -> list[dict]:
    """Ordered chips for one session: STT → GIGA → KB (grow right in one row)."""
    chips: list[dict] = []
    pipe_status = ""
    pipe_phase = ""
    pipe_path = session_dir / "pipeline_progress.json"
    if pipe_path.exists():
        try:
            pdata = json.loads(pipe_path.read_text(encoding="utf-8"))
            pipe_status = str(pdata.get("status") or "")
            pipe_phase = str(pdata.get("phase") or "")
        except (OSError, json.JSONDecodeError):
            pass

    stt_live = _merge_stt_progress(session_dir)
    stt_file = session_dir / "transcribe_progress.json"
    stt_stat = _file_status(stt_file)
    if not stt_stat:
        shared = _meeting_shared_root()
        if shared is not None:
            stt_stat = _file_status(
                shared / "sessions" / session_dir.name / "transcribe_progress.json"
            )

    giga_file = session_dir / "giga_progress.json"
    giga_data: dict = {}
    giga_mtime = 0.0
    if giga_file.exists():
        try:
            giga_mtime = giga_file.stat().st_mtime
            giga_data = json.loads(giga_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            giga_data = {}
    giga_live = _giga_still_running(session_dir, giga_data, giga_mtime, time.time())
    giga_stat = "running" if giga_live else (
        "done" if str(giga_data.get("status") or "") in ("done", "error")
        or (session_dir / "summary.md").exists()
        else _file_status(giga_file)
    )

    kb_done = (session_dir / "summary.md").exists() and pipe_phase in (
        "done",
        "kb",
    ) and pipe_status == "done"
    kb_live = pipe_status == "running" and pipe_phase in ("kb", "kb-add", "telegram")

    # Finished end-to-end — hide chips (don't keep sticky STT from NAS leftovers)
    if pipe_status == "done" and (session_dir / "summary.md").exists() and not giga_live:
        return []

    pipeline_active = pipe_status == "running" or bool(stt_live) or giga_live
    if not pipeline_active:
        return []

    # STT chip
    if stt_live:
        chips.append(
            {
                "id": "stt",
                "text": _label_from_stt(stt_live),
                "color": STT_COLOR,
                "live": True,
            }
        )
    elif stt_stat == "done" or pipe_phase in (
        "speakers",
        "giga",
        "analyze",
        "kb",
        "kb-add",
        "telegram",
        "done",
    ):
        chips.append(
            {"id": "stt", "text": "STT ok", "color": BADGE_DONE, "live": False}
        )
    elif pipe_status == "running" and pipe_phase in ("start", "stt", "transcribe", "queued"):
        chips.append(
            {"id": "stt", "text": "STT", "color": STT_COLOR, "live": True}
        )

    # GIGA chip — only after STT present/started
    if chips:
        if giga_live:
            chips.append(
                {
                    "id": "giga",
                    "text": _label_from_giga(giga_data),
                    "color": GIGA_COLOR,
                    "live": True,
                }
            )
        elif giga_stat == "done" or pipe_phase in ("kb", "kb-add", "telegram", "done"):
            chips.append(
                {"id": "giga", "text": "GIGA ok", "color": BADGE_DONE, "live": False}
            )
        elif pipe_status == "running" and pipe_phase in ("giga", "analyze", "speakers"):
            # speakers just before giga — preview upcoming chip lightly
            if pipe_phase in ("giga", "analyze"):
                chips.append(
                    {"id": "giga", "text": "GIGA", "color": GIGA_COLOR, "live": True}
                )

    # KB chip
    if any(c["id"] == "giga" for c in chips):
        if kb_live:
            chips.append(
                {"id": "kb", "text": "KB", "color": KB_COLOR, "live": True}
            )
        elif kb_done or (pipe_status == "done" and (session_dir / "summary.md").exists()):
            chips.append(
                {"id": "kb", "text": "KB ok", "color": BADGE_DONE, "live": False}
            )

    return chips


def read_pipeline_ui() -> Optional[dict]:
    """Active pipeline for widget: primary badge + ordered chips (grow right)."""
    primary = read_active_pipeline()
    if not primary:
        return None
    session = str(primary.get("session") or "")
    session_dir = MEETING_RECORDINGS / session if session else None
    chips: list[dict] = []
    if session_dir and session_dir.is_dir():
        chips = build_pipeline_chips(session_dir)
    if not chips and primary.get("active"):
        chips = [
            {
                "id": str(primary.get("kind") or "pipe"),
                "text": str(primary.get("label") or "PIPE"),
                "color": str(primary.get("color") or PIPE_COLOR),
                "live": True,
            }
        ]
    return {**primary, "chips": chips}


def print_status_once() -> int:
    proxy = check_proxy()
    agent = check_agent(proxy.ok)
    tickets = check_tickets()
    write_state(proxy, agent, tickets=tickets)
    pcol = "green" if proxy.ok else "red"
    acol = "green" if agent.ok else "red"
    tcol = tickets.color or ("green" if tickets.ok else "red")
    print(f"proxy={pcol} {proxy.detail}")
    print(f"agent={acol} {agent.detail}")
    print(f"tickets={tcol} {tickets.detail}")
    return 0 if proxy.ok and agent.ok else 1


def read_pid() -> Optional[int]:
    try:
        text = PID_FILE.read_text(encoding="utf-8").strip()
        return int(text) if text else None
    except (OSError, ValueError):
        return None


def write_pid(pid: int) -> None:
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(pid), encoding="utf-8")


def clear_pid() -> None:
    try:
        PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _taskkill(pid: int) -> None:
    if pid <= 0:
        return
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/F"],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )


def find_ui_pids_by_title() -> list[int]:
    """PIDs of visible Tk overlays titled 'Status Lights' (no WMI)."""
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    found: set[int] = set()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd: int, _lp: int) -> bool:
        try:
            length = int(user32.GetWindowTextLengthW(wintypes.HWND(hwnd)))
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
            if (buf.value or "") != "Status Lights":
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
            if int(pid.value) > 0:
                found.add(int(pid.value))
        except Exception:  # noqa: BLE001
            pass
        return True

    try:
        user32.EnumWindows(_enum, 0)
    except Exception as e:  # noqa: BLE001
        log(f"enum Status Lights windows: {e}")
    return sorted(found)


def stop_all_ui(*, keep: Optional[int] = None) -> list[int]:
    """Kill every widget instance (duplicates stack and flicker)."""
    pids: set[int] = set(find_ui_pids_by_title())
    file_pid = read_pid()
    if file_pid:
        pids.add(file_pid)
    killed: list[int] = []
    for pid in sorted(pids):
        if keep is not None and pid == keep:
            continue
        if pid == os.getpid():
            continue
        if not process_alive(pid):
            continue
        # A stale pid file can point at a reused PID: never kill anything but the widget.
        if not is_status_lights_process(pid):
            log(f"skip pid {pid}: not python(w).exe running status_lights.py")
            if pid == file_pid:
                print(f"ignored stale pid file: pid {pid} is not status-lights")
                clear_pid()
            continue
        _taskkill(pid)
        killed.append(pid)
    if keep is None:
        clear_pid()
    return killed


def stop_widget() -> int:
    killed = stop_all_ui()
    if killed:
        print(f"stopped pid {', '.join(str(p) for p in killed)}")
    else:
        print("not running")
    return 0


def _window_hwnd(root) -> int:
    """Resolve the real Win32 HWND for a Tk root (incl. overrideredirect)."""
    wid = int(root.winfo_id())
    user32 = ctypes.windll.user32
    parent = user32.GetParent(wintypes.HWND(wid))
    return int(parent) if parent else wid


def _apply_overlay_styles(hwnd: int) -> None:
    """Toolwindow (no taskbar) + TOPMOST once; no tray icon by design."""
    user32 = ctypes.windll.user32
    get_long = user32.GetWindowLongW
    set_long = user32.SetWindowLongW
    ex = int(get_long(wintypes.HWND(hwnd), GWL_EXSTYLE))
    ex = (ex | WS_EX_TOOLWINDOW | WS_EX_TOPMOST) & ~WS_EX_APPWINDOW
    set_long(wintypes.HWND(hwnd), GWL_EXSTYLE, ex)
    _set_topmost(hwnd)


def _set_topmost(hwnd: int) -> None:
    """Re-assert Z-order only — safe to call often; does not move/resize."""
    ctypes.windll.user32.SetWindowPos(
        wintypes.HWND(hwnd),
        wintypes.HWND(HWND_TOPMOST),
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
    )


def _move_window(hwnd: int, x: int, y: int) -> None:
    ctypes.windll.user32.SetWindowPos(
        wintypes.HWND(hwnd),
        wintypes.HWND(HWND_TOPMOST),
        int(x),
        int(y),
        0,
        0,
        SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
    )


def _place_window(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    """Move+resize; keeps topmost. Used so badge row can grow to the right."""
    ctypes.windll.user32.SetWindowPos(
        wintypes.HWND(hwnd),
        wintypes.HWND(HWND_TOPMOST),
        int(x),
        int(y),
        int(w),
        int(h),
        SWP_NOACTIVATE | SWP_SHOWWINDOW,
    )


def _dpi_scale_for(hwnd: int = 0) -> float:
    """Tk reqwidth vs Win32 pixels can disagree on scaled displays."""
    try:
        if hwnd and hasattr(ctypes.windll.user32, "GetDpiForWindow"):
            dpi = int(ctypes.windll.user32.GetDpiForWindow(wintypes.HWND(hwnd)))
            if dpi > 0:
                return dpi / 96.0
        hdc = ctypes.windll.user32.GetDC(0)
        try:
            dpi = int(ctypes.windll.gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
        finally:
            ctypes.windll.user32.ReleaseDC(0, hdc)
        if dpi > 0:
            return dpi / 96.0
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def run_ui() -> None:
    import tkinter as tk

    # Single instance: stacked overlays look like redraw/duplication.
    killed = stop_all_ui(keep=os.getpid())
    if killed:
        log(f"replacing previous widget pids={killed}")
        time.sleep(0.35)

    write_pid(os.getpid())
    log(
        f"start pid={os.getpid()} proxy={PROXY_URL} https_interval={HTTPS_INTERVAL_SEC:.0f}s"
        f" worker_name={WORKER_NAME or '*'}"
    )

    root = tk.Tk()
    root.title("Status Lights")
    root.resizable(False, False)
    root.configure(bg=DIM)
    # Frameless overlay; stay out of Alt-Tab / taskbar via Win32 styles below
    try:
        root.overrideredirect(True)
    except tk.TclError:
        pass
    try:
        root.attributes("-topmost", True)
    except tk.TclError:
        pass
    try:
        root.attributes("-toolwindow", True)
    except tk.TclError:
        pass

    # Single horizontal strip: С  А  |  ● / REC + timer + ⏹
    frame = tk.Frame(root, bg=DIM, padx=6, pady=4)
    frame.pack()

    row = tk.Frame(frame, bg=DIM)
    row.pack(side=tk.LEFT)

    lights = tk.Frame(row, bg=DIM)
    lights.pack(side=tk.LEFT)

    def make_light(parent: tk.Frame, letter: str) -> tuple[tk.Canvas, tk.Label]:
        col = tk.Frame(parent, bg=DIM)
        col.pack(side=tk.LEFT, padx=3)
        canvas = tk.Canvas(col, width=20, height=20, bg=DIM, highlightthickness=0)
        canvas.pack(side=tk.LEFT)
        canvas.create_oval(2, 2, 18, 18, fill=RED, outline="#111111", tags=("lamp",))
        label = tk.Label(
            col,
            text=letter,
            bg=DIM,
            fg="#c8c8c8",
            font=("Segoe UI", 8, "bold"),
            padx=2,
            pady=0,
        )
        label.pack(side=tk.LEFT)
        return canvas, label

    proxy_c, proxy_lbl = make_light(lights, "С")
    agent_c, agent_lbl = make_light(lights, "А")
    tickets_c, tickets_lbl = make_light(lights, "Б")

    sep = tk.Frame(row, bg="#555555", width=1, height=22)
    sep.pack(side=tk.LEFT, padx=(6, 6), fill=tk.Y)
    sep.pack_propagate(False)

    meet = tk.Frame(row, bg=DIM)
    meet.pack(side=tk.LEFT)

    # Inline REC indicator (dot + label) — same row as timer/stop
    rec_col = tk.Frame(meet, bg=DIM)
    rec_canvas = tk.Canvas(rec_col, width=16, height=16, bg=DIM, highlightthickness=0)
    rec_canvas.pack(side=tk.LEFT)
    rec_canvas.create_oval(2, 2, 14, 14, fill=REC_OFF, outline="#111111", tags=("rec",))
    rec_lbl = tk.Label(
        rec_col, text="REC", bg=DIM, fg=REC_ON, font=("Segoe UI", 8, "bold"), padx=2, pady=0
    )
    rec_lbl.pack(side=tk.LEFT)

    def make_icon_btn(
        parent: tk.Frame,
        glyph: str,
        *,
        fg: str = BTN_FG,
        bg: str = BTN_BG,
        font_size: int = 11,
        width: int = 2,
        pack: bool = False,
    ) -> tk.Label:
        btn = tk.Label(
            parent,
            text=glyph,
            bg=bg,
            fg=fg,
            font=("Segoe UI", font_size, "bold"),
            width=width,
            padx=2,
            pady=0,
            cursor="hand2",
        )
        if pack:
            btn.pack(side=tk.LEFT, padx=2)
        return btn

    # Start = red record circle; stop = solid square + text (emoji often invisible)
    btn_start = make_icon_btn(meet, "●", fg=REC_ON, bg=BTN_BG, font_size=16, width=2)
    btn_stop = tk.Label(
        meet,
        text="■ STOP",
        bg=BTN_BG,
        fg=BTN_FG,
        font=("Segoe UI", 9, "bold"),
        padx=6,
        pady=2,
        cursor="hand2",
    )
    btn_clear = tk.Label(
        meet,
        text="CLR",
        bg=BTN_BG,
        fg="#e67e22",
        font=("Segoe UI", 8, "bold"),
        padx=5,
        pady=2,
        cursor="hand2",
    )
    # Fixed-width timer so "00:00" / "1:23:45" do not shrink the label mid-tick
    timer_lbl = tk.Label(
        meet,
        text="00:00",
        bg=DIM,
        fg=REC_ON,
        font=("Consolas", 10, "bold"),
        width=7,
        anchor="e",
        padx=2,
        pady=0,
    )

    # Pipeline badges grow to the right in one row: STT → GIGA → KB
    stt_sep = tk.Frame(row, bg="#555555", width=1, height=22)
    badges = tk.Frame(row, bg=DIM)
    badge_widgets: dict[str, tk.Label] = {}
    for key in ("stt", "giga", "kb", "pipe"):
        badge_widgets[key] = tk.Label(
            badges,
            text="",
            bg=DIM,
            fg=STT_COLOR,
            font=("Segoe UI", 9, "bold"),
            padx=4,
            pady=0,
        )
    # Fixed-width ASCII spinner — variable ".." vs "..." was resizing the window
    pipe_spin = {"i": 0, "marks": (".  ", ".. ", "...")}
    ui_chips: list[dict] = []

    drag = {"active": False, "ox": 0, "oy": 0}
    hwnd_box: dict[str, int] = {"hwnd": 0}
    ui_meet = {
        "recording": False,
        "busy": False,
        "busy_since": 0.0,
        "pulse": False,
        "title": "",
        "timer_t0": None,  # wall-clock epoch when current recording started
        "started_at": "",
        "mode": "",  # idle | starting | recording | stopping — avoid re-pack flicker
    }
    ui_stt = {
        "active": False,
        "label": "",
        "color": STT_COLOR,
        "visible": False,
        "chips": [],
    }
    BUSY_TIMEOUT_SEC = 20.0

    def format_elapsed(seconds: float) -> str:
        s = max(0, int(seconds))
        h, rem = divmod(s, 3600)
        m, sec = divmod(rem, 60)
        if h > 0:
            return f"{h}:{m:02d}:{sec:02d}"
        return f"{m:02d}:{sec:02d}"

    def parse_started_at(value: object) -> Optional[float]:
        if not value:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            # Local ISO without Z from meeting.py
            from datetime import datetime

            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None

    def reset_timer() -> None:
        ui_meet["timer_t0"] = None
        timer_lbl.configure(text="00:00")

    def ensure_timer_running(started_at: object = None) -> None:
        """Start/restart timer from button press or session started_at."""
        t0 = parse_started_at(started_at)
        if t0 is None:
            t0 = time.time()
        # Restart if new session (started_at changed) or timer was idle
        prev = ui_meet.get("started_at") or ""
        new_key = str(started_at or "")
        if ui_meet["timer_t0"] is None or (new_key and new_key != prev):
            ui_meet["timer_t0"] = t0
            if new_key:
                ui_meet["started_at"] = new_key
        elapsed = max(0.0, time.time() - float(ui_meet["timer_t0"]))
        timer_lbl.configure(text=format_elapsed(elapsed))

    def meeting_mode() -> str:
        # Unstick: long busy without transition left the UI without STOP
        if ui_meet["busy"] and ui_meet.get("busy_since"):
            if time.time() - float(ui_meet["busy_since"]) > BUSY_TIMEOUT_SEC:
                ui_meet["busy"] = False
                ui_meet["busy_since"] = 0.0
        if ui_meet["recording"]:
            # Prefer recording controls (with STOP) even if busy flag stuck
            if ui_meet["busy"]:
                return "stopping"
            return "recording"
        if ui_meet["busy"]:
            return "starting"
        # After stop: STT/GIGA/KB — hide red record button (looked like REC)
        if ui_stt.get("active"):
            return "processing"
        return "idle"

    def pack_meeting_layout(mode: str) -> None:
        """Pack meeting controls once per mode — never on every pulse tick."""
        for w in (rec_col, timer_lbl, btn_stop, btn_start, btn_clear):
            w.pack_forget()
        def _ensure_meet_strip() -> None:
            if not sep.winfo_ismapped():
                sep.pack(side=tk.LEFT, padx=(6, 6), fill=tk.Y, after=lights)
                sep.pack_propagate(False)
            if not meet.winfo_ismapped():
                meet.pack(side=tk.LEFT, after=sep)

        if mode == "idle":
            _ensure_meet_strip()
            btn_start.pack(side=tk.LEFT, padx=2)
            btn_clear.pack(side=tk.LEFT, padx=2)
        elif mode == "processing":
            # Drop empty meet+sep so STT/GIGA badges get the width (no clip)
            meet.pack_forget()
            sep.pack_forget()
        elif mode == "starting":
            _ensure_meet_strip()
            # STOP first so it stays visible even if width is tight
            if ui_meet["recording"]:
                btn_stop.pack(side=tk.LEFT, padx=2)
            btn_start.pack(side=tk.LEFT, padx=2)
            if ui_meet["timer_t0"] is not None:
                timer_lbl.pack(side=tk.LEFT, padx=2)
        else:
            # recording / stopping: STOP first, then REC + timer
            _ensure_meet_strip()
            btn_stop.pack(side=tk.LEFT, padx=2)
            rec_col.pack(side=tk.LEFT, padx=3)
            timer_lbl.pack(side=tk.LEFT, padx=2)

    def resolve_hwnd() -> int:
        hwnd = hwnd_box["hwnd"]
        if hwnd:
            return hwnd
        try:
            hwnd = _window_hwnd(root)
            hwnd_box["hwnd"] = hwnd
            return hwnd
        except Exception as e:  # noqa: BLE001
            log(f"hwnd resolve: {e}")
            return 0

    def start_drag(event: tk.Event) -> None:
        drag["active"] = True
        drag["ox"] = event.x_root - root.winfo_x()
        drag["oy"] = event.y_root - root.winfo_y()

    def on_drag(event: tk.Event) -> None:
        if not drag["active"]:
            return
        x = int(event.x_root - drag["ox"])
        y = int(event.y_root - drag["oy"])
        hwnd = resolve_hwnd()
        if hwnd:
            _move_window(hwnd, x, y)
        else:
            root.geometry(f"+{x}+{y}")

    def end_drag(_event: tk.Event | None = None) -> None:
        if drag["active"]:
            try:
                save_window_position(int(root.winfo_x()), int(root.winfo_y()))
            except Exception:  # noqa: BLE001
                pass
        drag["active"] = False

    def bind_drag(widget: tk.Misc) -> None:
        widget.bind("<ButtonPress-1>", start_drag)
        widget.bind("<B1-Motion>", on_drag)
        widget.bind("<ButtonRelease-1>", end_drag)
        widget.bind("<Button-3>", on_right)

    def bind_drag_tree(widget: tk.Misc) -> None:
        bind_drag(widget)
        for child in widget.winfo_children():
            bind_drag_tree(child)

    menu = tk.Menu(root, tearoff=0)
    menu.add_command(label="Quit", command=root.destroy)

    def on_right(event: tk.Event) -> None:
        end_drag()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    state = {
        "proxy": CheckResult(False, "…"),
        "agent": CheckResult(False, "…"),
        "tickets": CheckResult(False, "…"),
        "meeting": {},
        "stt": None,
    }
    lock = threading.Lock()
    stop_evt = threading.Event()

    def setup_overlay() -> None:
        hwnd = resolve_hwnd()
        if not hwnd:
            return
        try:
            _apply_overlay_styles(hwnd)
            root.attributes("-topmost", True)
        except Exception as e:  # noqa: BLE001
            log(f"overlay setup: {e}")

    def force_topmost() -> None:
        if drag["active"]:
            return
        hwnd = resolve_hwnd()
        if not hwnd:
            return
        try:
            _set_topmost(hwnd)
            root.attributes("-topmost", True)
        except Exception as e:  # noqa: BLE001
            log(f"topmost: {e}")

    def set_lamp(canvas: tk.Canvas, ok: bool, color: Optional[str] = None) -> None:
        fill = color if color else (GREEN if ok else RED)
        canvas.itemconfigure("lamp", fill=fill)

    def apply_meeting_ui(*, force_layout: bool = False) -> None:
        mode = meeting_mode()
        layout_changed = mode != ui_meet["mode"] or force_layout
        if layout_changed:
            if mode == "idle":
                reset_timer()
                ui_meet["started_at"] = ""
            elif mode in ("recording", "stopping", "starting"):
                if mode != "starting":
                    ensure_timer_running(ui_meet.get("started_at"))
                elif ui_meet["timer_t0"] is not None:
                    elapsed = max(0.0, time.time() - float(ui_meet["timer_t0"]))
                    timer_lbl.configure(text=format_elapsed(elapsed))
            pack_meeting_layout(mode)
            ui_meet["mode"] = mode
            # Win32 size is sticky after fit_window — must grow when STOP appears
            fit_window_grow_right()

        if mode == "idle":
            btn_start.configure(state="normal", fg=REC_ON, bg=BTN_BG)
        elif mode == "starting":
            btn_start.configure(state="disabled", fg="#774444", bg="#2f2f2f")
            btn_stop.configure(state="normal", fg="#ffffff", bg="#8b1a1a")
        elif mode == "stopping":
            rec_canvas.itemconfigure("rec", fill="#f39c12")
            rec_lbl.configure(text="…", fg="#f39c12")
            btn_stop.configure(state="disabled", fg="#777777", bg="#2f2f2f")
        else:
            color = REC_ON if ui_meet["pulse"] else "#991f1a"
            rec_canvas.itemconfigure("rec", fill=color)
            rec_lbl.configure(text="REC", fg=REC_ON)
            btn_stop.configure(state="normal", fg="#ffffff", bg="#8b1a1a")

    def fit_window_grow_right() -> None:
        """Resize overlay to content; keep left edge fixed so badges grow right."""
        try:
            root.update_idletasks()
            req_w = max(
                int(frame.winfo_reqwidth()),
                int(row.winfo_reqwidth()),
                int(root.winfo_reqwidth()),
                40,
            )
            req_h = max(
                int(frame.winfo_reqheight()),
                int(row.winfo_reqheight()),
                int(root.winfo_reqheight()),
                24,
            )
            # Extra pad — bold Segoe + spinner was clipping 1–2 glyphs on the right
            req_w += 24
            req_h += 8
            hwnd = resolve_hwnd()
            # Only upscale when Tk is clearly under-reporting vs system DPI
            scale = _dpi_scale_for(hwnd)
            if scale >= 1.25:
                req_w = int(req_w * scale + 0.5)
                req_h = int(req_h * scale + 0.5)
            x = int(root.winfo_x())
            y = int(root.winfo_y())
            if hwnd:
                _place_window(hwnd, x, y, req_w, req_h)
            else:
                root.geometry(f"{req_w}x{req_h}+{x}+{y}")
        except Exception as e:  # noqa: BLE001
            log(f"fit_window: {e}")

    def _chip_text(chip: dict, mark: str) -> str:
        text = str(chip.get("text") or str(chip.get("id") or "STT").upper())
        if chip.get("live") and not text.endswith(("ok", "fail")):
            return f"{text}{mark}"
        return text

    def apply_stt_ui(*, spin_only: bool = False) -> None:
        active = bool(ui_stt.get("active"))
        chips = list(ui_stt.get("chips") or [])
        if active and not chips:
            chips = [
                {
                    "id": "stt",
                    "text": str(ui_stt.get("label") or "STT"),
                    "color": str(ui_stt.get("color") or STT_COLOR),
                    "live": True,
                }
            ]
        mark = pipe_spin["marks"][pipe_spin["i"] % len(pipe_spin["marks"])]
        layout_sig = tuple(
            (str(c.get("id")), str(c.get("text")), bool(c.get("live")))
            for c in chips
        )

        # Pulse tick: only rewrite live chip labels — never pack/resize
        if spin_only:
            if not (active and chips and ui_stt.get("visible")):
                return
            for chip in chips:
                key = str(chip.get("id") or "pipe")
                lbl = badge_widgets.get(key) or badge_widgets["pipe"]
                lbl.configure(
                    text=_chip_text(chip, mark),
                    fg=str(chip.get("color") or STT_COLOR),
                )
            return

        if active and chips:
            need_layout = (
                not ui_stt.get("visible")
                or ui_stt.get("_chip_sig") != layout_sig
            )
            if need_layout:
                for w in badge_widgets.values():
                    w.pack_forget()
                if not ui_stt.get("visible"):
                    stt_sep.pack(side=tk.LEFT, padx=(6, 6), fill=tk.Y)
                    stt_sep.pack_propagate(False)
                    badges.pack(side=tk.LEFT, padx=(0, 2))
                    ui_stt["visible"] = True
                for chip in chips:
                    key = str(chip.get("id") or "pipe")
                    lbl = badge_widgets.get(key) or badge_widgets["pipe"]
                    lbl.configure(
                        text=_chip_text(chip, mark),
                        fg=str(chip.get("color") or STT_COLOR),
                    )
                    lbl.pack(side=tk.LEFT, padx=(0, 4))
                if ui_meet.get("mode") != "processing" and not ui_meet.get("recording"):
                    apply_meeting_ui(force_layout=True)
                ui_stt["_chip_sig"] = layout_sig
                fit_window_grow_right()
            else:
                for chip in chips:
                    key = str(chip.get("id") or "pipe")
                    lbl = badge_widgets.get(key) or badge_widgets["pipe"]
                    lbl.configure(
                        text=_chip_text(chip, mark),
                        fg=str(chip.get("color") or STT_COLOR),
                    )
        else:
            if ui_stt.get("visible"):
                for w in badge_widgets.values():
                    w.pack_forget()
                badges.pack_forget()
                stt_sep.pack_forget()
                ui_stt["visible"] = False
                ui_stt["_chip_sig"] = None
                if ui_meet.get("mode") == "processing":
                    apply_meeting_ui(force_layout=True)
                fit_window_grow_right()
            elif ui_meet.get("mode") == "processing":
                apply_meeting_ui(force_layout=True)
                fit_window_grow_right()

    def set_pipeline_badge(
        label: str,
        *,
        color: str = STT_COLOR,
        active: bool = True,
        chips: Optional[list] = None,
    ) -> None:
        """Optimistic / forced badge from stop handler (until poller catches files)."""
        chip_list = chips
        if active and chip_list is None:
            chip_list = [
                {"id": "stt", "text": label, "color": color, "live": True}
            ]
        with lock:
            if active:
                state["stt"] = {
                    "active": True,
                    "label": label,
                    "color": color,
                    "kind": "stt",
                    "chips": chip_list or [],
                }
            else:
                state["stt"] = None
        ui_stt["active"] = active
        ui_stt["label"] = label if active else ""
        ui_stt["color"] = color
        ui_stt["chips"] = chip_list or []
        apply_stt_ui()

    def apply_ui() -> None:
        with lock:
            p, a = state["proxy"], state["agent"]
            t = state.get("tickets") or CheckResult(False, "…")
            m = state.get("meeting") or {}
            stt = state.get("stt")
        set_lamp(proxy_c, p.ok)
        set_lamp(agent_c, a.ok)
        set_lamp(tickets_c, t.ok, getattr(t, "color", None))
        was_recording = ui_meet["recording"]
        now_recording = bool(m.get("recording"))
        started_at = str(m.get("started_at") or "")
        ui_meet["recording"] = now_recording
        ui_meet["title"] = str(m.get("title") or "")
        # If poller sees live recording, never keep "starting" busy forever
        if now_recording and ui_meet["busy"] and ui_meet["mode"] == "starting":
            ui_meet["busy"] = False
            ui_meet["busy_since"] = 0.0
        if now_recording:
            # New session / first tick: (re)start from meeting started_at
            if not was_recording or (started_at and started_at != ui_meet.get("started_at")):
                ui_meet["timer_t0"] = None
            ui_meet["started_at"] = started_at
        else:
            if was_recording:
                ui_meet["timer_t0"] = None
                ui_meet["started_at"] = ""
            # Orphan timer (UI thought recording, backend idle) — clear
            elif ui_meet["timer_t0"] is not None and not ui_meet["busy"]:
                reset_timer()
        if isinstance(stt, dict) and stt.get("active"):
            ui_stt["active"] = True
            ui_stt["label"] = str(stt.get("label") or "STT")
            ui_stt["color"] = str(stt.get("color") or STT_COLOR)
            ui_stt["chips"] = list(stt.get("chips") or [])
        else:
            ui_stt["active"] = False
            ui_stt["label"] = ""
            ui_stt["color"] = STT_COLOR
            ui_stt["chips"] = []
        # Force re-pack when entering/leaving recording so STOP never gets lost
        prev_mode = ui_meet.get("mode")
        apply_meeting_ui(force_layout=(was_recording != now_recording))
        if ui_meet.get("mode") != prev_mode:
            apply_meeting_ui(force_layout=True)
        apply_stt_ui()

    def pulse_rec() -> None:
        if stop_evt.is_set():
            return
        # Only blink the REC lamp — do not re-pack (that clipped the timer).
        if ui_meet["recording"] and not ui_meet["busy"] and ui_meet["mode"] == "recording":
            ui_meet["pulse"] = not ui_meet["pulse"]
            color = REC_ON if ui_meet["pulse"] else "#991f1a"
            rec_canvas.itemconfigure("rec", fill=color)
        if ui_stt.get("active"):
            pipe_spin["i"] = (pipe_spin["i"] + 1) % len(pipe_spin["marks"])
            apply_stt_ui(spin_only=True)
        root.after(500, pulse_rec)

    def tick_timer() -> None:
        if stop_evt.is_set():
            return
        if ui_meet["mode"] in ("recording", "stopping", "starting") and ui_meet["timer_t0"] is not None:
            elapsed = max(0.0, time.time() - float(ui_meet["timer_t0"]))
            timer_lbl.configure(text=format_elapsed(elapsed))
        root.after(250, tick_timer)

    def reassert_topmost() -> None:
        if stop_evt.is_set():
            return
        force_topmost()
        root.after(TOPMOST_REASSERT_MS, reassert_topmost)

    def poller() -> None:
        while not stop_evt.is_set():
            try:
                proxy = check_proxy()
                try:
                    agent = check_agent(proxy.ok)
                except Exception as e:  # noqa: BLE001
                    log(f"agent check error: {e}")
                    agent = CheckResult(False, f"probe error: {e}")
                try:
                    reconcile_postprocess()
                except Exception as e:  # noqa: BLE001
                    log(f"postprocess reconcile error: {e}")
                try:
                    recording, mdata = meeting_is_recording()
                except Exception as e:  # noqa: BLE001
                    log(f"meeting status error: {e}")
                    recording, mdata = False, {}
                meeting = {
                    "recording": recording,
                    "title": mdata.get("title") if isinstance(mdata, dict) else "",
                    "status": mdata.get("status") if isinstance(mdata, dict) else "",
                    "session_dir": mdata.get("session_dir") if isinstance(mdata, dict) else "",
                    "started_at": mdata.get("started_at") if isinstance(mdata, dict) else "",
                }
                try:
                    tickets = check_tickets()
                except Exception as e:  # noqa: BLE001
                    log(f"tickets check error: {e}")
                    tickets = CheckResult(False, f"probe error: {e}")
                stt = read_pipeline_ui()
                write_state(
                    proxy,
                    agent,
                    {**meeting, "pipeline": stt or {}},
                    tickets=tickets,
                )
                with lock:
                    state["proxy"] = proxy
                    state["agent"] = agent
                    state["tickets"] = tickets
                    state["meeting"] = meeting
                    state["stt"] = stt
                root.after(0, apply_ui)
            except Exception as e:  # noqa: BLE001
                log(f"poll error: {e}")
            stop_evt.wait(POLL_SECONDS)

    def on_start_click(_event: tk.Event | None = None) -> None:
        if ui_meet["busy"] or ui_meet["recording"]:
            return
        ui_meet["busy"] = True
        ui_meet["busy_since"] = time.time()
        # Fresh timer from this click; will sync to session started_at when ready
        ui_meet["timer_t0"] = time.time()
        ui_meet["started_at"] = ""
        apply_meeting_ui(force_layout=True)

        def work() -> None:
            code, data = meeting_cli(
                "start",
                "--title",
                "рабочая встреча",
                timeout=30.0,
            )
            log(f"meeting start code={code} data={data!r}")
            recording, mdata = meeting_is_recording()
            started_at = ""
            session_dir = ""
            if isinstance(data, dict):
                started_at = str(data.get("started_at") or "")
                session_dir = str(data.get("session_dir") or "")
            if isinstance(mdata, dict):
                started_at = started_at or str(mdata.get("started_at") or "")
                session_dir = session_dir or str(mdata.get("session_dir") or "")
            # Speaker track (Telemost/Jazz/Zoom via CDP) — best-effort, never blocks record
            if recording and session_dir:
                sc, sd = speakers_cli(
                    "watch",
                    "--session-dir",
                    session_dir,
                    "--detach",
                    timeout=30.0,
                )
                log(f"speakers watch code={sc} data={sd!r}")
            with lock:
                state["meeting"] = {
                    "recording": recording,
                    "title": (mdata.get("title") if isinstance(mdata, dict) else "")
                    or "рабочая встреча",
                    "status": mdata.get("status") if isinstance(mdata, dict) else "",
                    "session_dir": session_dir
                    or (mdata.get("session_dir") if isinstance(mdata, dict) else ""),
                    "started_at": started_at,
                }

            def done() -> None:
                ui_meet["busy"] = False
                ui_meet["busy_since"] = 0.0
                if recording:
                    # Align to meeting session start (restarts cleanly each record)
                    ui_meet["timer_t0"] = None
                    ui_meet["started_at"] = started_at
                    ensure_timer_running(started_at or None)
                    ui_meet["recording"] = True
                else:
                    reset_timer()
                apply_meeting_ui(force_layout=True)
                apply_ui()

            root.after(0, done)

        threading.Thread(target=work, name="meeting-start", daemon=True).start()

    def on_stop_click(_event: tk.Event | None = None) -> None:
        # Allow stop whenever we believe recording (or timer running after stuck start)
        if ui_meet["busy"] and ui_meet["mode"] == "stopping":
            return
        if not ui_meet["recording"] and ui_meet["timer_t0"] is None:
            return
        ui_meet["busy"] = True
        ui_meet["busy_since"] = time.time()
        ui_meet["recording"] = True  # ensure STOP layout while stopping
        apply_meeting_ui(force_layout=True)

        def work() -> None:
            # Stop audio quickly; then background: speakers stop → postprocess
            code, data = meeting_cli("stop", "--no-transcribe", timeout=90.0)
            log(f"meeting stop code={code} data={data!r}")
            session_dir = ""
            if isinstance(data, dict):
                session_dir = str(data.get("session_dir") or "")
            elif isinstance(data, str):
                # Fallback if JSON still mixed with logs
                parsed = _extract_json_object(data)
                if parsed:
                    session_dir = str(parsed.get("session_dir") or "")
            if not session_dir:
                with lock:
                    prev = state.get("meeting") or {}
                session_dir = str(prev.get("session_dir") or "")
            if session_dir:
                # Show badge immediately — progress files appear a moment later
                root.after(
                    0,
                    lambda: set_pipeline_badge(
                        "STT>plex", color=STT_COLOR, active=True
                    ),
                )

                def post() -> None:
                    # Seed pipeline file so poller keeps badge even if STT is fast
                    seed = Path(session_dir) / "pipeline_progress.json"
                    try:
                        seed.write_text(
                            json.dumps(
                                {
                                    "status": "running",
                                    "phase": "stt",
                                    "worker": "plex-host",
                                    "updated_at": time.strftime(
                                        "%Y-%m-%dT%H:%M:%S"
                                    ),
                                },
                                ensure_ascii=False,
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                    except OSError as e:
                        log(f"pipeline seed: {e}")
                    c_stop, d_stop = speakers_cli(
                        "stop", "--session-dir", session_dir, timeout=8.0
                    )
                    log(f"speakers stop code={c_stop} data={d_stop!r}")
                    # Detached: the poller picks up done/error from the session files,
                    # also after the widget restarts (reconcile_postprocess).
                    if start_postprocess_detached(Path(session_dir)) is None:
                        root.after(0, lambda: set_pipeline_badge("", active=False))

                threading.Thread(target=post, name="meeting-postprocess", daemon=True).start()
            else:
                log("meeting stop: no session_dir — postprocess skipped")
            recording, mdata = meeting_is_recording()
            with lock:
                state["meeting"] = {
                    "recording": recording,
                    "title": mdata.get("title") if isinstance(mdata, dict) else "",
                    "status": mdata.get("status") if isinstance(mdata, dict) else "stopped",
                    "session_dir": session_dir
                    or (mdata.get("session_dir") if isinstance(mdata, dict) else ""),
                    "started_at": "",
                }

            def done() -> None:
                ui_meet["busy"] = False
                ui_meet["busy_since"] = 0.0
                ui_meet["recording"] = False
                reset_timer()
                apply_meeting_ui(force_layout=True)
                apply_ui()

            root.after(0, done)

        threading.Thread(target=work, name="meeting-stop", daemon=True).start()

    def on_clear_click(_event: tk.Event | None = None) -> None:
        if ui_meet["busy"] or ui_meet["recording"] or meeting_mode() != "idle":
            return
        from tkinter import messagebox

        ok = messagebox.askyesno(
            "Очистить",
            "Удалить все записи встреч и временные файлы?\n"
            "(сессии, wav/транскрипты, STT-чанки, логи meeting-*)",
            parent=root,
            icon="warning",
        )
        if not ok:
            return
        ui_meet["busy"] = True
        ui_meet["busy_since"] = time.time()
        apply_meeting_ui(force_layout=True)

        def work() -> None:
            # clear is fast (rename + detach purge); keep timeout short
            code, data = meeting_cli("clear", "--force", timeout=45.0)
            log(f"meeting clear code={code} data={data!r}")
            n = 0
            err = ""
            if isinstance(data, dict):
                n = int(data.get("removed_sessions_count") or 0)
                if not data.get("ok"):
                    err = str(data.get("error") or data.get("hint") or "clear failed")
            elif data == "timeout":
                err = "таймаут очистки (перезапусти виджет, если CLR ещё на старом коде)"
            elif code != 0:
                err = str(data) or f"exit {code}"

            def done() -> None:
                ui_meet["busy"] = False
                ui_meet["busy_since"] = 0.0
                ui_stt["active"] = False
                ui_stt["visible"] = False
                with lock:
                    state["meeting"] = {"recording": False, "status": "idle"}
                    state["stt"] = None
                apply_meeting_ui(force_layout=True)
                apply_ui()
                if err:
                    messagebox.showerror("Очистить", err, parent=root)
                else:
                    messagebox.showinfo(
                        "Очистить",
                        f"Удалено сессий: {n}",
                        parent=root,
                    )

            root.after(0, done)

        threading.Thread(target=work, name="meeting-clear", daemon=True).start()

    btn_start.bind("<Button-1>", on_start_click)
    btn_stop.bind("<Button-1>", on_stop_click)
    btn_clear.bind("<Button-1>", on_clear_click)
    # Right-click menu on buttons (no drag — clicks must win)
    for w in (btn_start, btn_stop, btn_clear):
        w.bind("<Button-3>", on_right)

    # Drag from anywhere except start/stop buttons.
    bind_drag_tree(lights)
    for w in (root, frame, row, sep, meet, rec_col, rec_canvas, rec_lbl, timer_lbl, stt_sep, badges):
        bind_drag(w)
    for w in badge_widgets.values():
        bind_drag(w)

    # Б lamp: still draggable; a press→release without movement opens the tickets page.
    tickets_press = {"x": 0, "y": 0}

    def on_tickets_press(event: tk.Event) -> None:
        tickets_press["x"], tickets_press["y"] = event.x_root, event.y_root
        start_drag(event)

    def on_tickets_release(event: tk.Event) -> None:
        moved = max(
            abs(event.x_root - tickets_press["x"]), abs(event.y_root - tickets_press["y"])
        )
        end_drag(event)
        if moved < CLICK_SLOP_PX:
            threading.Thread(target=open_tickets_page, name="open-tickets", daemon=True).start()

    for w in (tickets_c, tickets_lbl):
        w.configure(cursor="hand2")
        w.bind("<ButtonPress-1>", on_tickets_press)
        w.bind("<ButtonRelease-1>", on_tickets_release)

    t = threading.Thread(target=poller, name="status-lights-poll", daemon=True)
    t.start()

    # Restore last dragged position (default = current comfortable spot)
    pos_x, pos_y = load_window_position()
    pos_x, pos_y = clamp_window_position(pos_x, pos_y)
    root.geometry(f"+{pos_x}+{pos_y}")
    log(f"place +{pos_x}+{pos_y}")

    def on_close() -> None:
        try:
            save_window_position(int(root.winfo_x()), int(root.winfo_y()))
        except Exception:  # noqa: BLE001
            pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.update_idletasks()
    root.after(50, setup_overlay)
    root.after(TOPMOST_REASSERT_MS, reassert_topmost)
    root.after(200, pulse_rec)
    root.after(250, tick_timer)
    root.after(100, apply_meeting_ui)

    try:
        root.mainloop()
    finally:
        try:
            save_window_position(int(root.winfo_x()), int(root.winfo_y()))
        except Exception:  # noqa: BLE001
            pass
        stop_evt.set()
        clear_pid()
        log("exit")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="note-hp status lights")
    parser.add_argument(
        "command",
        nargs="?",
        default="ui",
        choices=["ui", "status", "once", "stop", "restart"],
        help="ui (default), stop/restart, status/once print checks",
    )
    args = parser.parse_args(argv)
    if args.command in ("status", "once"):
        return print_status_once()
    if args.command == "stop":
        return stop_widget()
    if args.command == "restart":
        stop_widget()
        time.sleep(0.4)
        run_ui()
        return 0
    run_ui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
