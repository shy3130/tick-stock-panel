"""ETF 联网权限和离线配置。数据源授权与工作台代码许可相互独立。"""

import json
import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from tivelo_market_cn.etf_rules import is_etf_symbol

Task = Literal["live", "actions", "history"]


class EtfDataError(ValueError):
    """可在任务状态中展示的业务错误，内容只包含本地常量和校验过的字段。"""


def current_routes() -> dict[str, str]:
    """按用户配置的来源标识记录授权，不使用插件缺失时的通用回退值。"""
    from app.services import preferences

    return {
        "depth5": preferences.configured_depth5_data_provider(),
        "adj_factor": preferences.configured_adj_factor_provider(),
    }


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbols: list[str] = Field(default_factory=list, max_length=300)
    # 旧配置不能作为向第三方传递代码或保存快照的许可。
    allow_network: StrictBool = False
    authorized_routes: dict[Literal["depth5", "adj_factor"], str] | None = None
    rule_sync: StrictBool = False
    actions_source: Literal["route", "eastmoney"] = "route"
    live: bool = False
    actions: bool = False
    live_source: Literal["route", "tencent"] = "route"
    history_source: Literal["route", "zhundata", "archive"] = "route"
    auto_days: int = Field(default=0, ge=0, le=30)

    @field_validator("symbols")
    @classmethod
    def codes(cls, values):
        result = []
        for value in values:
            s = value.strip().upper()
            if len(s) == 6:
                s += ".SH" if s.startswith("5") else ".SZ"
            if not is_etf_symbol(s):
                raise EtfDataError("列表中存在无效的沪深 ETF 代码")
            result.append(s)
        return sorted(set(result))

    def source(self, task: Task) -> str:
        return {
            "live": self.live_source,
            "actions": self.actions_source,
            "history": self.history_source,
        }[task]

    def require_access(self, task: Task) -> None:
        source = self.source(task)
        if source == "archive":
            return
        if self.authorized_routes is not None and self.authorized_routes != current_routes():
            raise EtfDataError("ETF 数据源已更改，请重新核对接收方和授权")
        if not self.allow_network:
            raise EtfDataError("ETF 联网未启用，请先在数据页核对数据使用范围，或使用本地文件")
        require_direct_source(source)


def config(root):
    if root is None:
        return Config()
    path = root / "etf_minute_sync" / "config.json"
    if not path.is_file():
        return Config()
    data = json.loads(path.read_bytes())
    # 老版本只有天天基金来源。保留用户的原始选择，不改文件，不继承联网权限。
    if isinstance(data, dict) and "actions_source" not in data:
        data["actions_source"] = "eastmoney"
    cfg = Config.model_validate(data)
    if cfg.allow_network and cfg.authorized_routes != current_routes():
        cfg.allow_network = False
    return cfg


def direct_sources():
    """部署方在核对专项许可后配置。不能通过前端、任务参数或策略自行开启。"""
    allowed = os.environ.get("TSP_ETF_AUTHORIZED_SOURCES", "").split(",")
    return sorted({s.strip() for s in allowed} & {"tencent", "eastmoney"})


def require_direct_source(source):
    if source in {"tencent", "eastmoney"} and source not in direct_sources():
        raise EtfDataError("当前部署未启用该站点的专项授权接入，请使用已获授权的插件或本地数据")
