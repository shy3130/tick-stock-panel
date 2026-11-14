# vite 前端保活壳：Start-Process 隐藏窗口下 vite 因 stdin 关闭自退，
# 这里用常开管道喂 stdin 让它活着。退出条件：vite 进程本身死亡。
import subprocess
import os
import sys

FE_DIR = r"D:\developer\apps\tickflow-stock-panel\frontend"
NODE = r"D:\Program Files\nodejs\node.exe"
VITE = os.path.join(FE_DIR, "node_modules", "vite", "bin", "vite.js")
PORT = sys.argv[1] if len(sys.argv) > 1 else "3011"

proc = subprocess.Popen(
    [NODE, VITE, "--host", "0.0.0.0", "--port", PORT],
    cwd=FE_DIR,
    stdin=subprocess.PIPE,
    creationflags=0x08000000,  # CREATE_NO_WINDOW: pythonw 无控制台, node 子进程否则自开命令窗
)
try:
    proc.wait()
except KeyboardInterrupt:
    proc.terminate()
