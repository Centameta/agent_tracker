#!/usr/bin/env python3
"""Version and release helper for the four Centameta repositories.

Implements docs/RELEASE_PROTOCOL.md:

  detect     show repo identity, version source, current version, latest tag
  check      validate version source, changelog structure, and release tags
  bump       compute (dry-run) or apply a SemVer bump + changelog promotion
  changelog  add an Unreleased changelog entry (dry-run unless --apply)
  tag        check (dry-run) or create the annotated vX.Y.Z tag locally
  order      print the cross-repo release order for changed repos
  audit      run check across every Centameta repo under a workspace

Every mutating command is a dry-run unless --apply is passed. The helper never
commits, pushes, creates a remote tag, or publishes a release.

Usage:
  release.py [--repo PATH] detect
  release.py [--repo PATH] check [--json] [--remote]
  release.py [--repo PATH] bump <major|minor|patch|X.Y.Z> [--apply]
                               [--date YYYY-MM-DD] [--allow-empty]
  release.py [--repo PATH] changelog add --type added|changed|deprecated|removed|fixed|security
                               --entry TEXT [--apply]
  release.py [--repo PATH] tag [--apply] [--offline] [--allow-branch]
  release.py order [--changed repo1,repo2] [--workspace DIR]
  release.py audit [--workspace DIR] [--json]

Exit codes: 0 ok, 1 validation failure / not ready, 2 usage or precondition.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import difflib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

GITHUB_ORG = "Centameta"
EXIT_OK = 0
EXIT_INVALID = 1
EXIT_USAGE = 2

SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<pre>(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
HEADING_RE = re.compile(r"^## \[(?P<label>[^\]]+)\](?: - (?P<date>\d{4}-\d{2}-\d{2}))?\s*$")
LINK_REF_RE = re.compile(r"^\[(?P<label>[^\]]+)\]:\s*(?P<url>\S+)\s*$")
SUBSECTION_RE = re.compile(r"^### (?P<name>.+?)\s*$")
COMPARE_RE = re.compile(r"/compare/v(?P<version>[^/\s]+)\.\.\.HEAD$")

CHANGELOG_CATEGORIES = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
CATEGORY_BY_LOWER = {name.lower(): name for name in CHANGELOG_CATEGORIES}


class ReleaseError(Exception):
    """Precondition or usage error (exit code 2)."""


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str = ""

    @classmethod
    def parse(cls, text: str) -> "SemVer":
        m = SEMVER_RE.match(text.strip())
        if not m:
            raise ReleaseError(f"not a SemVer 2.0.0 version: {text!r}")
        pre = tuple(m.group("pre").split(".")) if m.group("pre") else ()
        return cls(
            int(m.group("major")),
            int(m.group("minor")),
            int(m.group("patch")),
            pre,
            m.group("build") or "",
        )

    def __str__(self) -> str:
        text = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            text += "-" + ".".join(self.prerelease)
        if self.build:
            text += "+" + self.build
        return text

    def _pre_key(self) -> tuple:
        if not self.prerelease:
            return (1, ())
        return (
            0,
            tuple(
                (0, int(part), "") if part.isdigit() else (1, 0, part)
                for part in self.prerelease
            ),
        )

    def key(self) -> tuple:
        return (self.major, self.minor, self.patch, self._pre_key())

    def __lt__(self, other: "SemVer") -> bool:
        return self.key() < other.key()

    def __le__(self, other: "SemVer") -> bool:
        return self.key() <= other.key()

    def __gt__(self, other: "SemVer") -> bool:
        return self.key() > other.key()

    def __ge__(self, other: "SemVer") -> bool:
        return self.key() >= other.key()


def try_parse_semver(text: str) -> SemVer | None:
    try:
        return SemVer.parse(text)
    except ReleaseError:
        return None


def next_version(current: SemVer, target: str) -> SemVer:
    if target in ("major", "minor", "patch"):
        if current.prerelease:
            raise ReleaseError(
                f"current version {current} has a prerelease suffix; pass an explicit target version"
            )
        if target == "major":
            return SemVer(current.major + 1, 0, 0)
        if target == "minor":
            return SemVer(current.major, current.minor + 1, 0)
        return SemVer(current.major, current.minor, current.patch + 1)
    return SemVer.parse(target)


@dataclass(frozen=True)
class RepoSpec:
    name: str
    kind: str  # "version-file" | "cargo-workspace"
    version_path: str
    changelog: str
    layer: int
    depends_on: tuple[str, ...]
    note: str


REPOS: dict[str, RepoSpec] = {
    "agent_tracker": RepoSpec(
        name="agent_tracker",
        kind="version-file",
        version_path="VERSION",
        changelog="CHANGELOG.md",
        layer=0,
        depends_on=(),
        note="Independent tooling/control plane; release first only when shared release tooling changes.",
    ),
    "labwired": RepoSpec(
        name="labwired",
        kind="cargo-workspace",
        version_path="Cargo.toml",
        changelog="CHANGELOG.md",
        layer=1,
        depends_on=(),
        note="Base simulator (upstream fork); no Centameta-internal dependency.",
    ),
    "nixy-edge": RepoSpec(
        name="nixy-edge",
        kind="cargo-workspace",
        version_path="Cargo.toml",
        changelog="CHANGELOG.md",
        layer=2,
        depends_on=("labwired",),
        note="Vendors labwired at third_party/labwired and records its crate versions in Cargo.lock.",
    ),
    "centameta.com": RepoSpec(
        name="centameta.com",
        kind="version-file",
        version_path="VERSION",
        changelog="CHANGELOG.md",
        layer=3,
        depends_on=("labwired", "nixy-edge"),
        note="Documents/links nixy-edge and labwired; playground contracts align with both.",
    ),
}


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def git_tags(repo: Path) -> list[str]:
    res = git(repo, "tag", "-l")
    if res.returncode != 0:
        return []
    return sorted(tag for tag in res.stdout.splitlines() if tag.strip())


def tag_versions(tags: list[str]) -> tuple[dict[str, SemVer], list[str]]:
    """Split tags into valid vX.Y.Z release tags and malformed v-tags."""
    valid: dict[str, SemVer] = {}
    invalid: list[str] = []
    for tag in tags:
        if not tag.startswith("v"):
            continue  # non-release tags such as labwired firmware-demos-* are ignored
        parsed = try_parse_semver(tag[1:])
        if parsed is None:
            invalid.append(tag)
        else:
            valid[tag] = parsed
    return valid, invalid


# ---------------------------------------------------------------------------
# Version sources
# ---------------------------------------------------------------------------


def detect_spec(repo: Path) -> RepoSpec:
    name = repo.resolve().name
    if name in REPOS:
        return REPOS[name]
    cargo = repo / "Cargo.toml"
    if cargo.exists():
        try:
            read_cargo_workspace_version(cargo)
            return RepoSpec(
                name, "cargo-workspace", "Cargo.toml", "CHANGELOG.md", 99, (), "unregistered Cargo workspace"
            )
        except ReleaseError:
            pass
    if (repo / "VERSION").exists():
        return RepoSpec(name, "version-file", "VERSION", "CHANGELOG.md", 99, (), "unregistered version-file repo")
    raise ReleaseError(
        f"{repo}: cannot identify repo (no VERSION and no [workspace.package] version in Cargo.toml)"
    )


def read_version_file(path: Path) -> str:
    if not path.exists():
        raise ReleaseError(f"missing version file: {path}")
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise ReleaseError(f"version file is empty: {path}")
    return lines[0]


def _section_bounds(lines: list[str], header: str) -> tuple[int, int] | None:
    start = None
    for i, line in enumerate(lines):
        if line.strip() == header:
            start = i
            break
    if start is None:
        return None
    for j in range(start + 1, len(lines)):
        stripped = lines[j].strip()
        if stripped.startswith("[") and not stripped.startswith("[["):
            return start, j
    return start, len(lines)


def read_cargo_workspace_version(path: Path) -> tuple[str, int]:
    if not path.exists():
        raise ReleaseError(f"missing Cargo.toml: {path}")
    lines = path.read_text(encoding="utf-8").splitlines()
    bounds = _section_bounds(lines, "[workspace.package]")
    if bounds is None:
        raise ReleaseError(f"no [workspace.package] section in {path}")
    start, end = bounds
    for i in range(start + 1, end):
        m = re.match(r'^\s*version\s*=\s*"([^"]+)"\s*(?:#.*)?$', lines[i])
        if m:
            return m.group(1), i
    raise ReleaseError(f'no version = "..." key in [workspace.package] of {path}')


def read_version(repo: Path, spec: RepoSpec) -> str:
    path = repo / spec.version_path
    if spec.kind == "cargo-workspace":
        return read_cargo_workspace_version(path)[0]
    return read_version_file(path)


@dataclass(frozen=True)
class CargoMember:
    path: str
    name: str
    inherits_version: bool


def cargo_members(repo: Path, cargo_path: Path) -> list[CargoMember]:
    lines = cargo_path.read_text(encoding="utf-8").splitlines()
    bounds = _section_bounds(lines, "[workspace]")
    if bounds is None:
        return []
    start, end = bounds
    section = "\n".join(lines[start + 1 : end])
    m = re.search(r"(?ms)^\s*members\s*=\s*\[(.*?)\]", section)
    if not m:
        return []
    members: list[CargoMember] = []
    for entry in re.findall(r'"([^"]+)"', m.group(1)):
        if "*" in entry or "?" in entry:
            continue
        manifest = repo / entry / "Cargo.toml"
        if not manifest.exists():
            continue
        pkg_lines = manifest.read_text(encoding="utf-8").splitlines()
        pkg = _section_bounds(pkg_lines, "[package]")
        if pkg is None:
            continue
        name = ""
        inherits = False
        for i in range(pkg[0] + 1, pkg[1]):
            nm = re.match(r'^\s*name\s*=\s*"([^"]+)"', pkg_lines[i])
            if nm:
                name = nm.group(1)
            if re.match(r"^\s*version\.workspace\s*=\s*true\b", pkg_lines[i]):
                inherits = True
        if name:
            members.append(CargoMember(entry, name, inherits))
    return members


def _cargo_lock_blocks(text: str) -> list[tuple[int, int, str, str]]:
    lines = text.splitlines()
    blocks: list[tuple[int, int, str, str]] = []
    i = 0
    n = len(lines)
    while i < n:
        if lines[i].strip() == "[[package]]":
            j = i + 1
            while j < n and lines[j].strip() != "[[package]]":
                j += 1
            name = version = ""
            for k in range(i + 1, j):
                s = lines[k].strip()
                if s.startswith("name = "):
                    name = s.split("=", 1)[1].strip().strip('"')
                elif s.startswith("version = "):
                    version = s.split("=", 1)[1].strip().strip('"')
            blocks.append((i, j, name, version))
            i = j
        else:
            i += 1
    return blocks


def cargo_lock_versions(text: str) -> dict[str, str]:
    versions: dict[str, str] = {}
    for _start, _end, name, version in _cargo_lock_blocks(text):
        if name:
            versions.setdefault(name, version)
    return versions


def update_cargo_lock(text: str, member_names: set[str], old: str, new: str) -> tuple[str, int]:
    lines = text.splitlines()
    changed = 0
    for start, end, name, version in _cargo_lock_blocks(text):
        if name in member_names and version == old:
            for k in range(start + 1, end):
                if lines[k].strip().startswith("version = "):
                    lines[k] = f'version = "{new}"'
                    changed += 1
                    break
    return "\n".join(lines) + "\n", changed


# ---------------------------------------------------------------------------
# Changelog model
# ---------------------------------------------------------------------------


@dataclass
class Heading:
    label: str
    date: str | None
    line: int


@dataclass
class ChangelogDoc:
    lines: list[str]
    headings: list[Heading]
    link_refs: dict[str, tuple[int, str]]


def parse_changelog(text: str) -> ChangelogDoc:
    lines = text.splitlines()
    headings: list[Heading] = []
    link_refs: dict[str, tuple[int, str]] = {}
    for i, line in enumerate(lines):
        hm = HEADING_RE.match(line)
        if hm:
            headings.append(Heading(hm.group("label"), hm.group("date"), i))
            continue
        lm = LINK_REF_RE.match(line)
        if lm:
            link_refs.setdefault(lm.group("label"), (i, lm.group("url")))
    return ChangelogDoc(lines, headings, link_refs)


def section_body_range(doc: ChangelogDoc, heading: Heading) -> tuple[int, int]:
    """Line range of a heading body, bounded by the next heading or link-ref block."""
    end = len(doc.lines)
    for other in doc.headings:
        if other.line > heading.line:
            end = min(end, other.line)
            break
    for idx, _url in doc.link_refs.values():
        if idx > heading.line:
            end = min(end, idx)
    return heading.line + 1, end


def _unreleased_heading(doc: ChangelogDoc) -> Heading | None:
    for heading in doc.headings:
        if heading.label == "Unreleased":
            return heading
    return None


def _unreleased_body(doc: ChangelogDoc) -> tuple[Heading | None, list[str]]:
    heading = _unreleased_heading(doc)
    if heading is None:
        return None, []
    start, end = section_body_range(doc, heading)
    return heading, doc.lines[start:end]


def _valid_date(text: str) -> bool:
    try:
        dt.date.fromisoformat(text)
    except ValueError:
        return False
    return True


def validate_changelog(text: str, expected_version: str, spec: RepoSpec) -> tuple[list[str], list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []
    doc = parse_changelog(text)
    if not doc.lines or doc.lines[0].strip() != "# Changelog":
        errors.append(f"{spec.changelog} must start with '# Changelog'")
    if not doc.headings:
        errors.append(f"{spec.changelog} has no '## [version]' headings")
        return errors, warnings, info
    labels = [h.label for h in doc.headings]
    if "Unreleased" not in labels:
        errors.append(f"{spec.changelog} is missing the '## [Unreleased]' section")
    elif labels[0] != "Unreleased":
        errors.append("'## [Unreleased]' must be the first release heading")

    released = [h for h in doc.headings if h.label != "Unreleased"]
    seen: set[str] = set()
    prev: SemVer | None = None
    for heading in released:
        if heading.label in seen:
            errors.append(f"duplicate changelog heading [{heading.label}]")
            continue
        seen.add(heading.label)
        parsed = try_parse_semver(heading.label)
        if parsed is None:
            errors.append(f"changelog heading [{heading.label}] is not a SemVer 2.0.0 version")
            continue
        if heading.date is None:
            errors.append(f"changelog heading [{heading.label}] has no '- YYYY-MM-DD' date")
        elif not _valid_date(heading.date):
            errors.append(f"changelog heading [{heading.label}] has invalid date {heading.date!r}")
        if prev is not None and not parsed < prev:
            errors.append(f"changelog versions must be newest-first: [{heading.label}] appears after [{prev}]")
        prev = parsed

    if expected_version not in seen:
        errors.append(f"{spec.changelog} has no dated section for the current version {expected_version}")

    heading, body = _unreleased_body(doc)
    if heading is not None:
        category: str | None = None
        for line in body:
            stripped = line.strip()
            if not stripped:
                continue
            sm = SUBSECTION_RE.match(line)
            if sm:
                category = sm.group("name").strip()
                if category not in CHANGELOG_CATEGORIES:
                    warnings.append(f"[Unreleased] uses non-standard category '### {category}'")
                continue
            if category is None:
                warnings.append("[Unreleased] has content outside a '### <Category>' heading")
                category = "?"

    if not doc.link_refs:
        warnings.append(
            f"{spec.changelog} has no link references (legacy format); bump --apply adds them for new releases"
        )
    else:
        if "Unreleased" not in doc.link_refs:
            warnings.append(f"{spec.changelog} has no [Unreleased] compare link reference")
        else:
            url = doc.link_refs["Unreleased"][1]
            cm = COMPARE_RE.search(url)
            expected_base = released[0].label if released else expected_version
            if cm is None:
                warnings.append("[Unreleased] link reference is not a /compare/vX.Y.Z...HEAD URL")
            elif cm.group("version") != expected_base:
                errors.append(
                    f"[Unreleased] compare link points at v{cm.group('version')}, expected v{expected_base}"
                )
        for heading in released:
            if heading.label not in doc.link_refs:
                warnings.append(f"missing link reference [{heading.label}]: ...")
    return errors, warnings, info


def promote_changelog(text: str, version: str, date: str, spec: RepoSpec) -> str:
    doc = parse_changelog(text)
    heading, _body = _unreleased_body(doc)
    if heading is None:
        raise ReleaseError(f"{spec.changelog}: no '## [Unreleased]' section to promote")
    start, end = section_body_range(doc, heading)
    body = list(doc.lines[start:end])
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    tail = doc.lines[end:]
    while tail and not tail[0].strip():
        tail.pop(0)
    new_lines = doc.lines[: heading.line + 1] + ["", f"## [{version}] - {date}", ""]
    if body:
        new_lines += body + [""]
    new_lines += tail
    new_lines = _update_link_refs(new_lines, version, spec)
    return "\n".join(new_lines).rstrip("\n") + "\n"


def _update_link_refs(lines: list[str], version: str, spec: RepoSpec) -> list[str]:
    existing = {
        m.group("label")
        for line in lines
        if (m := LINK_REF_RE.match(line)) is not None
    }
    unreleased_idx = None
    unreleased_url = None
    for i, line in enumerate(lines):
        m = LINK_REF_RE.match(line)
        if m and m.group("label") == "Unreleased":
            unreleased_idx, unreleased_url = i, m.group("url")
            break
    base = f"https://github.com/{GITHUB_ORG}/{spec.name}"
    if unreleased_url and "/compare/" in unreleased_url:
        base = unreleased_url.split("/compare/")[0]
    new_unreleased = f"[Unreleased]: {base}/compare/v{version}...HEAD"
    new_ref = f"[{version}]: {base}/releases/tag/v{version}"
    if unreleased_idx is not None:
        if version in existing:
            return lines[:unreleased_idx] + [new_unreleased] + lines[unreleased_idx + 1 :]
        return lines[:unreleased_idx] + [new_unreleased, new_ref] + lines[unreleased_idx + 1 :]
    if version in existing:
        return lines
    out = list(lines)
    while out and not out[-1].strip():
        out.pop()
    return out + ["", new_unreleased, new_ref]


def add_changelog_entry(text: str, category: str, entry: str, spec: RepoSpec) -> str:
    doc = parse_changelog(text)
    heading, _body = _unreleased_body(doc)
    if heading is None:
        raise ReleaseError(f"{spec.changelog}: no '## [Unreleased]' section")
    start, end = section_body_range(doc, heading)
    lines = list(doc.lines)
    subs: list[tuple[str, int]] = []
    for i in range(start, end):
        sm = SUBSECTION_RE.match(lines[i])
        if sm:
            subs.append((sm.group("name").strip(), i))
    bullet = f"- {entry.strip()}"

    for pos, (name, idx) in enumerate(subs):
        if name != category:
            continue
        sub_end = subs[pos + 1][1] if pos + 1 < len(subs) else end
        insert_at = sub_end
        while insert_at > idx + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        if insert_at == idx + 1:
            lines[insert_at:insert_at] = ["", bullet]
            if insert_at + 2 < len(lines) and lines[insert_at + 2].startswith("###"):
                lines.insert(insert_at + 2, "")
        else:
            lines.insert(insert_at, bullet)
        return "\n".join(lines).rstrip("\n") + "\n"

    rank = CHANGELOG_CATEGORIES.index(category)
    insert_at = None
    for name, idx in subs:
        if name in CHANGELOG_CATEGORIES and CHANGELOG_CATEGORIES.index(name) > rank:
            insert_at = idx
            break
    if insert_at is not None:
        lines[insert_at:insert_at] = [f"### {category}", "", bullet, ""]
    else:
        insert_at = end
        while insert_at > start and not lines[insert_at - 1].strip():
            insert_at -= 1
        lines[insert_at:insert_at] = ["", f"### {category}", "", bullet]
    return "\n".join(lines).rstrip("\n") + "\n"


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    repo: str
    path: str
    kind: str
    version: str | None
    source: str
    latest_tag: str | None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def check_repo(repo: Path, spec: RepoSpec, *, remote: bool = False) -> CheckResult:
    res = CheckResult(
        repo=spec.name,
        path=str(repo),
        kind=spec.kind,
        version=None,
        source=spec.version_path,
        latest_tag=None,
    )
    try:
        version_text = read_version(repo, spec)
    except ReleaseError as exc:
        res.errors.append(str(exc))
        return res
    res.version = version_text
    current = try_parse_semver(version_text)
    if current is None:
        res.errors.append(f"{spec.version_path}: version {version_text!r} is not SemVer 2.0.0")
        return res

    changelog_path = repo / spec.changelog
    changelog_labels: set[str] = set()
    if not changelog_path.exists():
        res.errors.append(f"missing changelog: {spec.changelog}")
    else:
        changelog_text = changelog_path.read_text(encoding="utf-8")
        changelog_labels = {h.label for h in parse_changelog(changelog_text).headings}
        errs, warns, infos = validate_changelog(changelog_text, str(current), spec)
        res.errors.extend(errs)
        res.warnings.extend(warns)
        res.info.extend(infos)

    if spec.kind == "cargo-workspace":
        cargo_path = repo / spec.version_path
        members = cargo_members(repo, cargo_path)
        lock_path = repo / "Cargo.lock"
        if members and lock_path.exists():
            lock_versions = cargo_lock_versions(lock_path.read_text(encoding="utf-8"))
            inheriting = [m for m in members if m.inherits_version]
            for member in inheriting:
                lock_version = lock_versions.get(member.name)
                if lock_version is None:
                    res.warnings.append(f"Cargo.lock has no entry for workspace member {member.name}")
                elif lock_version != str(current):
                    res.errors.append(
                        f"Cargo.lock lists {member.name} at {lock_version} but [workspace.package].version is "
                        f"{current}; refresh Cargo.lock with `cargo metadata --format-version 1 --no-deps >/dev/null`"
                    )
            independent = sorted(m.name for m in members if not m.inherits_version)
            if independent:
                shown = ", ".join(independent[:8]) + (" ..." if len(independent) > 8 else "")
                res.info.append(f"{len(independent)} member(s) keep independent versions: {shown}")

    tags = git_tags(repo)
    if remote:
        remote_res = git(repo, "ls-remote", "--tags", "origin")
        if remote_res.returncode == 0:
            for line in remote_res.stdout.splitlines():
                ref = line.split("\t")[-1].strip()
                if ref.startswith("refs/tags/") and not ref.endswith("^{}"):
                    tag = ref[len("refs/tags/") :]
                    if tag not in tags:
                        tags.append(tag)
        else:
            res.warnings.append("could not list remote tags (git ls-remote --tags origin failed)")

    valid_tags, invalid_tags = tag_versions(tags)
    for tag in invalid_tags:
        res.errors.append(f"tag {tag!r} is not a valid vMAJOR.MINOR.PATCH release tag")
    non_release = sorted(tag for tag in tags if not tag.startswith("v"))
    if non_release:
        res.info.append("non-release tags ignored: " + ", ".join(non_release))

    latest: tuple[str, SemVer] | None = None
    for tag, version in valid_tags.items():
        if latest is None or version > latest[1]:
            latest = (tag, version)
    if latest is not None:
        res.latest_tag = latest[0]
        if current < latest[1]:
            res.errors.append(f"version source {current} is behind latest release tag {latest[0]}")
        elif current > latest[1]:
            res.info.append(f"release prepared: {current} is ahead of latest tag {latest[0]}")
        else:
            res.info.append(f"at latest release tag {latest[0]}")
    else:
        res.info.append(f"no release tags yet; {current} is the prepared baseline")

    for tag, version in sorted(valid_tags.items()):
        if str(version) not in changelog_labels:
            res.errors.append(f"release tag {tag} has no dated changelog section [{version}]")
    return res


def format_check(res: CheckResult) -> str:
    lines = [
        f"{res.repo}: version {res.version or '?'} (source {res.source}), "
        f"latest tag: {res.latest_tag or 'none'}"
    ]
    for msg in res.info:
        lines.append(f"  info: {msg}")
    for msg in res.warnings:
        lines.append(f"  warn: {msg}")
    for msg in res.errors:
        lines.append(f"  error: {msg}")
    if res.ok:
        lines.append("  status: ok")
    else:
        lines.append(f"  status: FAILED ({len(res.errors)} error(s))")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Bump / changelog / tag plans
# ---------------------------------------------------------------------------


@dataclass
class FileEdit:
    path: Path
    rel: str
    old: str
    new: str

    def diff(self) -> str:
        return "".join(
            difflib.unified_diff(
                self.old.splitlines(keepends=True),
                self.new.splitlines(keepends=True),
                fromfile=f"a/{self.rel}",
                tofile=f"b/{self.rel}",
            )
        )


@dataclass
class BumpPlan:
    repo: str
    old_version: str
    new_version: str
    date: str
    edits: list[FileEdit]
    notes: list[str]


def plan_bump(repo: Path, spec: RepoSpec, target: str, *, date: str, allow_empty: bool) -> BumpPlan:
    old_text = read_version(repo, spec)
    current = SemVer.parse(old_text)
    new = next_version(current, target)
    if new <= current:
        raise ReleaseError(f"target version {new} must be greater than current version {current}")
    if new.build:
        raise ReleaseError("release versions must not carry build metadata")
    if f"v{new}" in git_tags(repo):
        raise ReleaseError(f"tag v{new} already exists in {repo}")

    changelog_path = repo / spec.changelog
    if not changelog_path.exists():
        raise ReleaseError(f"missing changelog: {changelog_path}")
    changelog_text = changelog_path.read_text(encoding="utf-8")
    doc = parse_changelog(changelog_text)
    if any(h.label == str(new) for h in doc.headings):
        raise ReleaseError(f"{spec.changelog} already has a [{new}] section")
    heading, body = _unreleased_body(doc)
    if heading is None:
        raise ReleaseError(f"{spec.changelog}: no '## [Unreleased]' section")
    if not any(line.strip() for line in body) and not allow_empty:
        raise ReleaseError(
            "the [Unreleased] changelog section is empty; nothing to release (pass --allow-empty to override)"
        )

    edits: list[FileEdit] = []
    notes: list[str] = []
    if spec.kind == "version-file":
        version_path = repo / spec.version_path
        old_version_text = version_path.read_text(encoding="utf-8")
        edits.append(FileEdit(version_path, spec.version_path, old_version_text, f"{new}\n"))
    else:
        cargo_path = repo / spec.version_path
        cargo_text = cargo_path.read_text(encoding="utf-8")
        _version, line_idx = read_cargo_workspace_version(cargo_path)
        cargo_lines = cargo_text.splitlines()
        cargo_lines[line_idx] = re.sub(
            r'(version\s*=\s*")[^"]+(")', rf"\g<1>{new}\g<2>", cargo_lines[line_idx]
        )
        edits.append(FileEdit(cargo_path, spec.version_path, cargo_text, "\n".join(cargo_lines) + "\n"))
        lock_path = repo / "Cargo.lock"
        if lock_path.exists():
            members = cargo_members(repo, cargo_path)
            inheriting = {m.name for m in members if m.inherits_version}
            lock_text = lock_path.read_text(encoding="utf-8")
            new_lock, changed = update_cargo_lock(lock_text, inheriting, str(current), str(new))
            if changed:
                edits.append(FileEdit(lock_path, "Cargo.lock", lock_text, new_lock))
                notes.append(f"Cargo.lock: updated {changed} workspace-member package version(s)")
            else:
                notes.append("Cargo.lock: no workspace-member entries matched the current version; verify manually")

    new_changelog = promote_changelog(changelog_text, str(new), date, spec)
    edits.append(FileEdit(changelog_path, spec.changelog, changelog_text, new_changelog))
    return BumpPlan(spec.name, str(current), str(new), date, edits, notes)


def apply_edits(edits: list[FileEdit]) -> None:
    for edit in edits:
        edit.path.write_text(edit.new, encoding="utf-8")


@dataclass
class TagPlan:
    repo: str
    tag: str
    version: str
    head: str
    branch: str
    dirty: bool
    remote_exists: bool | None
    blockers: list[str]
    warnings: list[str]
    notes: list[str]


def plan_tag(repo: Path, spec: RepoSpec, *, offline: bool, allow_branch: bool) -> TagPlan:
    check = check_repo(repo, spec, remote=False)
    head = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    dirty = bool(git(repo, "status", "--porcelain").stdout.strip())
    version = check.version or ""
    tag = f"v{version}"
    blockers = list(check.errors)
    notes = list(check.info)
    warnings = list(check.warnings)
    if tag in git_tags(repo):
        blockers.append(f"tag {tag} already exists locally")
    if dirty:
        blockers.append("worktree has uncommitted changes; commit or stash before tagging")
    if branch != "main" and not allow_branch:
        blockers.append(f"HEAD is on branch {branch!r}, not 'main' (pass --allow-branch to override)")
    remote_exists: bool | None = None
    if not offline:
        rr = git(repo, "ls-remote", "--tags", "origin", f"refs/tags/{tag}")
        if rr.returncode == 0:
            remote_exists = bool(rr.stdout.strip())
            if remote_exists:
                blockers.append(f"tag {tag} already exists on origin")
        else:
            warnings.append("could not query origin tags; pass --offline to silence")
    return TagPlan(spec.name, tag, version, head, branch, dirty, remote_exists, blockers, warnings, notes)


# ---------------------------------------------------------------------------
# Cross-repo ordering / audit
# ---------------------------------------------------------------------------


def ordered_specs(changed: list[str] | None = None) -> list[RepoSpec]:
    if changed:
        unknown = [name for name in changed if name not in REPOS]
        if unknown:
            raise ReleaseError(
                "unknown repo(s): " + ", ".join(unknown) + " (known: " + ", ".join(REPOS) + ")"
            )
        specs = [REPOS[name] for name in changed]
    else:
        specs = list(REPOS.values())
    return sorted(specs, key=lambda s: (s.layer, s.name))


def coordination_notes(changed: set[str]) -> list[str]:
    notes: list[str] = []
    if "agent_tracker" in changed:
        notes.append(
            "agent_tracker is independent (no runtime dependency on the product repos); release it first "
            "only when shared release tooling or the protocol changed."
        )
    if "labwired" in changed and "nixy-edge" in changed:
        notes.append(
            "nixy-edge pins labwired at third_party/labwired: tag labwired first, then advance the subtree "
            "pin + Cargo.lock and record the labwired version in nixy-edge's changelog before releasing nixy-edge."
        )
    elif "labwired" in changed:
        notes.append(
            "labwired release alone: no other repo needs a release unless nixy-edge advances its "
            "third_party/labwired pin or centameta.com changes its compatibility statement."
        )
    if "nixy-edge" in changed and "centameta.com" in changed:
        notes.append(
            "centameta.com documents/links nixy-edge: update version references and playground contract "
            "notes before releasing centameta.com."
        )
    elif "nixy-edge" in changed:
        notes.append(
            "nixy-edge release alone: centameta.com needs a release only if its docs or playground contracts change."
        )
    if "labwired" in changed and "centameta.com" in changed and "nixy-edge" not in changed:
        notes.append(
            "centameta.com's playground contracts align with labwired engines: confirm the compatibility "
            "statement before releasing centameta.com."
        )
    return notes


def audit_workspace(workspace: Path, *, remote: bool = False) -> tuple[list[CheckResult], list[str]]:
    results: list[CheckResult] = []
    missing: list[str] = []
    for spec in ordered_specs():
        repo = workspace / spec.name
        if not repo.is_dir():
            missing.append(spec.name)
            continue
        results.append(check_repo(repo, spec, remote=remote))
    return results, missing


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release.py",
        description="Version and release helper for the four Centameta repositories (docs/RELEASE_PROTOCOL.md).",
        epilog="Mutating commands are dry-runs unless --apply is passed; the helper never commits, pushes, or publishes.",
    )
    parser.add_argument("--repo", default=".", help="repository path (default: current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("detect", help="show repo identity, version source, current version, latest tag")

    p_check = sub.add_parser("check", help="validate version source, changelog, and tags")
    p_check.add_argument("--json", action="store_true", help="emit JSON")
    p_check.add_argument("--remote", action="store_true", help="also inspect tags on origin (git ls-remote)")

    p_bump = sub.add_parser("bump", help="compute or apply a SemVer bump + changelog promotion")
    p_bump.add_argument("part", help="major | minor | patch | explicit X.Y.Z")
    p_bump.add_argument("--apply", action="store_true", help="write the files (default: dry run)")
    p_bump.add_argument("--date", default=None, help="release date YYYY-MM-DD (default: today, UTC)")
    p_bump.add_argument("--allow-empty", action="store_true", help="allow promoting an empty Unreleased section")

    p_cl = sub.add_parser("changelog", help="changelog maintenance")
    cl_sub = p_cl.add_subparsers(dest="cl_command", required=True)
    p_add = cl_sub.add_parser("add", help="add an entry under ## [Unreleased]")
    p_add.add_argument("--type", required=True, choices=sorted(CATEGORY_BY_LOWER), dest="category")
    p_add.add_argument("--entry", required=True, help="entry text (a leading '- ' is added automatically)")
    p_add.add_argument("--apply", action="store_true", help="write the file (default: dry run)")

    p_tag = sub.add_parser("tag", help="check readiness and print or create the annotated vX.Y.Z tag")
    p_tag.add_argument("--apply", action="store_true", help="create the local annotated tag (never pushes)")
    p_tag.add_argument("--offline", action="store_true", help="skip the origin tag check")
    p_tag.add_argument("--allow-branch", action="store_true", help="allow tagging from a branch other than main")

    p_order = sub.add_parser("order", help="print the cross-repo release order")
    p_order.add_argument("--changed", default="", help="comma-separated repos that changed (default: all)")
    p_order.add_argument("--workspace", default="/workspace", help="workspace root holding the repos")

    p_audit = sub.add_parser("audit", help="run check across all Centameta repos under a workspace")
    p_audit.add_argument("--workspace", default="/workspace", help="workspace root holding the repos")
    p_audit.add_argument("--json", action="store_true", help="emit JSON")
    p_audit.add_argument("--remote", action="store_true", help="also inspect tags on origin (git ls-remote)")
    return parser


def _resolve_date(value: str | None) -> str:
    if value is None:
        return dt.datetime.now(dt.timezone.utc).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", value) or not _valid_date(value):
        raise ReleaseError(f"--date must be YYYY-MM-DD, got {value!r}")
    return value


def _cmd_detect(repo: Path, spec: RepoSpec) -> int:
    version_text = read_version(repo, spec)
    parsed = SemVer.parse(version_text)
    tags = git_tags(repo)
    valid, _invalid = tag_versions(tags)
    latest = max(valid.items(), key=lambda kv: kv[1])[0] if valid else None
    print(f"repo: {spec.name}")
    print(f"path: {repo}")
    print(f"kind: {spec.kind}")
    print(f"version_source: {spec.version_path}")
    print(f"changelog: {spec.changelog}")
    print(f"version: {version_text}")
    print(f"latest_tag: {latest or 'none'}")
    print(
        "next: "
        f"patch={next_version(parsed, 'patch')} "
        f"minor={next_version(parsed, 'minor')} "
        f"major={next_version(parsed, 'major')}"
    )
    print(f"release_stage: {spec.layer}")
    print(f"depends_on: {', '.join(spec.depends_on) if spec.depends_on else 'none'}")
    print(f"note: {spec.note}")
    return EXIT_OK


def _cmd_check(repo: Path, spec: RepoSpec, args: argparse.Namespace) -> int:
    res = check_repo(repo, spec, remote=args.remote)
    if args.json:
        print(json.dumps(dataclasses.asdict(res) | {"ok": res.ok}, indent=2, sort_keys=True))
    else:
        print(format_check(res))
    return EXIT_OK if res.ok else EXIT_INVALID


def _cmd_bump(repo: Path, spec: RepoSpec, args: argparse.Namespace) -> int:
    date = _resolve_date(args.date)
    plan = plan_bump(repo, spec, args.part, date=date, allow_empty=args.allow_empty)
    mode = "apply" if args.apply else "dry-run"
    print(f"bump {mode}: {plan.repo} {plan.old_version} -> {plan.new_version} ({plan.date})")
    for note in plan.notes:
        print(f"  note: {note}")
    for edit in plan.edits:
        print(edit.diff().rstrip("\n"))
    if not args.apply:
        print("dry run: no files written (pass --apply to write)")
        return EXIT_OK
    apply_edits(plan.edits)
    print("updated: " + ", ".join(edit.rel for edit in plan.edits))
    print("next steps:")
    print("  1. review `git diff` and run the repo's local checks")
    print(f"  2. `release.py --repo {repo} check` must report status: ok")
    print("  3. commit, open a PR, merge per docs/INDEX.md §6.2")
    print(f"  4. on main: `release.py --repo {repo} tag --apply`, then `git push origin v{plan.new_version}`")
    return EXIT_OK


def _cmd_changelog(repo: Path, spec: RepoSpec, args: argparse.Namespace) -> int:
    changelog_path = repo / spec.changelog
    if not changelog_path.exists():
        raise ReleaseError(f"missing changelog: {changelog_path}")
    category = CATEGORY_BY_LOWER[args.category]
    old_text = changelog_path.read_text(encoding="utf-8")
    new_text = add_changelog_entry(old_text, category, args.entry, spec)
    edit = FileEdit(changelog_path, spec.changelog, old_text, new_text)
    mode = "apply" if args.apply else "dry-run"
    print(f"changelog add {mode}: {spec.name} ### {category}")
    print(edit.diff().rstrip("\n"))
    if not args.apply:
        print("dry run: no files written (pass --apply to write)")
        return EXIT_OK
    changelog_path.write_text(new_text, encoding="utf-8")
    print(f"updated: {spec.changelog}")
    return EXIT_OK


def _cmd_tag(repo: Path, spec: RepoSpec, args: argparse.Namespace) -> int:
    plan = plan_tag(repo, spec, offline=args.offline, allow_branch=args.allow_branch)
    print(f"tag check: {plan.repo} {plan.tag} -> HEAD {plan.head} (branch {plan.branch})")
    for note in plan.notes:
        print(f"  info: {note}")
    for warning in plan.warnings:
        print(f"  warn: {warning}")
    for blocker in plan.blockers:
        print(f"  blocker: {blocker}")
    command = f'git -C {repo} tag -a {plan.tag} -m "Release {plan.tag}"'
    if not args.apply:
        print(f"  would run: {command}")
        if plan.blockers:
            print(f"  dry run: NOT READY ({len(plan.blockers)} blocker(s)); no tag created")
            return EXIT_INVALID
        print("  dry run: ready to tag; no tag created (pass --apply to create it locally)")
        return EXIT_OK
    if plan.blockers:
        print(f"refused: {len(plan.blockers)} blocker(s); no tag created")
        return EXIT_USAGE
    res = git(repo, "tag", "-a", plan.tag, "-m", f"Release {plan.tag}")
    if res.returncode != 0:
        raise ReleaseError(f"git tag failed: {res.stderr.strip()}")
    created = git(repo, "tag", "-l", plan.tag).stdout.strip()
    if created != plan.tag:
        raise ReleaseError(f"tag {plan.tag} was not created")
    print(f"created local annotated tag {plan.tag} at HEAD {plan.head}")
    print(f"next step (approved action): git -C {repo} push origin {plan.tag}")
    return EXIT_OK


def _cmd_order(args: argparse.Namespace) -> int:
    changed = [name.strip() for name in args.changed.split(",") if name.strip()]
    workspace = Path(args.workspace)
    specs = ordered_specs(changed or None)
    print("Cross-repo release order (dependency-first):")
    for index, spec in enumerate(specs, start=1):
        repo = workspace / spec.name
        version_text = "?"
        if repo.is_dir():
            try:
                version_text = read_version(repo, spec)
            except ReleaseError:
                version_text = "?"
        deps = ", ".join(spec.depends_on) if spec.depends_on else "none"
        print(f"  {index}. {spec.name:<15} {version_text:<10} stage {spec.layer}  deps: {deps}")
    notes = coordination_notes(set(changed) if changed else set(REPOS))
    if notes:
        print("")
        print("Coordination notes:")
        for note in notes:
            print(f"  - {note}")
    return EXIT_OK


def _cmd_audit(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace)
    results, missing = audit_workspace(workspace, remote=args.remote)
    failed = [res for res in results if not res.ok]
    if args.json:
        payload = {
            "workspace": str(workspace),
            "missing": missing,
            "results": [dataclasses.asdict(res) | {"ok": res.ok} for res in results],
            "failed": [res.repo for res in failed],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"release audit: {workspace}")
        print(f"  {'repo':<15} {'version':<10} {'latest_tag':<10} {'errors':>6} {'warnings':>8}  status")
        for res in results:
            print(
                f"  {res.repo:<15} {res.version or '?':<10} {res.latest_tag or '-':<10} "
                f"{len(res.errors):>6} {len(res.warnings):>8}  {'ok' if res.ok else 'FAILED'}"
            )
        for res in failed:
            print("")
            print(format_check(res))
        if missing:
            print("")
            print("missing repos (not present under workspace): " + ", ".join(missing))
    return EXIT_INVALID if failed else EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "order":
            return _cmd_order(args)
        if args.command == "audit":
            return _cmd_audit(args)
        repo = Path(args.repo).resolve()
        if not repo.is_dir():
            raise ReleaseError(f"not a directory: {repo}")
        spec = detect_spec(repo)
        if args.command == "detect":
            return _cmd_detect(repo, spec)
        if args.command == "check":
            return _cmd_check(repo, spec, args)
        if args.command == "bump":
            return _cmd_bump(repo, spec, args)
        if args.command == "changelog":
            return _cmd_changelog(repo, spec, args)
        if args.command == "tag":
            return _cmd_tag(repo, spec, args)
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    parser.error(f"unknown command: {args.command}")
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
