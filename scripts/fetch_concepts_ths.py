"""THS(同花顺) 概念归属全量快照: 概念目录 → 逐概念成分分页 → ths_concepts.jsonl + part.parquet。

主源切换(东财 slist 降兜底, 2026-11-15 用户拍板)。协议栈:
  ths-data/runtime/session.json (mint_session.py 已铸, 本脚本只消费不登录)
  → upass docookie2 换 SSO cookie (1 次, 失败即停)
  → q.10jqka.com.cn/gn/ 字母分组目录 (全量概念, 1 页)
  → q.10jqka.com.cn/gn/detail/code/{code}/ 成分表 (10 行/页, page_info=cur/total)
      >1 页翻 order/desc/page/{n}/ (非 ajax, ajax 变体 401 实测勿用)
  页面 GBK 编码。

纪律:
  - 串行 + 0.35s 间隔 (>=0.3s); 全程预估 60~100 分钟
  - 认证失败(docookie2/401/403) 1 次即停 exit 2, 不循环重试不换变体
  - 单概念任一页失败 → 该概念整体进 fail 列表(不落半拉数据), 不阻塞整批
  - 6位码不在 instruments.parquet → unmatched, 不落盘
落盘 ({DATA_DIR}/ext_data/ext_gn_ths/):
  ths_concepts.jsonl          行级 {symbol,code,股票代码,股票简称,所属概念,fetched_at}
  part.parquet                THS 聚合覆盖写 (5 列对齐, (symbol,code) 去重; 写前东财聚合备份 .bak_slist_1115)
  ths_concepts_meta.json      fetched_at/counts/fail 清单
用法: backend/.venv/Scripts/python.exe -X utf8 scripts/fetch_concepts_ths.py
冒烟: ... --limit 3 --out D:/tmp/ths_smoke  (只取前 N 概念, 产物写临时目录, 不碰真快照)
"""
import argparse
import json
import os
import re
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INTERVAL_S = 0.35          # 请求间隔下限 0.3s
PAGE_SIZE = 10             # THS 成分表每页 10 行 (实测)
CATALOG_MIN_CONCEPTS = 300 # 目录结构变更熔断
GN_DIR_NAME = "ext_data/ext_gn_ths"
EM_BACKUP_NAME = "part.parquet.bak_slist_1115"   # 东财 slist 聚合产物 (兜底真源)

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


class AuthError(RuntimeError):
    """认证/授权类失败: 1 次即停。"""


def resolve_data_dir() -> Path:
    env = os.environ.get("DATA_DIR")
    if env:
        return Path(env)
    env_file = REPO / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("DATA_DIR="):
                return Path(line.split("=", 1)[1].strip())
    return Path("D:/developer/apps/tickflow-data")


