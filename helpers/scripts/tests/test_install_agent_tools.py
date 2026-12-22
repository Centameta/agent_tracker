"""Offline tests for helpers/scripts/install-agent-tools.sh."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "install-agent-tools.sh"
WRAPPERS = ("nix", "nix-shell", "nix-instantiate", "nix-build", "nix-env")


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
    )


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    env.update(extra)
    return env


def test_version():
    res = _run(["--version"], _env(Path("/tmp")))
    assert res.returncode == 0
    assert "install-agent-tools.sh 1.0.0" in res.stdout


def test_help_mentions_flags():
    res = _run(["--help"], _env(Path("/tmp")))
    assert res.returncode == 0
    for flag in ("--prefix", "--check", "--skip-verify"):
        assert flag in res.stdout


def test_check_reports_missing_tools(tmp_path):
    prefix = tmp_path / "prefix"
    res = _run(["--prefix", str(prefix), "--check"], _env(tmp_path))
    assert res.returncode == 1
    assert "ctx7: MISSING" in res.stderr
    assert "nix-portable: MISSING" in res.stderr


def test_skip_verify_installs_wrappers_for_pinned_binary(tmp_path):
    prefix = tmp_path / "prefix"
    bindir = prefix / "bin"
    bindir.mkdir(parents=True)

    fake_ctx7 = bindir / "ctx7"
    fake_ctx7.write_text("#!/usr/bin/env bash\necho 0.13.6\n")
    fake_ctx7.chmod(0o755)

    fake_nix_portable = bindir / "nix-portable"
    fake_nix_portable.write_bytes(b"#!/usr/bin/env bash\nexit 0\n")
    fake_nix_portable.chmod(0o755)
    sha = hashlib.sha256(fake_nix_portable.read_bytes()).hexdigest()

    res = _run(
        ["--prefix", str(prefix), "--skip-verify"],
        _env(tmp_path, NIX_PORTABLE_SHA256=sha),
    )
    assert res.returncode == 0, res.stderr
    assert "ctx7: already installed" in res.stdout
    assert "nix-portable: already installed" in res.stdout

    for name in WRAPPERS:
        wrapper = bindir / name
        assert wrapper.is_file()
        assert os.access(wrapper, os.X_OK)
        text = wrapper.read_text()
        assert f'exec "{bindir}/nix-portable" {name} "$@"' in text
        assert "PROOT_TMP_DIR" in text
