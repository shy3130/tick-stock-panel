"""ETF 权益数据源。只接收回测所需的日期、比例、现金额和取整规则。"""

import re
from datetime import date
from decimal import Decimal

import httpx
import polars as pl
from tivelo_market_cn.etf_rules import is_etf_symbol

from app.services.etf_access import EtfDataError, require_direct_source


def parse_fund_history(html: str):
    if "每10份分红" not in html or "拆分折算日" not in html:
        raise EtfDataError("天天基金分红送配表缺失，请检查数据源")
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells = [x.strip() for x in re.findall(r"<td[^>]*>([^<>]+)</td>", row, re.I)]
        if len(cells) == 5 and (m := re.fullmatch(r"每10份派现金([0-9.]+)元", cells[3])):
            yield dict(
                record_date=date.fromisoformat(cells[1]),
                ex_date=date.fromisoformat(cells[2]),
                payment_date=date.fromisoformat(cells[4]),
                dividend=str(Decimal(m[1]) / 10),
            )
        if (
            len(cells) == 4
            and cells[2] in ("份额分拆", "份额折算", "份额合并")
            and (m := re.fullmatch(r"1[:：]([0-9.]+)", cells[3]))
        ):
            # 折算登记日不是除权交易日，必须再与本地除权因子日期比对。
            yield dict(record_date=date.fromisoformat(cells[1]), quantity_ratio=m[1])


def fund_history(symbol: str):
    if not is_etf_symbol(symbol):
        raise EtfDataError("无效的 ETF 代码")
    require_direct_source("eastmoney")
    url = f"https://fundf10.eastmoney.com/fhsp_{symbol[:6]}.html"
    try:
        response = httpx.get(url, timeout=8)
        response.raise_for_status()
        html = response.content.decode("utf-8")
        rows = list(parse_fund_history(html))
        for field, empty in (("dividend", "暂无分红信息"), ("quantity_ratio", "暂无拆分信息")):
            if empty not in html and not any(field in row for row in rows):
                raise EtfDataError("分红送配表行格式异常")
        return rows
    except (httpx.HTTPError, ValueError, ArithmeticError):
        raise EtfDataError(
            f"{symbol} 分红送配资料无法核实，请检查授权数据源或提供本地 etf_actions"
        ) from None


def plugin_history(symbol, approved_provider):
    from app.data_providers import custom
    from app.services import preferences

    name = preferences.configured_adj_factor_provider()
    if not approved_provider or name != approved_provider:
        raise EtfDataError("除权因子来源已变更，请重新核对接收方和授权")
    if name == "tickflow" or not custom.provider_has_dataset(name, "adj_factor"):
        raise EtfDataError(
            "当前除权因子源不支持 ETF 权益明细，请配置授权插件或提供本地 etf_actions"
        )
    try:
        fetch = getattr(custom.get_provider(name), "get_etf_actions", None)
    except Exception:  # noqa: BLE001 — 第三方异常可能携带凭证
        raise EtfDataError("除权因子插件加载失败，请检查配置") from None
    if not callable(fetch):
        raise EtfDataError("当前除权因子插件没有 get_etf_actions 接口，请提供本地 etf_actions")
    try:
        rows = fetch(symbol)
        if isinstance(rows, pl.DataFrame):
            rows = rows.iter_rows(named=True)
        events = []
        for row in rows:
            if row["symbol"] != symbol:
                raise ValueError
            # 比例应以字符串保留完整精度。禁止将任意附加字段、下载地址或密钥写入缓存及证据。
            item = {
                k: date.fromisoformat(str(row[k]))
                for k in ("record_date", "ex_date", "payment_date")
                if row.get(k) is not None
            }
            if "record_date" not in item or (
                "dividend" in row
                and row.get("dividend") is not None
                and not {"payment_date", "ex_date"} <= item.keys()
            ):
                raise ValueError
            fields = [k for k in ("dividend", "quantity_ratio") if row.get(k) is not None]
            if len(fields) != 1:
                raise ValueError
            field = fields[0]
            amount = Decimal(str(row[field]))
            if not amount.is_finite() or amount <= 0:
                raise ValueError
            item[field] = str(amount)
            policy = row.get("fraction_policy")
            if policy is not None:
                if field != "quantity_ratio" or policy not in {"ceil", "floor", "half_up"}:
                    raise ValueError
                item["fraction_policy"] = policy
            events.append(item)
        return events
    except Exception:  # noqa: BLE001
        raise EtfDataError("ETF 权益插件请求失败或明细格式错误，请核对代码、日期和比例") from None