class ThsClient:
    """只用现有 session 出票; 认证失败 1 次即停。"""

    def __init__(self):
        session_path = Path("D:/developer/apps/ths-data/runtime/session.json")
        if not session_path.exists():
            raise AuthError(f"session.json 不存在: {session_path}")
        s = json.loads(session_path.read_text(encoding="utf-8"))
        sid, uid = s.get("sessionid"), s.get("userid")
        if not sid or not uid:
            raise AuthError(f"session.json 缺 sessionid/userid: keys={sorted(s)}")
        self.base_cookie = f"@#!rsa_version!#@=default_5; @#!sessionid!#@={sid}; @#!userid!#@={uid}"
        self._sso_cookie = None

    def _cookie(self) -> str:
        if self._sso_cookie:
            return self._sso_cookie
        # docookie2 换全套 SSO cookie (用现有 session, 非登录链路); 1 次失败即停
        sid, uid = re.search(r"sessionid!#@=([0-9a-f]+)", self.base_cookie).group(1), \
            re.search(r"userid!#@=(\d+)", self.base_cookie).group(1)
        url = (f"http://upass.10jqka.com.cn/docookie2.php?userid={uid}&sessionid={sid}&signvalid=2026121516")
        req = urllib.request.Request(url, headers={
            "Cookie": self.base_cookie, "Referer": "http://www.10jqka.com.cn/", "User-Agent": UA})
        try:
            r = urllib.request.urlopen(req, timeout=20, context=SSL_CTX)
            extra = [c.split(";")[0] for c in (r.headers.get_all("Set-Cookie") or [])]
            r.read()
        except Exception as e:
            raise AuthError(f"docookie2 失败(不重试): {type(e).__name__}: {e}") from e
        self._sso_cookie = self.base_cookie + ("; " + "; ".join(extra) if extra else "")
        return self._sso_cookie

    def get_gbk(self, url: str, referer: str = "http://q.10jqka.com.cn/gn/") -> str:
        req = urllib.request.Request(url, headers={
            "Cookie": self._cookie(), "Accept": "*/*", "User-Agent": UA, "Referer": referer})
        try:
            r = urllib.request.urlopen(req, timeout=20, context=SSL_CTX)
            return r.read().decode("gbk", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise AuthError(f"HTTP {e.code} (session 失效或端点封禁, 不重试): {url}") from e
            raise
        except Exception:
            raise


ROW_RE = re.compile(
    r"stockpage\.10jqka\.com\.cn/(\d{6})/?\"[^>]*>\s*\d{6}\s*</a>\s*</td>\s*<td[^>]*>\s*<a[^>]*>([^<]+)</a>")
PAGEINFO_RE = re.compile(r'class="page_info">(\d+)/(\d+)</span>')
CATALOG_RE = re.compile(r'href="http://q\.10jqka\.com\.cn/gn/detail/code/(\d+)/"[^>]*>([^<]+)</a>')


def fetch_catalog(cli: ThsClient) -> list[tuple[str, str]]:
    html = cli.get_gbk("http://q.10jqka.com.cn/gn/")
    seen: set[str] = set()
    concepts: list[tuple[str, str]] = []
    for code, name in CATALOG_RE.findall(html):
        name = name.strip()
        if code not in seen and name:
            seen.add(code)
            concepts.append((code, name))
    if len(concepts) < CATALOG_MIN_CONCEPTS:
        raise RuntimeError(f"概念目录仅 {len(concepts)} 条 (<{CATALOG_MIN_CONCEPTS}), 目录结构可能变更, 停止")
    return concepts


def fetch_concept_members(cli: ThsClient, code: str) -> list[tuple[str, str]]:
    """全部页成员 [(6位码, 简称)]; 任一页失败抛异常(该概念整体失败)。"""
    members: list[tuple[str, str]] = []
    seen: set[str] = set()
    total_pages = 1
    page = 0
    while page < total_pages:
        page += 1
        url = (f"http://q.10jqka.com.cn/gn/detail/code/{code}/order/desc/page/{page}/"
               if page > 1 else f"http://q.10jqka.com.cn/gn/detail/code/{code}/")
        html = cli.get_gbk(url)
        rows = [(c, n.strip()) for c, n in ROW_RE.findall(html) if c not in seen]
        if not rows and page == total_pages:
            break  # 末页空响应: page_info 总页数与实际渲染页差 1, 视为取完
        if not rows:
            raise RuntimeError(f"page {page} 解析 0 行")
        seen.update(c for c, _ in rows)
        members.extend(rows)
        pi = PAGEINFO_RE.findall(html)
        if pi:
            cur, total = int(pi[-1][0]), int(pi[-1][1])
            if cur != page:
                raise RuntimeError(f"page_info cur={cur} != 请求页 {page}")
            total_pages = total
        else:
            total_pages = 1
        if page < total_pages:
            time.sleep(INTERVAL_S)
    return members


def _aggregated_rows(jsonl_path: Path) -> dict[tuple[str, str], dict]:
    rows: dict[tuple[str, str], dict] = {}
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            rows[(r["symbol"], r["code"])] = r
    return rows


def finalize_from_jsonl(gn_dir: Path) -> int:
    """jsonl → part.parquet (+meta 增补), 供主流程末段写盘失败后零重跑恢复。"""
    import polars as pl

    jsonl_path = gn_dir / "ths_concepts.jsonl"
    if not jsonl_path.exists():
        print(f"finalize: jsonl 不存在 {jsonl_path}")
        return 1
    rows = _aggregated_rows(jsonl_path)
    df = pl.DataFrame(list(rows.values())).select(
        ["symbol", "code", "股票代码", "股票简称", "所属概念"]).sort("symbol")
    dst = gn_dir / "part.parquet"
    bak = gn_dir / EM_BACKUP_NAME
    if not bak.exists() and dst.exists():
        shutil.copy2(dst, bak)
    tmp = gn_dir / "part.parquet.tmp"
    df.write_parquet(tmp)
    os.replace(tmp, dst)
    meta_path = gn_dir / "ths_concepts_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    meta.update({
        "finalized_at": datetime.now().isoformat(timespec="seconds"),
        "rows": df.height,
        "symbols": df["symbol"].n_unique(),
    })
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"finalize OK: rows={df.height} symbols={meta['symbols']}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--finalize", action="store_true", help="从已落盘 jsonl 重建聚合 parquet (运行末段写盘失败时零重跑恢复)")
    ap.add_argument("--only", default="", help="补抓指定概念 (逗号分隔 gn code), 追加进现有 jsonl 后重建 parquet")
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 个概念 (冒烟)")
    ap.add_argument("--out", default="", help="产物目录覆盖 (冒烟用, 不碰真快照)")
    args = ap.parse_args()

    data_dir = resolve_data_dir()
    gn_dir = Path(args.out) if args.out else data_dir / GN_DIR_NAME
    if args.finalize:
        return finalize_from_jsonl(gn_dir)
    print(f"DATA_DIR={data_dir}")
    started = datetime.now()
    fetched_at = started.isoformat(timespec="seconds")

    try:
        cli = ThsClient()
        concepts = fetch_catalog(cli)
        if args.only:
            want = [c.strip() for c in args.only.split(",") if c.strip()]
            concepts = [(c, n) for c, n in concepts if c in want]
            if not concepts:
                print(f"--only 未命中目录概念: {want}")
                return 1
            jsonl_path = gn_dir / "ths_concepts.jsonl"
            have = {(r["code"]) for r in _aggregated_rows(jsonl_path).values()} if jsonl_path.exists() else set()
            concepts = [(c, n) for c, n in concepts if c not in have]
            if not concepts:
                print("--only 概念已在 jsonl, 无需补抓")
                return 0
        if args.limit:
            concepts = concepts[: args.limit]
    except AuthError as e:
        print(f"AUTH-STOP: {e}")
        return 2
    print(f"目录概念: {len(concepts)} 条, fetched_at={fetched_at}")

    import polars as pl
    inst_path = data_dir / "instruments" / "instruments.parquet"
    inst_full = pl.read_parquet(inst_path, columns=["symbol", "code", "name", "region", "type"]).filter(
        (pl.col("region") == "CN") & (pl.col("type") == "stock"))
    code2sym = {r["code"]: r["symbol"] for r in inst_full.iter_rows(named=True)}
    code2name = {r["code"]: r["name"] for r in inst_full.iter_rows(named=True)}
    print(f"instruments CN-stock: {len(code2sym)} 票")

    jsonl_path = gn_dir / "ths_concepts.jsonl"
    gn_dir.mkdir(parents=True, exist_ok=True)
    rows: dict[tuple[str, str], dict] = _aggregated_rows(jsonl_path) if args.only else {}
    fail: list[dict] = []
    unmatched: set[str] = set()
    done = 0
    try:
        open_mode = "a" if args.only else "w"
        with open(jsonl_path, open_mode, encoding="utf-8") as fj:
            for idx, (ccode, cname) in enumerate(concepts, 1):
                try:
                    members = fetch_concept_members(cli, ccode)
                except AuthError as e:
                    print(f"AUTH-STOP at concept {idx}/{len(concepts)} {ccode}: {e}")
                    return 2
                except Exception as e:  # noqa: BLE001
                    fail.append({"code": ccode, "name": cname, "error": f"{type(e).__name__}: {e}"})
                    print(f"[{idx}/{len(concepts)}] FAIL {ccode} {cname}: {type(e).__name__}: {e}", flush=True)
                    time.sleep(INTERVAL_S)
                    continue
                n_new = 0
                for scode, sname in members:
                    sym = code2sym.get(scode)
                    if not sym:
                        unmatched.add(scode)
                        continue
                    key = (sym, ccode)
                    if key in rows:
                        continue
                    rec = {
                        "symbol": sym, "code": ccode,
                        "股票代码": scode,
                        "股票简称": sname or code2name.get(scode, ""),
                        "所属概念": cname,
                        "fetched_at": fetched_at,
                    }
                    rows[key] = rec
                    fj.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    n_new += 1
                fj.flush()
                done += 1
                print(f"[{idx}/{len(concepts)}] {ccode} {cname}: 成员 {len(members)}, 累计 {len(rows)} 行", flush=True)
                time.sleep(INTERVAL_S)
    except KeyboardInterrupt:
        print("中断: 保留已落盘 jsonl, 不写 parquet")
        return 130

    if not rows:
        print("0 行产出, 不写 parquet (保留原 part.parquet)")
        return 1

    df = pl.DataFrame(list(rows.values())).select(
        ["symbol", "code", "股票代码", "股票简称", "所属概念"]).sort("symbol")
    dst = gn_dir / "part.parquet"
    bak = gn_dir / EM_BACKUP_NAME
    if not bak.exists() and dst.exists():
        shutil.copy2(dst, bak)
        print(f"东财聚合产物已备份: {bak}")
    tmp = gn_dir / "part.parquet.tmp"
    df.write_parquet(tmp)
    os.replace(tmp, dst)

    if args.only:
        ok_codes = {c for c, _ in concepts}
        prior_fail = []
        if (gn_dir / "ths_concepts_meta.json").exists():
            prior_fail = json.loads((gn_dir / "ths_concepts_meta.json").read_text(encoding="utf-8")).get("fail") or []
        fail = [x for x in prior_fail if x.get("code") not in ok_codes] + fail
        meta_extra = {"refetched": sorted(ok_codes), "refetched_at": fetched_at}
    else:
        meta_extra = {}
    meta = {
        **meta_extra,
        "fetched_at": fetched_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "source": "ths gn catalog+members (q.10jqka.com.cn/gn/)",
        "concepts_total": len(concepts),
        "concepts_ok": done,
        "concepts_failed": len(fail),
        "rows": df.height,
        "symbols": df["symbol"].n_unique(),
        "unmatched_codes": sorted(unmatched),
        "fail": fail,
    }
    (gn_dir / "ths_concepts_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    bar = int(77988 * 0.8)
    print("=" * 60)
    print(f"rows={df.height}  symbols={meta['symbols']}  concepts_ok={done}/{len(concepts)}  fail={len(fail)}  unmatched={len(unmatched)}")
    print(f"验收: 覆盖票数 {meta['symbols']} (>=5700: {'PASS' if meta['symbols'] >= 5700 else 'FAIL'})")
    print(f"验收: 行数 {df.height} vs 80%线 {bar} ({'PASS' if df.height >= bar else 'FAIL'})")
    print(f"耗时: {(datetime.now() - started).total_seconds():.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
