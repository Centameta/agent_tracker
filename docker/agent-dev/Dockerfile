# syntax=docker/dockerfile:1
#
# Centameta agent development image.
#
# Extends the Hermes Agent image with the toolchains the Centameta
# repositories need:
#   * Rust 1.95.0 (labwired) and 1.98.1 (nixy-edge), plus the embedded and
#     wasm targets their CI builds for, rustfmt and clippy;
#   * gh, jq, git-lfs, clang/libclang (bindgen), and the labwired test
#     dependencies (ngspice, arm-none-eabi, device-tree-compiler);
#   * wasm-pack, trunk, wasm-opt for the browser/dashboard builds;
#   * PyYAML, pytest and pre-commit in a development venv, and an isolated
#     MkDocs venv for the labwired docs;
#   * ctx7 (Context7 CLI) and nix-portable (Nix via proot, no root).
#
# Everything here is additive. The base image's ENTRYPOINT, CMD, runtime user
# and s6 supervision layout are left untouched, so the container starts as
# the Hermes gateway exactly like the upstream image.
#
# Build from the repository root:
#   docker build -f docker/agent-dev/Dockerfile \
#     --build-arg BASE_IMAGE=nousresearch/hermes-agent:latest \
#     -t centameta-agent-dev .
#
# See README.md in this directory for the compose equivalent.

# Keep this the same tag the compose file already runs so the rebuild does
# not silently move to another upstream channel.
ARG BASE_IMAGE=nousresearch/hermes-agent:latest
FROM ${BASE_IMAGE}

USER root

# Every version is pinned so a rebuild produces the same toolchain.
ARG TARGETARCH=amd64
ARG RUST_DEFAULT_TOOLCHAIN=1.98.1
ARG RUST_TOOLCHAINS="1.95.0 1.98.1"
ARG RUST_TARGETS="thumbv6m-none-eabi thumbv7m-none-eabi thumbv7em-none-eabi thumbv7em-none-eabihf thumbv8m.main-none-eabi riscv32i-unknown-none-elf riscv32im-unknown-none-elf riscv32imc-unknown-none-elf wasm32-unknown-unknown"
ARG GH_VERSION=2.108.0
ARG WASM_PACK_VERSION=0.13.1
ARG TRUNK_VERSION=0.22.2
ARG BINARYEN_VERSION=134
ARG PYYAML_VERSION=6.0.5
ARG PYTEST_VERSION=9.2.0
ARG PRECOMMIT_VERSION=4.7.0
ARG MKDOCS_MATERIAL_VERSION=9.8.3
ARG MKDOCS_MERMAID2_VERSION=1.2.3
ARG SHFMT_VERSION=3.15.0
ARG YQ_VERSION=4.55.1
ARG ACTIONLINT_VERSION=1.7.12
ARG NEXTEST_VERSION=0.9.154
ARG SCCACHE_VERSION=0.21.0
ARG BASH_LS_VERSION=5.8.1
ARG YAML_LS_VERSION=2.0.0
ARG WASM_BINDGEN_VERSION=0.2.130
ARG AST_GREP_VERSION=0.51.3
ARG OSV_SCANNER_VERSION=2.8.0
ARG BETTERLEAKS_VERSION=1.10.1
ARG CTX7_VERSION=0.13.6
ARG NIX_PORTABLE_VERSION=v012

ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:${PATH}

# System packages: C toolchain and headers for -sys crates, clang/libclang
# for bindgen, the labwired CI test dependencies, and the CLI tools the agent
# was missing.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        clang \
        curl \
        device-tree-compiler \
        fd-find \
        gcc-arm-none-eabi \
        git \
        git-delta \
        git-lfs \
        iproute2 \
        jq \
        libclang-dev \
        libnewlib-arm-none-eabi \
        libngspice0 \
        libssl-dev \
        less \
        lsof \
        ngspice \
        pkg-config \
        python3-pip \
        python3-venv \
        rsync \
        shellcheck \
        sqlite3 \
        tree \
        unzip \
        xz-utils \
        zip \
    && rm -rf /var/lib/apt/lists/* \
    && ln -sf /usr/bin/fdfind /usr/local/bin/fd

# Expose the base image's bundled uv binary on PATH.
RUN set -eu; \
    set -- /opt/hermes/tools/uv-*/uv; \
    test "$#" -eq 1 && test -x "$1"; \
    ln -sf "$1" /usr/local/bin/uv

