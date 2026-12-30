# one-click launcher: backend 3018 (+ 前端 dist 由 3018 托管) + datasource 3021, then browser
# 注: data-hub 已并入后端进程 (backend/app/services/data_hub_local.py), 无需再起 :3022;
#     前端 dist 已构建, 由后端 :3018 直接托管, 无需再起 vite :3011 (改前端代码时才临时 npm run dev)。
$ErrorActionPreference = 'SilentlyContinue'
$root = 'D:\developer\apps\tickflow-stock-panel'
$be   = Join-Path $root 'backend\.venv\Scripts\python.exe'

function Test-Port($p) { [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue) }

# 1. backend :3018
if (-not (Test-Port 3018)) {
  Start-Process -WindowStyle Hidden $be -ArgumentList '-m','uvicorn','app.main:app','--host','0.0.0.0','--port','3018' -WorkingDirectory (Join-Path $root 'backend')
}

# 2. datasource :3021 (DuckDB readonly)
if (-not (Test-Port 3021)) {
  Start-Process -WindowStyle Hidden $be -ArgumentList '-m','uvicorn','server:app','--host','127.0.0.1','--port','3021' -WorkingDirectory (Join-Path $root 'local_datasource')
}

# 3. wait for ports (后端启动要跑 DuckDB 视图注册, 约 40s 才就绪)
#    :3018 在 lifespan 期间端口已 LISTEN 但请求会挂起 → 必须等 HTTP 真 200, 否则浏览器超时
$ok = $false
foreach ($i in 1..120) {
  Start-Sleep 1
  $beUp = $false
  try { $r = Invoke-WebRequest 'http://127.0.0.1:3018/docs' -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop; $beUp = ($r.StatusCode -eq 200) } catch { }
  if ($beUp -and (Test-Port 3021)) { $ok = $true; break }
}

# 4. open workbench window
Start-Process 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe' -ArgumentList '--app=http://localhost:3018/'
if (-not $ok) { Write-Output 'NOT READY after 40s' }
