# 两阶段构建:前端 dist 拷进后端镜像,单容器运行
# 可选:构建网络无法直连官方源时,传入 --build-arg USE_CN_MIRROR=1 启用国内镜像
ARG USE_CN_MIRROR=1
ARG NPM_REGISTRY=https://registry.npmmirror.com
ARG PYPI_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
# 备用 PyPI 源:主源同步延迟/故障时自动兜底(阿里云与清华互为补充)
ARG PYPI_FALLBACK=https://mirrors.aliyun.com/pypi/simple
ARG BACKEND_EXTRAS=
ARG CODEX_CLI_VERSION=0.144.3

# === Stage 1: 前端构建 ===
# 只向运行镜像复制静态 dist，在构建机上编译一次，避免用 QEMU 运行 pnpm。
FROM --platform=$BUILDPLATFORM node:20-alpine AS frontend-builder
ARG USE_CN_MIRROR=1
ARG NPM_REGISTRY=https://registry.npmmirror.com
WORKDIR /build
# 关键:corepack 不读 npm 的 registry 配置,且跨 RUN 不保留环境变量,
# 因此国内网络下最稳的做法是直接用 npm 安装 pnpm(npm 会读取 .npmrc 镜像源),
# 彻底绕开 corepack 再次联网下载 pnpm 的问题。
RUN if [ "$USE_CN_MIRROR" = "1" ]; then npm config set registry "$NPM_REGISTRY"; fi && \
    npm install -g pnpm@9
# 让 pnpm 走镜像源安装依赖
RUN if [ "$USE_CN_MIRROR" = "1" ]; then pnpm config set registry "$NPM_REGISTRY"; fi
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

# === Stage 1c: Codex CLI ===
# 固定版本保证镜像可复现；只复制安装产物到运行镜像，不保留 npm。
FROM node:20-bookworm-slim AS codex-builder
ARG USE_CN_MIRROR=1
ARG NPM_REGISTRY=https://registry.npmmirror.com
# 版本由顶层 ARG CODEX_CLI_VERSION 提供, 这里仅声明以继承, 不再重复默认值。
ARG CODEX_CLI_VERSION
RUN if [ "$USE_CN_MIRROR" = "1" ]; then npm config set registry "$NPM_REGISTRY"; fi \
    && npm install --global --prefix /opt/codex "@openai/codex@${CODEX_CLI_VERSION}" \
    && CODEX_NATIVE="$(find /opt/codex -type f -path '*/vendor/*/bin/codex' -print -quit)" \
    && test -n "$CODEX_NATIVE" \
    && cp "$CODEX_NATIVE" /opt/codex-native \
    && chmod +x /opt/codex-native \
    && /opt/codex-native --version

# === Stage 2: Python 运行时 ===
FROM python:3.11-slim AS runtime
ARG USE_CN_MIRROR=1
ARG PYPI_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PYPI_FALLBACK=https://mirrors.aliyun.com/pypi/simple
ARG BACKEND_EXTRAS=
WORKDIR /app

# Codex CLI 从官方 npm 包提取原生二进制，不依赖运行时 Node.js。
# 国内构建换 apt 阿里云镜像 (bookworm deb822 格式)。官方 python slim 镜像的
# sources 指向 deb.debian.org, 部分国内网络下 apt 极慢(实测阿里云 ECS 拉官方源
# 单阶段可达 8 分钟以上); USE_CN_MIRROR 与 npm/pypi 的换源开关注一脉相承。
# tesseract-ocr: 自选截图导入（始终安装）
RUN if [ "$USE_CN_MIRROR" = "1" ]; then \
        sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list 2>/dev/null || true; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && tesseract --version

# 安装 uv(快) —— 国内镜像下三重兜底:主源 → 备用源 → 官方源,
# 任一成功即可,避免单一镜像同步延迟/故障导致构建失败。
# 固定到与 CI/Release 一致的版本，避免 Newer/older uv 改写 uv.lock 或触发
# pyproject.toml 的 required-version 失败；三个源都仍保留兜底。
ARG UV_VERSION=0.13.15
RUN if [ "$USE_CN_MIRROR" = "1" ]; then \
      pip install --no-cache-dir "uv==$UV_VERSION" -i "$PYPI_INDEX" || \
      pip install --no-cache-dir "uv==$UV_VERSION" -i "$PYPI_FALLBACK" || \
      pip install --no-cache-dir "uv==$UV_VERSION"; \
    else \
      pip install --no-cache-dir "uv==$UV_VERSION"; \
    fi

