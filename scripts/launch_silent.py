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
# data-hub 统一数据接口 :3022 (venv019 python 3.12; 平台后端 py3.14 不能 import data_hub)
DH_PY = r"D:\hermes\venv019\Scripts\python.exe"
DH_SRV = r"D:\developer\apps\data-hub\server.py"

# 幂等: 端口已 LISTEN 则跳过 (launch_all.ps1 同样有 Test-Port 保护, 双保险)
if not _port_listening(3022):
    subprocess.Popen(
        [DH_PY, DH_SRV],
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )

subprocess.Popen(
    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
     "-WindowStyle", "Hidden", "-File", PS1],
    creationflags=0x08000000,  # CREATE_NO_WINDOW
)
