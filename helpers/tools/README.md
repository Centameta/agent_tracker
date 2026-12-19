# helpers/tools

Custom tool wrappers and schemas used by Hermes on this node.

| File | What it contains |
|---|---|
| `README.md` | This overview, toolset snapshot, and wrapper/schema conventions. |
| `wrappers.json` | Manifests for the local script wrappers (`pull_drive.py`, `preflight-check.sh`): runtime, invocation, writes, env var names. |
| `kanban-tools.json` | Schema manifest for the `kanban_*` board tools used by dispatched workers. |

## Toolset snapshot (`hermes tools list`, 2026-12-19)

Enabled built-in toolsets (CLI): `web`, `browser`, `terminal`, `file`,
`code_execution`, `vision`, `image_gen`, `tts`, `skills`, `todo`, `memory`,
`session_search`, `connections`, `clarify`, `delegation`, `cronjob`,
`computer_use`.

Disabled built-in toolsets (CLI): `video`, `video_gen`, `x_search`, `stt`,
`kanban` (CLI default; dispatched Kanban board workers receive the `kanban_*`
tools from the dispatcher), `a2a` (plugin toolset).

Enabled plugin toolset: `mobile_device` (`hermes-mobile-app-connector`).

## Wrapper conventions

- Scripts live in `../scripts/`; this directory only records their manifests
  and schemas, never copies or secrets.
- No MCP tools are configured (`../mcp/servers.json` is empty).
- Hosted connector tools (`connectors__googledrive__*`) are documented in
  `../connectors/connectors.json`; they are not custom wrappers.
