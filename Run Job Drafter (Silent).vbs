Option Explicit
Dim fso, shell, scriptDir, pythonw, pythonExe, launcherPy, batFile

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = fso.BuildPath(scriptDir, ".venv\Scripts\pythonw.exe")
pythonExe = fso.BuildPath(scriptDir, ".venv\Scripts\python.exe")
launcherPy = fso.BuildPath(scriptDir, "launch_gui.py")
batFile = fso.BuildPath(scriptDir, "Run Job Drafter.bat")

shell.CurrentDirectory = scriptDir

If fso.FileExists(pythonw) Then
    shell.Run """" & pythonw & """ """ & launcherPy & """", 0, False
ElseIf fso.FileExists(pythonExe) Then
    shell.Run """" & pythonExe & """ """ & launcherPy & """", 0, False
Else
    ' First-time setup: show visible terminal so package installation progress is clear.
    shell.Run """" & batFile & """", 1, False
End If
