# Centameta Release Protocol

> **Scope:** all four Centameta repositories — `agent_tracker`, `nixy-edge`,
> `labwired`, and `centameta.com`.
> **Applies to:** every human and every AI agent that bumps a version, edits a
> changelog, creates a release tag, or publishes a release.
> **Tooling:** `helpers/scripts/release.py` (dry-run by default) and its test
> suite `helpers/scripts/tests/test_release.py`.
> **Status:** adopted 2026-12-22 (UTC); `agent_tracker` version `0.1.0`.

Normative words: **MUST**, **MUST NOT**, **SHOULD**, **MAY**. When this
document and a repository's own release runbook disagree on a version source,
tag name, or release order, this document wins; repository-specific runbooks
remain authoritative for extra release artifacts (for example labwired's
`docs/releases/vX.Y.Z.md`).

---

## 1. Version sources (one per repository)

Each repository has exactly **one** machine-readable version source. No other
file (README, package manifest, HTML, docs) may be the source of truth.

| Repo | Version source | Format | Tag | Release stage |
| --- | --- | --- | --- | --- |
| `agent_tracker` | `VERSION` | bare `X.Y.Z` line | `vX.Y.Z` | 0 — independent tooling |
| `labwired` | `Cargo.toml` → `[workspace.package].version` (+ `Cargo.lock` for inheriting members) | TOML string | `vX.Y.Z` | 1 — base simulator |
| `nixy-edge` | `Cargo.toml` → `[workspace.package].version` (+ `Cargo.lock` for inheriting members) | TOML string | `vX.Y.Z` | 2 — edge/fleet product |
| `centameta.com` | `VERSION` | bare `X.Y.Z` line | `vX.Y.Z` | 3 — site + playground contracts |

Rules:

