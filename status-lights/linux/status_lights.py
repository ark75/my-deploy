#!/usr/bin/env python3
"""Desktop traffic lights for Happ proxy and Cursor agent worker.

Pure GTK3 + CSS (no cairo drawing) so it works without python3-gi-cairo.

When HTTPS to cursor.com via 127.0.0.1:10809 fails, an embedded Happ watchdog
restarts the user-session Happ GUI (which auto-reconnects on start) with
delay + backoff, keeping the Happ light red until the proxy probe succeeds.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

HAPP_HOST = "127.0.0.1"
HAPP_PORT = 10809
HAPP_PROXY = f"http://{HAPP_HOST}:{HAPP_PORT}"
# HTTPS targets probed *through* the local Happ proxy (not direct).
HAPP_PROBE_URLS = (
    "https://cursor.com/",
    "https://api2.cursor.sh/",
)
HAPP_TIMEOUT_SEC = 5.0

# Agent bridge: ConnectRPC ListPrivateWorkers on api2 (worker registered online).
AGENT_LIST_URL = (
    "https://api2.cursor.sh/aiserver.v1.BackgroundComposerService/ListPrivateWorkers"
)
AGENT_AUTH_PATH = Path.home() / ".config" / "cursor" / "auth.json"
AGENT_STATE_PATH = Path.home() / ".cursor" / "agent-cli-state.json"
AGENT_PREFERRED_NAME = "plex-host"
AGENT_TIMEOUT_SEC = 5.0
# Empty ListPrivateWorkers body defaults to page size 1. plex-host is often
# not the first row (other machines sort ahead), so a single page reads as
# "not online" while this worker is registered.
AGENT_PAGE_SIZE = 100
AGENT_MAX_PAGES = 20

POLL_SECONDS = 3

OK_HEX = "#2ecc71"
BAD_HEX = "#e74c3c"

LOG = logging.getLogger("status-lights")

CSS = b"""
window.status-lights {
  background-color: transparent;
}
.panel {
  background-color: #1a1d22;
  border-radius: 12px;
  border: 1px solid #2c313a;
  padding: 10px;
}
label.title {
  color: #e8eaed;
  font-weight: bold;
  font-size: 11px;
}
label.caption {
  color: #9aa0a6;
  font-size: 10px;
}
label.detail {
  color: #9aa0a6;
  font-size: 9px;
}
label.dot {
  font-size: 28px;
}
"""


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    return int(_env_float(name, float(default)))


@dataclass
class Status:
    ok: bool
    detail: str


@dataclass
class WatchdogConfig:
    """Knobs for Happ auto-restart (env STATUS_LIGHTS_HAPP_*)."""

    enabled: bool = True
    # Seconds to wait after a restart before rechecking cursor.com via 10809.
    # Default 30m so a flaky Happ UI does not thrash the live Cursor session.
    delay_sec: float = 1800.0
    # Multiplier applied per subsequent attempt: delay * backoff^(n-1).
    backoff: float = 1.0
    # Cap consecutive restart attempts before a long cooldown.
    max_attempts: int = 5
    # After max_attempts exhausted, pause this long before trying again.
    cooldown_sec: float = 1800.0
    # Seconds between SIGTERM of Happ and relaunch (let xray die / port free).
    kill_settle_sec: float = 2.0
    # After widget start, do not kill/relaunch Happ (boot race: proxy HTTPS
    # often lags 30–60s behind the GUI process).
    grace_sec: float = 120.0
    # Require this many consecutive dual-red polls before a restart.
    fail_streak_needed: int = 3
    happ_bin: str = "/opt/happ/bin/Happ"
    # Matches ~/.config/autostart/Happ.desktop (subsConnectOnOpen reconnects).
    start_args: tuple[str, ...] = ("--autostart",)
    log_path: Path = Path("/tmp/status-lights-happ-watchdog.log")

    @classmethod
    def from_env(cls) -> WatchdogConfig:
        args_raw = os.environ.get("STATUS_LIGHTS_HAPP_START_ARGS", "--autostart").strip()
        start_args = tuple(a for a in args_raw.split() if a) or ("--autostart",)
        log_raw = os.environ.get(
            "STATUS_LIGHTS_HAPP_WATCHDOG_LOG", "/tmp/status-lights-happ-watchdog.log"
        )
        return cls(
            enabled=_env_bool("STATUS_LIGHTS_HAPP_WATCHDOG", True),
            delay_sec=max(5.0, _env_float("STATUS_LIGHTS_HAPP_RESTART_DELAY", 1800.0)),
            backoff=max(1.0, _env_float("STATUS_LIGHTS_HAPP_RESTART_BACKOFF", 1.0)),
            max_attempts=max(1, _env_int("STATUS_LIGHTS_HAPP_RESTART_MAX", 5)),
            cooldown_sec=max(30.0, _env_float("STATUS_LIGHTS_HAPP_RESTART_COOLDOWN", 1800.0)),
            kill_settle_sec=max(0.5, _env_float("STATUS_LIGHTS_HAPP_KILL_SETTLE", 2.0)),
            grace_sec=max(0.0, _env_float("STATUS_LIGHTS_HAPP_GRACE", 120.0)),
            fail_streak_needed=max(
                1, _env_int("STATUS_LIGHTS_HAPP_FAIL_STREAK", 3)
            ),
            happ_bin=os.environ.get("STATUS_LIGHTS_HAPP_BIN", "/opt/happ/bin/Happ"),
            start_args=start_args,
            log_path=Path(log_raw),
        )


def _tcp_open(host: str, port: int, timeout: float = 0.8) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _https_via_proxy(url: str, proxy: str, timeout: float) -> tuple[bool, str]:
    """Return (ok, detail). ok if an HTTPS response is received via the HTTP proxy."""
    # Prefer curl: reliable HTTP CONNECT + TLS through local proxies.
    curl = _https_via_proxy_curl(url, proxy, timeout)
    if curl is not None:
        return curl
    return _https_via_proxy_urllib(url, proxy, timeout)


def _https_via_proxy_curl(
    url: str, proxy: str, timeout: float
) -> tuple[bool, str] | None:
    try:
        proc = subprocess.run(
            [
                "curl",
                "-sS",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "--connect-timeout",
                str(max(1, int(timeout // 2) or 1)),
                "--max-time",
                str(max(1, int(timeout))),
                "-x",
                proxy,
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 1.5,
            check=False,
        )
    except FileNotFoundError:
        return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"proxy probe failed ({exc.__class__.__name__})"

    code = (proc.stdout or "").strip()
    if proc.returncode == 0 and code.isdigit() and code != "000":
        return True, f"via {proxy} → {url} HTTP {code}"
    err = (proc.stderr or "").strip().splitlines()
    err_tail = err[-1] if err else f"curl exit {proc.returncode}"
    return False, f"via {proxy} → {url} failed ({err_tail})"


def _https_via_proxy_urllib(
    url: str, proxy: str, timeout: float
) -> tuple[bool, str]:
    handlers = [
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
    ]
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return True, f"via {proxy} → {url} HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        # TLS + proxy path worked; server rejected the request.
        return True, f"via {proxy} → {url} HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001 — surface any probe failure
        return False, f"via {proxy} → {url} failed ({exc.__class__.__name__})"


def check_happ() -> Status:
    # Happ green only if the local HTTP proxy accepts TCP *and* can complete an
    # HTTPS request to cursor.com (fallback api2.cursor.sh) through
    # http://127.0.0.1:10809 within HAPP_TIMEOUT_SEC. Port-only listen is red.
    if not _tcp_open(HAPP_HOST, HAPP_PORT):
        return Status(False, f"{HAPP_HOST}:{HAPP_PORT} closed")

    last_detail = f"{HAPP_HOST}:{HAPP_PORT} up, proxy probe failed"
    for url in HAPP_PROBE_URLS:
        ok, detail = _https_via_proxy(url, HAPP_PROXY, HAPP_TIMEOUT_SEC)
        if ok:
            return Status(True, detail)
        last_detail = detail
    return Status(False, last_detail)


def _load_expected_worker_ids() -> tuple[set[str], set[str]]:
    """Return (worker_ids, display_names) we consider the local plex-host worker."""
    ids: set[str] = set()
    names: set[str] = {AGENT_PREFERRED_NAME}
    try:
        state = json.loads(AGENT_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ids, names
    mapping = state.get("workerIdsByDisplayName") or {}
    if isinstance(mapping, dict):
        for name, wid in mapping.items():
            if isinstance(name, str) and name:
                names.add(name)
            if isinstance(wid, str) and wid:
                ids.add(wid)
        if AGENT_PREFERRED_NAME in mapping and isinstance(
            mapping[AGENT_PREFERRED_NAME], str
        ):
            ids.add(mapping[AGENT_PREFERRED_NAME])
    return ids, names


def _load_access_token() -> str | None:
    try:
        auth = json.loads(AGENT_AUTH_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    token = auth.get("accessToken")
    return token if isinstance(token, str) and token else None


def _list_private_workers(token: str) -> list[dict]:
    # Reach api2 *through* Happ: direct egress is geo-blocked here
    # ("Cursor is not supported in your region"), matching the worker's path.
    handlers = [
        urllib.request.ProxyHandler({"http": HAPP_PROXY, "https": HAPP_PROXY}),
    ]
    opener = urllib.request.build_opener(*handlers)
    workers: list[dict] = []
    page_token = ""
    for _ in range(AGENT_MAX_PAGES):
        # statusFilter ALL: online workers, in use or idle. Page through
        # nextPageToken so a short first page cannot hide plex-host.
        body: dict[str, object] = {
            "pageSize": AGENT_PAGE_SIZE,
            "statusFilter": "ALL",
        }
        if page_token:
            body["pageToken"] = page_token
        req = urllib.request.Request(
            AGENT_LIST_URL,
            data=json.dumps(body).encode(),
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Connect-Protocol-Version", "1")
        with opener.open(req, timeout=AGENT_TIMEOUT_SEC) as resp:
            payload = json.load(resp)
        if not isinstance(payload, dict):
            break
        batch = payload.get("workers")
        if isinstance(batch, list):
            workers.extend(w for w in batch if isinstance(w, dict))
        next_token = payload.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token or next_token == page_token:
            break
        page_token = next_token
    return workers


def check_worker() -> Status:
    # Agent green iff api2 ConnectRPC ListPrivateWorkers (via local Happ proxy,
    # every page) includes this host's worker (id from
    # ~/.cursor/agent-cli-state.json and/or displayName "plex-host") — i.e. the
    # Cursor bridge has the worker registered online. A local
    # `agent worker start` process alone is not enough.
    if not _tcp_open(HAPP_HOST, HAPP_PORT):
        return Status(False, f"proxy {HAPP_HOST}:{HAPP_PORT} closed (need for API)")

    token = _load_access_token()
    if not token:
        return Status(False, f"missing auth at {AGENT_AUTH_PATH}")

    expected_ids, expected_names = _load_expected_worker_ids()
    try:
        workers = _list_private_workers(token)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:80]
        except Exception:  # noqa: BLE001
            pass
        detail = f"ListPrivateWorkers HTTP {exc.code}"
        if body:
            detail = f"{detail}: {body}"
        return Status(False, detail)
    except Exception as exc:  # noqa: BLE001
        return Status(False, f"ListPrivateWorkers failed ({exc.__class__.__name__})")

    for w in workers:
        wid = w.get("workerId")
        names = {
            n
            for n in (w.get("displayName"), w.get("machineDisplayName"))
            if isinstance(n, str) and n
        }
        id_hit = isinstance(wid, str) and wid in expected_ids
        name_hit = bool(names & expected_names)
        if id_hit or name_hit:
            label = next(iter(names & expected_names), None) or (
                wid[:8] + "…" if isinstance(wid, str) else "worker"
            )
            return Status(True, f"{label} registered online")

    if not workers:
        return Status(False, "no workers registered online")
    return Status(
        False,
        f"plex-host not in online list ({len(workers)} other)",
    )


def happ_pids() -> list[int]:
    """PIDs of the user-session Happ GUI (not root happd)."""
    try:
        proc = subprocess.run(
            ["pgrep", "-u", str(os.getuid()), "-x", "Happ"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return []
    out = (proc.stdout or "").strip()
    if not out:
        return []
    pids: list[int] = []
    for line in out.splitlines():
        try:
            pids.append(int(line.strip()))
        except ValueError:
            continue
    return pids


def stop_happ(settle_sec: float = 2.0) -> str:
    """SIGTERM user Happ (xray child dies with it). No sudo / no happd restart."""
    before = happ_pids()
    if not before:
        return "Happ not running"
    subprocess.run(
        ["pkill", "-u", str(os.getuid()), "-x", "Happ"],
        check=False,
        capture_output=True,
    )
    deadline = time.monotonic() + max(0.5, settle_sec)
    while time.monotonic() < deadline:
        if not happ_pids():
            break
        time.sleep(0.2)
    left = happ_pids()
    if left:
        subprocess.run(
            ["pkill", "-9", "-u", str(os.getuid()), "-x", "Happ"],
            check=False,
            capture_output=True,
        )
        time.sleep(0.3)
        left = happ_pids()
    if left:
        return f"stop incomplete; still running pids={left}"
    return f"stopped pids={before}"


def start_happ(
    happ_bin: str = "/opt/happ/bin/Happ",
    start_args: tuple[str, ...] = ("--autostart",),
    log_path: Path | None = None,
) -> str:
    """Launch Happ the same way as autostart (VPN reconnects via subsConnectOnOpen)."""
    bin_path = Path(happ_bin)
    if not bin_path.is_file():
        return f"missing binary {happ_bin}"
    if happ_pids():
        return f"already running pids={happ_pids()}"

    env = os.environ.copy()
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":1"
    log_path = log_path or Path("/tmp/status-lights-happ-watchdog.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_f = open(log_path, "a", encoding="utf-8")  # noqa: SIM115 — kept for child life
    log_f.write(f"\n--- start {time.strftime('%Y-%m-%d %H:%M:%S %Z')} ---\n")
    log_f.flush()
    try:
        proc = subprocess.Popen(
            [str(bin_path), *start_args],
            stdout=log_f,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        log_f.close()
        return f"start failed: {exc}"
    return f"started pid={proc.pid} cmd={[str(bin_path), *start_args]}"


def restart_happ(cfg: WatchdogConfig) -> str:
    """Full user-session Happ recycle so 10809 comes back after auto-reconnect."""
    stop_msg = stop_happ(cfg.kill_settle_sec)
    start_msg = start_happ(cfg.happ_bin, cfg.start_args, cfg.log_path)
    return f"{stop_msg}; {start_msg}"


def explain_restart_commands(cfg: WatchdogConfig | None = None) -> str:
    """Dry explanation of the restart sequence (no process changes)."""
    cfg = cfg or WatchdogConfig.from_env()
    uid = os.getuid()
    display = os.environ.get("DISPLAY", ":1")
    args = " ".join(cfg.start_args)
    return f"""# Happ restart used by status-lights watchdog (user session; no sudo / no password)
