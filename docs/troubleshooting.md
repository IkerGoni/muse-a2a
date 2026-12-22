# Troubleshooting

## Exit Codes

### Bridge and Local Inbox (`bridge.py`, `local_inbox.py`)

| Exit Code | Meaning |
|---|---|
| `0` | Success (all checks healthy). |
| `1` | Operational failure (invalid config, permission/link check failure, DB error, unhealthy check, or domain `Fault`). |
| `2` | CLI argument syntax error. |

### Optional Client (`mcp_client.py`)

| Exit Code | Meaning |
|---|---|
| `0` | Success. |
| `2` | CLI argument or input validation error. |
| `3` | Config, endpoint, auth-source, missing/bypassed HTTPS proxy (`proxy_required`), or private permission error. |
| `4` | Authentication or authorization rejected by server or edge proxy (`HTTP 401` / `403`). |
| `5` | Transport error (connection, TLS, timeout, redirect refused, oversized response, `429`). |
| `6` | Protocol or malformed JSON / SSE / JSON-RPC error. |
| `7` | Definitive server tool error (pre-acceptance rejection or missing/expired claim). |
| `8` | Idempotency or reply conflict (arguments differ from prior attempt). |
| `9` | Ambiguous/unconfirmed delivery or in-flight attempt (do not mint a new key). |

### One-Shot Peek Runner (`peek_runner.py`)

| Exit Code | Meaning |
|---|---|
| `0` | Valid HTTP `200` and valid marker (`wake` or `silent`). |
| `1` | Network, HTTP, redirect, or invalid-marker error (including `mailbox unreachable` alerts). |
| `2` | CLI syntax error. |
| `3` | Invalid peek URL or insecure state file permissions. |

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
A previous remote `send_message` with that `idempotencykey` had an uncertain outcome (timeout, `5xx`, network error, or malformed/mismatched/ambiguous response). Definitive **fresh** preacceptance rejections (`HTTP 401`/`403`/`413`, local encoded payload `> 131072` bytes, unreachable own bridge `connection_refused`, and strictly matched JSON-RPC 2.0 `-32600`/`-32601`/`-32602` with matching `id`) release a fresh reservation for deliberate same-key retry without leaving an `unconfirmed` row. Any rejection occurring during `reconcile: true` after an earlier uncertain send still returns exit `9` with the original `<mid>` so the earlier attempt is never mistaken for a clean rejection. A receiver `Idempotency conflict` (`-32602`) means the key was already accepted with a different `messageId` or payload (not rejected before acceptance). For unconfirmed sends, do **not** retry under a new key and do **not** edit SQLite manually. Re-run `send_message` with explicit `reconcile: true` (`mcp_client.py send-message --reconcile`) and the **exact same original arguments**; the bridge replays using the stored `<mid>` so a deduplicating Muse A2A receiver within `retention_days` (default `7d`) returns the original task receipt (including any completed reply) without duplicate jobs. For uncertain replies (`in_flight` / `ambiguous`), `inbox-release` refuses with exit `9`; retry `inbox-reply` identically instead of releasing. See [docs/deployment.md](deployment.md#periodic-maintenance) for non-deduplicating peer and retention boundaries.

### `proxy_required` (surrogate mode)
`mcp_client.py --auth-mode surrogate` defaults to `--surrogate-transport env-proxy` and fails closed when no `HTTPS_PROXY` applies or case-insensitive `NO_PROXY` / `No_Proxy` / `no_proxy` bypasses the target endpoint, preventing silent direct connections. Configure the platform proxy, or opt into `--surrogate-transport transparent-egress` only on a verified platform that intercepts outbound HTTPS transparently.

### `HTTP 403` from an edge proxy
A `403` response may originate from the Muse A2A server (wrong `Origin` or token scope) **or** an upstream edge proxy (for example WAF / bot filtering). `mcp_client.py` sends `User-Agent: muse-a2a-client/0.2.0rc3` (never impersonating browsers). Verify endpoint routing and token scope before rotating credentials.

### `Local inbox message limit reached` / `Local inbox storage limit reached`
`max_messages` or `max_db_bytes` has been reached (serialized UTF-8 task + subject bytes or SQLite live bytes). Run `local_inbox.py prune --json` to expire old rows and compact storage, or raise the configured limits if appropriate. Idempotent replays of already-stored keys continue to succeed.

### `Local inbox is busy; retry prune later`
Another connection held a SQLite lock longer than `busy_timeout=5000` during `VACUUM`. Retry `local_inbox.py prune --json` once heavy traffic subsides.

### `Refusing to export to symlink` / `Refusing to export to hardlinked file`
Export targets must be non-symlink, non-hardlink regular files inside an existing `0700` directory. Choose a new filename inside a private directory.

### `State directory already contains existing runtime files` / `Mailbox and peer identities must differ`
`bridge.py init` refuses to overwrite directories containing `mail.db*`, `*.token`, `local-inbox`, or `director-inbox`, and requires distinct `[a-z0-9_-]{1,48}` values for `--mailbox` and `--peer` (and neither may be `local` when `--enable-local-inbox` is set). Inspect existing directories with `bridge.py doctor --json` or choose a fresh `0700` directory.

### `Destination unavailable` on `get_task`
The task ID belongs to a previously enabled local inbox that is now disabled on `0.2.0rc3` (and `0.2.0rc2`). Re-enable the local inbox to read it; `0.2.0rc3` refuses to forward local task IDs to `peer_url`. Note: reverting application code to `0.1.0` does not read `outgoing_dest`, so delete or expire local-destination rows before downgrading (see [docs/deployment.md](deployment.md#rollback)).

### macOS Python 3.9 / `zsh: no matches found`
Apple's default `/usr/bin/python3` on macOS is often `3.9` (below `>=3.11`). Use `uv sync --locked --python 3.12` for bridge installs or Homebrew/pyenv Python `>= 3.11` for stdlib-only `mcp_client.py`. In `zsh`, quote URLs containing `[::1]` and globs such as `'*.token'`.

### Client Timeout Shorter Than Bridge Outbound Timeout
`peer.py` uses a `4s` outbound HTTP timeout while `mcp_client.py` defaults to `--timeout 10.0`. Keep `--timeout >= 6` for `send-message`; a shorter client timeout can exit `9` (ambiguous) while the bridge is still completing the outbound send (recover via `--reconcile`, never mint a new key).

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
