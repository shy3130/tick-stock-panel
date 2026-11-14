# one-click launcher: backend 3018 + datasource 3021 + frontend 3011, then browser
$ErrorActionPreference = 'SilentlyContinue'
$root = 'D:\developer\apps\tickflow-stock-panel'
$be   = Join-Path $root 'backend\.venv\Scripts\python.exe'
$dhpy = 'D:\hermes\venv019\Scripts\python.exe'

function Test-Port($p) { [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue) }

# 0. data-hub 统一数据接口 :3022 (venv019; 平台后端 py3.14 不能 import data_hub)
if (-not (Test-Port 3022)) {
  Start-Process -WindowStyle Hidden $dhpy -ArgumentList 'D:\developer\apps\data-hub\server.py' -WorkingDirectory 'D:\developer\apps\data-hub'
}

# 1. backend :3018
if (-not (Test-Port 3018)) {
  Start-Process -WindowStyle Hidden $be -ArgumentList '-m','uvicorn','app.main:app','--host','0.0.0.0','--port','3018' -WorkingDirectory (Join-Path $root 'backend')
}

# 2. datasource :3021 (DuckDB readonly)
if (-not (Test-Port 3021)) {
  Start-Process -WindowStyle Hidden $be -ArgumentList '-m','uvicorn','server:app','--host','127.0.0.1','--port','3021' -WorkingDirectory (Join-Path $root 'local_datasource')
}

# 3. frontend :3011 (fe_keepalive feeds stdin so vite stays alive)
if (-not (Test-Port 3011)) {
  Start-Process -WindowStyle Hidden (Join-Path $root 'backend\.venv\Scripts\pythonw.exe') -ArgumentList (Join-Path $root 'scripts\fe_keepalive.py'),'3011'
}

# 4. wait for ports
$ok = $false
foreach ($i in 1..40) {
  Start-Sleep 1
  if ((Test-Port 3018) -and (Test-Port 3021) -and (Test-Port 3011)) { $ok = $true; break }
}

# 5. open workbench window
Start-Process 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe' -ArgumentList '--app=http://localhost:3011/'
if (-not $ok) { Write-Output 'NOT READY after 40s' }
