' Autostart status-lights (note-hp) — silent overlay, no console / no tray
' Python: STATUS_LIGHTS_PYTHONW env var, else %LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\status-lights")
sh.CurrentDirectory = dir
pyw = sh.ExpandEnvironmentStrings("%STATUS_LIGHTS_PYTHONW%")
If pyw = "%STATUS_LIGHTS_PYTHONW%" Or Not fso.FileExists(pyw) Then
  pyw = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe")
End If
If Not fso.FileExists(pyw) Then
  pyw = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python312\python.exe")
End If
sh.Run """" & pyw & """ """ & dir & "\status_lights.py"" ui", 0, False
