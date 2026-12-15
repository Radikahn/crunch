FROM debian:bookworm-slim

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        bash ca-certificates curl wget git jq ripgrep universal-ctags \
        build-essential pkg-config unzip xz-utils zip procps less file \
        libssl-dev zlib1g-dev libffi-dev libbz2-dev libreadline-dev libsqlite3-dev liblzma-dev \
    && rm -rf /var/lib/apt/lists/*

# mise manages language runtimes; uv manages Python packages.
RUN curl -fsSL https://mise.run | MISE_INSTALL_PATH=/usr/local/bin/mise sh \
    && curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh

# crunch-index (tree-sitter symbol index over /workspace and /context). Installed in the image, before the ENV
# block below points uv at the per-user runtime volume. language-pack 0.x bundles its grammars (1.x+ downloads them).
RUN UV_PYTHON_INSTALL_DIR=/opt/crunch-python uv venv -q --python 3.12 /opt/crunch-index \
    && UV_PYTHON_INSTALL_DIR=/opt/crunch-python uv pip install -q --python /opt/crunch-index/bin/python \
        'tree-sitter>=0.23,<0.28' 'tree-sitter-language-pack==0.13.0' \
    && rm -rf /root/.cache/uv

# Everything installed at runtime lives under /opt/runtimes, which is a per-user volume.
ENV RUNTIMES_DIR=/opt/runtimes \
    MISE_DATA_DIR=/opt/runtimes/mise \
    MISE_CACHE_DIR=/opt/runtimes/cache/mise \
    MISE_GLOBAL_CONFIG_FILE=/opt/runtimes/mise/config.toml \
    MISE_YES=1 \
    MISE_IDIOMATIC_VERSION_FILE_ENABLE_TOOLS=node,python,ruby,go,bun \
    UV_CACHE_DIR=/opt/runtimes/cache/uv \
    UV_PYTHON_INSTALL_DIR=/opt/runtimes/uv-python \
    UV_TOOL_DIR=/opt/runtimes/uv-tools \
    UV_TOOL_BIN_DIR=/opt/runtimes/bin \
    UV_LINK_MODE=copy \
    PIP_CACHE_DIR=/opt/runtimes/cache/pip \
    npm_config_cache=/opt/runtimes/cache/npm \
    npm_config_prefix=/opt/runtimes/npm-global \
    PNPM_HOME=/opt/runtimes/pnpm \
    COREPACK_HOME=/opt/runtimes/corepack \
    BUN_INSTALL=/opt/runtimes/bun \
    CARGO_HOME=/opt/runtimes/cargo \
    RUSTUP_HOME=/opt/runtimes/rustup \
    GOPATH=/opt/runtimes/go \
    PATH=/opt/runtimes/bin:/opt/runtimes/mise/shims:/opt/runtimes/npm-global/bin:/opt/runtimes/pnpm:/opt/runtimes/bun/bin:/opt/runtimes/cargo/bin:/opt/runtimes/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    GIT_AUTHOR_NAME=crunch GIT_AUTHOR_EMAIL=crunch@localhost \
    GIT_COMMITTER_NAME=crunch GIT_COMMITTER_EMAIL=crunch@localhost

COPY bin/ /usr/local/bin/
RUN chmod +x /usr/local/bin/crunch-* && mkdir -p /workspace /context /opt/runtimes \
    && git config --system --add safe.directory '*' \
    && git config --system init.defaultBranch main

WORKDIR /workspace
CMD ["sleep", "infinity"]
