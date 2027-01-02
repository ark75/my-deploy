# Status Lights (note-hp / win-lenovo)

Always-on-top desktop overlay with three lights, polled every 3s. Runs as a silent user-level background process started at logon — **no tray icon, no taskbar button, no console**. True Windows Service is not used (Session 0 cannot show an interactive overlay).

Topmost is enforced via Win32 `HWND_TOPMOST` + toolwindow styles and reasserted every 2s so other windows do not cover it.

## Lights

| Light | Green | Red / Amber |
|-------|-------|-----|
| **Proxy (С)** | TCP to the proxy (default `192.168.0.54:10809`) open on every poll **and** the last HTTPS check to `cursor.com` (fallback `api2.cursor.sh`) through it succeeded. HTTPS is checked at most every 45s (`https_interval`, 30–600s) | TCP fail or proxy HTTPS fail |
| **Agent (А)** | A live `agent worker start` process (found via cursor-agent `.running\<pid>` markers or a PID in `worker.lock`, confirmed by its command line; `worker_name` set → also `--name <worker_name>`) **and** Cursor via proxy OK or the worker holds a TCP connection to the proxy | No worker process; interactive CLI sessions and an empty/stale `worker.lock` do not count; worker up but proxy path down; check error |
| **Tickets (Б)** | `ticket-watch` process alive **and** `%LOCALAPPDATA%\ticket-watch\heartbeat.json` fresh (≤90s; written ~30s) | Red if stopped, heartbeat missing/unreadable or stale; **amber** if продажи/места уже доступны |

Meeting controls: idle shows a red **●** (start) and **CLR** (delete all meeting recordings, with confirmation); while recording shows blinking **REC**, timer and **■ STOP**. Recording state is read from `meeting-recorder\current.json` (same answer as `meeting.py status`, without spawning it every poll). After stop, `meeting.py postprocess` runs as a detached process (`postprocess.pid` / `postprocess.log` in the session folder); pipeline chips `STT → GIGA → KB` follow its progress files, and the final status is picked up even if the widget was restarted meanwhile.

## Files

| File | Installed as |
|------|--------------|
| `status_lights.py` | `%LOCALAPPDATA%\status-lights\status_lights.py` |
| `status-lights.cmd` | `%LOCALAPPDATA%\status-lights\status-lights.cmd` (launcher: start/stop/restart/status) |
| `start-silent.vbs` | `%LOCALAPPDATA%\status-lights\start-silent.vbs` (runs `pythonw status_lights.py ui` hidden) |
| `config.example.json` | optional `%LOCALAPPDATA%\status-lights\config.json` |
| `autostart/status-lights.vbs` | `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\status-lights.vbs` |

Runtime files (not in git): `status-lights.pid`, `last-status.json`, `window-position.json` next to the script; log in `%TEMP%\status-lights.log`.

## Configuration

Each setting comes from an environment variable, else `config.json` next to the script, else the default:

| Env var | `config.json` key | Default |
|---------|-------------------|---------|
| `STATUS_LIGHTS_PROXY_HOST` | `proxy_host` | `192.168.0.54` |
| `STATUS_LIGHTS_PROXY_PORT` | `proxy_port` | `10809` |
| `STATUS_LIGHTS_HTTPS_INTERVAL` | `https_interval` | `45` (seconds, clamped to 30–600) |
| `STATUS_LIGHTS_WORKER_NAME` | `worker_name` | empty = any `agent worker start` process |
| `STATUS_LIGHTS_TICKETS_URL` | `tickets_url` | `widget_url` from `%LOCALAPPDATA%\ticket-watch\config.json`, else `https://tickets.mos.ru/widget/wv2/?eventId=96298&agentId=museum171_nonmos` |
| `STATUS_LIGHTS_PYTHON` | `python` | `%LOCALAPPDATA%\Programs\Python\Python312\python.exe` (runs meeting scripts) |
| `STATUS_LIGHTS_PYTHONW` | — | `%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe` (used by `start-silent.vbs` / `status-lights.cmd` to start the widget) |

## Requirements

- Windows 10/11, Python 3.12 with tkinter (stdlib only, no pip packages). `status-lights.cmd` also falls back to Python 3.11 / `pythonw` on PATH.
- Optional neighbours read at runtime (lights stay red / buttons do nothing without them):
  - LAN HTTP proxy (Happ/xray via socat on plex-host);
  - cursor-agent worker (`%LOCALAPPDATA%\cursor-agent\versions\*\.running\<pid>`, `worker.lock`);
  - `%LOCALAPPDATA%\ticket-watch\` (`ticket-watch.pid`, `heartbeat.json`, `state.json`);
  - `%LOCALAPPDATA%\meeting-recorder\meeting.py` (+ `current.json`) and `%LOCALAPPDATA%\meeting-speakers\speakers.py`; meeting share from `MEETING_SHARED` env, `meeting-recorder\shared-root.txt` or `\\192.168.0.54\user\data\meetings`.

## Install

```bat
mkdir "%LOCALAPPDATA%\status-lights"
copy /Y status-lights\windows\status_lights.py "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\status-lights.cmd "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\start-silent.vbs "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\README.md "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\autostart\status-lights.vbs "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\"
```

### Autostart: use one mechanism

Use **only the Startup-folder VBS** above (per-user, no admin, no extra settings). Do not also register a scheduled task: both run at logon, and the second start kills and replaces the first widget. If an older install created the task, remove it:

```bat
schtasks /Delete /TN "Status Lights Widget" /F
```

If you prefer the task instead (e.g. for its 30s logon delay), create it and delete `status-lights.vbs` from the Startup folder:

```bat
schtasks /Create /TN "Status Lights Widget" /SC ONLOGON /DELAY 0000:30 /RL LIMITED /TR "wscript.exe //nologo \"%LOCALAPPDATA%\status-lights\start-silent.vbs\""
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\status-lights.vbs"
```

## Start / stop

```bat
"%LOCALAPPDATA%\status-lights\status-lights.cmd" start
"%LOCALAPPDATA%\status-lights\status-lights.cmd" stop
"%LOCALAPPDATA%\status-lights\status-lights.cmd" restart
"%LOCALAPPDATA%\status-lights\status-lights.cmd" status
```

`status` prints one round of checks without UI (exit 0 only if Proxy and Agent are green). `stop` kills only `python(w).exe` processes running `status_lights.py`; a PID file that points at anything else is ignored and removed.

UI: drag with left mouse; right-click → Quit. Click (without dragging) on the **Б** lamp opens the tickets page (`tickets_url`) in the default browser; the cursor turns into a hand over it.

## Proxy / worker helpers

- LAN Happ proxy: `http://192.168.0.54:10809` (plex-host socat → local xray)
- Start worker: `agent worker start --name <name>` (on win-lenovo: `%LOCALAPPDATA%\cursor-agent\start-worker.cmd`, name `win-lenovo`)