# Rust: both pinned toolchains with rustfmt/clippy and every target the two
# repositories build for. rust-toolchain.toml in each repo picks its own
# toolchain, so no per-repo rustup override is needed. The container runs as
# an unprivileged uid (1000 here), so the toolchains and cargo cache are made
# writable by that user.
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
        | sh -s -- -y --no-modify-path --profile minimal --default-toolchain "${RUST_DEFAULT_TOOLCHAIN}" \
    && for toolchain in ${RUST_TOOLCHAINS}; do \
         rustup toolchain install "${toolchain}" --profile minimal \
             --component rustfmt --component clippy; \
       done \
    && rustup default "${RUST_DEFAULT_TOOLCHAIN}" \
    && for toolchain in ${RUST_TOOLCHAINS}; do \
         rustup target add --toolchain "${toolchain}" ${RUST_TARGETS}; \
       done \
    && chmod -R a+rwX "${RUSTUP_HOME}" "${CARGO_HOME}"

# gh CLI from a pinned release tarball (Debian's package lags behind).
RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) gh_arch=amd64 ;; \
        arm64) gh_arch=arm64 ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${gh_arch}.tar.gz" \
        | tar -xz --strip-components=2 -C /usr/local/bin "gh_${GH_VERSION}_linux_${gh_arch}/bin/gh"; \
    chmod 0755 /usr/local/bin/gh

# wasm-pack; v0.13.1 is the version labwired CI's installer pins.
RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) wasm_arch=x86_64 ;; \
        arm64) wasm_arch=aarch64 ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/rustwasm/wasm-pack/releases/download/v${WASM_PACK_VERSION}/wasm-pack-v${WASM_PACK_VERSION}-${wasm_arch}-unknown-linux-musl.tar.gz" \
        | tar -xz --strip-components=1 -C /usr/local/bin "wasm-pack-v${WASM_PACK_VERSION}-${wasm_arch}-unknown-linux-musl/wasm-pack"; \
    chmod 0755 /usr/local/bin/wasm-pack

# trunk for the nixy-edge dashboard (Leptos CSR build).
RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) trunk_arch=x86_64 ;; \
        arm64) trunk_arch=aarch64 ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/trunk-rs/trunk/releases/download/v${TRUNK_VERSION}/trunk-${trunk_arch}-unknown-linux-gnu.tar.gz" \
        | tar -xz -C /usr/local/bin trunk; \
    chmod 0755 /usr/local/bin/trunk

# wasm-opt (Binaryen) for wasm-pack release builds.
RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) bin_arch=x86_64 ;; \
        arm64) bin_arch=aarch64 ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/WebAssembly/binaryen/releases/download/version_${BINARYEN_VERSION}.a/binaryen-version_${BINARYEN_VERSION}.a-${bin_arch}-linux.tar.gz" \
        | tar -xz --strip-components=2 -C /usr/local/bin "binaryen-version_${BINARYEN_VERSION}.a/bin/wasm-opt"; \
    chmod 0755 /usr/local/bin/wasm-opt

# wasm-bindgen-cli pinned to nixy-edge/centaRadar/nautilus_trader Cargo.lock (0.2.130).
# Note: labwired currently pins 0.2.121.
RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) wbg_arch=x86_64 ;; \
        arm64) wbg_arch=aarch64 ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/wasm-bindgen/wasm-bindgen/releases/download/${WASM_BINDGEN_VERSION}/wasm-bindgen-${WASM_BINDGEN_VERSION}-${wbg_arch}-unknown-linux-musl.tar.gz" \
        | tar -xz --strip-components=1 -C /usr/local/bin \
            "wasm-bindgen-${WASM_BINDGEN_VERSION}-${wbg_arch}-unknown-linux-musl/wasm-bindgen"; \
    chmod 0755 /usr/local/bin/wasm-bindgen

