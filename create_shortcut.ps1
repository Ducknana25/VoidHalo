$ErrorActionPreference = "Stop"

$AppDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$ParentDir = Split-Path -Parent $AppDir
$MainScript = Join-Path $AppDir "main.py"
$IcoPath = Join-Path $AppDir "voidhalo.ico"

function Resolve-PythonBinary {
    param([string]$BinaryName)

    $localCandidate = Join-Path $AppDir ".venv\Scripts\$BinaryName"
    if (Test-Path $localCandidate) { return $localCandidate }

    $parentCandidate = Join-Path $ParentDir ".venv\Scripts\$BinaryName"
    if (Test-Path $parentCandidate) { return $parentCandidate }

    $sysCmd = Get-Command $BinaryName -ErrorAction SilentlyContinue
    if ($sysCmd) { return $sysCmd.Source }

    return $null
}

$PythonExe  = Resolve-PythonBinary "python.exe"
$PythonwExe = Resolve-PythonBinary "pythonw.exe"

if (-not $PythonwExe) {
    throw "pythonw.exe was not found. Run setup_and_run.bat first to create .venv."
}
if (-not $PythonExe) {
    $PythonExe = $PythonwExe
}

# 1. Generate multi-resolution voidhalo.ico using PySide6 + Pillow
$genCode = "import sys; sys.path.insert(0, r'$AppDir'); from PySide6.QtGui import QGuiApplication; from renderer import export_app_ico; app = QGuiApplication([]); print(export_app_ico(r'$IcoPath', 'cyan_mint'))"
& $PythonExe -c $genCode
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $IcoPath)) {
    throw "Failed to generate $IcoPath"
}

# 2. Create VoidHalo.lnk on Desktop pointing directly to resolved pythonw.exe (zero console popup)
$DesktopDir = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $DesktopDir "VoidHalo.lnk"

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath       = $PythonwExe
$Shortcut.Arguments        = "`"$MainScript`""
$Shortcut.WorkingDirectory = $AppDir
$Shortcut.IconLocation     = "$IcoPath,0"
$Shortcut.Description      = "VoidHalo — Real-Time Circular Desktop Audio Visualizer"
$Shortcut.Save()

Write-Output "Created Desktop shortcut: $ShortcutPath"
Write-Output "Target: $PythonwExe `"$MainScript`""
Write-Output "Icon:   $IcoPath"
