"""兼容转发: 限速工具已迁至 ``app.data_providers.rate_limits``。

保留旧导入路径 ``app.tickflow.rate_limits`` 以兼容历史引用。通过替换
``sys.modules`` 条目保持模块身份不变, 进程级共享的限速槽位
(``_next_slot``) 在新旧路径下仍是同一份状态。
"""
import sys

from app.data_providers import rate_limits as _implementation

sys.modules[__name__] = _implementation
