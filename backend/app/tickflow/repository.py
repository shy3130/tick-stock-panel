"""兼容转发: 存储层已迁至 ``app.repository``。

保留旧导入路径 ``app.tickflow.repository`` 以兼容历史引用(含测试的
monkeypatch 路径)。通过替换 ``sys.modules`` 条目保持模块身份不变,
``setattr("app.tickflow.repository.x", ...)`` 与新路径作用于同一对象。
"""
import sys

from app import repository as _implementation

sys.modules[__name__] = _implementation
