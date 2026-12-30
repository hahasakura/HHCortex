# HHCortex 平台 0.4.5（Python 实现）容器镜像。
# 1) chatbot 阶段用 Node 22 构建原生聊天前端 web/native-chat
# 2) runtime 阶段安装 Python 平台包（editable 安装以保留仓库目录布局，
#    hhcortex.httpapi.studio 等模块通过 __file__ 的 parents[3] 定位 web/ 与 internal/）
FROM --platform=$BUILDPLATFORM docker.m.daocloud.io/library/node:22-bookworm-slim AS chatbot
WORKDIR /src
COPY chatbot/package.json chatbot/package-lock.json chatbot/
RUN --mount=type=cache,target=/root/.npm npm --prefix chatbot ci --include=dev --no-audit --no-fund
COPY chatbot/ chatbot/
COPY web/app/ web/app/
RUN npm --prefix chatbot run build && test -f web/native-chat/index.html

FROM docker.m.daocloud.io/library/python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HHCORTEX_STATIC_ROOT=/app/web
# kubectl 供 agentflow-kubernetes 适配器在集群内调用 apiserver（与集群 v1.32.x 对齐）。
# 构建时可用 --build-arg KUBECTL_DOWNLOAD_BASE=<镜像地址> 替换下载源。
ARG KUBECTL_VERSION=v1.32.13
ARG KUBECTL_DOWNLOAD_BASE=https://dl.k8s.io/release
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git openssh-client bash \
 && curl -fsSL "${KUBECTL_DOWNLOAD_BASE}/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" -o /usr/local/bin/kubectl \
 && chmod 0755 /usr/local/bin/kubectl \
 && kubectl version --client \
 && rm -rf /var/lib/apt/lists/*
# 平台本机的 AI 工作台会直接以 CLI 进程运行 Codex 等 Agent CLI，需要 Node.js/npm。
# 直接复用 chatbot 构建阶段的 Node 22 运行时，并在构建期预装 Codex（避免运行时下载受限）。
COPY --from=chatbot /usr/local/bin/node /usr/local/bin/node
COPY --from=chatbot /usr/local/lib/node_modules /usr/local/lib/node_modules
ARG CODEX_PACKAGE=@openai/codex@0.162.1
RUN ln -sf ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && node --version && npm --version \
 && npm install -g --registry=https://registry.npmmirror.com --no-audit --no-fund "${CODEX_PACKAGE}" \
 && codex --version
WORKDIR /app
COPY pyproject.toml LICENSE THIRD_PARTY_NOTICES.md ./
COPY src/ ./src/
COPY internal/ ./internal/
COPY web/ ./web/
COPY migrations/ ./migrations/
COPY --from=chatbot /src/web/native-chat/ ./web/native-chat/
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install \
      -i https://mirrors.aliyun.com/pypi/simple/ \
      --extra-index-url https://pypi.org/simple/ \
      -e ".[mysql]" \
 && python -c "import asyncmy, hhcortex, hhcortex.cli.agentflow, hhcortex.httpapi.server"
EXPOSE 8080
ENTRYPOINT ["agentflow"]