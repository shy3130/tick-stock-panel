"""东财匿名板块拉取实测脚本 (验收用, 不进常规流程)。

用法:
  python scripts/verify_em_pull.py smoke   # 目录翻页 + 3 个板块成分股 (~12 请求)
  python scripts/verify_em_pull.py full    # 概念表全量拉取落盘 (串行 1.2s, 40-60 分钟)
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

DATA = Path(__file__).resolve().parents[2] / "data"


async def _migrated_config():
    from app.services.ext_data import ExtConfigStore
    from app.services.ext_presets import ensure_builtin_presets

    await ensure_builtin_presets(DATA)
    cfg = ExtConfigStore(DATA).get("ext_gn_ths")
    assert cfg and cfg.pull, "ext_gn_ths 配置缺失"
    print("url:", cfg.pull.url)
    print("auth:", cfg.pull.auth or "(无)")
    print("headers:", cfg.pull.headers)
    print("min_interval_s:", cfg.pull.min_interval_s, "page:", cfg.pull.page_param, cfg.pull.page_size)
    return cfg


async def smoke():
    cfg = await _migrated_config()
    from app.services.ext_fanout import _Pacer, _extract_rows_or_empty, _extract_total
    from app.services.ext_pull import _append_query_params, _extract_rows, _request_json

    pacer = _Pacer(cfg.pull.min_interval_s)
    pull = cfg.pull
    entries: list[dict] = []
    total = None
    page = 1
    while page <= pull.max_pages:
        await pacer.wait()
        data = await _request_json(
            pull, cfg.id, None,
            extra_params={"pn": str(page), "pz": str(pull.page_size)},
        )
        total = _extract_total(data, pull.total_path) if total is None else total
        page_rows = _extract_rows_or_empty(data, pull.response_path)
        if not page_rows:
            break
        entries.extend(page_rows)
        if total is not None and len(entries) >= total:
            break
        if pull.page_size > 0 and len(page_rows) < pull.page_size:
            break
        page += 1
    print(f"catalog pages fetched: {page}, total={total}")
    print("catalog boards:", len(entries), "示例:", entries[:2])
    assert len(entries) >= 300, f"概念板块目录不足 300: {len(entries)}"

    fanout = cfg.pull.fanout
    for entry in entries[-3:]:
        code = entry[fanout["id_field"]]
        total = None
        rows: list[dict] = []
        page = 1
        while True:
            await pacer.wait()
            url = _append_query_params(
                fanout["url"], {"fs": f"b:{code}", "pn": str(page), "pz": "100"}
            )
            data = await _request_json(cfg.pull, cfg.id, None, url_override=url)
            total = _extract_total_local(data) if total is None else total
            page_rows = _extract_rows(data, fanout["items_path"])
            if not page_rows:
                break
            rows.extend(page_rows)
            if total is not None and len(rows) >= total:
                break
            page += 1
        print(f"board {code} {entry.get(fanout['label_field'])}: total={total} fetched={len(rows)} 示例={rows[:2]}")
        assert rows, f"板块 {code} 成分股为空"
    print("SMOKE OK")


def _extract_total_local(data) -> int | None:
    try:
        return int((data or {}).get("data", {}).get("total"))
    except (TypeError, ValueError):
        return None


async def full():
    cfg = await _migrated_config()
    from app.services.ext_pull import fetch_and_ingest

    n, d = await fetch_and_ingest(cfg, DATA)
    print("FULL PULL OK rows:", n, "date:", d)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mode = sys.argv[1] if len(sys.argv) > 1 else "smoke"
    asyncio.run(smoke() if mode == "smoke" else full())
