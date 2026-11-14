
$ErrorActionPreference = "Stop"
$s = New-Object -ComObject WScript.Shell
$lnkFile = Get-ChildItem "D:\Desktop\*.lnk" | Where-Object { $_.Name -match "工作台" } | Select-Object -First 1
Write-Output ("找到: " + $lnkFile.FullName)
$lnk = $s.CreateShortcut($lnkFile.FullName)
Write-Output ("旧目标: " + $lnk.TargetPath + " " + $lnk.Arguments)
$lnk.TargetPath = "C:\Windows\System32\wscript.exe"
$lnk.Arguments = '"D:\developer\apps	ickflow-stock-panel\scripts\launch_all_silent.vbs"'
$lnk.WindowStyle = 7
$lnk.Description = "Quant Workbench silent"
$lnk.Save()
$chk = $s.CreateShortcut($lnkFile.FullName)
Write-Output ("新目标: " + $chk.TargetPath + " " + $chk.Arguments)
