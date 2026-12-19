# helpers/mcp

Sanitized MCP (Model Context Protocol) server manifests for this node.
**No secret values belong here** — only server names, transport, commands or
URLs, and the *names* of required environment variables.

## Active status

As of 2026-12-19, `hermes mcp list` reports:

```
No MCP servers configured.
```

`servers.json` is therefore an empty manifest. Hosted app connectors (for
example Google Drive) are separate from MCP and are documented in
`../connectors/`.

## Manifest schema

`servers.json`:

```json
{
  "schema_version": 1,
  "generated_at": "<YYYY-MM-DD>",
  "mcpServers": {
    "<server-name>": {
      "transport": "stdio | http",
      "command": "<executable>",
      "args": ["<arg>", "..."],
      "url": "<https://endpoint>",
      "required_env": ["<ENV_VAR_NAME>"],
      "enabled": true,
      "purpose": "<one line>"
    }
  }
}
```

Use `command` + `args` for stdio servers, or `url` for HTTP servers. Put
`<ENV_VAR_NAME>` placeholders in `required_env`; never paste values.

## Adding a server

```bash
hermes mcp add <name> --url <endpoint>
# or
hermes mcp add <name> --command <cmd> --args <args...>
```

Then record the same server in `servers.json` with env var names only and
verify with `hermes mcp list` / `hermes mcp test <name>`. Do not commit OAuth
tokens, API keys, or `.env` files.
