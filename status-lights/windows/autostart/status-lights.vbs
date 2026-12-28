' Autostart status-lights (note-hp) — silent overlay, no console / no tray
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "C:\Users\User\AppData\Local\status-lights"
sh.Run "wscript.exe //nologo ""C:\Users\User\AppData\Local\status-lights\start-silent.vbs""", 0, False