- The version source MUST hold a valid [SemVer 2.0.0](https://semver.org/spec/v2.0.0.html)
  version (`MAJOR.MINOR.PATCH`, optional `-prerelease`, no build metadata on releases).
- Rust workspace members SHOULD use `version.workspace = true` so they inherit
  the workspace version. A member that deliberately keeps its own version (for
  example `nixy-edge/crates/circuit-core` at `0.1.0`, or the labwired firmware
  demo crates) is allowed, is **not** touched by a workspace bump, and MUST be
  listed in the release notes if it changes.
- `Cargo.lock` is part of the version source for inheriting members: a release
  is not valid while a `version.workspace = true` member is listed in
  `Cargo.lock` at a different version. `release.py bump --apply` updates those
  entries; `release.py check` fails if they drift.
- `agent_tracker` and `centameta.com` MUST NOT embed the version in HTML, JS, or
  README text as a second source. Documentation may mention a version, but the
  helper always reads `VERSION`.

---

## 2. Semantic Versioning rules

`MAJOR.MINOR.PATCH` with the standard meanings:

- **PATCH** — backward-compatible bug fixes, documentation-only corrections,
  dependency pin refreshes with no behavior change.
- **MINOR** — backward-compatible new capability (new helper script, new device
  model, new wire message, new playground pane/contract), deprecations.
- **MAJOR** — breaking change to a public contract.

### 2.1 What counts as a breaking change, per repo

| Repo | Public contract whose break requires MAJOR |
| --- | --- |
| `agent_tracker` | Helper CLI flags/exit codes documented in `helpers/scripts/README.md`, `helpers/tools/wrappers.json` schema, cron `script:` entry names, control-plane boot protocol (`agent-control-plane/AGENTS.txt`), `docs/RELEASE_PROTOCOL.md` rules. |
| `labwired` | `labwired` CLI commands/flags, config/manifest schema, Rust public API of published crates, device-model semantics (e.g. a `VTO` sign convention change), release artifact layout. |
| `nixy-edge` | Wire protocol codec, Circuit Netlist schema (`crates/circuit-core`), bench HTTP API, dashboard/edge-gateway contract, deployment profile keys. |
| `centameta.com` | Published URLs/routes, `src/playground/` contract modules and event/envelope schemas, `agent.txt` machine-readable instructions. |

### 2.2 Pre-1.0 (`0.x`) policy

All four repositories are at `0.x` at adoption time. While `0.x`:

- A **MINOR** bump MAY contain breaking changes. Every breaking change MUST be
  listed under `### Changed` and prefixed **`**Breaking:**`**, with the
  migration step.
- A **PATCH** bump MUST remain backward compatible.
- Do not claim compatibility without evidence; state the tested surface.
- `1.0.0` is declared when the public contract is considered stable. After
  `1.0.0` the normal MAJOR/MINOR/PATCH rules apply without exceptions.

### 2.3 Pre-releases

- Pre-releases use `X.Y.Z-rc.N` (for example `0.3.0-rc.1`) and tag
  `vX.Y.Z-rc.N`. They are allowed for candidate validation in `labwired` and
  `nixy-edge` only.
- A pre-release MUST be superseded by the final `X.Y.Z` tag or a newer `-rc.N`.
  A pre-release tag is never reused or moved.
- `agent_tracker` and `centameta.com` publish only stable versions.

### 2.4 Bump selection

- `release.py --repo <path> detect` prints the current version and the next
  `patch` / `minor` / `major` candidates.
- `release.py bump` refuses a downgrade, a version that already has a changelog
  section, a version whose tag already exists, and a bump from a pre-release
  unless an explicit `X.Y.Z` target is passed.

---

## 3. Branch and tag naming

### 3.1 Branches

| Purpose | Pattern | Notes |
| --- | --- | --- |
| Task work | `task/<task-id>-<slug>` | Created by `helpers/scripts/task_commit.sh start`. Never commit directly to `main`. |
| Release preparation | `task/<task-id>-release-vX.Y.Z` or `release/vX.Y.Z` | `labwired` keeps `release/vX.Y.Z` (`RELEASE_PROCESS.md`). Preparation ends in a PR to `main`. |
| Hotfix | `hotfix/vX.Y.Z` | Branched from the broken release tag or `main`, merged by PR, tagged after merge. |

### 3.2 Tags

- Release tags MUST be annotated tags named `vMAJOR.MINOR.PATCH` (or
  `vMAJOR.MINOR.PATCH-rc.N`), created on `main` with message
  `Release vX.Y.Z`.
- A release tag MUST point at a commit whose tree has:
  1. version source == `X.Y.Z`,
  2. a dated changelog section `## [X.Y.Z] - YYYY-MM-DD`,
  3. all repository checks passing.
- Tags are **immutable**. Never move, force-update, or delete a published tag.
  A bad release is fixed by publishing the next PATCH (or a pre-release) — never
  by retagging.
- Tagging from a task branch is forbidden. `release.py tag --apply` refuses
  unless `HEAD` is `main`; `--allow-branch` exists only for dry-run inspection
  or a documented exception approved by the operator.
- `labwired` non-core artifact tags (`firmware-demos-*`) are separate artifacts
  and are exempt from the `vX.Y.Z` rule. They MUST NOT be used to identify a
  core release.
- Publishing a tag (`git push origin vX.Y.Z`) and creating a GitHub Release are
  external, irreversible actions and fall under the approval gates in
  `docs/INDEX.md` §6.4: do them only when the task or operator explicitly
  authorizes publishing.

---

## 4. Changelog format

Every repository keeps `CHANGELOG.md` in [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/)
format:

```markdown
# Changelog

All notable changes to <repo> are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- <user-visible change> ([#123](https://github.com/Centameta/<repo>/pull/123)).

## [1.2.0] - 2026-12-22

### Fixed

- <fix>.

[Unreleased]: https://github.com/Centameta/<repo>/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/Centameta/<repo>/releases/tag/v1.2.0
```

Rules:

- `## [Unreleased]` is always the first release heading and is never deleted.
- Allowed categories, in this order: `Added`, `Changed`, `Deprecated`,
  `Removed`, `Fixed`, `Security`. A category is omitted when empty.
- Released headings are `## [X.Y.Z] - YYYY-MM-DD` (UTC date of the release),
  ordered newest-first, with a SemVer label and a date. Duplicates are errors.
- Link references at the bottom: `[Unreleased]: .../compare/v<latest>...HEAD`
  and `[X.Y.Z]: .../releases/tag/vX.Y.Z`. They are required for new releases;
  `release.py bump --apply` adds them for the new version and updates the
  `[Unreleased]` compare link. (`labwired`'s legacy changelog has no link
  references yet; the helper reports it as a warning and fixes it on the next
  bump.)
- Entries describe user-visible changes, one bullet per change, with the PR or
  issue link when one exists. Internal refactors with no behavior change MAY be
  omitted.
- Breaking changes are prefixed `**Breaking:**` and include the migration step.
- A deprecation is announced under `### Deprecated` at least one MINOR release
  before removal.
- Never hand-edit the dated heading or link references of a release; use
  `release.py bump` and `release.py changelog add` so structure cannot drift.

---

## 5. Release workflow

Run from `/workspace/agent_tracker` (or with `--repo` pointing at the target
checkout). Every command is a dry run unless `--apply` is passed.

1. **Orient.** `release.py --repo <path> detect` and `release.py --repo <path> check`.
   Fix every `error` before continuing.
2. **Complete the changelog.** For each unreleased change not yet recorded:
   `release.py --repo <path> changelog add --type added|changed|deprecated|removed|fixed|security --entry "<text>" --apply`.
3. **Choose the bump** using §2. Note the decision in the PR/commit message
   (`chore(release): vX.Y.Z`).
4. **Prepare the bump.** Dry-run, review the diff, then apply:
   ```bash
   python3 helpers/scripts/release.py --repo /workspace/<repo> bump patch
   python3 helpers/scripts/release.py --repo /workspace/<repo> bump patch --apply
   ```
   This updates the version source (+ `Cargo.lock` for Rust workspaces) and
   promotes `[Unreleased]` to `## [X.Y.Z] - <date>` with fresh link references.
5. **Run the repository's local checks** (the merge gate is local verification
   on `HEAD`, see `docs/INDEX.md` §6.2):
   - `agent_tracker`: `python3 -m pytest helpers/scripts/tests -q`,
     `python3 agent-control-plane/scripts/validate_repo.py --root agent-control-plane`,
     `pre-commit run --all-files`.
   - `nixy-edge`: `bash helpers/scripts/ci_local.sh --repo /workspace/nixy-edge --keep-going`.
   - `labwired`: `cargo fmt --all -- --check`, `cargo clippy --all-targets -- -D warnings`,
     `cargo test` (package filters allowed), `cargo metadata --locked --no-deps --format-version 1`.
   - `centameta.com`: `node --test src/playground/playground.test.mjs`, HTML/CSS checks.
