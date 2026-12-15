"""Built-in chart formulas and defaults for an unconfigured workspace."""

from datetime import datetime, timedelta

from app.indicators.chart import (
    ChartIndicator,
    ChartLibrary,
    ChartOutput,
    ChartSelection,
    VolumeCompareSettings,
)


def _line(key: str, formula: str, color: str, *, label: str | None = None) -> ChartOutput:
    return ChartOutput(
        key=key, label=label or key, formula=formula, color=color, color_mode="fixed"
    )


def _rsi(period: int, color: str) -> ChartOutput:
    gain = f"SMA_FIRST(GAIN,{period},1)"
    loss = f"SMA_FIRST(LOSS,{period},1)"
    return _line(f"RSI{period}", f"100-100/(1+{gain}/MAX({loss},0.000000000001))", color)


_MA = ChartIndicator(
    id="builtin_ma",
    name="MA",
    pane="main",
    format="price",
    outputs=[
        _line("MA5", "MA(C,5)", "#A1A1A1"),
        _line("MA10", "MA(C,10)", "#3B82F6"),
        _line("MA20", "MA(C,20)", "#F97316"),
        _line("MA60", "MA(C,60)", "#8B5CF6"),
    ],
)

_VOLUME = ChartIndicator(
    id="builtin_volume",
    name="成交量",
    format="volume",
    outputs=[
        ChartOutput(
            key="VOLBAR", label="量", formula="V", style="volume",
            color="#C74040", color_mode="candle",
        ),
        _line("VOL5", "MA(V,5)", "#FACC15"),
        _line("VOL10", "MA(V,10)", "#8B5CF6"),
    ],
)

BUILTIN_CHART_INDICATORS = (
    _MA,
    ChartIndicator(
        id="builtin_macd",
        name="MACD",
        precision=3,
        outputs=[
            _line("DIF", "EMA_FIRST(C,12)-EMA_FIRST(C,26)", "#FACC15"),
            _line("DEA", "EMA_FIRST(DIF,9)", "#8B5CF6"),
            ChartOutput(
                key="MACD", label="MACD", formula="(DIF-DEA)*2", style="histogram",
                color="#C74040", color_mode="sign",
            ),
        ],
    ),
    _VOLUME,
    ChartIndicator(
        id="builtin_rsi",
        name="RSI",
        precision=1,
        outputs=[
            ChartOutput(key="GAIN", label="上涨额", formula="MAX(C-REF(C,1),0)", hidden=True),
            ChartOutput(key="LOSS", label="下跌额", formula="MAX(REF(C,1)-C,0)", hidden=True),
            _rsi(6, "#FACC15"),
            _rsi(14, "#3B82F6"),
            _rsi(24, "#8B5CF6"),
        ],
    ),
    ChartIndicator(
        id="builtin_kdj",
        name="KDJ",
        precision=1,
        outputs=[
            ChartOutput(
                key="RSV", label="RSV",
                formula="100*(C-LLV(L,9))/MAX(HHV(H,9)-LLV(L,9),0)", hidden=True,
            ),
            _line("K", "SMA_FIRST(RSV,3,1)", "#FACC15"),
            _line("D", "SMA_FIRST(K,3,1)", "#3B82F6"),
            _line("J", "3*K-2*D", "#8B5CF6"),
        ],
    ),
    ChartIndicator(
        id="builtin_boll",
        name="BOLL",
        pane="main",
        format="price",
        outputs=[
            _line("MID", "MA(C,20)", "#F97316", label="中轨"),
            _line("UPPER", "MID+2*STD(C,20)", "#D58BDB", label="上轨"),
            _line("LOWER", "MID-2*STD(C,20)", "#22D3EE", label="下轨"),
        ],
    ),
)


# 已保存的内置指标也可编辑。仅原公式启用分时平价显示，不能按名称或 ID 补值。
_KDJ = next(d for d in BUILTIN_CHART_INDICATORS if d.id == "builtin_kdj")
_KDJ_FORMULAS = {
    _KDJ.id: tuple(o.formula for o in _KDJ.outputs),
    "preset_kdj": (
        "(C-LLV(L,N))/(HHV(H,N)-LLV(L,N))*100",
        "SMA_FIRST(RSV,SMOOTH1,1)",
        "SMA_FIRST(KVAL,SMOOTH2,1)",
        "3*KVAL-2*DVAL",
    ),
}


def intraday_kdj_holds(
    definition: ChartIndicator, rows: list[dict], outputs: list[dict]
) -> dict[int, int]:
    """仅标记可见分时点沿用的读数下标。原始空值不参与 K、D 递推。"""
    formulas = _KDJ_FORMULAS.get(definition.id)
    if (
        not formulas
        or definition.syntax != "expression"
        or tuple(o.formula for o in definition.outputs) != formulas
        or not definition.outputs[0].hidden
    ):
        return {}

    held: dict[int, int] = {}
    last: int | None = None
    for i, rsv in enumerate(outputs[0]["values"]):
        if rsv is not None:
            last = i
            continue
        if last is None:
            continue
        # 从完整窗口开始，逐分钟排除缺价、缺分钟和跨日，剩余的空 RSV 才是零振幅。
        prev, curr = rows[i - 1], rows[i]
        before, now = prev["time"], curr["time"]
        lunch = before[11:16] == "11:30" and now[11:16] in ("13:00", "13:01")
        gap = datetime.fromisoformat(now) - datetime.fromisoformat(before)
        if (
            before[:10] != now[:10]
            or (not lunch and gap != timedelta(minutes=1))
            or not (curr["high"] == curr["low"] == curr["close"] == prev["close"])
        ):
            last = None
            continue
        held[i] = last
    return held


def default_chart_library() -> ChartLibrary:
    return ChartLibrary(
        definitions=[_MA.model_copy(deep=True), _VOLUME.model_copy(deep=True)],
        views={
            "daily": [
                ChartSelection(id=_MA.id),
                ChartSelection(id=_VOLUME.id, volume_compare=VolumeCompareSettings()),
            ],
            "minute": [],
        },
    )


def migrate_library(raw: object) -> ChartLibrary:
    # Preserve historical IDs and version markers, including explicit empty libraries.
    return ChartLibrary.model_validate({} if raw is None else raw)