# Install dev tools separately; only the dev venv sees Hermes dependencies
# so tests can import Hermes modules without changing its lock-managed venv.
RUN runtime_site="$(/opt/hermes/.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" \
    && uv venv --python /opt/hermes/.venv/bin/python /opt/dev-venv \
    && uv pip install --no-cache --python /opt/dev-venv/bin/python \
        "PyYAML==${PYYAML_VERSION}" "pytest==${PYTEST_VERSION}" "pre-commit==${PRECOMMIT_VERSION}" \
    && /opt/dev-venv/bin/python -c 'from pathlib import Path; import sys, sysconfig; Path(sysconfig.get_path("purelib"), "hermes-runtime.pth").write_text("\n".join(sys.argv[1:]) + "\n", encoding="utf-8")' /opt/hermes "$runtime_site" \
    && printf '#!/bin/sh\nexec /opt/dev-venv/bin/python "$@"\n' > /usr/local/bin/dev-python \
    && chmod 0755 /usr/local/bin/dev-python \
    && ln -s /opt/dev-venv/bin/pytest /usr/local/bin/pytest \
    && ln -s /opt/dev-venv/bin/pre-commit /usr/local/bin/pre-commit

# Developer CLIs from pinned release tarballs (shell/YAML/CI linting and faster
# Rust tests/builds): shfmt, yq, actionlint, cargo-nextest, sccache.
RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) arch_musl=x86_64; shfmt_arch=amd64; yq_arch=amd64; al_arch=amd64 ;; \
        arm64) arch_musl=aarch64; shfmt_arch=arm64; yq_arch=arm64; al_arch=arm64 ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/mvdan/sh/releases/download/v${SHFMT_VERSION}/shfmt_v${SHFMT_VERSION}_linux_${shfmt_arch}" \
        -o /usr/local/bin/shfmt && chmod 0755 /usr/local/bin/shfmt; \
    curl -fsSL "https://github.com/mikefarah/yq/releases/download/v${YQ_VERSION}/yq_linux_${yq_arch}" \
        -o /usr/local/bin/yq && chmod 0755 /usr/local/bin/yq; \
    curl -fsSL "https://github.com/rhysd/actionlint/releases/download/v${ACTIONLINT_VERSION}/actionlint_${ACTIONLINT_VERSION}_linux_${al_arch}.tar.gz" \
        | tar -xz -C /usr/local/bin actionlint && chmod 0755 /usr/local/bin/actionlint; \
    curl -fsSL "https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-${NEXTEST_VERSION}/cargo-nextest-${NEXTEST_VERSION}-${arch_musl}-unknown-linux-musl.tar.gz" \
        | tar -xz -C /usr/local/bin cargo-nextest && chmod 0755 /usr/local/bin/cargo-nextest; \
    curl -fsSL "https://github.com/mozilla/sccache/releases/download/v${SCCACHE_VERSION}/sccache-v${SCCACHE_VERSION}-${arch_musl}-unknown-linux-musl.tar.gz" \
        | tar -xz --strip-components=1 -C /usr/local/bin "sccache-v${SCCACHE_VERSION}-${arch_musl}-unknown-linux-musl/sccache" && chmod 0755 /usr/local/bin/sccache

