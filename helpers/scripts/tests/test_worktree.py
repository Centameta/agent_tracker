"""Offline tests for helpers/scripts/worktree.sh (per-agent worktree isolation)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "worktree.sh"
AUTHOR = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]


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


def _try_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )


def _commit(repo: Path, message: str, *paths: str) -> str:
    _git(repo, "add", *paths)
    _git(repo, *AUTHOR, "commit", "-m", message, "--quiet")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "shared.txt").write_text("shared line\n")
    _git(repo, "add", "shared.txt")
    _git(repo, *AUTHOR, "commit", "-m", "base", "--quiet")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)
    # Another task's in-progress branch: a new task worktree must not start here.
    _git(repo, "switch", "-c", "other")
    (repo / "other.txt").write_text("other work\n")
    _git(repo, "add", "other.txt")
    _git(repo, *AUTHOR, "commit", "-m", "other task", "--quiet")
    _git(repo, "switch", "main")
    return repo, base_sha


def test_create_makes_worktree_on_task_branch_from_origin_main(repo):
    repo, base_sha = repo
    res = _run("create", str(repo), "default", "t_abc", "my-slug")
    assert res.returncode == 0, res.stderr
    wt = repo / ".worktrees" / "default" / "t_abc"
    assert wt.is_dir()
    assert f"created worktree: {wt} (branch: task/t_abc-my-slug, base: origin/main" in res.stdout
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "task/t_abc-my-slug"
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == base_sha
    # The shared checkout stays clean: .worktrees/ is ignored, no tracking set.
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    assert _try_git(repo, "config", "--get", "branch.task/t_abc-my-slug.remote").returncode == 1


def test_create_refuses_second_worktree_for_same_agent(repo):
    repo, _ = repo
    assert _run("create", str(repo), "default", "t_one", "first").returncode == 0
    res = _run("create", str(repo), "default", "t_two", "second")
    assert res.returncode == 2
    assert "agent default already has a worktree" in res.stderr
    assert not (repo / ".worktrees" / "default" / "t_two").exists()
    assert _git(repo, "branch", "--list", "task/t_two-second").stdout.strip() == ""


def test_create_refuses_branch_checked_out_in_another_agent_worktree(repo):
    repo, _ = repo
    assert _run("create", str(repo), "director", "t_same", "slug").returncode == 0
    res = _run("create", str(repo), "default", "t_same", "slug")
    assert res.returncode == 2
    assert "already checked out at" in res.stderr
    assert not (repo / ".worktrees" / "default" / "t_same").exists()


def test_create_is_idempotent_for_same_agent_and_task(repo):
    repo, _ = repo
    assert _run("create", str(repo), "default", "t_one", "first").returncode == 0
    res = _run("create", str(repo), "default", "t_one", "first")
    assert res.returncode == 0, res.stderr
    assert "resumed worktree:" in res.stdout
    assert len(_git(repo, "worktree", "list", "--porcelain").stdout.split("worktree ")) == 3


def test_create_attaches_existing_unmerged_branch(repo):
    repo, _ = repo
    wt = repo / ".worktrees" / "director" / "t_move"
    assert _run("create", str(repo), "director", "t_move", "slug").returncode == 0
    (wt / "work.txt").write_text("wip\n")
    _git(wt, "add", "work.txt")
    _git(wt, *AUTHOR, "commit", "-m", "wip", "--quiet")
    tip = _git(wt, "rev-parse", "HEAD").stdout.strip()
    res = _run("remove", str(repo), "director", "t_move")
    assert res.returncode == 0, res.stderr
    assert "kept branch: task/t_move-slug" in res.stdout
    # Another agent can pick up the existing branch in its own worktree.
    res = _run("create", str(repo), "default", "t_move", "slug")
    assert res.returncode == 0, res.stderr
    assert "attached worktree:" in res.stdout and "existing" in res.stdout
    assert _git(repo / ".worktrees" / "default" / "t_move", "rev-parse", "HEAD").stdout.strip() == tip


def test_create_honours_explicit_base(repo):
    repo, _ = repo
    other_sha = _git(repo, "rev-parse", "other").stdout.strip()
    res = _run("create", str(repo), "default", "t_other", "from-other", "--base", "other")
    assert res.returncode == 0, res.stderr
    wt = repo / ".worktrees" / "default" / "t_other"
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == other_sha


def test_create_rejects_unknown_base_and_non_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, *AUTHOR, "commit", "-m", "base", "--quiet")
    res = _run("create", str(repo), "default", "t_bad", "slug", "--base", "nope")
    assert res.returncode == 2
    assert "base ref not found: nope" in res.stderr
    res = _run("create", str(tmp_path / "missing"), "default", "t_bad", "slug")
    assert res.returncode == 2
    assert "not a git repository" in res.stderr


def test_list_shows_agents_tasks_branches_and_dirty_counts(repo):
    repo, _ = repo
    assert _run("create", str(repo), "director", "t_a", "alpha").returncode == 0
    assert _run("create", str(repo), "default", "t_b", "beta").returncode == 0
    (repo / ".worktrees" / "default" / "t_b" / "wip.txt").write_text("dirty\n")
    res = _run("list", str(repo))
    assert res.returncode == 0, res.stderr
    lines = res.stdout.strip().splitlines()
    assert len(lines) == 2
    assert any(
        "agent=director task=t_a branch=task/t_a-alpha dirty=0" in line for line in lines
    ), lines
    assert any(
        "agent=default task=t_b branch=task/t_b-beta dirty=1" in line for line in lines
    ), lines
    res = _run("list", str(repo), "--agent", "default")
    assert res.stdout.strip().splitlines() == [
        line for line in lines if "agent=default" in line
    ]


def test_remove_refuses_dirty_worktree_then_force_removes_and_keeps_branch(repo):
    repo, _ = repo
    assert _run("create", str(repo), "default", "t_rm", "slug").returncode == 0
    wt = repo / ".worktrees" / "default" / "t_rm"
    (wt / "dirty.txt").write_text("uncommitted\n")
    res = _run("remove", str(repo), "default", "t_rm")
    assert res.returncode == 2
    assert "uncommitted path(s)" in res.stderr
    assert wt.is_dir()
    res = _run("remove", str(repo), "default", "t_rm", "--force")
    assert res.returncode == 0, res.stderr
    assert not wt.exists()
    assert "kept branch: task/t_rm-slug" in res.stdout
    assert _git(repo, "branch", "--list", "task/t_rm-slug").stdout.strip() != ""
    # Removing again is a clear error, not a silent no-op.
    res = _run("remove", str(repo), "default", "t_rm")
    assert res.returncode == 2
    assert "no worktree for agent default task t_rm" in res.stderr


def test_remove_delete_branch_keeps_unmerged_branch(repo):
    repo, _ = repo
    assert _run("create", str(repo), "default", "t_wip", "slug").returncode == 0
    wt = repo / ".worktrees" / "default" / "t_wip"
    (wt / "wip.txt").write_text("wip\n")
    _commit(wt, "wip", "wip.txt")
    res = _run("remove", str(repo), "default", "t_wip", "--delete-branch")
    assert res.returncode == 0, res.stderr
    assert not wt.exists()
    assert "kept branch: task/t_wip-slug (not merged into" in res.stdout
    assert _git(repo, "branch", "--list", "task/t_wip-slug").stdout.strip() != ""


def test_remove_delete_branch_deletes_merged_branch(repo):
    repo, _ = repo
    assert _run("create", str(repo), "default", "t_done", "slug").returncode == 0
    wt = repo / ".worktrees" / "default" / "t_done"
    (wt / "done.txt").write_text("done\n")
    tip = _commit(wt, "done", "done.txt")
    # Merge the PR and refresh origin/main as `git fetch` would.
    _git(repo, "merge", "--no-ff", "-m", "merge task/t_done-slug", "task/t_done-slug")
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD").stdout.strip())
    res = _run("remove", str(repo), "default", "t_done", "--delete-branch")
    assert res.returncode == 0, res.stderr
    assert "deleted branch: task/t_done-slug (merged into refs/remotes/origin/main)" in res.stdout
    assert _git(repo, "branch", "--list", "task/t_done-slug").stdout.strip() == ""
    assert _git(repo, "merge-base", "--is-ancestor", tip, "main").returncode == 0


def test_check_reports_single_owner_and_duplicate_violation(repo):
    repo, _ = repo
    assert _run("create", str(repo), "director", "t_chk", "slug").returncode == 0
    wt = repo / ".worktrees" / "director" / "t_chk"
    res = _run("check", str(repo), "task/t_chk-slug")
    assert res.returncode == 0, res.stderr
    assert f"is checked out in exactly one worktree: {wt}" in res.stdout
    res = _run("check", str(repo), "task/never-made")
    assert res.returncode == 0
    assert "not checked out in any worktree" in res.stdout
    # A forced duplicate checkout (git allows it) is reported as a violation.
    dup = repo / ".worktrees" / "rogue" / "t_chk"
    _git(repo, "worktree", "add", "--force", str(dup), "task/t_chk-slug")
    res = _run("check", str(repo), "task/t_chk-slug")
    assert res.returncode == 1
    assert "violation: branch task/t_chk-slug is checked out in 2 worktrees" in res.stderr


def test_two_agents_edit_same_file_in_separate_worktrees_without_collisions(repo):
    repo, base_sha = repo
    a = repo / ".worktrees" / "director" / "t_alpha"
    b = repo / ".worktrees" / "default" / "t_beta"
    assert _run("create", str(repo), "director", "t_alpha", "rules").returncode == 0
    assert _run("create", str(repo), "default", "t_beta", "docs").returncode == 0

    (a / "shared.txt").write_text("edited by director\n")
    (b / "shared.txt").write_text("edited by default\n")
    sha_a = _commit(a, "director edit", "shared.txt")
    sha_b = _commit(b, "default edit", "shared.txt")

    # Each worktree holds only its own edit; the shared checkout is untouched.
    assert (a / "shared.txt").read_text() == "edited by director\n"
    assert (b / "shared.txt").read_text() == "edited by default\n"
    assert (repo / "shared.txt").read_text() == "shared line\n"
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    docs_a = _git(a, "diff", "--name-only", base_sha, sha_a).stdout.split()
    docs_b = _git(b, "diff", "--name-only", base_sha, sha_b).stdout.split()
    assert docs_a == ["shared.txt"] and docs_b == ["shared.txt"]

    # Separate branches, each containing only its own commit.
    branch_a = _git(a, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    branch_b = _git(b, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    assert branch_a == "task/t_alpha-rules" and branch_b == "task/t_beta-docs"
    assert _git(a, "log", "--format=%H", f"{base_sha}..HEAD").stdout.split() == [sha_a]
    assert _git(b, "log", "--format=%H", f"{base_sha}..HEAD").stdout.split() == [sha_b]

    res = _run("list", str(repo))
    assert sorted(line.split(" ")[0] for line in res.stdout.strip().splitlines()) == [
        "agent=default",
        "agent=director",
    ]

    # Teardown: both worktrees removed, both branches kept for their PRs.
    for agent, task, branch in (
        ("director", "t_alpha", branch_a),
        ("default", "t_beta", branch_b),
    ):
        res = _run("remove", str(repo), agent, task)
        assert res.returncode == 0, res.stderr
        assert f"kept branch: {branch}" in res.stdout
    assert not a.exists() and not b.exists()
    assert _git(repo, "worktree", "list", "--porcelain").stdout.count("worktree ") == 1
