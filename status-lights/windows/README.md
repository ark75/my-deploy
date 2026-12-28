# Status Lights (note-hp / win-lenovo)

Always-on-top desktop overlay with three lights, polled every 3s. Runs as a silent user-level background process (Scheduled Task + Startup VBS) — **no tray icon, no taskbar button, no console**. True Windows Service is not used (Session 0 cannot show an interactive overlay).

Topmost is enforced via Win32 `HWND_TOPMOST` + toolwindow styles and reasserted every 2s so other windows do not cover it.

## Lights

| Light | Green | Red / Amber |
|-------|-------|-----|
| **Proxy (С)** | TCP `192.168.0.54:10809` open **and** HTTPS to `cursor.com` (fallback `api2.cursor.sh`) via `http://192.168.0.54:10809` succeeds within ~5s | TCP fail or proxy HTTPS fail |
| **Agent (А)** | Local cursor-agent `worker` for `note-hp` is running **and** usable (proxy TCP or Cursor HTTPS via proxy OK). Also green if `worker.lock` exists and proxy is OK. | No worker process/lock, or worker up but proxy path down |
| **Tickets (Б)** | `ticket-watch` process alive + heartbeat fresh (`%LOCALAPPDATA%\ticket-watch\heartbeat.json`, ~30s) | Red if stopped/stale; **amber** if продажи/места уже доступны |

Meeting controls: idle shows a red **●** (start) and **CLR** (delete all meeting recordings, with confirmation); while recording shows blinking **REC**, timer and **■ STOP**. After stop, pipeline chips `STT → GIGA → KB` show post-processing progress.

## Files

| File | Installed as |
|------|--------------|
| `status_lights.py` | `%LOCALAPPDATA%\status-lights\status_lights.py` |
| `status-lights.cmd` | `%LOCALAPPDATA%\status-lights\status-lights.cmd` (launcher: start/stop/restart/status) |
| `start-silent.vbs` | `%LOCALAPPDATA%\status-lights\start-silent.vbs` (runs `pythonw status_lights.py ui` hidden) |
| `autostart/status-lights.vbs` | `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\status-lights.vbs` |

Runtime files (not in git): `status-lights.pid`, `last-status.json`, `window-position.json` next to the script; log in `%TEMP%\status-lights.log`.

## Requirements

- Windows 10/11, Python 3.12 with tkinter (stdlib only, no pip packages). The VBS scripts expect `%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe`; `status-lights.cmd` also falls back to Python 3.11 / `pythonw` on PATH.
- Optional neighbours read at runtime (lights stay red / buttons do nothing without them):
  - LAN HTTP proxy `http://192.168.0.54:10809` (Happ/xray via socat on plex-host);
  - cursor-agent worker (`%LOCALAPPDATA%\cursor-agent\versions\*\.running\<pid>`, `worker.lock`);
  - `%LOCALAPPDATA%\ticket-watch\` (`ticket-watch.pid`, `heartbeat.json`, `state.json`);
  - `%LOCALAPPDATA%\meeting-recorder\meeting.py` and `%LOCALAPPDATA%\meeting-speakers\speakers.py`; meeting share from `MEETING_SHARED` env, `meeting-recorder\shared-root.txt` or `\\192.168.0.54\user\data\meetings`.

Proxy host/port, worker name and paths are constants at the top of `status_lights.py`; edit them there for another network.

## Install

The scripts hardcode `C:\Users\User\...` paths (as installed). For another Windows user, adjust the paths in `start-silent.vbs` and `autostart\status-lights.vbs` first.

```bat
mkdir "%LOCALAPPDATA%\status-lights"
copy /Y status-lights\windows\status_lights.py "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\status-lights.cmd "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\start-silent.vbs "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\README.md "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\autostart\status-lights.vbs "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\"
```

Optional logon task (30s delay), as on win-lenovo:

```bat
schtasks /Create /TN "Status Lights Widget" /SC ONLOGON /DELAY 0000:30 /RL LIMITED /TR "wscript.exe //nologo \"%LOCALAPPDATA%\status-lights\start-silent.vbs\""
```

Startup VBS and the task both start the widget; the second instance kills the first (single instance by window title + PID file).

## Start / stop

```bat
"%LOCALAPPDATA%\status-lights\status-lights.cmd" start
"%LOCALAPPDATA%\status-lights\status-lights.cmd" stop
"%LOCALAPPDATA%\status-lights\status-lights.cmd" restart
"%LOCALAPPDATA%\status-lights\status-lights.cmd" status
```

`status` prints one round of checks without UI (exit 0 only if Proxy and Agent are green).

UI: drag with left mouse; right-click → Quit.

## Proxy / worker helpers

- LAN Happ proxy: `http://192.168.0.54:10809` (plex-host socat → local xray)
- Start worker: `agent worker start --name note-hp`
