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

import logging
from types import SimpleNamespace

import httpx
import polars as pl
import pytest

from app.services import instrument_sync as isync

PLUGIN_NAME = "stock_plugin"
BACKUP_NAME = "backup_plugin"
# 虚构的测试标记: 只用于断言日志脱敏, 不是任何真实凭据。
LEAK_MARKER = "fake-credential-7d41c9ae"


def _plugin_rows(n_sh: int = 3200, n_sz: int = 2000, n_bj: int = 400) -> list[dict]:
    """覆盖 SH/SZ(00+30 两段)/BJ 的规律样本: 5600 个唯一有效股票代码。"""
    rows: list[dict] = []
    for i in range(n_sh):
        rows.append({
            "symbol": f"60{i:04d}.SH", "name": f"沪{i}", "code": f"60{i:04d}",
            "exchange": "SH", "region": "CN", "type": "stock",
        })
    for i in range(n_sz):
        # 深市必须同时有 00(主板) 与 30(创业板) 两段, 否则完整性校验判残缺
        prefix = "30" if i >= n_sz * 2 // 3 else "00"
        rows.append({
            "symbol": f"{prefix}{i:04d}.SZ", "name": f"深{i}", "code": f"{prefix}{i:04d}",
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
    """自动选择: 跟随日K源抛错 → 同轮继续尝试下一个声明了 instruments 的可用插件。"""
    from app.services import preferences

    broken_calls: list = []
    backup_calls: list = []
    rows = _plugin_rows(n_sh=2100, n_sz=1000, n_bj=300)
    register_plugin(PLUGIN_NAME, _plugin_provider(broken_calls, error=RuntimeError("boom")))
    register_plugin(BACKUP_NAME, _plugin_provider(backup_calls, items=rows))
    preferences.save({"daily_data_provider": PLUGIN_NAME})
    tf_calls = _forbid_tickflow(monkeypatch)

    assert isync._instrument_source_candidates() == [PLUGIN_NAME, BACKUP_NAME]

    written = isync.sync_instruments(tmp_path / "panel")

    assert broken_calls == ["stock"]
    assert backup_calls == ["stock"]
    assert tf_calls == []
    assert written == 3400


def test_explicit_plugin_without_valid_stocks_retries_then_keeps_old(
    monkeypatch, tmp_path, register_plugin
):
    """显式指定的源只返回 ETF/空列表 → 重试同一源, 不切 TickFlow, 失败不写盘。"""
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
    tf_calls = _forbid_tickflow(monkeypatch)
    monkeypatch.setattr(isync, "sleep", lambda *_: None)

    with pytest.raises(isync.InstrumentSyncError) as failure:
        isync.sync_instruments(tmp_path / "panel")

    assert failure.value.can_reuse is False
    assert plugin_calls == ["stock"] * 3
    assert tf_calls == []
    assert not (tmp_path / "panel" / "instruments" / "instruments.parquet").exists()


# ---------- 评审 2026-12-27 [P0]: 插件异常文本不得进日志 ----------


def _status_error_with_fake_credential() -> httpx.HTTPStatusError:
    """构造 500 响应的 ``httpx.HTTPStatusError``: URL 与请求头都带虚构测试标记。"""
    request = httpx.Request(
        "GET",
        f"https://quote.example/api/instruments?token={LEAK_MARKER}",
        headers={"Authorization": f"Bearer {LEAK_MARKER}"},
    )
    response = httpx.Response(500, request=request, text=f"<html>{LEAK_MARKER}</html>")
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return exc
    raise AssertionError("500 响应必须让 raise_for_status() 抛错")  # pragma: no cover


def test_plugin_http_failure_log_omits_exception_text(
    monkeypatch, tmp_path, register_plugin, caplog
):
    """[P0] 插件请求失败时日志只留 数据源 + 失败阶段 + 异常类型, 不留异常文本。"""
    from app.services import preferences

    calls: list = []
    register_plugin(PLUGIN_NAME, _plugin_provider(calls, error=_status_error_with_fake_credential()))
    register_plugin(BACKUP_NAME, _plugin_provider([], items=_plugin_rows()))
    # 自动选择(跟随日K源): 失败后同轮继续下一个候选, 日志仍不得泄漏异常文本
    preferences.save({"daily_data_provider": PLUGIN_NAME})
    _forbid_tickflow(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="app.services.instrument_sync"):
        written = isync.sync_instruments(tmp_path / "panel")

    warnings = "\n".join(
        record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING
    )
    assert LEAK_MARKER not in caplog.text
    assert LEAK_MARKER not in warnings
    assert PLUGIN_NAME in warnings           # 数据源
    assert "get_instruments" in warnings     # 失败阶段
    assert "HTTPStatusError" in warnings     # 异常类型
    assert calls == ["stock"]                # 抛错后只尝试一次即回退下一个候选
    assert written == 5600


# ---------- 评审 2026-12-27 [P1]: 深市 30 代码段整体缺失不得覆盖名单 ----------


def _rows_with_extra_chinext(n_extra: int = 1000) -> list[dict]:
    """``_plugin_rows()`` + ``n_extra`` 只唯一 30xxxx.SZ: 共 5600 + n_extra 只。"""
    rows = _plugin_rows()
    rows += [
        {
            "symbol": f"30{i:04d}.SZ", "name": f"创业{i}", "code": f"30{i:04d}",
            "exchange": "SZ", "region": "CN", "type": "stock",
        }
        for i in range(2000, 2000 + n_extra)
    ]
    return rows


def _rows_without_chinext() -> list[dict]:
    """三市都在、但深市只剩 00 段的残缺名单: 5600 只, 缺整个 30(创业板) 代码段。"""
    return [
        {
            "symbol": f"00{i:04d}.SZ", "name": f"深{i}", "code": f"00{i:04d}",
            "exchange": "SZ", "region": "CN", "type": "stock",
        }
        for i in range(2000)
    ] + [
        row for row in _plugin_rows(n_sz=0)
    ]


def test_chinext_gap_is_rejected_on_first_sync(
    monkeypatch, tmp_path, register_plugin, caplog
):
    """[P1] 首次同步(无旧表)时深市只有 00 段 → 重试后抛错且不产生维表文件。"""
    from app.services import preferences

    register_plugin(PLUGIN_NAME, _plugin_provider([], items=_rows_without_chinext()))
    preferences.save({"instruments_data_provider": PLUGIN_NAME})
    _forbid_tickflow(monkeypatch)
    monkeypatch.setattr(isync, "sleep", lambda *_: None)

    data_dir = tmp_path / "panel"
    with pytest.raises(isync.InstrumentSyncError) as failure:
        isync.sync_instruments(data_dir)

    assert failure.value.can_reuse is False
    assert "深市" in str(failure.value) and "30" in str(failure.value)
    assert not (data_dir / "instruments" / "instruments.parquet").exists()


def test_chinext_gap_keeps_full_table_after_grown_sync(
    monkeypatch, tmp_path, register_plugin
):
    """[P1] 首轮 6600 只(含 1000 只 30xxxx.SZ) 落盘; 第二轮深市只剩 00 段 5600 只。

    预期: 重试 2 次后抛 ``InstrumentSyncError(can_reuse=True)``, 磁盘仍是 6600 只。
    """
    from app.services import preferences

    calls: list = []
    replies: list[list[dict]] = [_rows_with_extra_chinext(), _rows_without_chinext()]

    def get_instruments(_asset_type: str = "stock"):
        calls.append(_asset_type)
        return replies.pop(0) if replies else _rows_without_chinext()

    register_plugin(PLUGIN_NAME, SimpleNamespace(
        get_instruments=get_instruments, close=lambda: None,
    ))
    preferences.save({"instruments_data_provider": PLUGIN_NAME})
    _forbid_tickflow(monkeypatch)
    monkeypatch.setattr(isync, "sleep", lambda *_: None)

    data_dir = tmp_path / "panel"
    table = data_dir / "instruments" / "instruments.parquet"
    assert isync.sync_instruments(data_dir) == 6600
    before = table.read_bytes()

    with pytest.raises(isync.InstrumentSyncError) as failure:
        isync.sync_instruments(data_dir)

    assert failure.value.can_reuse is True
    assert "深市" in str(failure.value) and "30" in str(failure.value)
    assert calls == ["stock"] * 4  # 首轮 1 次 + 第二轮 1 次 + 2 次重试
    assert table.read_bytes() == before
    saved = pl.read_parquet(table)
    assert saved.height == 6600
    expected_thirty = sum(1 for row in _rows_with_extra_chinext() if row["symbol"].startswith("30"))
    assert saved.filter(pl.col("symbol").str.starts_with("30")).height == expected_thirty


# ---------- 评审 2026-12-30: 旧插件兼容 / 显式与自动选择 / 超时空响应残缺规则 ----------


def _named_rows(rows: list[dict], name: str) -> list[dict]:
    return [{**row, "name": name} for row in rows]


def _replies_provider(calls: list, replies: list, *, include_daily: bool = False):
    """按顺序回复(末项重复)的模拟插件; 可附带一个不会被同步调用的 get_daily。"""
    daily_calls: list = []

    def get_instruments(_asset_type: str = "stock"):
        calls.append(_asset_type)
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    provider = SimpleNamespace(get_instruments=get_instruments, close=lambda: None)
    if include_daily:
        provider.get_daily = lambda *a, **k: daily_calls.append("daily") or pl.DataFrame()
    provider.daily_calls = daily_calls
    return provider


def test_legacy_daily_plugin_with_instruments_interface_is_used(
    monkeypatch, tmp_path, register_plugin
):
    """旧插件只声明 daily 但实现 get_instruments: 未单独设维表偏好时跟随日K源使用。"""
    from app.services import preferences

    plugin_calls: list = []
    rows = _named_rows(_plugin_rows(), "selected")
    provider = _replies_provider(plugin_calls, [rows], include_daily=True)
    register_plugin(PLUGIN_NAME, provider, datasets=("daily",))
    preferences.save({"daily_data_provider": PLUGIN_NAME})
    tf_calls = _fake_tickflow(monkeypatch, _named_rows(_plugin_rows(), "fallback"))

    written = isync.sync_instruments(tmp_path / "panel")

    assert plugin_calls == ["stock"]
    assert tf_calls == []
    assert provider.daily_calls == []
    assert written == 5600
    saved = pl.read_parquet(tmp_path / "panel" / "instruments" / "instruments.parquet")
    assert set(saved["name"].unique()) == {"selected"}


def test_explicit_tickflow_overrides_legacy_daily_plugin(monkeypatch, tmp_path, register_plugin):
    """显式选 TickFlow 时即使跟随日K插件有名单接口也不调用它。"""
    from app.services import preferences

    plugin_calls: list = []
    register_plugin(
        PLUGIN_NAME,
        _replies_provider(plugin_calls, [_named_rows(_plugin_rows(), "selected")]),
        datasets=("daily",),
    )
    preferences.save({
        "daily_data_provider": PLUGIN_NAME,
        "instruments_data_provider": "tickflow",
    })
    tf_calls = _fake_tickflow(monkeypatch, _named_rows(_plugin_rows(), "fallback"))

    assert isync._instrument_source_candidates() == []
    written = isync.sync_instruments(tmp_path / "panel")

    assert plugin_calls == []
    assert {exchange for exchange, _ in tf_calls} == {"SH", "SZ", "BJ"}
    assert written == 5600
    saved = pl.read_parquet(tmp_path / "panel" / "instruments" / "instruments.parquet")
    assert set(saved["name"].unique()) == {"fallback"}


def test_explicit_instruments_provider_legacy_plugin_used_directly(
    monkeypatch, tmp_path, register_plugin
):
    """显式把只声明 daily 的旧插件设为维表源: 按其实际接口使用, 不请求 TickFlow。"""
    from app.services import preferences

    plugin_calls: list = []
    register_plugin(
        PLUGIN_NAME,
        _replies_provider(plugin_calls, [_named_rows(_plugin_rows(), "selected")]),
        datasets=("daily",),
    )
    preferences.save({"instruments_data_provider": PLUGIN_NAME})
    tf_calls = _forbid_tickflow(monkeypatch)

    assert isync._instrument_source_candidates() == [PLUGIN_NAME]
    written = isync.sync_instruments(tmp_path / "panel")

    assert plugin_calls == ["stock"]
    assert tf_calls == []
    assert written == 5600
    saved = pl.read_parquet(tmp_path / "panel" / "instruments" / "instruments.parquet")
    assert set(saved["name"].unique()) == {"selected"}


def test_daily_plugin_without_instruments_interface_falls_back_to_tickflow(
    monkeypatch, tmp_path, register_plugin
):
    """旧插件只有 get_daily 没有名单接口: 自动回退 TickFlow, 不调用 get_daily。"""
    from app.services import preferences

    daily_calls: list = []
    provider = SimpleNamespace(
        get_daily=lambda *a, **k: daily_calls.append("daily") or pl.DataFrame(),
        close=lambda: None,
    )
    register_plugin(PLUGIN_NAME, provider, datasets=("daily",))
    preferences.save({"daily_data_provider": PLUGIN_NAME})
    tf_calls = _fake_tickflow(monkeypatch, _named_rows(_plugin_rows(), "fallback"))

    assert isync._instrument_source_candidates() == []
    written = isync.sync_instruments(tmp_path / "panel")

    assert daily_calls == []
    assert {exchange for exchange, _ in tf_calls} == {"SH", "SZ", "BJ"}
    assert written == 5600
    saved = pl.read_parquet(tmp_path / "panel" / "instruments" / "instruments.parquet")
    assert set(saved["name"].unique()) == {"fallback"}


def test_explicit_provider_timeout_retries_same_source(
    monkeypatch, tmp_path, register_plugin
):
    """显式指定维表源: 首次超时后按文档重试同一源, 第二次成功即落盘, 不切源。"""
    from app.services import preferences

    plugin_calls: list = []
    rows = _named_rows(_plugin_rows(), "selected")
    register_plugin(PLUGIN_NAME, _replies_provider(plugin_calls, [TimeoutError("t"), rows]))
    preferences.save({
        "daily_data_provider": PLUGIN_NAME,
        "instruments_data_provider": PLUGIN_NAME,
    })
    tf_calls = _forbid_tickflow(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(isync, "sleep", lambda seconds: sleeps.append(seconds))

    written = isync.sync_instruments(tmp_path / "panel")

    assert plugin_calls == ["stock", "stock"]
    assert sleeps == [1]
    assert tf_calls == []
    assert written == 5600
    saved = pl.read_parquet(tmp_path / "panel" / "instruments" / "instruments.parquet")
    assert set(saved["name"].unique()) == {"selected"}


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("timeout"), [], "partial"],
    ids=["timeout", "empty", "partial"],
)
def test_explicit_provider_failure_retries_then_raises_without_switching(
    monkeypatch, tmp_path, register_plugin, failure
):
    """显式指定: 超时/空响应/残缺名单统一重试 3 次后抛错保留旧表, 不切换 TickFlow。"""
    from app.services import preferences

    plugin_calls: list = []
    if failure == "partial":
        reply: object = _plugin_rows(n_sh=3200, n_sz=0, n_bj=0)  # 仅沪市, 残缺名单
    else:
        reply = failure
    register_plugin(PLUGIN_NAME, _replies_provider(plugin_calls, [reply]))
    preferences.save({"instruments_data_provider": PLUGIN_NAME})
    tf_calls = _forbid_tickflow(monkeypatch)
    monkeypatch.setattr(isync, "sleep", lambda *_: None)

    with pytest.raises(isync.InstrumentSyncError) as failure_info:
        isync.sync_instruments(tmp_path / "panel")

    assert failure_info.value.can_reuse is False
    assert plugin_calls == ["stock"] * 3
    assert tf_calls == []


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("timeout"), [], "partial"],
    ids=["timeout", "empty", "partial"],
)
def test_auto_selection_failure_continues_to_next_candidate(
    monkeypatch, tmp_path, register_plugin, failure
):
    """自动选择: 首选源超时/空响应/残缺名单后同轮继续下一个候选, 成功即不切 TickFlow。"""
    from app.services import preferences

    first_calls: list = []
    backup_calls: list = []
    if failure == "partial":
        reply: object = _plugin_rows(n_sh=3200, n_sz=0, n_bj=0)
    else:
        reply = failure
    register_plugin(PLUGIN_NAME, _replies_provider(first_calls, [reply]), datasets=("daily",))
    register_plugin(
        BACKUP_NAME,
        _replies_provider(backup_calls, [_named_rows(_plugin_rows(), "selected")]),
    )
    preferences.save({"daily_data_provider": PLUGIN_NAME})
    tf_calls = _forbid_tickflow(monkeypatch)
    monkeypatch.setattr(isync, "sleep", lambda *_: None)

    written = isync.sync_instruments(tmp_path / "panel")

    assert first_calls == ["stock"]
    assert backup_calls == ["stock"]
    assert tf_calls == []
    assert written == 5600
    saved = pl.read_parquet(tmp_path / "panel" / "instruments" / "instruments.parquet")
    assert set(saved["name"].unique()) == {"selected"}


def test_instrument_frame_handles_late_numeric_share_column(tmp_path, monkeypatch, register_plugin):
    """float_shares 前 3200 行为空、后续行为整数时构造 DataFrame 不得失败。"""
    from app.services import preferences

    rows = _plugin_rows()
    for i, row in enumerate(rows):
        if i >= 3200:
            row["float_shares"] = 120000000
    register_plugin(PLUGIN_NAME, _replies_provider([], [rows]))
    preferences.save({"instruments_data_provider": PLUGIN_NAME})
    _forbid_tickflow(monkeypatch)

    written = isync.sync_instruments(tmp_path / "panel")

    assert written == 5600
    saved = pl.read_parquet(tmp_path / "panel" / "instruments" / "instruments.parquet")
    assert saved["float_shares"][0] is None
    assert saved["float_shares"][-1] == 120000000
