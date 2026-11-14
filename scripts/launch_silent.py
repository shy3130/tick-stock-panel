# 静默启动: 无命令窗口。由桌面快捷方式(pythonw.exe)调用。
import subprocess

PS1 = r"D:\developer\apps\tickflow-stock-panel\scripts\launch_all.ps1"
subprocess.Popen(
    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
     "-WindowStyle", "Hidden", "-File", PS1],
    creationflags=0x08000000,  # CREATE_NO_WINDOW
)