# Backend deps
COPY README.md /README.md
COPY backend/pyproject.toml backend/uv.lock ./
# Keep the same ../packages relation as the source checkout.
COPY packages/tivelo-contracts /packages/tivelo-contracts
COPY packages/tivelo-extensions /packages/tivelo-extensions
COPY packages/tivelo-data /packages/tivelo-data
COPY packages/tivelo-market-cn /packages/tivelo-market-cn
# uv 原生支持同时挂多个 index(主源 + 备用源),会自动在两源中查找,
# 比逐个重试更稳健 —— 任一源缺包时另一源补位。
#
# 必须始终 `--frozen`: 无锁回退会静默偏离 uv.lock 的已验证版本, 由
# tests/test_dependency_checks.py::test_frozen_installs_have_no_unlocked_fallback
# 把关。历史备注: 在旧版 uv 上实测过 `--frozen` 按锁内 files.pythonhosted.org
# 绝对 URL 下载、镜像源被忽略 (单包 573s/783s 未完成, 去锁后 35s)。该行为在
# 本仓库钉住的 uv 版本上未复测, 若国内镜像构建再次卡住, 应改锁生成侧或向上游
# 提 index 重映射问题, 不在本地放宽锁约束。
# Kronos 推理依赖（CPU 版 PyTorch）默认内置；BACKEND_EXTRAS 可追加 legacy-cpu 等。
RUN if [ "$USE_CN_MIRROR" = "1" ]; then \
      export UV_DEFAULT_INDEX="$PYPI_INDEX" UV_EXTRA_INDEX_URL="$PYPI_FALLBACK"; \
    fi; \
    set -- --no-dev --extra kronos; \
    for extra in $BACKEND_EXTRAS; do \
      if [ "$extra" != "kronos" ]; then \
        set -- "$@" --extra "$extra"; \
      fi; \
    done; \
    uv sync --frozen "$@"

# Backend code
# 注意:Docker 里 WORKDIR=/app, 而 config.py 的 _PROJECT_ROOT 是按开发布局
# (<root>/backend/app/) 推导的, 容器内会错算到 /。这里用环境变量显式指定
# 三个关键路径；TSP_DOCKER 也确保 env_file 中的相对 DATA_DIR 按 /app 解析。
COPY backend/app ./app
COPY tiers.yaml /app/tiers.yaml
# 与源码目录保持相同的相对路径，/app/app/__init__.py 上溯两级后读取它。
COPY frontend/package.json /frontend/package.json
ENV STATIC_DIR=/app/static \
    TIERS_YAML=/app/tiers.yaml \
    DATA_DIR=/app/data \
    TSP_DOCKER=1 \
    TICKFLOW_ENV_FILE=/app/.env

# Frontend 静态产物
COPY --from=frontend-builder /build/dist ./static
# Check the actual image inputs without copying local fingerprints into any layer.
RUN --mount=type=bind,source=scripts/check_distribution.py,target=/tmp/check_distribution.py \
    python3 -B /tmp/check_distribution.py ./app ./static /packages

# 升级保护清单: 全量程序文件 sha256 基线 (二次开发升级对比用)。
# 必须在 app/ 与 static/ 都落位之后生成; .venv/data 等由脚本排除规则剔除。
# 版本号唯一权威 = frontend/package.json (与 app/__init__._load_version 同源)。
COPY scripts/generate_manifest.py /tmp/generate_manifest.py
COPY frontend/package.json /tmp/package.json
RUN APP_VER=$(python3 -c "import json;print(json.load(open('/tmp/package.json'))['version'])") && \
    python3 /tmp/generate_manifest.py --root /app --output /app/app/upgrade_manifest.json --version "$APP_VER"

# Codex CLI 使用官方 npm 包携带的当前平台原生二进制，无需运行时 Node.js。
COPY --from=codex-builder /opt/codex-native /usr/local/bin/codex
RUN codex --version

ENV PYTHONPATH=/app
# 运行时为按需安装的数据源 SDK 保留镜像源。启动只使用构建时装好的依赖。
ARG PYPI_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PYPI_FALLBACK=https://mirrors.aliyun.com/pypi/simple
ENV UV_DEFAULT_INDEX=${PYPI_INDEX} \
    UV_EXTRA_INDEX_URL=${PYPI_FALLBACK}
# 兜底时区: 交易时段判断已在代码里显式用北京时间 (app/market_time.py),
# 此处让日志时间戳等其余 naive 时间也对齐北京时间。
ENV TZ=Asia/Shanghai
EXPOSE 3018
CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "3018"]
