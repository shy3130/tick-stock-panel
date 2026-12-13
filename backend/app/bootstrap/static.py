"""生产期前端静态文件与 SPA 回退路由挂载。"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from app import __version__
from app.frontend_static import FrontendStaticFiles, frontend_file_response, root_asset


def _register_static_routes(target: FastAPI, static_dir: Path) -> None:
    """挂载前端构建产物: /assets 走静态服务, 根级文件直出, 其余回退 SPA。

    根级静态文件 (favicon.svg / donate-wechat.jpg 等) 必须原样返回。此前所有
    未匹配路径都回退 index.html, 浏览器把 HTML 当图标解析失败, Docker 与桌面
    安装包的浏览器页签因此没有图标。
    """
    # 旧客户端可能缓存了 text/plain 的 JS/CSS。使用版本化资源地址，连带
    # 相对路径动态 import 的分块一起绕过旧缓存；保留 /assets 兼容旧链接。
    static_dir = static_dir.resolve()
    asset_base = f"/_static/{__version__}/assets"
    if (static_dir / "assets").exists():
        assets = FrontendStaticFiles(directory=static_dir / "assets")
        target.mount("/assets", assets, name="assets")
        target.mount(asset_base, assets, name="versioned-assets")

    @target.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        # 只直出 dist 根目录文件 (单段路径); index.html 仍走下方 no-store 分支。
        if full_path != "index.html":
            asset = root_asset(static_dir, full_path)
            if asset is not None:
                return frontend_file_response(asset)
        index = root_asset(static_dir, "index.html")
        if index is not None:
            markup = index.read_text(encoding="utf-8")
            for quote in ('"', "'"):
                markup = markup.replace(f"{quote}/assets/", f"{quote}{asset_base}/")
            return HTMLResponse(
                markup,
                headers={"Cache-Control": "no-store, must-revalidate"},
            )
        return {"error": "frontend not built"}
