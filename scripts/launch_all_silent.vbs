' 静默启动量化平台: 无任何命令窗口, 只弹量化工作台 UI (Edge app 窗口)
' 用法: 桌面快捷方式目标 = wscript.exe "D:\developer\apps\tickflow-stock-panel\scripts\launch_all_silent.vbs"
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""D:\developer\apps\tickflow-stock-panel\scripts\launch_all.ps1""", 0, False
