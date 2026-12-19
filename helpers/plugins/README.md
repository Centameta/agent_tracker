# helpers/plugins

Inventory of plugins/extensions active on this node (Hermes Agent `v1.0.7`,
upstream `364f6582`, Python 3.14.9, install dir `/opt/hermes`).

- `inventory.md` — human-readable inventory: 5 installed official-catalog
  plugins plus the 53 enabled bundled plugins, with versions and purpose.
- `plugins.json` — machine-readable export of all 58 enabled plugins
  (`name`, `version`, `status`, `source`, `description`), generated from
  `hermes plugins list --json` on 2026-12-19.

## Reinstall / enable on a new node

```bash
hermes plugins install google
hermes plugins install hermes-mobile-app-connector
hermes plugins install memory-wiki
hermes plugins install qqbot
hermes plugins install weixin
hermes plugins enable google hermes-mobile-app-connector memory-wiki qqbot weixin
hermes plugins list --enabled
```

Bundled plugins are installed with Hermes and enabled by default; only the
disabled ones listed in `inventory.md` need attention. Plugin config lives in
`$HERMES_HOME/config.yaml` (`plugins.enabled` / `plugins.disabled`). Never put
API keys or tokens in this directory — only env var names belong in the
inventory.
