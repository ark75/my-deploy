# Status Lights (plex-host)

Always-on-top desktop widget with two indicators, plus an embedded **Happ watchdog** that restarts the VPN/proxy when `cursor.com` via `127.0.0.1:10809` fails.

| Light | Green | Red |
|-------|-------|-----|
| **Happ** | TCP `127.0.0.1:10809` up **and** HTTPS to `cursor.com` (fallback `api2.cursor.sh`) succeeds **through** `http://127.0.0.1:10809` within ~5s | Port closed, proxy CONNECT/TLS fails, **or** watchdog is mid-restart / waiting to recheck |
| **Agent** | `ListPrivateWorkers` on `api2.cursor.sh` **via** Happ includes this host’s worker (`plex-host` / id in `~/.cursor/agent-cli-state.json`). The call asks for `statusFilter=ALL` and follows `nextPageToken` (a bare `{}` returns one worker per page, so later rows look offline). | Proxy/auth/API failure, or worker not in the online list (unchanged; local `agent worker start` alone is not enough) |

## Commands

```bash
status-lights start              # launch widget (idempotent)
status-lights stop               # quit widget
status-lights restart
status-lights status             # print green/red once (no GUI)
status-lights start --click-through
status-lights explain-restart    # dry-print Happ stop/start commands (no changes)
status-lights restart-happ       # one manual Happ recycle (user session; no sudo)
```

- Drag with left mouse; right-click → Quit.
- Polls every 3 seconds.
- Autostart: `~/.config/autostart/status-lights.desktop`

## After reboot

GDM auto-logs in as `user`, then GNOME starts:

| Piece | Entry | What runs |
|-------|--------|-----------|
| Happ | `~/.config/autostart/Happ.desktop` | `/opt/happ/bin/Happ --autostart` |
| Widget | `~/.config/autostart/status-lights.desktop` | `status-lights start` (8s delay) |
| All three | `~/.config/autostart/plex-host-session.desktop` | `plex-host-session start` (5s delay) |

`plex-host-session` is the backstop. It starts Happ only if it is not already running, waits until `127.0.0.1:10809` accepts connections, starts the status-lights widget if needed, and enables the user systemd unit `plex-host-agent.service` for the Cursor worker.

### Agent as a process (`plex-host-agent.service`)

| | |
|--|--|
| Unit | `~/.config/systemd/user/plex-host-agent.service` |
| Start | after login via `plex-host-session` (`systemctl --user enable --now` when no worker is already up) |
| Proxy | `HTTP(S)_PROXY=http://127.0.0.1:10809` (required; without it api2 returns geo **403**) |
| Pre | `plex-host-wait-proxy` — waits for TCP `10809` **and** HTTPS via that proxy to `cursor.com` |
| Cmd | `plex-host-agent-start` → `agent worker --computer-use --display $DISPLAY --name plex-host --worker-dir … --idle-release-timeout 0 start` (`start` is the subcommand; never `--wait start`) |
| Restart | `on-failure`, `RestartSec=15` (exit 0 if a plex-host worker already runs — no duplicate) |

```bash
systemctl --user status plex-host-agent.service
journalctl --user -u plex-host-agent.service -f
plex-host-session status
```

Logs: `/tmp/plex-host-session.log`; unit journal via `journalctl --user -u plex-host-agent`.

## Happ watchdog

When the Happ probe fails **and** the Agent probe is also red, the widget restarts **user-session GUI Happ** so the child `xray` binds `10809` again. If `plex-host` is already listed online by Cursor, Happ is left alone (lamp may stay red; caption `H hold`). It does **not** `systemctl restart happd`.

Failed probes / watchdog errors **must never quit the widget** — lights stay mapped and turn red. Probes run off the GTK thread so a slow curl cannot freeze or appear to “vanish” the UI.

Restart sequence (see also `status-lights explain-restart`):

1. Wait `STATUS_LIGHTS_HAPP_GRACE` (default **120s**) after widget start — no kill during boot while Happ/xray is still connecting
2. Require `STATUS_LIGHTS_HAPP_FAIL_STREAK` (default **3**) consecutive dual-red polls
3. `pkill -u "$UID" -x Happ` (SIGTERM; SIGKILL only if still alive after settle)
4. Wait `STATUS_LIGHTS_HAPP_KILL_SETTLE` (default **2s**)
5. `DISPLAY=$DISPLAY /opt/happ/bin/Happ --autostart &` — same as `~/.config/autostart/Happ.desktop`
6. Wait `STATUS_LIGHTS_HAPP_RESTART_DELAY` (default **1800s / 30m**), then recheck HTTPS via `10809`
7. If still down: restart again with delay × `STATUS_LIGHTS_HAPP_RESTART_BACKOFF`^(attempt−1) (default backoff **1.0** → flat 30m)
8. After `STATUS_LIGHTS_HAPP_RESTART_MAX` attempts: pause for `STATUS_LIGHTS_HAPP_RESTART_COOLDOWN` (default **1800s**), then allow another burst

Happ is configured with `Subscriptions\subsConnectOnOpen=true` in `~/.config/Happ.conf`, so a clean relaunch reconnects the VPN without a password or GUI click.

No sudo and no stored password. Watchdog log: `/tmp/status-lights-happ-watchdog.log`.

### Knobs (environment)

| Variable | Default | Meaning |
|----------|---------|---------|
| `STATUS_LIGHTS_HAPP_WATCHDOG` | `1` | `0`/`false` disables auto-restart |
| `STATUS_LIGHTS_HAPP_RESTART_DELAY` | `1800` | Seconds after a restart before recheck (min 5) |
| `STATUS_LIGHTS_HAPP_RESTART_BACKOFF` | `1.0` | Delay multiplier per attempt |
| `STATUS_LIGHTS_HAPP_RESTART_MAX` | `5` | Attempts before cooldown |
| `STATUS_LIGHTS_HAPP_RESTART_COOLDOWN` | `1800` | Seconds to wait after max attempts |
| `STATUS_LIGHTS_HAPP_KILL_SETTLE` | `2` | Seconds between stop and start |
| `STATUS_LIGHTS_HAPP_GRACE` | `120` | Seconds after widget start with no Happ kill |
| `STATUS_LIGHTS_HAPP_FAIL_STREAK` | `3` | Consecutive dual-red polls before a restart |
| `STATUS_LIGHTS_HAPP_BIN` | `/opt/happ/bin/Happ` | Happ GUI binary |
| `STATUS_LIGHTS_HAPP_START_ARGS` | `--autostart` | Args passed on launch |
| `STATUS_LIGHTS_HAPP_WATCHDOG_LOG` | `/tmp/status-lights-happ-watchdog.log` | Action log |

Example:

```bash
STATUS_LIGHTS_HAPP_RESTART_DELAY=1800 STATUS_LIGHTS_HAPP_RESTART_MAX=3 status-lights restart
```

## Paths

- Script: `~/.local/share/status-lights/status_lights.py`
- README: `~/.local/share/status-lights/README.md`
- Launcher: `~/.local/bin/status-lights`
- Session backstop: `~/.local/bin/plex-host-session`
- Auth (Agent probe): `~/.config/cursor/auth.json`
- Worker id map: `~/.cursor/agent-cli-state.json`
- Widget log: `/tmp/status-lights.log`
- Watchdog log: `/tmp/status-lights-happ-watchdog.log`
