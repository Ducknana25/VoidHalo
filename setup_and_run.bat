@echo off
setlocal
cd /d "%~dp0"

set "VENV_DIR=%~dp0.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "VENV_PYW=%VENV_DIR%\Scripts\pythonw.exe"

if not exist "%VENV_PYW%" (
    echo [VoidHalo] First-time setup: creating local .venv...
    where py >nul 2>&1
    if %errorlevel%==0 (
        py -3 -m venv "%VENV_DIR%"
    ) else (
        where python >nul 2>&1
        if %errorlevel%==0 (
            python -m venv "%VENV_DIR%"
        ) else (
            echo [ERROR] Python 3 was not found on PATH. Install Python 3.10+ from https://www.python.org/downloads/
            pause
            exit /b 1
        )
    )
    if not exist "%VENV_PY%" (
        echo [ERROR] Failed to create virtual environment in "%VENV_DIR%".
        pause
        exit /b 1
    )

    echo [VoidHalo] Installing dependencies from requirements.txt...
    "%VENV_PY%" -m pip install --upgrade pip >nul 2>&1
    "%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo [ERROR] Dependency installation failed. Check your internet connection and try again.
        pause
        exit /b 1
    )
)

start "" /D "%~dp0" "%VENV_PYW%" "%~dp0main.py"
exit /b 0
