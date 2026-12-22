"""Offline tests for helpers/scripts/task_commit.sh (branch + checkpoint helper)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "task_commit.sh"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)
    # A second branch stands in for another task's in-progress work.
    _git(repo, "switch", "-c", "other")
    (repo / "other.txt").write_text("other\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-m", "other task")
    return repo, base_sha


def test_start_branches_from_origin_main_not_current_head(repo):
    repo, base_sha = repo
    res = _run("start", str(repo), "t_abc", "my-slug")
    assert res.returncode == 0, res.stderr
    assert "created branch: task/t_abc-my-slug (base: origin/main" in res.stdout
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "task/t_abc-my-slug"
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == base_sha


def test_start_refuses_dirty_worktree_when_creating_branch(repo):
    repo, _ = repo
    (repo / "dirty.txt").write_text("uncommitted\n")
    res = _run("start", str(repo), "t_dirty", "dirty-slug")
    assert res.returncode == 2
    assert "refusing to create task/t_dirty-dirty-slug from a dirty worktree" in res.stderr
    branches = _git(repo, "branch", "--list", "task/t_dirty-dirty-slug").stdout
    assert branches == ""


def test_start_honours_explicit_base(repo):
    repo, _ = repo
    other_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    res = _run("start", str(repo), "t_other", "from-other", "--base", "other")
    assert res.returncode == 0, res.stderr
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == other_sha


def test_start_resumes_existing_branch_even_when_dirty(repo):
    repo, _ = repo
    assert _run("start", str(repo), "t_resume", "slug").returncode == 0
    (repo / "wip.txt").write_text("work in progress\n")
    res = _run("start", str(repo), "t_resume", "slug")
    assert res.returncode == 0, res.stderr
    assert "resumed branch: task/t_resume-slug" in res.stdout


def test_push_refuses_main(repo):
    repo, _ = repo
    _git(repo, "switch", "main")
    res = _run("push", str(repo))
    assert res.returncode == 2
    assert "refusing to push directly from main" in res.stderr


def test_accepts_git_worktree(repo, tmp_path):
    repo, _ = repo
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-b", "task/t_wt-slug", str(wt), "main")
    assert (wt / ".git").is_file()
    res = _run("status", str(wt))
    assert res.returncode == 0, res.stderr
    assert "branch: task/t_wt-slug" in res.stdout
