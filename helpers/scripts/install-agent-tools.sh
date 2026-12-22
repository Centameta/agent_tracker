#!/usr/bin/env bash
# Install the agent tools listed in reference/agent-tools.md that the base
# image does not provide:
#   * ctx7 (Context7 CLI) - current library docs without an MCP server;
#   * nix (nix-portable) - Nix for nixy-edge flakes without root or /nix.
#
# Idempotent: a tool already at its pinned version is skipped. Versions and
# the nix-portable archive checksums are pinned so a rebuild is reproducible.
#
# Usage:
#   install-agent-tools.sh [--prefix DIR] [--check] [--skip-verify] [--version]
#
# Default prefix: /usr/local when run as root, $HOME/.local otherwise.
# --check verifies the pinned versions without downloading or installing.
# --skip-verify installs and writes wrappers without executing nix (used in
# image builds so the build does not download the ~600 MB Nix store).
#
# Environment overrides: CTX7_VERSION, NIX_PORTABLE_VERSION,
# NIX_PORTABLE_SHA256.

set -euo pipefail

CTX7_VERSION="${CTX7_VERSION:-0.13.6}"
NIX_PORTABLE_VERSION="${NIX_PORTABLE_VERSION:-v012}"
NIX_PORTABLE_SHA256="${NIX_PORTABLE_SHA256:-}"
NIX_WRAPPERS="nix nix-shell nix-instantiate nix-build nix-env"

usage() {
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

prefix=""
check_only=0
skip_verify=0
while (($# > 0)); do
    case "$1" in
    --prefix)
        if (($# < 2)); then
            echo "install-agent-tools.sh: --prefix needs a directory" >&2
            exit 2
        fi
        prefix=$2
        shift 2
        ;;
    --prefix=*)
        prefix=${1#*=}
        shift
        ;;
    --check)
        check_only=1
        shift
        ;;
    --skip-verify)
        skip_verify=1
        shift
        ;;
    --version)
        echo "install-agent-tools.sh 1.0.0"
        exit 0
        ;;
    -h | --help)
        usage
        exit 0
        ;;
    *)
        echo "install-agent-tools.sh: unknown argument: $1" >&2
        usage >&2
        exit 2
        ;;
    esac
done

if [[ -z $prefix ]]; then
    if [[ $(id -u) -eq 0 ]]; then
        prefix=/usr/local
    else
        prefix="${HOME}/.local"
    fi
fi
mkdir -p "${prefix}/bin"
bindir="$(cd "${prefix}/bin" && pwd)"
export PATH="${bindir}:${PATH}"

arch_name() {
    case "$(uname -m)" in
    x86_64 | amd64)
        echo "x86_64"
        ;;
    aarch64 | arm64)
        echo "aarch64"
        ;;
    *)
        echo "unsupported architecture: $(uname -m)" >&2
        return 1
        ;;
    esac
}

nix_portable_sha() {
    if [[ -n $NIX_PORTABLE_SHA256 ]]; then
        echo "${NIX_PORTABLE_SHA256}"
        return 0
    fi
    case "$(arch_name)" in
    x86_64)
        echo "b409c55904c909ac3aeda3fb1253319f86a89ddd1ba31a5dec33d4a06414c72a"
        ;;
    aarch64)
        echo "af41d8defdb9fa17ee361220ee05a0c758d3e6231384a3f969a314f9133744ea"
        ;;
    esac
}

install_ctx7() {
    if command -v ctx7 >/dev/null 2>&1 && [[ "$(ctx7 --version 2>/dev/null)" == "${CTX7_VERSION}" ]]; then
        echo "ctx7: already installed (${CTX7_VERSION})"
        return 0
    fi
    if ((check_only)); then
        echo "ctx7: MISSING (want ${CTX7_VERSION})" >&2
        return 1
    fi
    if ! command -v npm >/dev/null 2>&1; then
        echo "ctx7: npm is required to install ctx7" >&2
        return 1
    fi
    npm install -g --prefix "${prefix}" --no-audit --no-fund "ctx7@${CTX7_VERSION}"
    echo "ctx7: installed ${CTX7_VERSION} (npm install -g --prefix ${prefix} ctx7@${CTX7_VERSION})"
}