# Security scanners: osv-scanner (dependency vulns) and betterleaks (secret scans).
RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) osv_arch=amd64; bl_arch=x64 ;; \
        arm64) osv_arch=arm64; bl_arch=arm64 ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/google/osv-scanner/releases/download/v${OSV_SCANNER_VERSION}/osv-scanner_linux_${osv_arch}" \
        -o /usr/local/bin/osv-scanner && chmod 0755 /usr/local/bin/osv-scanner; \
    curl -fsSL "https://github.com/betterleaks/betterleaks/releases/download/v${BETTERLEAKS_VERSION}/betterleaks_${BETTERLEAKS_VERSION}_linux_${bl_arch}.tar.gz" \
        | tar -xz -C /usr/local/bin betterleaks && chmod 0755 /usr/local/bin/betterleaks

# Language servers for shell/YAML editing (npm is present in the base image).
RUN npm install -g --prefix /usr/local --no-audit --no-fund \
        --allow-scripts "@ast-grep/cli@${AST_GREP_VERSION}" \
        "bash-language-server@${BASH_LS_VERSION}" \
        "yaml-language-server@${YAML_LS_VERSION}" \
        "@ast-grep/cli@${AST_GREP_VERSION}" \
    && rm -f /usr/local/bin/sg \
    && npm cache clean --force

# Context7 CLI (ctx7) for current library docs, and nix-portable (Nix without
# root or /nix) for nixy-edge flakes. The same versioned script installs both
# into a running container; --skip-verify keeps the image build from
# downloading the ~600 MB Nix store, which populates on first runtime use.
COPY helpers/scripts/install-agent-tools.sh /usr/local/bin/install-agent-tools.sh
RUN chmod 0755 /usr/local/bin/install-agent-tools.sh \
    && CTX7_VERSION="${CTX7_VERSION}" NIX_PORTABLE_VERSION="${NIX_PORTABLE_VERSION}" \
       /usr/local/bin/install-agent-tools.sh --prefix /usr/local --skip-verify

# MkDocs toolchain for the labwired docs, in its own venv so it cannot
# disturb the Hermes environment. The venv bin dir is appended to PATH so
# `mkdocs` resolves but `python3` still resolves to the Hermes venv.
RUN /usr/bin/python3 -m venv /opt/docs-venv \
    && /opt/docs-venv/bin/pip install --no-cache-dir \
        "mkdocs-material==${MKDOCS_MATERIAL_VERSION}" "mkdocs-mermaid2-plugin==${MKDOCS_MERMAID2_VERSION}"
ENV PATH="${PATH}:/opt/docs-venv/bin"

# Build-time smoke check: a broken layer fails the build instead of surfacing
# later inside a task.
RUN printf '#!/bin/sh\nLD_LIBRARY_PATH=/usr/lib/x86_64-linux-gnu exec /usr/bin/sqlite3 "$@"\n' \
      > /usr/local/bin/sqlite3 \
    && chmod +x /usr/local/bin/sqlite3

RUN git --version \
    && gh --version \
    && jq --version \
    && sqlite3 --version \
    && fd --version \
    && ip -V \
    && rsync --version \
    && unzip -v \
    && zip -v \
    && lsof -v \
    && uv --version \
    && wasm-bindgen --version \
    && ast_grep_version="$(ast-grep --version 2>&1)" \
    && printf '%s\n' "$ast_grep_version" \
    && test "$ast_grep_version" = "ast-grep ${AST_GREP_VERSION}" \
    && osv-scanner --version \
    && (betterleaks version || betterleaks --version) \
    && shfmt --version \
    && yq --version \
    && actionlint -version \
    && cargo-nextest --version \
    && sccache --version \
    && pre-commit --version \
    && ctx7 --version \
    && test -x /usr/local/bin/nix-portable \
    && test -x /usr/local/bin/nix \
    && bash-language-server --version \
    && yaml-language-server --version \
    && rustup show \
    && cargo --version \
    && rustc --version \
    && rustup target list --installed --toolchain 1.95.0 \
    && rustup target list --installed --toolchain 1.98.1 \
    && wasm-pack --version \
    && trunk --version \
    && wasm-opt --version \
    && dev-python -c "import yaml, pytest; print('dev python ok', yaml.__version__, pytest.__version__)" \
    && mkdocs --version

USER 1000:1000
