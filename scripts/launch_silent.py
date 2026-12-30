# 静默启动: 无命令窗口。由桌面快捷方式(pythonw.exe)调用。
import subprocess
import socket


def _port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False

PS1 = r"D:\developer\apps\tickflow-stock-panel\scripts\launch_all.ps1"

# data-hub 已并入后端进程 (backend/app/services/data_hub_local.py), 不再起 :3022 独立服务;
# 前端 dist 由后端 :3018 托管, 不再起 vite :3011。

subprocess.Popen(
    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
     "-WindowStyle", "Hidden", "-File", PS1],
    creationflags=0x08000000,  # CREATE_NO_WINDOW
)
