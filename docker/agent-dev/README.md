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
| `gh`, `jq`, `git-lfs`, `tree`, `less`, `shellcheck` | pinned / distro | GitHub workflow and script work |
| `clang`, `libclang-dev`, `pkg-config`, `libssl-dev`, `build-essential` | distro | `-sys` crates and `bindgen` |
| `ngspice`, `libngspice0`, `gcc-arm-none-eabi`, `libnewlib-arm-none-eabi`, `device-tree-compiler` | distro | labwired CI test dependencies |
| `wasm-pack` | 0.13.1 | labwired browser build (the version CI pins) |
| `wasm-opt` (Binaryen) | 134 | wasm release optimization |
| `trunk` | 0.22.2 | nixy-edge dashboard build |
| PyYAML, pytest | 6.0.5, 9.2.0 | CI scripts, installed into the Hermes venv |
| MkDocs Material + mermaid2 | 9.8.3, 1.2.3 | labwired docs, isolated in `/opt/docs-venv` |

Not included: the Espressif `esp` rustup channel (only needed for the Xtensa
firmware crates in `labwired`; install `espup` inside the container if a task
touches them) and `nix` (`nixy-edge` CI runs its checks through `nix develop`,
but every check is plain `cargo`/`trunk` and runs directly with the toolchains
above).

## Build

From the repository root:

```sh
docker build -f docker/agent-dev/Dockerfile \
  -t centameta-agent-dev:local .
```

Override `BASE_IMAGE` to match the tag the compose service already runs, for
example `--build-arg BASE_IMAGE=nousresearch/hermes-agent:stable`.

With Compose, replace the service's inline build section with:

```yaml
services:
  hermes:
    build:
      context: /path/to/agent_tracker
      dockerfile: docker/agent-dev/Dockerfile
      args:
        BASE_IMAGE: nousresearch/hermes-agent:latest
```

Then `docker compose up -d --build`.

## Verifying after a rebuild

```sh
docker compose exec hermes sh -lc '
  cargo --version && rustc --version && rustup show &&
  gh --version && jq --version && wasm-pack --version &&
  trunk --version && wasm-opt --version &&
  python3 -c "import yaml, pytest" && mkdocs --version'
```

Each repository picks its own Rust toolchain from its `rust-toolchain.toml`;
`rustup show` inside `/workspace/labwired` should report 1.95.0 and inside
`/workspace/nixy-edge` 1.98.1.
