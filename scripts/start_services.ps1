# tickflow-stock-panel 常驻启动脚本（D盘铁律：脚本进项目，日志进 runtime/logs）
# 用法: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_services.ps1
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$LogDir = Join-Path $Root 'runtime\logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# 端口占用检查（有活进程则先杀树）
foreach ($port in 3018) {
    $conns = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue
    if ($conns) {
        $conns.OwningProcess | Sort-Object -Unique | ForEach-Object {
            if ($_ -gt 0) { cmd /c "taskkill /F /T /PID $_ 2>nul" | Out-Null }
        }
        Start-Sleep 2
    }
}

# 后端 :3018
$backend = Start-Process -FilePath (Join-Path $Root 'backend\.venv\Scripts\python.exe') `
    -ArgumentList '-m','uvicorn','app.main:app','--env-file',(Join-Path $Root '.env'),'--host','0.0.0.0','--port','3018' `
    -WorkingDirectory (Join-Path $Root 'backend') `
    -WindowStyle Hidden -RedirectStandardOutput (Join-Path $LogDir 'backend.out.log') -RedirectStandardError (Join-Path $LogDir 'backend.err.log') `
    -PassThru

# 前端不再单独起 :3011 — dist 由后端 :3018 托管 (改前端代码时才手动 `npm run dev`)。

"backend PID=$($backend.Id)" | Out-File (Join-Path $LogDir 'pids.txt') -Encoding utf8
Write-Host "backend PID=$($backend.Id) -> http://localhost:3018"
Write-Host "logs: $LogDir"