install_nix_wrappers() {
    local name bin
    # shellcheck disable=SC2016 # written literally into the wrapper script
    local w_tmp='tmp_dir="${PROOT_TMP_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/nix-portable/tmp}"'
    # shellcheck disable=SC2016 # written literally into the wrapper script
    local w_mkdir='mkdir -p "$tmp_dir"'
    # shellcheck disable=SC2016 # written literally into the wrapper script
    local w_export='export PROOT_TMP_DIR="$tmp_dir"'
    for name in ${NIX_WRAPPERS}; do
        bin="${bindir}/${name}"
        {
            printf '%s\n' '#!/usr/bin/env bash'
            printf '%s\n' "# Wrapper around nix-portable so \`${name}\` works on PATH."
            printf '%s\n' "# proot needs a tmp dir on an exec-capable filesystem; the container's /tmp is"
            printf '%s\n' '# mounted noexec, so use a directory under the user cache dir.'
            printf '%s\n' 'set -euo pipefail'
            printf '%s\n' "${w_tmp}" "${w_mkdir}" "${w_export}"
            printf 'exec "%s/nix-portable" %s "$@"\n' "${bindir}" "${name}"
        } >"${bin}"
        chmod 0755 "${bin}"
    done
}

install_nix_portable() {
    local bin="${bindir}/nix-portable"
    local arch sha url
    arch="$(arch_name)"
    sha="$(nix_portable_sha)"
    if [[ -x ${bin} ]] && [[ "$(sha256sum "${bin}" | awk '{print $1}')" == "${sha}" ]]; then
        echo "nix-portable: already installed (${NIX_PORTABLE_VERSION}, ${arch})"
    else
        if ((check_only)); then
            echo "nix-portable: MISSING (want ${NIX_PORTABLE_VERSION}, ${arch})" >&2
            return 1
        fi
        if ! command -v curl >/dev/null 2>&1; then
            echo "nix-portable: curl is required to download nix-portable" >&2
            return 1
        fi
        url="https://github.com/DavHau/nix-portable/releases/download/${NIX_PORTABLE_VERSION}/nix-portable-${arch}"
        curl -fsSL -o "${bin}.tmp" "${url}"
        if ! printf '%s  %s\n' "${sha}" "${bin}.tmp" | sha256sum -c -; then
            rm -f "${bin}.tmp"
            echo "nix-portable: checksum mismatch for ${url}" >&2
            return 1
        fi
        mv "${bin}.tmp" "${bin}"
        chmod 0755 "${bin}"
        echo "nix-portable: installed ${NIX_PORTABLE_VERSION} (${arch}) from ${url}"
    fi
    install_nix_wrappers
    echo "nix wrappers: ${bindir}/{${NIX_WRAPPERS// /,}}"
}

verify_ctx7() {
    if command -v ctx7 >/dev/null 2>&1; then
        echo "ctx7 $(ctx7 --version)"
        return 0
    fi
    echo "ctx7 MISSING" >&2
    return 1
}

verify_nix() {
    if command -v nix >/dev/null 2>&1; then
        nix --version
        return 0
    fi
    echo "nix MISSING" >&2
    return 1
}

status=0
install_ctx7 || status=1
install_nix_portable || status=1

if ((check_only || skip_verify)); then
    if ((check_only)); then
        verify_ctx7 || status=1
        if command -v nix >/dev/null 2>&1; then
            echo "nix wrapper present: $(command -v nix)"
        else
            echo "nix MISSING" >&2
            status=1
        fi
    fi
else
    verify_ctx7 || status=1
    verify_nix || status=1
fi

if ((status != 0)); then
    echo "install-agent-tools.sh: one or more tools are missing or failed" >&2
    exit 1
fi
echo "install-agent-tools.sh: OK (${bindir})"
