# Troubleshooting

## Exit Codes

| Exit Code | Meaning |
|---|---|
| `0` | Success (all checks healthy). |
| `1` | Operational failure (invalid config, permission/link check failure, DB error, unhealthy check, or domain `Fault`). |
| `2` | CLI argument syntax error. |

## Common Errors and Fixes

### `Run init first`
`MUSE_HOME` does not contain `config.json`. Export the intended `MUSE_HOME` or run `bridge.py init --non-interactive`.

### `Local inbox storage permissions are not private` / `private_files: false`
One or more directories are not `0700`, regular files are not `0600`, an entry is owned by another UID, or a symlink/hardlink (`st_nlink != 1`) exists inside the directory. Inspect with `ls -la` and fix permissions (`chmod 700` on dirs, `chmod 600` on regular files) or remove symlinks/hardlinks.

### `Non-loopback listen host is restricted to explicit container mode`
`MUSE_LISTEN_HOST=0.0.0.0` is blocked on regular hosts. Unset `MUSE_LISTEN_HOST` or set it to `127.0.0.1` / `::1`. Inside Docker Compose, both `MUSE_ALLOW_CONTAINER_LISTEN=1` and a container marker (`/.dockerenv` or `/run/.containerenv`) are required.

### `Configure only one of local_inbox or legacy director_inbox`
Remove either the canonical `local_inbox` block or the legacy `director_inbox` block from `config.json` and restart.

### `Local inbox module is not installed`
`local_inbox` (or `director_inbox`) is enabled in `config.json`, but `local_inbox.py` is missing from the runtime directory. Copy `local_inbox.py` or disable the block.

### `Delivery unconfirmed. Reconcile with peer using messageId <mid>`
A previous remote `send_message` with that `idempotencykey` had an uncertain outcome (timeout, `5xx`, network error, or malformed/mismatched/ambiguous response). Definitive preacceptance rejections (`HTTP 401`/`403` and strictly matched JSON-RPC 2.0 `-32600`/`-32601`/`-32602` with matching `id`) release the reservation for deliberate same-key retry without leaving an `unconfirmed` row. For unconfirmed sends, do **not** retry under a new key. Unconfirmed rows (`result IS NULL`) retain only metadata/fingerprint (no message bodies), do not auto-expire after `retention_days`, and persist across restarts until explicit reconciliation. Check the remote peer for `<mid>`, inspect `doctor --json` `unconfirmed`, and follow the reconciliation steps in [docs/deployment.md](deployment.md#periodic-maintenance).

### `Local inbox message limit reached` / `Local inbox storage limit reached`
`max_messages` or `max_db_bytes` has been reached (serialized UTF-8 task + subject bytes or SQLite live bytes). Run `local_inbox.py prune --json` to expire old rows and compact storage, or raise the configured limits if appropriate. Idempotent replays of already-stored keys continue to succeed.

### `Local inbox is busy; retry prune later`
Another connection held a SQLite lock longer than `busy_timeout=5000` during `VACUUM`. Retry `local_inbox.py prune --json` once heavy traffic subsides.

### `Refusing to export to symlink` / `Refusing to export to hardlinked file`
Export targets must be non-symlink, non-hardlink regular files inside an existing `0700` directory. Choose a new filename inside a private directory.

### `Destination unavailable` on `get_task`
The task ID belongs to a previously enabled local inbox that is now disabled on `0.2.0rc1`. Re-enable the local inbox to read it; `0.2.0rc1` refuses to forward local task IDs to `peer_url`. Note: reverting application code to `0.1.0` does not read `outgoing_dest`, so delete or expire local-destination rows before downgrading (see [docs/deployment.md](deployment.md#rollback)).

### `Invalid secret: expected 64 lowercase hex characters`
`config.json` `secret` is missing, a placeholder string, or not exactly 64 lowercase hex characters (`[0-9a-f]{64}`). Generate one with `bridge.py init` or `python3 -c "import secrets; print(secrets.token_hex(32))"` before starting `serve`.

### `Cannot bind listener on <host>:<port>`
One of the configured listener ports is already in use or unavailable. Both sockets are pre-bound before Uvicorn starts, so a conflict on either port leaves neither listener open. Choose free loopback ports in `config.json`.

### `Mailbox pending limit reached`
Active (`pending` + `claimed`) jobs in `mail.db` reached `max_pending` (default `1000`). Claim and reply to pending tasks (or wait for expiry), or raise `max_pending`. Idempotent retries of already-stored keys continue to succeed.

### `doctor` shows `integrity: missing`, `insecure_permissions`, or `initialized: false`
Because `bridge.py doctor` and `local_inbox.py status` are read-only, they report missing databases without creating them and refuse to open insecurely permissioned DBs (preventing `0644` WAL sidecar creation). On a read-only directory where a cleanly closed WAL DB lacks `-shm`, SQLite's WAL reader may report `integrity: error`. Run `bridge.py init` (or `local_inbox.py init` / `bridge.py serve`) first, or fix permissions (`0700` dir / `0600` files).

### `HTTP 401` / `403` / `413` / `429` / `499`
- `401`: Missing, malformed, unknown, or revoked Bearer token.
- `403`: Wrong token scope (`mcp` vs. `a2a`) or disallowed `Origin` header.
- `413`: Request body exceeded `128 KiB`.
- `429`: Rate limit exceeded (`180/min` per token hash on API; `60/min` per IP on `/peek`).
- `499`: Client disconnected before sending the complete request body.
