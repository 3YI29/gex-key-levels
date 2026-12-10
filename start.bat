@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
    py -3 -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
    if errorlevel 1 (
        python -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
        if errorlevel 1 goto setup_error
        python -m venv .venv
    ) else (
        py -3 -m venv .venv
    )
    if errorlevel 1 goto setup_error
)
call ".venv\Scripts\activate.bat"
python -c "import tkinter,sys; sys.exit(sys.version_info < (3,11))"
if errorlevel 1 goto setup_error
python -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto setup_error
python -m gex %*
if errorlevel 1 goto setup_error
exit /b 0

:setup_error
echo GEX could not start. Install Python 3.11+ with Tcl/Tk and check the error above.
if "%~1"=="" pause
exit /b 1
