"""策略结果列。默认列与旧接口共用，命名方案和绑定跟随偏好备份。"""
from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services import preferences


class Columns(BaseModel):
    # 图形、显示规则等配置由通用列编辑器维护，保留各类列的可扩展属性。
    columns: list[dict]

    @field_validator("columns")
    @classmethod
    def valid_columns(cls, columns: list[dict]) -> list[dict]:
        ids = set()
        for column in columns:
            key = column.get("id")
            source = column.get("source")
            if (not isinstance(key, str) or not key or key in ids
                    or not isinstance(column.get("visible"), bool)
                    or not isinstance(column.get("label"), str)
                    or not isinstance(source, dict)):
                raise ValueError("列配置不完整或列 ID 重复")
            kind = source.get("type")
            if kind not in ("builtin", "ext", "computed"):
                raise ValueError("未知列类型")
            if kind == "ext" and not all(isinstance(source.get(k), str) and source[k]
                                         for k in ("configId", "fieldName")):
                raise ValueError("扩展列缺少字段")
            if kind == "computed":
                config = column.get("computedConfig")
                if (not isinstance(config, dict) or not isinstance(config.get("parts"), list)
                        or any(not isinstance(p, dict) or not isinstance(p.get("source"), dict)
                               for p in config["parts"])):
                    raise ValueError("合成列配置不完整")
            ids.add(key)
        return columns


class Profile(Columns):
    model_config = ConfigDict(str_strip_whitespace=True)
    id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=64)


class ColumnProfiles(Columns):
    revision: str
    profiles: list[Profile]
    bindings: dict[str, str]

    @model_validator(mode="after")
    def valid_bindings(self) -> ColumnProfiles:
        ids = {p.id for p in self.profiles}
        names = {p.name.casefold() for p in self.profiles}
        if len(ids) != len(self.profiles) or len(names) != len(self.profiles) or "全局默认" in names:
            raise ValueError("列方案名称或 ID 重复")
        if any(not key.strip() or value not in ids for key, value in self.bindings.items()):
            raise ValueError("列方案绑定无效")
        return self


class StaleProfilesError(Exception):
    pass


def _revision(data: dict) -> str:
    # 仅列配置变化才冲突。旧客户端对默认列的写入也必须参与比较。
    values = (data.get("screener_result_columns"), data.get("screener_column_profiles"))
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def read() -> dict:
    data = preferences.load()
    packed = data.get("screener_column_profiles")
    profiles = json.loads(packed) if packed else {"profiles": [], "bindings": {}}
    return {**profiles, "columns": data.get("screener_result_columns"), "revision": _revision(data)}


def write(snapshot: ColumnProfiles) -> str:
    # preferences.load 在行情热路径深拷贝整个字典。命名方案打包为不可变字符串，
    # 只在策略页读取时解析，避免每轮行情都遍历所有方案的列和规则。
    packed = snapshot.model_dump_json(include={"profiles", "bindings"})
    with preferences.mutation():
        if snapshot.revision != _revision(preferences.load()):
            raise StaleProfilesError
        saved = preferences.save({
            "screener_result_columns": snapshot.columns,
            "screener_column_profiles": packed,
        })
        return _revision(saved)
