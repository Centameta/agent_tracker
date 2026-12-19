# Pre-Flight Check — <YYYY-MM-DD>
- **Timestamp:** `<YYYY-MM-DDTHH:MM:SSZ>`
- **Overall Status:** `PASS | WARN | FAIL`

| Check | Status | Latency / Details | Action |
|---|---|---|---|
| CoralBricks (`deepseek-v4.1-flash-value`) | `PASS/WARN/FAIL` | `HTTP 200`, `<ms>` | `none` / `<note>` |
| OpenCode Zen (`deepseek-v4.1-flash-free`) | `PASS/WARN/FAIL` | `HTTP 200`, `<ms>` | `none` / `<note>` |
| Fallback Chain (`hermes fallback list`) | `PASS/WARN/FAIL` | Primary + 1 fallback active | `none` / `<note>` |
| Gateway Service | `PASS/WARN/FAIL` | Running / PID | `none` / `<note>` |
| Google Drive Write Access | `PASS/WARN/FAIL` | Created/updated report | `none` / `<note>` |
| Repo (`/workspace/nixy-edge`) | `PASS/WARN/FAIL` | `<branch> @ <short-hash>`, `<clean/dirty>` | `none` / `<note>` |