6. **Validate.** `release.py --repo <path> check` MUST print `status: ok`.
7. **Commit, PR, merge.** Commit the bump on a task/release branch, open a PR,
   record commands + pass/fail counts in the PR body, and merge per
   `docs/INDEX.md` §6.2.
8. **Tag on `main`.** After the merge, with a clean checkout of `main`:
   ```bash
   python3 helpers/scripts/release.py --repo /workspace/<repo> tag            # dry run
   python3 helpers/scripts/release.py --repo /workspace/<repo> tag --apply    # local annotated tag
   git -C /workspace/<repo> push origin vX.Y.Z                                # approval gate
   ```
   `tag --apply` refuses a dirty tree, a non-`main` branch, a failed check, or a
   tag that already exists locally or on `origin`.
9. **Publish the release notes.** Create the GitHub Release from the dated
   changelog section (`gh release create vX.Y.Z --notes-file <section>`);
   `labwired` additionally commits `docs/releases/vX.Y.Z.md` per its
   `RELEASE_PROCESS.md`. Verify with
   `release.py --repo <path> check --remote` → `status: ok`.

### 5.1 Hotfix

1. Branch `hotfix/vX.Y.Z` from the broken release tag (or `main` when the tag is
   not affected).
2. Add a `### Fixed` entry under `[Unreleased]`, run `bump patch --apply`, run
   the repo checks.
3. PR → merge → `tag --apply` on `main` → push tag → release notes.
4. If the fix also belongs on `main` development, merge/cherry-pick it there;
   never tag a commit that is not on `main`.

### 5.2 Rollback / bad release

- Never delete or move a tag. Publish a new PATCH that reverts the change and
  says so in `### Fixed` (`Reverts vX.Y.Z because ...`).
- If a release is not yet published (tag not pushed), delete the **local** tag
  only after the operator approves, fix, and re-run the workflow.
- Do not reuse a version number for a different tree.

---

## 6. Cross-repo dependency model and release order

