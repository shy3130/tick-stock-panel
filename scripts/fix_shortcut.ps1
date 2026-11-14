$ErrorActionPreference = "Stop"
$s = New-Object -ComObject WScript.Shell
$lnkFile = Get-ChildItem "D:\Desktop\*.lnk" | Where-Object { $_.Name -match "江龙版" } | Select-Object -First 1
Write-Output ("找到: " + $lnkFile.FullName)
$lnk = $s.CreateShortcut($lnkFile.FullName)
Write-Output ("旧目标: [" + $lnk.TargetPath + "] [" + $lnk.Arguments + "]")
$lnk.TargetPath = "D:\developer\apps\tickflow-stock-panel\backend\.venv\Scripts\pythonw.exe"
$lnk.Arguments = "D:\developer\apps\tickflow-stock-panel\scripts\launch_silent.py"
$lnk.WorkingDirectory = "D:\developer\apps\tickflow-stock-panel"
$lnk.WindowStyle = 7
$lnk.Save()
$chk = $s.CreateShortcut($lnkFile.FullName)
Write-Output ("新目标: [" + $chk.TargetPath + "] [" + $chk.Arguments + "]")
