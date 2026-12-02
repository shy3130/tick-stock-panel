"""兼容转发: Cap / CapabilitySet 已迁至 ``app.data_providers.capability_set``。

保留旧导入路径 ``app.tickflow.capabilities`` 以兼容历史引用。通过替换
``sys.modules`` 条目保持模块身份不变, ``CapabilityDenied`` 等异常类在
新旧路径下是同一对象, ``except`` 与 ``patch`` 均不受影响。
"""
import sys

from app.data_providers import capability_set as _implementation

sys.modules[__name__] = _implementation
