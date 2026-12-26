"""backtest 测试目录 conftest（信号冻结 v1 验收包新增）。

只做一件事：注册 `acceptance` 标记，避免 §10.2 验收套件产生未知标记告警。
不修改任何既有测试/夹具。
"""
from __future__ import annotations


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "acceptance: 信号冻结 v1 验收用例（docs/signal_freeze_design.md §10.2 用例 1-20）",
    )
