# Status Lights

Always-on-top desktop widget: proxy/Happ reachability + Cursor agent worker status (Windows also: ticket-watch and meeting recording).

| Tree | Host | Runtime path |
|------|------|--------------|
| [`linux/`](linux/) | plex-host (Linux/GNOME) | `~/.local/share/status-lights` |
| [`windows/`](windows/) | note-hp (Windows) | `%LOCALAPPDATA%\status-lights` |

No secrets in this tree. Agent auth (Linux) is read at runtime from `~/.config/cursor/auth.json` on the host.

## Install — Linux (plex-host)

```bash
mkdir -p ~/.local/share/status-lights ~/.local/bin ~/.config/autostart
cp status-lights/linux/status_lights.py status-lights/linux/README.md ~/.local/share/status-lights/
cp status-lights/linux/status-lights ~/.local/bin/ && chmod +x ~/.local/bin/status-lights
cp status-lights/linux/status-lights.desktop ~/.config/autostart/
# Ensure ~/.local/bin is on PATH, then:
status-lights start
```

Needs Python 3 + GTK 3 (`python3-gi`, `gir1.2-gtk-3.0`).

## Install — Windows (note-hp)

```bat
mkdir "%LOCALAPPDATA%\status-lights"
copy /Y status-lights\windows\*.* "%LOCALAPPDATA%\status-lights\"
copy /Y status-lights\windows\autostart\status-lights.vbs "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\"
"%LOCALAPPDATA%\status-lights\status-lights.cmd" start
```

Windows adds a Tickets light and meeting record/stop controls; see [`windows/README.md`](windows/README.md) for lights, dependencies and the optional logon task. Needs Python 3.12 with tkinter.

## Proxy notes

- **plex-host (Linux):** Happ/xray listens on `127.0.0.1:10809`. Status-lights and the local Cursor worker use `http://127.0.0.1:10809`.
- **LAN Windows (note-hp):** use the forwarder `http://192.168.0.54:10809` (socat → loopback Happ). Set Cursor/system HTTP(S) proxy to that URL.
- If Happ drops, both local and LAN paths fail until it reconnects (Linux widget can auto-restart GUI Happ).

## Commands

Linux: `status-lights start|stop|restart|status`  
Windows: `status-lights.cmd start|stop|restart|status`