# Prefer GUI Happ recycle (not systemctl happd): xray/10809 is a child of /opt/happ/bin/Happ.
# Autostart equivalent: ~/.config/autostart/Happ.desktop → Happ --autostart
# Happ.conf: Subscriptions\\subsConnectOnOpen=true → VPN reconnects on launch.

# 1) Stop cleanly (SIGTERM; SIGKILL only if still alive after settle)
pkill -u {uid} -x Happ
# wait ~{cfg.kill_settle_sec:g}s for xray to exit and 127.0.0.1:10809 to close
# if needed: pkill -9 -u {uid} -x Happ

# 2) Start (same flags as desktop autostart)
DISPLAY={display} {cfg.happ_bin} {args} &

# 3) Wait STATUS_LIGHTS_HAPP_RESTART_DELAY (default {cfg.delay_sec:g}s, backoff×{cfg.backoff:g}),
#    then recheck:
curl -sS -o /dev/null -w '%{{http_code}}\\n' -x http://127.0.0.1:10809 --max-time 5 https://cursor.com/

# Caps: max {cfg.max_attempts} attempts, then cooldown {cfg.cooldown_sec:g}s.
# Not used: sudo systemctl restart happd  (root daemon only; does not restore 10809 alone)
"""


class HappWatchdog:
    """Restart Happ when cursor.com via 10809 fails; backoff so we don't thrash.

    Exceptions here must never escape to the GTK main loop — a failed probe or
    restart must leave the widget painted red, not quit the process.
    """

    def __init__(self, cfg: WatchdogConfig | None = None) -> None:
        self.cfg = cfg or WatchdogConfig.from_env()
        self.attempts = 0
        self.fail_streak = 0
        self.wait_until = 0.0
        self.cooldown_until = 0.0
        self.last_action = "idle"
        self._pending_start = False
        self._born = time.monotonic()

    def note(self, msg: str) -> None:
        self.last_action = msg
        LOG.info("happ-watchdog: %s", msg)
        try:
            with self.cfg.log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S %Z')} {msg}\n")
        except OSError:
            pass

    def _next_delay(self) -> float:
        # attempt is 1-based when called after increment
        exp = max(0, self.attempts - 1)
        return self.cfg.delay_sec * (self.cfg.backoff**exp)

    def on_probe(self, ok: bool) -> str:
        """Update state from a Happ probe. Returns short UI/status suffix."""
        try:
            return self._on_probe_inner(ok)
        except Exception as exc:  # noqa: BLE001 — never take down the UI
            LOG.exception("happ-watchdog on_probe failed")
            try:
                self.note(f"on_probe error ({exc.__class__.__name__}): {exc}")
            except Exception:  # noqa: BLE001
                pass
            return f"watchdog error ({exc.__class__.__name__})"

    def _on_probe_inner(self, ok: bool) -> str:
        if not self.cfg.enabled:
            return ""
        now = time.monotonic()
        if ok:
            if self.attempts or self._pending_start or self.fail_streak:
                self.note("probe OK; reset attempts")
            self.attempts = 0
            self.fail_streak = 0
            self.wait_until = 0.0
            self.cooldown_until = 0.0
            self._pending_start = False
            return ""

        # Dual-red: keep counting, but do not recycle Happ during startup grace.
        self.fail_streak += 1
        grace_left = self.cfg.grace_sec - (now - self._born)
        if grace_left > 0:
            return (
                f"grace {int(grace_left + 0.999)}s "
                f"(red ×{self.fail_streak}, no restart yet)"
            )

        if now < self.wait_until:
            left = max(1, int(self.wait_until - now + 0.999))
            return (
                f"restarting · recheck {left}s "
                f"(try {self.attempts}/{self.cfg.max_attempts})"
            )

        if now < self.cooldown_until:
            left = max(1, int(self.cooldown_until - now + 0.999))
            return f"cooldown {left}s after {self.cfg.max_attempts} tries"

        # Cooldown finished → allow a fresh burst of restarts.
        if self.cooldown_until and now >= self.cooldown_until:
            self.note("cooldown elapsed; resetting attempts")
            self.attempts = 0
            self.cooldown_until = 0.0

        if self.attempts >= self.cfg.max_attempts:
            self.cooldown_until = now + self.cfg.cooldown_sec
            self.note(
                f"max attempts {self.cfg.max_attempts}; "
                f"cooldown {self.cfg.cooldown_sec:g}s"
            )
            return f"cooldown {int(self.cfg.cooldown_sec)}s after max tries"

        needed = self.cfg.fail_streak_needed
        if self.fail_streak < needed:
            return f"red ×{self.fail_streak}/{needed} (hold restart)"

        # Fire a restart (stop now; start after settle via GLib so UI stays responsive).
        self.attempts += 1
        self.fail_streak = 0
        delay = self._next_delay()
        self.wait_until = now + delay
        self._pending_start = True
        try:
            stop_msg = stop_happ(0.1)  # quick signal; settle before start
        except Exception as exc:  # noqa: BLE001
            stop_msg = f"stop failed ({exc.__class__.__name__})"
            LOG.exception("happ-watchdog stop_happ failed")
        self.note(
            f"attempt {self.attempts}/{self.cfg.max_attempts}: {stop_msg}; "
            f"start in {self.cfg.kill_settle_sec:g}s; recheck in {delay:g}s"
        )
        settle_ms = int(self.cfg.kill_settle_sec * 1000)
        GLib.timeout_add(settle_ms, self._start_after_settle)
        return (
            f"restart Happ try {self.attempts}/{self.cfg.max_attempts}; "
            f"wait {int(delay)}s"
        )

    def _start_after_settle(self) -> bool:
        try:
            if not self._pending_start:
                return False
            self._pending_start = False
            # Ensure stop finished
            if happ_pids():
                stop_happ(self.cfg.kill_settle_sec)
            msg = start_happ(self.cfg.happ_bin, self.cfg.start_args, self.cfg.log_path)
            self.note(msg)
        except Exception as exc:  # noqa: BLE001 — keep GTK alive
            LOG.exception("happ-watchdog start-after-settle failed")
            try:
                self.note(f"start-after-settle error ({exc.__class__.__name__}): {exc}")
            except Exception:  # noqa: BLE001
                pass
            self._pending_start = False
        return False  # one-shot


class Light(Gtk.Box):
    def __init__(self, title: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.set_halign(Gtk.Align.CENTER)

        self.dot = Gtk.Label()
        self.dot.get_style_context().add_class("dot")
        self.dot.set_use_markup(True)

        caption = Gtk.Label(label=title)
        caption.get_style_context().add_class("caption")

        self.pack_start(self.dot, False, False, 0)
        self.pack_start(caption, False, False, 0)
        self._ok: bool | None = None
        self.set_ok(False)

    def set_ok(self, ok: bool) -> None:
        if ok is self._ok:
            return
        self._ok = ok
        color = OK_HEX if ok else BAD_HEX
        self.dot.set_markup(f'<span foreground="{color}">●</span>')


class StatusLights(Gtk.Window):
    def __init__(
        self, click_through: bool = False, watchdog: HappWatchdog | None = None
    ) -> None:
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.set_title("Status Lights")
        self.set_decorated(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_resizable(False)
        self.set_border_width(0)
        self.set_type_hint(Gdk.WindowTypeHint.DOCK)
        self.get_style_context().add_class("status-lights")

        screen = self.get_screen()
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self.connect("button-press-event", self._on_button)
        self.connect("destroy", Gtk.main_quit)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        panel.get_style_context().add_class("panel")
        panel.set_border_width(10)

        title = Gtk.Label(label="plex-host")
        title.get_style_context().add_class("title")
        panel.pack_start(title, False, False, 0)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self.happ = Light("Happ")
        self.agent = Light("Agent")
        row.pack_start(self.happ, False, False, 0)
        row.pack_start(self.agent, False, False, 0)
        panel.pack_start(row, False, False, 0)

        self.detail = Gtk.Label(label="…")
        self.detail.get_style_context().add_class("detail")
        self.detail.set_line_wrap(True)
        self.detail.set_max_width_chars(28)
        self.detail.set_justify(Gtk.Justification.CENTER)
        panel.pack_start(self.detail, False, False, 0)

        self.add(panel)
        self._click_through = click_through
        self.watchdog = watchdog or HappWatchdog()
        self._probe_busy = False

        # Sit clear of the GNOME dock.
        self.move(72, 48)
        self.show_all()

        self.refresh()
        GLib.timeout_add_seconds(POLL_SECONDS, self.refresh)

    def _on_button(self, _widget, event) -> bool:
        if event.button == 3:
            menu = Gtk.Menu()
            quit_item = Gtk.MenuItem(label="Quit")
            quit_item.connect("activate", lambda *_: Gtk.main_quit())
            menu.append(quit_item)
            menu.show_all()
            menu.popup_at_pointer(event)
            return True
        if event.button == 1 and not self._click_through:
            self.begin_move_drag(
                event.button, int(event.x_root), int(event.y_root), event.time
            )
            return True
        return False

    def refresh(self) -> bool:
        """Schedule probes off the GTK thread; always keep the timer alive."""
        try:
            if self._probe_busy:
                return True
            self._probe_busy = True
            threading.Thread(target=self._probe_worker, daemon=True, name="sl-probe").start()
        except Exception:  # noqa: BLE001
            LOG.exception("refresh schedule failed")
            self._probe_busy = False
            try:
                self.happ.set_ok(False)
                self.agent.set_ok(False)
                self.detail.set_text("H bad · A bad")
            except Exception:  # noqa: BLE001
                pass
        return True  # never cancel the GLib timer

    def _probe_worker(self) -> None:
        try:
            try:
                happ = check_happ()
            except Exception as exc:  # noqa: BLE001
                LOG.exception("check_happ failed")
                happ = Status(False, f"check_happ error ({exc.__class__.__name__})")
            try:
                worker = check_worker()
            except Exception as exc:  # noqa: BLE001
                LOG.exception("check_worker failed")
                worker = Status(False, f"check_worker error ({exc.__class__.__name__})")
        except Exception as exc:  # noqa: BLE001 — absolute fallback
            LOG.exception("probe worker crashed")
            happ = Status(False, f"probe crash ({exc.__class__.__name__})")
            worker = Status(False, f"probe crash ({exc.__class__.__name__})")
        GLib.idle_add(self._apply_status, happ, worker)

    def _apply_status(self, happ: Status, worker: Status) -> bool:
        try:
            # Happ lamp follows the proxy probe only. Watchdog restart is gated
            # on *both* failing: if ListPrivateWorkers already shows plex-host
            # online, Cursor still has a path and we must not kill/relaunch Happ.
            self.happ.set_ok(happ.ok)
            self.agent.set_ok(worker.ok)
            try:
                wd_note = self.watchdog.on_probe(happ.ok or worker.ok)
            except Exception as exc:  # noqa: BLE001
                LOG.exception("watchdog.on_probe escaped")
                wd_note = f"watchdog error ({exc.__class__.__name__})"

            happ_detail = happ.detail
            if not happ.ok and worker.ok:
                happ_detail = f"{happ.detail} · agent online; no Happ restart"
            elif wd_note:
                happ_detail = f"{happ.detail} · {wd_note}"
            tip = (
                f"Happ: {'OK' if happ.ok else 'BAD'} — {happ_detail}\n"
                f"Agent: {'OK' if worker.ok else 'BAD'} — {worker.detail}"
            )
            self.set_tooltip_text(tip)
            if happ.ok:
                short_h = "ok"
            elif worker.ok:
                short_h = "hold"
            elif wd_note:
                short_h = "rst"
            else:
                short_h = "bad"
            self.detail.set_text(
                f"H {short_h} · A {'ok' if worker.ok else 'bad'}"
            )
        except Exception:  # noqa: BLE001
            LOG.exception("apply_status failed")
            try:
                self.happ.set_ok(False)
                self.agent.set_ok(False)
                self.detail.set_text("H bad · A bad")
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._probe_busy = False
        return False


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Happ + Cursor agent status lights")
    p.add_argument(
        "--click-through",
        action="store_true",
        help="Ignore mouse input (right-click menu disabled)",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Print status once and exit (no GUI)",
    )
    p.add_argument(
        "--explain-restart",
        action="store_true",
        help="Print Happ restart commands (dry; no changes) and exit",
    )
    p.add_argument(
        "--restart-happ-now",
        action="store_true",
        help="Perform one Happ restart now (no GUI); for manual recovery",
    )
    return p.parse_args(argv)


def _install_excepthook() -> None:
    """Log unexpected errors; never let a probe/watchdog bug silent-exit the UI."""

    def _hook(exc_type, exc, tb) -> None:
        try:
            LOG.error(
                "unhandled exception in status-lights:\n%s",
                "".join(traceback.format_exception(exc_type, exc, tb)),
            )
        except Exception:  # noqa: BLE001
            pass
        # Still print to stderr for /tmp/status-lights.log via nohup redirect.
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _hook


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
    )
    _install_excepthook()
    cfg = WatchdogConfig.from_env()

    if args.explain_restart:
        print(explain_restart_commands(cfg), end="")
        return 0

    if args.restart_happ_now:
        msg = restart_happ(cfg)
        print(msg)
        return 0

    if args.once:
        h = check_happ()
        w = check_worker()
        print(f"happ={'green' if h.ok else 'red'} {h.detail}")
        print(f"agent={'green' if w.ok else 'red'} {w.detail}")
        if cfg.enabled:
            print(
                f"watchdog=on delay={cfg.delay_sec:g}s max={cfg.max_attempts} "
                f"backoff={cfg.backoff:g} cooldown={cfg.cooldown_sec:g}s "
                f"grace={cfg.grace_sec:g}s streak={cfg.fail_streak_needed}"
            )
        else:
            print("watchdog=off")
        return 0 if h.ok and w.ok else 1

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, Gtk.main_quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, Gtk.main_quit)
    StatusLights(click_through=args.click_through, watchdog=HappWatchdog(cfg))
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
