# Status Lights (note-hp)

Always-on-top tkinter widget with Proxy + Agent lights.

- Proxy green: TCP 192.168.0.54:10809 + HTTPS to cursor.com via that proxy
- Agent green: local `agent worker … --name note-hp` and proxy path

```
status-lights.cmd start|stop|restart|status
```

Autostart: Startup\status-lights.vbs → start-silent.vbs