# 重启 3018 / 3021（沿用原命令行，隐藏窗口，日志进 runtime/logs）
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$root = 'D:\developer\apps\tickflow-stock-panel'
$log  = Join-Path $root 'runtime\logs'
New-Item -ItemType Directory -Force -Path $log | Out-Null

foreach ($port in 3018, 3021) {
  $c = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue
  if ($c) {
    $c.OwningProcess | Sort-Object -Unique | ForEach-Object {
      if ($_ -gt 0) { cmd /c "taskkill /F /T /PID $_ 2>nul" | Out-Null; Write-Host "killed :$port pid=$_" }
    }
  }
}
Start-Sleep 3

$be  = Start-Process -FilePath 'C:\Python314\python.exe' -ArgumentList '-X','utf8','-m','uvicorn','server:app','--host','127.0.0.1','--port','3021' `
      -WorkingDirectory (Join-Path $root 'local_datasource') -WindowStyle Hidden `
      -RedirectStandardOutput (Join-Path $log 'datasource.out.log') -RedirectStandardError (Join-Path $log 'datasource.err.log') -PassThru
Start-Sleep 2
$api = Start-Process -FilePath (Join-Path $root 'backend\.venv\Scripts\python.exe') -ArgumentList '-X','utf8','-m','uvicorn','app.main:app','--host','0.0.0.0','--port','3018' `
      -WorkingDirectory (Join-Path $root 'backend') -WindowStyle Hidden `
      -RedirectStandardOutput (Join-Path $log 'backend.out.log') -RedirectStandardError (Join-Path $log 'backend.err.log') -PassThru
Write-Host "datasource pid=$($be.Id)  backend pid=$($api.Id)"

foreach ($i in 1..90) {
  Start-Sleep 2
  $ok1 = $false; $ok2 = $false
  try { $r = Invoke-WebRequest 'http://127.0.0.1:3021/docs' -UseBasicParsing -TimeoutSec 3; $ok1 = ($r.StatusCode -eq 200) } catch { }
  try { $r = Invoke-WebRequest 'http://127.0.0.1:3018/docs' -UseBasicParsing -TimeoutSec 3; $ok2 = ($r.StatusCode -eq 200) } catch { }
  if ($ok1 -and $ok2) { Write-Host "READY after $($i*2)s"; break }
  if ($i -eq 90) { Write-Host "NOT READY ok1=$ok1 ok2=$ok2" }
}
