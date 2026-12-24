# syntax=docker/dockerfile:1.7
#
# 单镜像、多阶段构建。CI 构建后推 ghcr.io，生产只拉不构建
# （生产机 1.87 GB 内存，跑 npm + webpack + uv 会 OOM）。
#
# 运行时目录约定与裸机安装完全一致：
#   /app            代码 + .venv（start.sh 原样复用，不另起一套启动逻辑）
#   /app/frontend/dist  前端产物（镜像内，Django 直接托管）
#   /app/staticfiles    collectstatic 输出（nginx 直出 → 必须 bind mount 到宿主机）
#   /opt/club/data      media / private_media / ip2region 库（宿主持久卷，路径与 .env 一致）
#   /app/run/gunicorn.sock   nginx 反代目标（bind mount 到 /opt/club/run）

ARG PYTHON_VERSION=3.14
ARG NODE_VERSION=22
ARG UV_VERSION=0.11.28
ARG RUST_VERSION=1.100.1

# ── 0. uv 二进制 ───────────────────────────────────────────────────────
# 单独一个 stage：`COPY --from=<image>` 不会展开 ARG（只有 FROM 行会），
# 写成 `COPY --from=ghcr.io/astral-sh/uv:${UV_VERSION}` 会报
# "failed to parse stage name ... invalid reference format"。
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uvbinary

# ── 1. 前端产物 ────────────────────────────────────────────────────────
FROM node:${NODE_VERSION}-bookworm-slim AS frontend
WORKDIR /build/frontend

# 先只拷 manifest：依赖层可缓存，改业务代码不必重装 node_modules
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/ ./
# npm run build 末尾自带 assert-live2d-dist / assert-surveyjs-dist 两个构建缝检查，
# 任一资产缺失即整步失败——不要在 Dockerfile 里绕过它们。
RUN npm run build && test -f dist/surveyjs/survey.core.min.js

# ── 2. Python 依赖 ─────────────────────────────────────────────────────
FROM python:${PYTHON_VERSION}-slim AS deps
COPY --from=uvbinary /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project

# ── 2b. 原生图像扩展（Rust abi3-py314）─────────────────────────────────
# rust:${RUST_VERSION}-slim-trixie 与 python:3.14-slim 同为 debian:trixie-slim（glibc 2.41），
# 无需额外 apt 依赖（镜像自带 gcc / libc6-dev），也无需在 builder 内安装 Python：
# PyO3 abi3-py314 走 stable ABI；PYO3_NO_PYTHON=1 不探测解释器，
# PYO3_BUILD_EXTENSION_MODULE=1 告知 pyo3 这是扩展模块（Linux 下不链接 libpython）。
FROM rust:${RUST_VERSION}-slim-trixie AS rust-builder
ENV PYO3_NO_PYTHON=1 \
    PYO3_BUILD_EXTENSION_MODULE=1
WORKDIR /build/native/club_native
COPY native/club_native/Cargo.toml native/club_native/Cargo.lock ./
COPY native/club_native/src ./src
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    mkdir -p /out \
    && cargo build --release --locked --manifest-path Cargo.toml \
    && cp target/release/libclub_native.so /out/libclub_native.so

# ── 3. 源码修剪 ────────────────────────────────────────────────────────
# 构建期才需要的东西（node_modules / src / vendor / .git）必须在这一层删掉。
# 直接在 runtime 里 COPY 再 rm 没用：rm 只产生 whiteout，被删的字节仍留在
# 前面那层的 blob 里，镜像照样大几百 MB。COPY --from 拷的是层内当前状态。
FROM python:${PYTHON_VERSION}-slim AS source
WORKDIR /src
COPY . ./
RUN rm -rf \
        frontend/node_modules \
        frontend/dist \
        frontend/src \
        frontend/vendor \
        frontend/e2e \
        frontend/playwright-report \
        frontend/test-results \
        .git .github docs .venv \
        data media private_media staticfiles backups run tmp \
        native \
    && find . -name '__pycache__' -type d -prune -exec rm -rf {} + \
    && find . -name '*.py[cod]' -delete

# ── 4. 运行时 ──────────────────────────────────────────────────────────
FROM python:${PYTHON_VERSION}-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    DJANGO_SETTINGS_MODULE=config.settings \
    PATH=/app/.venv/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin

WORKDIR /app

COPY --from=deps /app/.venv /app/.venv
COPY --from=source /src /app
COPY --from=frontend /build/frontend/dist /app/frontend/dist
COPY --from=rust-builder /out/libclub_native.so /tmp/libclub_native.so
# 从 venv 的 sysconfig 查真实 site-packages（不依赖全局 ARG PYTHON_VERSION 在 stage 内重新声明），
# 并在构建期就加载一次扩展：链接/glibc/ABI 一旦不匹配，docker build 当场失败。
RUN SITE_PACKAGES="$(/app/.venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" \
    && mv /tmp/libclub_native.so "$SITE_PACKAGES/club_native.abi3.so" \
    && /app/.venv/bin/python -c "import club_native; from common import native_image; assert native_image.native_available() and club_native.api_version() >= 1"
COPY --from=source /src/scripts/entrypoint.sh /usr/local/bin/club-entrypoint
RUN chmod +x /usr/local/bin/club-entrypoint /app/start.sh

# HEALTHCHECK 探的是 nginx 真正反代的那个 unix socket：socket 能连上，
# 说明 gunicorn 已经接管请求，比探 TCP 端口更接近「站点可用」。
# 注意：HEALTHCHECK 不支持 heredoc（只有 RUN 支持），必须写成单行。
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import socket,sys; s=socket.socket(socket.AF_UNIX); s.settimeout(3); sys.exit(s.connect_ex('/app/run/gunicorn.sock'))"

EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/club-entrypoint"]
CMD ["web"]
