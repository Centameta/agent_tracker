#!/usr/bin/env python3
"""Validate the control plane; optionally check JSONL history against a git ref."""

import argparse
import datetime as dt
import json
import math
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
MAX_FILE_SIZE = 200 * 1024
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|password)\s*[:=]\s*['\"]?([A-Za-z0-9_./+~-]{20,})"),
    re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/-]{30,})"),
)
PLACEHOLDER = re.compile(r"(?i)(?:example|placeholder|replace|dummy|sample|your[_-]|changeme|redacted|<|\$\{)")
EVENTS = {
    "heartbeat", "created", "updated", "claimed", "claim", "released",
    "release", "completed", "complete", "failed", "cancelled", "canceled",
    "progress", "note", "awaiting_approval", "approved", "rejected", "claim_resolved",
    "checkpoint", "blocked", "unblocked",
}


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def string_list(value):
    return isinstance(value, list) and all(nonempty(item) for item in value)


def is_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def is_uri(value):
    if not nonempty(value) or any(character.isspace() for character in value):
        return False
    try:
        return bool(urlsplit(value).scheme)
    except ValueError:
        return False


def timestamp(value):
    if not nonempty(value):
        return None
    try:
        result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            return None
        return result.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def parse_json(text):
    def invalid_constant(value):
        raise ValueError(f"invalid JSON constant {value}")
    return json.loads(text, parse_constant=invalid_constant)


