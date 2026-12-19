# helpers/connectors

Connector definitions and required scopes/permissions for hosted app accounts.
No tokens, refresh tokens, client secrets, or account identifiers live here.

## Active status

| Connector | Status | Auth | Required permissions (capability level) |
|---|---|---|---|
| `googledrive` | connected | OAuth 2.0 via Nous Portal hosted connectors | List/search files, download/export files, create folders/files, edit file content, move/rename metadata |

`hermes connectors list` shows the other hosted connectors as
`not connected`; `hermes connectors accounts` confirms `googledrive` is active.

## Auth model

- Tokens are stored outside the repo by Nous Portal / Hermes; `helpers/`
  records only the connector name and the permissions it needs.
- Connect or re-authorize on a node with `hermes connectors connect googledrive`
  (browser OAuth). Do not paste tokens into configs or issue comments.
- The Drive routines use these operations: `FIND_FILE`, `DOWNLOAD_FILE`,
  `CREATE_FOLDER`, `CREATE_FILE_FROM_TEXT`, `EDIT_FILE`, `UPDATE_FILE_PUT`,
  `MOVE_FILE`, `GET_FILE_METADATA`.

## Verification

```bash
hermes connectors list | grep -i connected
hermes connectors accounts
```

If a routine returns 401/403 or `scope_insufficient`, re-run
`hermes connectors connect googledrive` instead of retrying in a loop.
