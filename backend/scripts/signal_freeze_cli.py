"""信号冻结 CLI 脚本入口（等价于 ``python -m app.cli.signal_freeze``）。

冻结记录里的 ``reproduce.command`` 指向本脚本；从仓库根目录或 backend/ 运行均可。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.cli.signal_freeze import main

if __name__ == "__main__":
    main()

