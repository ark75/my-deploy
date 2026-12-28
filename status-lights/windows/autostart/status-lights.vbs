' Autostart status-lights (note-hp) — silent overlay, no console / no tray
Set sh = CreateObject("WScript.Shell")
dir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\status-lights")
sh.CurrentDirectory = dir
sh.Run "wscript.exe //nologo """ & dir & "\start-silent.vbs""", 0, False
