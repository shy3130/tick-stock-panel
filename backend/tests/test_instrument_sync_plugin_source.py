"""外部/内置插件作为标的维表源时的取数与回退 (#602 第二轮评审)。

评审复现: 模拟插件 ``stock_plugin`` 声明 ``daily`` + ``instruments``, 注册后把
``instruments_data_provider`` 显式设为它 —— 设置页能力表显示
``source=stock_plugin, usable=True``, 但 ``sync_instruments`` 候选列表为空
(``_instrument_declaring_sources`` 只扫 ``list_sources()``, 内置/外部插件被
过滤), 插件 ``get_instruments`` 调用 0 次, 实际回退去请求了 TickFlow。

覆盖:
- 显式选中的可用插件进入候选并排第一, 同步实际调用插件、不请求 TickFlow
- 不可用插件 (available=False) 不进候选
- 插件抛错 / 返回空 / 无有效股票时回退到下一个声明源, 全部落空才回退 TickFlow
"""
from __future__ import annotations

from types import SimpleNamespace

import polars as pl
import pytest

from app.services import instrument_sync as isync

PLUGIN_NAME = "stock_plugin"
BACKUP_NAME = "backup_plugin"


def _plugin_rows(n_sh: int = 3200, n_sz: int = 2000, n_bj: int = 400) -> list[dict]:
    """覆盖 SH/SZ/BJ 的规律样本: 5600 个唯一有效股票代码。"""
    rows: list[dict] = []
    for i in range(n_sh):
        rows.append({
            "symbol": f"60{i:04d}.SH", "name": f"沪{i}", "code": f"60{i:04d}",
            "exchange": "SH", "region": "CN", "type": "stock",
        })
    for i in range(n_sz):
        rows.append({
            "symbol": f"00{i:04d}.SZ", "name": f"深{i}", "code": f"00{i:04d}",
            "exchange": "SZ", "region": "CN", "type": "stock",
        })
    for i in range(n_bj):
        rows.append({
            "symbol": f"83{i:04d}.BJ", "name": f"京{i}", "code": f"83{i:04d}",
            "exchange": "BJ", "region": "CN", "type": "stock",
        })
    return rows


def _plugin_provider(calls: list, items=None, error: Exception | None = None):
    """模拟插件 provider: 记录 ``get_instruments`` 被调用次数。"""

    def get_instruments(_asset_type: str = "stock"):
        calls.append(_asset_type)
        if error is not None:
            raise error
        return items

    return SimpleNamespace(get_instruments=get_instruments, close=lambda: None)


@pytest.fixture
def register_plugin(monkeypatch, tmp_path):
    """注册模拟插件 + 隔离偏好存储; 结束时清理注册与偏好缓存避免污染其他用例。"""
    from app.config import settings
    from app.data_providers.custom import loader
    from app.services import preferences

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    preferences._invalidate_cache()
    created: list[str] = []

    def register(name: str, provider, *, available: bool = True,
                 datasets: tuple[str, ...] = ("daily", "instruments")) -> str:
        doc = {
            "name": name,
            "display_name": name,
            "datasets": list(datasets),
            "version": "1.0.0",
            "runtime": "none",
            "entry": "fake.module:create",
        }
        loader.publish_external(
            doc, provider if available else None, "ok" if available else "未安装",
            metadata=False,
        )
        created.append(name)
        return name

    yield register

    for name in created:
        provider = loader._PROVIDERS.pop(name, None)
        if provider is not None:
            provider.close()
        loader._PLUGIN_STATUS.pop(name, None)
    preferences._invalidate_cache()


def _forbid_tickflow(monkeypatch) -> list:
    """TickFlow 客户端替身: 被调用即失败并计数。"""
    calls: list = []

    def get_client():
        calls.append("get_client")
        raise AssertionError("显式选中的可用插件可用时不应回退 TickFlow")

    monkeypatch.setattr(isync, "get_client", get_client)
    monkeypatch.setattr(isync.tf_client, "current_mode", lambda: "free")
    return calls


