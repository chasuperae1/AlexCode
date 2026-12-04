@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1

rem Modes:
rem   start.bat           background session (default) - workspace tabs work
rem   start.bat debug     in-process (--no-daemon) - one workspace, no tabs
rem   start.bat plain     plain REPL
rem   start.bat restart   stop the running Alex window, then start normally

rem Find a Python interpreter even when PATH is not inherited by double-click.
set "PYTHON="
set "PYTHON_ARGS="
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"
if not defined PYTHON (
    where python >nul 2>&1 && set "PYTHON=python"
)
if not defined PYTHON (
    where py >nul 2>&1 && set "PYTHON=py" && set "PYTHON_ARGS=-3"
)
if not defined PYTHON if exist "%LocalAppData%\Programs\Python\Python313\python.exe" set "PYTHON=%LocalAppData%\Programs\Python\Python313\python.exe"
if not defined PYTHON if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PYTHON=%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PYTHON if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set "PYTHON=%LocalAppData%\Programs\Python\Python311\python.exe"
if not defined PYTHON if exist "%LocalAppData%\Programs\Python\Python310\python.exe" set "PYTHON=%LocalAppData%\Programs\Python\Python310\python.exe"
if not defined PYTHON if exist "%ProgramFiles%\Python313\python.exe" set "PYTHON=%ProgramFiles%\Python313\python.exe"
if not defined PYTHON if exist "%ProgramFiles%\Python312\python.exe" set "PYTHON=%ProgramFiles%\Python312\python.exe"

if not defined PYTHON (
    echo Python not found.
    echo Install Python 3.10+ or add it to PATH, then run this again.
    pause
    exit /b 1
)

if /i "%~1"=="restart" call :stop_tui

if /i "%~1"=="plain" (
    echo Mode: plain REPL
    "%PYTHON%" %PYTHON_ARGS% -m alex.cli
    goto :after
)

if /i "%~1"=="debug" goto :debug
if /i "%~1"=="nodaemon" goto :debug

rem Default: text UI on top of a background daemon. This is the only mode that
rem can hold several workspace tabs, so keep it the default.
echo Mode: background session - workspace tabs enabled
"%PYTHON%" %PYTHON_ARGS% -m alex.tui
goto :after

:debug
echo Mode: in-process (--no-daemon) - single workspace, tabs are off.
echo       Run start.bat without the "debug" argument to get workspace tabs.
"%PYTHON%" %PYTHON_ARGS% -m alex.tui --no-daemon

:after
if errorlevel 1 (
    echo.
    echo Launch failed. Check API_KEY in .env and installed dependencies.
    echo If it says Alex is already running, use: start.bat restart
    pause
)
exit /b 0

:stop_tui
echo Stopping the running Alex window...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -like '*alex.tui*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1
rem ping instead of timeout: timeout refuses to run when stdin is redirected
ping -n 2 127.0.0.1 >nul
exit /b 0
