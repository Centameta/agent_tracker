#!/usr/bin/env bash
#
# Verify that every tool documented in docker/agent-dev/README.md is installed.
#
# Prints one line per tool with its reported version. Exits non-zero and names
# every missing or failing tool so a broken image rebuild fails loudly.

set -euo pipefail

missing=()
verified=0

# check NAME BINARY [ARGS...]
# Runs BINARY ARGS... and folds its output onto one line. Records NAME as
# missing when BINARY is not on PATH or the version command exits non-zero.
check() {
    local name=$1
    local bin=$2
    shift 2

    if ! command -v "$bin" >/dev/null 2>&1; then
        printf '%-26s MISSING (not on PATH)\n' "$name"
        missing+=("$name")
        return 0
    fi

    local raw output
    if ! raw=$("$bin" "$@" 2>&1); then
        printf '%-26s FAILED (%s %s exited non-zero)\n' "$name" "$bin" "$*"
        missing+=("$name")
        return 0
    fi

    output=$(printf '%s\n' "$raw" | tr '\n' ' ' | tr -s ' ')
    output=${output% }
    printf '%-26s %s\n' "$name" "$output"
    verified=$((verified + 1))
}

check git git --version
check gh gh --version
check jq jq --version
check sqlite3 sqlite3 --version
check rsync rsync --version
check unzip unzip -v
check zip zip -v
check lsof lsof -v
check ast-grep ast-grep --version
check shfmt shfmt --version
check yq yq --version
check actionlint actionlint -version
check cargo-nextest cargo-nextest --version
check sccache sccache --version
check pre-commit pre-commit --version
check ctx7 ctx7 --version
check nix nix --version
check bash-language-server bash-language-server --version
check yaml-language-server yaml-language-server --version
check delta delta --version
check wasm-pack wasm-pack --version
check trunk trunk --version
check wasm-opt wasm-opt --version
check shellcheck shellcheck --version
check node node --version
check uv uv --version
check betterleaks betterleaks version
check wasm-bindgen wasm-bindgen --version
check hermes-python /opt/hermes/.venv/bin/python --version
check dev-python dev-python -c 'import platform, yaml, pytest; print("Python %s (PyYAML %s, pytest %s)" % (platform.python_version(), yaml.__version__, pytest.__version__))'
check mkdocs mkdocs --version
check cargo cargo --version
check rustc rustc --version
check rustup rustup show active-toolchain
for toolchain in 1.95.0 1.98.1; do
    check "rustc $toolchain" rustup run "$toolchain" rustc --version
    check "rustfmt $toolchain" rustup run "$toolchain" rustfmt --version
    check "clippy $toolchain" rustup run "$toolchain" cargo clippy --version
done

if ((${#missing[@]} > 0)); then
    printf '\nMissing or failing tools (%d): %s\n' "${#missing[@]}" "${missing[*]}" >&2
    exit 1
fi

printf '\nAll %d tool checks passed.\n' "$verified"