def _fake_tickflow(monkeypatch, rows: list[dict]) -> list:
    """TickFlow 客户端替身: 按交易所返回样本行并记录请求次数。"""
    calls: list = []

    class _Exchanges:
        def get_instruments(self, exchange: str, instrument_type: str = "stock"):
            calls.append((exchange, instrument_type))
            return [r for r in rows if r.get("exchange") == exchange]

    client = SimpleNamespace(exchanges=_Exchanges())
    monkeypatch.setattr(isync, "get_client", lambda: client)
    monkeypatch.setattr(isync.tf_client, "current_mode", lambda: "free")
    return calls


def test_explicit_available_plugin_syncs_without_tickflow(monkeypatch, tmp_path, register_plugin):
    """评审场景: 显式选声明了 daily+instruments 的可用插件 → 走插件, 请求 TickFlow 0 次。"""
    from app.services import preferences

    calls: list = []
    rows = _plugin_rows()
    register_plugin(PLUGIN_NAME, _plugin_provider(calls, items=rows))
    preferences.save({"instruments_data_provider": PLUGIN_NAME})
    tf_calls = _forbid_tickflow(monkeypatch)

    assert isync._instrument_declaring_sources() == [PLUGIN_NAME]
    assert isync._instrument_source_candidates() == [PLUGIN_NAME]

    data_dir = tmp_path / "panel"
    written = isync.sync_instruments(data_dir)

    assert len(calls) >= 1
    assert tf_calls == []
    assert written == len({row["symbol"] for row in rows}) == 5600
    df = pl.read_parquet(data_dir / "instruments" / "instruments.parquet")
    assert df.height == 5600
    assert set(df["exchange"].unique()) == {"SH", "SZ", "BJ"}


def test_unavailable_plugin_is_not_a_candidate(monkeypatch, register_plugin):
    """available=False 的插件不得进候选: 不能靠它取数, 只能回退 TickFlow。"""
    from app.services import preferences

    register_plugin(PLUGIN_NAME, None, available=False)
    preferences.save({"instruments_data_provider": PLUGIN_NAME})

    assert isync._instrument_declaring_sources() == []
    assert isync._instrument_source_candidates() == []


def test_failing_plugin_falls_back_to_next_declaring_plugin(
    monkeypatch, tmp_path, register_plugin
):
    """首选插件抛错 → 回退到下一个声明了 instruments 的可用插件。"""
    from app.services import preferences

    broken_calls: list = []
    backup_calls: list = []
    rows = _plugin_rows(n_sh=2100, n_sz=1000, n_bj=300)
    register_plugin(PLUGIN_NAME, _plugin_provider(broken_calls, error=RuntimeError("boom")))
    register_plugin(BACKUP_NAME, _plugin_provider(backup_calls, items=rows))
    preferences.save({"instruments_data_provider": PLUGIN_NAME})
    tf_calls = _forbid_tickflow(monkeypatch)

    assert isync._instrument_source_candidates() == [PLUGIN_NAME, BACKUP_NAME]

    written = isync.sync_instruments(tmp_path / "panel")

    assert broken_calls == ["stock"]
    assert backup_calls == ["stock"]
    assert tf_calls == []
    assert written == 3400


def test_plugin_without_valid_stocks_falls_back_to_tickflow(
    monkeypatch, tmp_path, register_plugin
):
    """插件只返回 ETF 或空列表 → 视为未命中, 全部候选落空后回退 TickFlow 直连。"""
    from app.services import preferences

    plugin_calls: list = []
    register_plugin(
        PLUGIN_NAME,
        _plugin_provider(
            plugin_calls,
            items=[{"symbol": "510300.SH", "exchange": "SH", "type": "etf"}],
        ),
    )
    preferences.save({"instruments_data_provider": PLUGIN_NAME})
    tf_calls = _fake_tickflow(monkeypatch, _plugin_rows(n_sh=3200, n_sz=2000, n_bj=400))

    written = isync.sync_instruments(tmp_path / "panel")

    assert plugin_calls == ["stock"]
    assert {exchange for exchange, _ in tf_calls} == {"SH", "SZ", "BJ"}
    assert written == 5600
