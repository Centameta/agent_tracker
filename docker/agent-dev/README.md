# Agent development image

`Dockerfile` extends the Hermes Agent image with the toolchains the Centameta
repositories need. It only adds packages and binaries; the base image's
`ENTRYPOINT`, `CMD`, runtime user and s6 supervision are left untouched, so a
container built from it starts as the Hermes gateway exactly like the upstream
image.

## What is included

| Tool | Version | Why |
| --- | --- | --- |
| Rust toolchains | 1.95.0, 1.98.1 | `labwired/rust-toolchain.toml`, `nixy-edge/rust-toolchain.toml` |
| Rust targets | `thumbv6m-none-eabi`, `thumbv7m-none-eabi`, `thumbv7em-none-eabi`, `thumbv7em-none-eabihf`, `thumbv8m.main-none-eabi`, `riscv32i-unknown-none-elf`, `riscv32im-unknown-none-elf`, `riscv32imc-unknown-none-elf`, `wasm32-unknown-unknown` | CI cross-compilation in both Rust repos |
| rustfmt, clippy | per toolchain | `cargo fmt` / `cargo clippy` gates |
| `gh`, `jq`, `git-lfs`, `tree`, `less`, `shellcheck`, `sqlite3`, `git-delta` | pinned / distro | GitHub workflow and script work, read-only DB queries, readable diffs |
| `rsync`, `unzip`, `zip`, `lsof` | distro | file transfer, archives, and process diagnostics |
| `ast-grep` | 0.51.3 | structural code search; native binary installed by its npm postinstall |
| `shfmt`, `yq`, `actionlint`, `cargo-nextest`, `sccache` | 3.15.0, 4.55.1, 1.7.12, 0.9.154, 0.21.0 | shell/YAML/workflow linting, faster Rust tests and cached builds |
| `pre-commit` | 4.7.0 | git hooks across active repos |
| `betterleaks` | 1.10.1 | repository secret scanning |
| Hermes Python, Node.js, `uv` | inherited from the pinned Hermes base | gateway and developer tooling |
| `wasm-bindgen` | 0.2.130 | CLI for matching lockfiles; labwired currently needs 0.2.121 |
| `ctx7` (Context7 CLI) | 0.13.6 | current library docs without an MCP server (`ctx7 search` / `ctx7 docs`) |
| `nix` (nix-portable) | v012 (Nix 2.20.6) | `nix develop` / flake checks for `nixy-edge` without root; store downloads into `$HOME/.nix-portable` on first use |
| `bash-language-server`, `yaml-language-server` | 5.8.1, 2.0.0 | LSPs for shell/YAML editing |
| `clang`, `libclang-dev`, `pkg-config`, `libssl-dev`, `build-essential` | distro | `-sys` crates and `bindgen` |
| `ngspice`, `libngspice0`, `gcc-arm-none-eabi`, `libnewlib-arm-none-eabi`, `device-tree-compiler` | distro | labwired CI test dependencies |
| `wasm-pack` | 0.13.1 | labwired browser build (the version CI pins) |
| `wasm-opt` (Binaryen) | 134 | wasm release optimization |
| `trunk` | 0.22.2 | nixy-edge dashboard build |
| PyYAML, pytest | 6.0.5, 9.2.0 | CI scripts, installed with pre-commit in `/opt/dev-venv` |
| MkDocs Material + mermaid2 | 9.8.3, 1.2.3 | labwired docs, isolated in `/opt/docs-venv` |

Not included: the Espressif `esp` rustup channel (only needed for the Xtensa
firmware crates in `labwired`; install `espup` inside the container if a task
touches them). `nix` is included as nix-portable (proot runtime, no root or
`/nix` needed); its store downloads into `$HOME/.nix-portable` on first `nix`
use. `ci_local.sh` still runs the `nixy-edge` checks without nix when needed.

Use `dev-python -m pytest` inside the image for the pinned development tools.
`python3` still uses Hermes's own environment, which the overlay does not modify.

## Build

From the repository root:

```sh
docker build -f docker/agent-dev/Dockerfile \
  -t centameta-agent-dev:local .
```

The default base digest matches Compose. To test an upgrade, pass
`--build-arg BASE_IMAGE=<image@digest>` and use the same digest for
`HERMES_BASE_IMAGE` in Compose. Keep both defaults in sync when promoting it.

For Compose, use the [portable Hermes deployment](../hermes/README.md).
It builds this Dockerfile and refreshes the persistent dependency selection
before starting the gateway.

## Verifying after a rebuild

`verify-tools.sh` checks every tool listed above, prints one line per tool with
its version, and exits non-zero naming anything missing or broken.

Inside the running container (from a checkout at `/workspace/agent_tracker`):

```sh
docker compose exec hermes bash /workspace/agent_tracker/docker/agent-dev/verify-tools.sh
```

Or directly on any host with the same tools installed, from the repository
root:

```sh
bash docker/agent-dev/verify-tools.sh
```

Each repository picks its own Rust toolchain from its `rust-toolchain.toml`;
`rustup show` inside `/workspace/labwired` should report 1.95.0 and inside
`/workspace/nixy-edge` 1.98.1.