class Validator:
    def __init__(self, root):
        self.root = root.resolve()
        self.errors = []
        self.events = []
        self.tasks = {}

    def error(self, path, message):
        try:
            path = str(path.relative_to(self.root))
        except ValueError:
            path = str(path)
        self.errors.append(f"{path}: {message}")

    def check_files(self):
        repo = self.root.parent
        if (repo / ".git").exists():
            try:
                listing = subprocess.run(
                    ["git", "-C", str(repo), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                ).stdout
                paths = sorted({repo / name for name in listing.decode("utf-8").split("\0") if name})
            except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
                self.error(repo, f"cannot list repository files: {exc}")
                return
        else:
            paths = sorted(self.root.rglob("*"))
        for path in paths:
            if path.is_symlink():
                self.error(path, "symbolic links are not allowed")
                continue
            if not path.is_file():
                continue
            try:
                if path.stat().st_size > MAX_FILE_SIZE:
                    self.error(path, "exceeds 200 KiB limit")
                    continue
                data = path.read_bytes()
            except OSError as exc:
                self.error(path, f"cannot read file: {exc}")
                continue
            try:
                text = data.decode("utf-8")
                if "\0" in text:
                    raise ValueError("NUL byte")
            except (UnicodeError, ValueError):
                self.error(path, "binary files are not allowed")
                continue
            for pattern in SECRET_PATTERNS:
                for match in pattern.finditer(text):
                    candidate = match.group(1) if match.lastindex else match.group()
                    if not PLACEHOLDER.search(candidate):
                        self.error(path, "possible secret detected")
                        break
                else:
                    continue
                break

    def check_specs(self):
        for path in sorted((self.root / "nodes").glob("*.spec.yaml")):
            try:
                spec = parse_json(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError) as exc:
                self.error(path, f"invalid JSON node spec: {exc}")
                continue
            if not isinstance(spec, dict):
                self.error(path, "node spec must be an object")
                continue
            if not isinstance(spec.get("node_id"), str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", spec["node_id"]):
                self.error(path, "node_id must match [a-z0-9][a-z0-9-]*")
            elif spec["node_id"] != path.name[:-len(".spec.yaml")]:
                self.error(path, "node_id must match the spec filename")
            if not string_list(spec.get("capabilities")):
                self.error(path, "capabilities must be a list of nonempty strings")
            elif len(spec["capabilities"]) != len(set(spec["capabilities"])):
                self.error(path, "capabilities must be unique")
            if spec.get("tier") not in ("local-free", "cloud-paid"):
                self.error(path, "tier must be local-free or cloud-paid")
            disk = spec.get("min_free_disk_gb", 0)
            if not is_number(disk) or disk < 0:
                self.error(path, "min_free_disk_gb must be a nonnegative number")
            if set(spec) - {"node_id", "capabilities", "tier", "min_free_disk_gb"}:
                self.error(path, "node spec contains unknown properties")

    def check_ref(self, path, ref):
        if not nonempty(ref):
            self.error(path, "empty path reference")
            return
        target = (self.root / ref).resolve()
        if not target.is_relative_to(self.root) or not target.is_file():
            self.error(path, f"missing or invalid path reference: {ref}")

    def check_manifests(self):
        for path in sorted((self.root / "projects").glob("*.txt")):
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError) as exc:
                self.error(path, f"cannot read manifest: {exc}")
                continue
            keys = set()
            for number, line in enumerate(lines, 1):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                key, sep, value = line.partition(":")
                key = key.strip()
                if not sep or not re.fullmatch(r"[a-z][a-z0-9_]*", key):
                    self.error(path, f"line {number}: expected key: value")
                    continue
                if key in keys:
                    self.error(path, f"line {number}: duplicate key {key}")
                keys.add(key)
                if key in ("required_guidelines", "required_skills"):
                    if value.strip():
                        for ref in value.split(","):
                            self.check_ref(path, ref.strip())
                if key in ("target_repo", "default_branch", "preferred_language") and not value.strip():
                    self.error(path, f"line {number}: {key} must not be empty")
            required = {"target_repo", "default_branch", "preferred_language", "disallowed_languages",
                        "required_guidelines", "required_skills"}
            for key in sorted(required - keys):
                self.error(path, f"missing manifest key {key}")

    def check_event(self, path, number, event):
        prefix = f"line {number}: "
        if not isinstance(event, dict):
            self.error(path, prefix + "event must be an object")
            return
        kind = event.get("event")
        if not isinstance(kind, str) or kind not in EVENTS:
            self.error(path, prefix + f"unknown event type {kind!r}")
            return
        when = timestamp(event.get("ts"))
        if when is None:
            self.error(path, prefix + "ts must be an ISO 8601 timestamp with timezone")
        if kind == "heartbeat":
            if not nonempty(event.get("node_id")) or not string_list(event.get("capabilities")):
                self.error(path, prefix + "heartbeat requires node_id and capabilities")
            if event.get("tier") not in ("local-free", "cloud-paid"):
                self.error(path, prefix + "heartbeat requires a valid tier")
        else:
            if not nonempty(event.get("task_id")):
                self.error(path, prefix + "event requires task_id")
            if kind in ("claimed", "claim", "released", "release", "completed", "complete",
                        "failed", "blocked", "unblocked", "awaiting_approval", "approved") and not nonempty(event.get("node_id")):
                self.error(path, prefix + f"{kind} requires node_id")
            if kind in ("claimed", "claim"):
                expires = timestamp(event.get("lease_expires_at"))
                if expires is None or (when is not None and expires <= when):
                    self.error(path, prefix + "claim requires a future lease_expires_at")
                for field in ("control_plane_sha", "target_branch"):
                    if not nonempty(event.get(field)):
                        self.error(path, prefix + f"claim requires {field}")
            if kind == "claim_resolved" and event.get("resolution") != "released":
                self.error(path, prefix + "claim_resolved requires resolution: released")
            if kind == "created":
                for field in ("project", "title", "target_branch"):
                    if not nonempty(event.get(field)):
                        self.error(path, prefix + f"created requires {field}")
                for field in ("required_caps", "forbidden_caps", "depends_on", "related_notes"):
                    if not string_list(event.get(field)):
                        self.error(path, prefix + f"created requires {field} as a list")
                if event.get("preferred_tier") not in ("local-free", "cloud-paid"):
                    self.error(path, prefix + "created requires a valid preferred_tier")
                if not is_number(event.get("priority")):
                    self.error(path, prefix + "created requires numeric priority")
                if not is_number(event.get("max_cost_usd")) or event["max_cost_usd"] < 0:
                    self.error(path, prefix + "created requires nonnegative max_cost_usd")
                if not isinstance(event.get("requires_approval"), bool):
                    self.error(path, prefix + "created requires boolean requires_approval")
            for field in ("depends_on", "required_caps", "forbidden_caps", "related_notes"):
                if field in event and not string_list(event[field]):
                    self.error(path, prefix + f"{field} must be a list of nonempty strings")
            if "lease_expires_at" in event and timestamp(event["lease_expires_at"]) is None:
                self.error(path, prefix + "invalid lease_expires_at")
            if "artifacts" in event:
                artifacts = event["artifacts"]
                if not isinstance(artifacts, list):
                    self.error(path, prefix + "artifacts must be a list")
                else:
                    for artifact in artifacts:
                        if not isinstance(artifact, dict) or not is_uri(artifact.get("uri")) or not isinstance(artifact.get("sha256"), str) or not re.fullmatch(r"[a-fA-F0-9]{64}", artifact["sha256"]):
                            self.error(path, prefix + "artifacts require uri and a SHA-256 digest")
        if when is not None and nonempty(event.get("task_id")):
            self.events.append((when, str(path), number, event))

    def check_jsonl(self):
        for path in sorted(self.root.rglob("*.jsonl")):
            try:
                with path.open(encoding="utf-8") as file:
                    for number, line in enumerate(file, 1):
                        if not line.strip():
                            self.error(path, f"line {number}: blank JSONL line")
                            continue
                        try:
                            event = parse_json(line)
                        except ValueError as exc:
                            self.error(path, f"line {number}: invalid JSON: {exc}")
                            continue
                        self.check_event(path, number, event)
            except (OSError, UnicodeError) as exc:
                self.error(path, f"cannot read JSONL: {exc}")

    def check_tasks(self):
        claims, conflicts, approved, terminal, state = {}, set(), set(), set(), {}
        rank = {"created": 0, "claimed": 2, "claim": 2, "released": 3,
                "release": 3, "completed": 3, "complete": 3, "claim_resolved": 4}
        # Audit logs can repeat state events; replay authoritative state only.
        for when, filename, number, event in sorted(
            self.events, key=lambda x: (x[0], rank.get(x[3]["event"], 1), x[1], x[2])
        ):
            path = Path(filename)
            if not path.is_relative_to(self.root / "state"):
                continue
            task_id, kind = event["task_id"], event["event"]
            if task_id in terminal and kind in ("blocked", "unblocked", "awaiting_approval", "approved"):
                self.error(path, f"line {number}: {kind} cannot change terminal task {task_id}")
                continue
            if kind == "created":
                if task_id in self.tasks:
                    self.error(path, f"line {number}: duplicate task {task_id}")
                else:
                    self.tasks[task_id] = dict(event)
                    state[task_id] = "open"
            elif kind == "updated" and task_id in self.tasks:
                self.tasks[task_id].update(event)
            elif kind != "created" and task_id not in self.tasks:
                self.error(path, f"line {number}: event for unknown task {task_id}")
            if kind in ("claimed", "claim"):
                node = event.get("node_id")
                old = claims.get(task_id)
                if old and old[2] is not None and old[2] <= when:
                    claims.pop(task_id)
                    old = None
                if old and old[0] != node:
                    conflicts.add(task_id)
                elif nonempty(node):
                    claims[task_id] = (node, when, timestamp(event.get("lease_expires_at")))
            elif kind in ("released", "release", "completed", "complete", "failed",
                          "blocked", "unblocked", "awaiting_approval", "approved"):
                old = claims.get(task_id)
                if task_id in conflicts or not old or old[0] != event.get("node_id") or (old[2] is not None and old[2] <= when):
                    conflicts.add(task_id)
                elif kind in ("released", "release", "completed", "complete", "failed"):
                    if kind in ("completed", "complete"):
                        if self.tasks.get(task_id, {}).get("requires_approval") is True and task_id not in approved:
                            self.error(path, f"line {number}: task {task_id} completed without approval")
                        if state.get(task_id) != "open":
                            self.error(path, f"line {number}: task {task_id} completed while {state.get(task_id)}")
                        terminal.add(task_id)
                    elif kind == "failed":
                        state[task_id] = "open"
                    del claims[task_id]
                elif kind in ("awaiting_approval", "blocked"):
                    state[task_id] = kind
                    if kind == "awaiting_approval":
                        approved.discard(task_id)
                elif kind == "approved":
                    if state.get(task_id) != "awaiting_approval":
                        self.error(path, f"line {number}: approval for {task_id} was not requested")
                    else:
                        approved.add(task_id)
                        state[task_id] = "open"
                elif kind == "unblocked" and state.get(task_id) == "blocked":
                    state[task_id] = "open"
            elif kind in ("cancelled", "canceled", "rejected"):
                claims.pop(task_id, None)
                terminal.add(task_id)
            elif kind == "claim_resolved" and event.get("resolution") == "released" and task_id not in terminal:
                conflicts.discard(task_id)
                claims.pop(task_id, None)
                approved.discard(task_id)
                state[task_id] = "open"

        for task_id in sorted(conflicts):
            self.error(self.root / "state", f"concurrent or invalid claims for {task_id}")

        graph = {}
        for task_id, task in self.tasks.items():
            deps = task.get("depends_on", [])
            if not string_list(deps):
                continue
            graph[task_id] = deps
            for dep in deps:
                if dep not in self.tasks:
                    self.error(self.root / "state", f"task {task_id} has missing dependency {dep}")
            notes = task.get("related_notes", [])
            if string_list(notes):
                for ref in notes:
                    self.check_ref(self.root / "state", ref)
        visited, active = set(), set()
        for task_id in graph:
            stack = [(task_id, False)]
            while stack:
                current, leaving = stack.pop()
                if leaving:
                    active.discard(current)
                    visited.add(current)
                elif current in active:
                    self.error(self.root / "state", f"dependency cycle involving {current}")
                elif current not in visited:
                    active.add(current)
                    stack.append((current, True))
                    stack.extend((dep, False) for dep in graph.get(current, []) if dep in graph)

    def check_base(self, ref):
        def git(*args):
            return subprocess.run(["git", "-C", str(self.root), *args], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, check=True)
        try:
            commit = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").stdout.decode().strip()
            repo = Path(git("rev-parse", "--show-toplevel").stdout.decode().strip()).resolve()
            relative = self.root.relative_to(repo).as_posix()
            entries = git("ls-tree", "-r", "-z", "--name-only", commit, "--", relative).stdout.split(b"\0")
            for entry in entries:
                if not entry or not entry.endswith(b".jsonl"):
                    continue
                name = entry.decode("utf-8")
                path = repo / name
                previous = git("show", f"{commit}:{name}").stdout
                if not path.is_file() or path.is_symlink():
                    self.error(path, "historical JSONL file deleted or replaced")
                else:
                    current = path.read_bytes()
                    if not current.startswith(previous) or (len(current) > len(previous) and previous and not previous.endswith(b"\n")):
                        self.error(path, "JSONL history is not append-only")
        except (subprocess.CalledProcessError, OSError, UnicodeError, ValueError) as exc:
            self.error(self.root, f"cannot compare base ref {ref!r}: {exc}")

    def run(self, base=None):
        if not self.root.is_dir():
            self.error(self.root, "control plane directory does not exist")
            return self.errors
        self.check_files()
        self.check_specs()
        self.check_manifests()
        self.check_jsonl()
        self.check_tasks()
        if base:
            self.check_base(base)
        return self.errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="git ref whose JSONL files must remain append-only")
    parser.add_argument("--root", type=Path, default=ROOT, help="control plane directory (default: script parent)")
    args = parser.parse_args(argv)
    errors = Validator(args.root).run(args.base)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        print(f"Validation failed: {len(errors)} error(s).", file=sys.stderr)
        return 1
    print("Validation passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
