"""backend/tests 顶层隔离 — 所有测试 session 的数据目录强制指向独立临时目录。

背景 (2026-11-16 红队 Major-2): 默认环境下测试读到真实 data/user_data/
preferences.json (自定义实时源配置), test_quote_demand 因此 10 失败; 此前
API 测试误打真实 watchlist.parquet 事故同源。conftest 顶层先于任何测试
模块 import 执行, 重定向 settings.data_dir 让单测环境默认与真实用户数据
隔离; 个别需要落盘数据的测试用 fixture 在 tmp 下自建 (如
test_watchlist_etf.repo)。

机制说明: 用 os.environ["DATA_DIR"] 也能隔离, 但环境变量优先级高于
pydantic-settings 的 _env_file —— test_auth_env_bootstrap 用自建 .env 传
DATA_DIR, 会被环境变量压掉而误判 (2026-11-16 实测)。因此这里直接改
settings 单例属性; 产品运行时一律经 settings.data_dir 取路径 (全仓无
os.environ["DATA_DIR"] 直读), 隔离面等价。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

# 每次 pytest 进程一个独立空目录; 单测永不读写真实用户数据。
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="tsp-tests-data-")

from app.config import settings  # noqa: E402 — 单例在此会话内首次创建

settings.data_dir = Path(_TEST_DATA_DIR)
