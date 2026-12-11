Option Explicit
Dim sh, fso, pyw, script, dir
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\status-lights")
script = dir & "\status_lights.py"
pyw = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe")
If Not fso.FileExists(pyw) Then pyw = "pythonw"
If fso.FileExists(script) Then
  sh.Run """" & pyw & """ """ & script & """ ui", 0, False
End If