```text
agent_tracker (stage 0, independent: tooling, protocol, helpers)
        │  (no runtime dependency; release first only when shared tooling/protocol changes)
        ▼
labwired (stage 1, base simulator — upstream fork)
        │  vendored into nixy-edge at third_party/labwired (pinned commit;
        │  nixy-edge/Cargo.lock records labwired crate versions)
        ▼
nixy-edge (stage 2, edge/fleet product + circuit netlist schema)
        │  documented and linked by centameta.com; playground contracts align
        ▼
centameta.com (stage 3, site + src/playground contracts)
```

`release.py order [--changed repo1,repo2]` prints this order with current
versions, dependencies, and coordination notes.

### 6.1 Order rules

1. **Dependency-first.** When a change spans repositories, merge and tag in
   stage order: `labwired` → `nixy-edge` → `centameta.com`. A downstream tag
   MUST NOT be created before the upstream tag it depends on exists.
2. **`agent_tracker` is independent** (no repository imports its code). Release
   it first only when the change alters shared release tooling or this protocol
   — so the other repos release with the new helper. Otherwise it can be
   released at any point in the sequence.
3. **nixy-edge pins labwired.** After `labwired` is tagged, an `nixy-edge`
   release that consumes the new labwired MUST:
   - update `third_party/labwired` to the labwired release tag/commit (subtree
     merge or checkout, per `docs/INDEX.md` §2.6),
   - refresh `Cargo.lock` so the recorded labwired crate versions match,
   - record the labwired version **and** subtree commit SHA in the nixy-edge
     changelog under `### Changed`,
   - run the nixy-edge checks (`ci_local.sh`, `cargo xtask circuit-check|firmware-check|circuit-web`).
4. **centameta.com documents the product repos.** A centameta.com release that
   depends on new labwired/nixy-edge behavior MUST update its version references
   and playground compatibility notes before bumping, and record the compatible
   `labwired` and `nixy-edge` versions in its changelog.
5. **labwired release alone** needs no downstream release unless the nixy-edge
   subtree pin or the centameta.com compatibility statement changes.
6. **Pins are recorded, not implied.** Every downstream release note MUST state
   the exact upstream version (and subtree SHA for `nixy-edge`) it was verified
   against.
7. **Coordinated breaking changes.** A breaking change that spans repos uses one
   release train: open all PRs first, merge and tag upstream→downstream, and
   list the minimum required upstream versions in each changelog. Never leave
   `main` of a downstream repo depending on an untagged upstream commit.

### 6.2 Compatibility statements

| Downstream | Depends on | Must record in its changelog |
| --- | --- | --- |
| `nixy-edge` | `labwired` (subtree pin) | `labwired X.Y.Z` + subtree commit SHA |
| `centameta.com` | `labwired`, `nixy-edge` | compatible `labwired` and `nixy-edge` versions when its contracts/docs reference them |
| `agent_tracker` | none | — |

---

## 7. Automation: `helpers/scripts/release.py`

Stdlib-only Python 3. No third-party packages, no network except the optional
`git ls-remote --tags origin` tag check.

| Command | Purpose |
| --- | --- |
| `release.py [--repo PATH] detect` | Repo identity, version source, current version, latest tag, next patch/minor/major, release stage. |
| `release.py [--repo PATH] check [--json] [--remote]` | Validate version source (SemVer), `Cargo.lock` sync, changelog structure (Keep a Changelog, newest-first, dates, link refs, current version documented), tag naming, version vs latest tag, and tag↔changelog coverage. Exit 1 on any error. |
| `release.py [--repo PATH] bump <major\|minor\|patch\|X.Y.Z> [--apply] [--date YYYY-MM-DD] [--allow-empty]` | Compute (dry run) or apply the version bump, `Cargo.lock` update, and changelog promotion. Refuses an empty `[Unreleased]`, an existing section/tag, or a downgrade. |
| `release.py [--repo PATH] changelog add --type <category> --entry TEXT [--apply]` | Insert an entry under `## [Unreleased]`, creating the category subsection in canonical order. |
| `release.py [--repo PATH] tag [--apply] [--offline] [--allow-branch]` | Readiness check (clean tree, `main`, `check` ok, tag absent locally and on origin) and, with `--apply`, create the annotated local tag. Never pushes. |
| `release.py order [--changed a,b] [--workspace DIR]` | Cross-repo release order and coordination notes. |
| `release.py audit [--workspace DIR] [--json] [--remote]` | Run `check` across all four repos present under the workspace; exit 1 if any fails. |

