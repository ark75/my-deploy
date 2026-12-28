' Autostart status-lights (note-hp) — silent overlay, no console / no tray
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "C:\Users\User\AppData\Local\status-lights"
pyw = "C:\Users\User\AppData\Local\Programs\Python\Python312\pythonw.exe"
If CreateObject("Scripting.FileSystemObject").FileExists(pyw) = False Then
  pyw = "C:\Users\User\AppData\Local\Programs\Python\Python312\python.exe"
End If
sh.Run """" & pyw & """ ""C:\Users\User\AppData\Local\status-lights\status_lights.py"" ui", 0, False
