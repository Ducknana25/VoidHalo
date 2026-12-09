' Silent zero-terminal portable launcher for VoidHalo
Dim fso, WshShell, AppDir, ParentDir, MainScript, PythonwExe
Set fso = CreateObject("Scripting.FileSystemObject")
Set WshShell = CreateObject("WScript.Shell")

AppDir = fso.GetParentFolderName(WScript.ScriptFullName)
ParentDir = fso.GetParentFolderName(AppDir)
MainScript = fso.BuildPath(AppDir, "main.py")

' Prefer repo-local .venv, fall back to parent .venv, then system pythonw.exe
If fso.FileExists(fso.BuildPath(AppDir, ".venv\Scripts\pythonw.exe")) Then
    PythonwExe = fso.BuildPath(AppDir, ".venv\Scripts\pythonw.exe")
ElseIf fso.FileExists(fso.BuildPath(ParentDir, ".venv\Scripts\pythonw.exe")) Then
    PythonwExe = fso.BuildPath(ParentDir, ".venv\Scripts\pythonw.exe")
Else
    PythonwExe = "pythonw.exe"
End If

WshShell.CurrentDirectory = AppDir
WshShell.Run """" & PythonwExe & """ """ & MainScript & """", 0, False