Guarantees:

- **Dry-run by default** for every mutating command; `--apply` is required to
  write files or create a local tag.
- **Never commits, pushes, creates a remote tag, or publishes a release.**
- **Idempotent checks**: `check` and `audit` are read-only; `bump --apply` fails
  instead of duplicating a version or changelog section.
- Exit codes: `0` ok, `1` validation failure / not ready, `2` usage or
  precondition error.

Regenerate the committed dry-run evidence after changing the helper:

```bash
cd /workspace/agent_tracker
{
  for r in agent_tracker nixy-edge labwired centameta.com; do
    echo "### release.py --repo /workspace/$r check"
    python3 helpers/scripts/release.py --repo "/workspace/$r" check || true
  done
  echo "### release.py order"
  python3 helpers/scripts/release.py order
  echo "### release.py audit"
  python3 helpers/scripts/release.py audit || true
} > docs/release-dryrun.log
```

The dry-run log is read-only evidence: it runs `check`, `bump` (dry run),
`changelog add` (dry run), `tag` (dry run), `order`, and `audit` against the
real checkouts without writing to them. The automated proof (version bump,
changelog generation, tag check, no mutation) lives in
`helpers/scripts/tests/test_release.py`, which operates on temporary fixture
repositories.

---

## 8. Agent obligations

- Read this protocol before any version bump, changelog edit, or tag operation.
- Run `release.py --repo <path> check` before starting and after finishing.
- Never hand-edit the version source line, a dated changelog heading, or the
  link-reference block; use `release.py bump` / `changelog add`.
- Never tag from a task branch, never move/delete a published tag, never
  force-push a release branch.
- Publishing a tag or GitHub Release is an external action: only when the card
  or operator explicitly authorizes it.
- A task card that changes behavior in a repo SHOULD include the release
  decision (bump level or "no release") and an `[Unreleased]` changelog entry.
- A change that spans repos MUST state the release order and the upstream
  version/SHA pins in its card body and PR description.
- Keep `docs/INDEX.md` (when present) and `README.md` links current; this
  protocol is referenced from both entry points.

---

## 9. Adoption snapshot (2026-12-22, UTC)

| Repo | Version | Latest tag | Changelog state | Notes |
| --- | --- | --- | --- | --- |
| `agent_tracker` | `0.1.0` | none (prepared baseline) | Keep a Changelog with link refs | `VERSION` and `CHANGELOG.md` added by this protocol. |
| `labwired` | `0.26.0` | none local (`firmware-demos-*` are separate artifacts) | legacy format, no link refs | `release.py` reports a warning; next bump adds link refs. |
| `nixy-edge` | `0.2.0` | `v0.2.0` | Keep a Changelog with link refs | `crates/circuit-core` keeps an independent `0.1.0`. |
| `centameta.com` | `0.1.0` | `v0.1.0` | Keep a Changelog with link refs | `VERSION` file. |

Known drift reported by `release.py audit` at adoption (warnings, not errors):

- `labwired/CHANGELOG.md` has no link references (legacy format).
- `nixy-edge/Cargo.lock` has no entry for workspace member `circuit-lab`;
  `labwired/Cargo.lock` has no entry for `gen-peripherals-manifest`.
- `nixy-edge` checkout may sit on a task branch rather than `main`.
- `docs/INDEX.md` is not on `main` at adoption (the master-index branch is still
  pending review). `README.md` carries the protocol link on `main`; the
  `docs/INDEX.md` entries (§2.1, §2.6, §6.2, §8) are added by a follow-up card
  once the index lands.

---

## 10. References

- Tooling: `helpers/scripts/release.py`
- Tests: `helpers/scripts/tests/test_release.py`
- Dry-run evidence: `docs/release-dryrun.log`
- Helper index: `helpers/scripts/README.md`, `helpers/tools/wrappers.json`
- Master index: `docs/INDEX.md` (§2.1, §2.6, §6.2, §8)
- Repo-specific runbooks: `labwired/RELEASE_PROCESS.md`,
  `labwired/docs/release_strategy.md`, `centameta.com/DEPLOY.md`,
  `nixy-edge/docs/development.md`
