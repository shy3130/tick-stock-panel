@echo off
setlocal enableextensions
rem local_datasource self-healing watchdog: keep `sync.py --loop` alive, idempotent.
cd /d "%~dp0"
set "DIR=%~dp0"
set "PY=D:\developer\apps\tickflow-stock-panel\backend\.venv\Scripts\python.exe"
set "LOGDIR=%DIR%data"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
set "WLOG=%LOGDIR%\watchdog.log"
set "OUTLOG=%LOGDIR%\loop.out.log"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

if not exist "%PY%" (
  >>"%WLOG%" echo [%date% %time%] ERROR python not found: %PY%
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -match 'sync\.py' -and $_.CommandLine -match '--loop' }; if ($p) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
  >>"%WLOG%" echo [%date% %time%] alive: sync.py --loop already running
  exit /b 0
)

>>"%WLOG%" echo [%date% %time%] missing: starting sync.py --loop
start "" /b "%PY%" "%DIR%sync.py" --loop >>"%OUTLOG%" 2>&1
>>"%WLOG%" echo [%date% %time%] start issued pid tree
exit /b 0
