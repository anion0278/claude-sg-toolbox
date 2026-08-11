' Launch the Claude Quota widget with no console window and no flashing.
' Double-click this file to start the widget; drop a shortcut to it into the
' Startup folder (Win+R -> shell:startup) to auto-run it at login.
Set sh = CreateObject("WScript.Shell")
base = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\"))
sh.CurrentDirectory = base
sh.Run "pythonw " & Chr(34) & base & "quota_widget.pyw" & Chr(34), 0, False
