# Configuration

Configuration lives in `<MUSE_HOME>/config.json` (default `MUSE_HOME=state`). Protect `<MUSE_HOME>` with mode `0700` and all files inside it with mode `0600`. Restart `bridge.py serve` after editing `config.json`.

See [docs/examples/config.example.json](examples/config.example.json) for a synthetic loopback template.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `MUSE_HOME` | `state` | Private `0700` directory holding `config.json`, `mail.db`, and tokens. |
| `MUSE_LISTEN_HOST` | `127.0.0.1` | Bind address (`127.0.0.1` or `::1`). `0.0.0.0` is blocked unless container mode is active. `bridge.py healthcheck` and `probe.py` support `::1` via bracketed IPv6 loopback URLs, map wildcard hosts (`0.0.0.0` / `::`) to loopback (`127.0.0.1` / `::1`), and reject external hosts before opening connections or sending credentials. |
| `MUSE_ALLOW_CONTAINER_LISTEN` | unset | Must be `"1"` together with container marker (`/.dockerenv` or `/run/.containerenv`) to permit `MUSE_LISTEN_HOST=0.0.0.0`. |

## Top-Level `config.json` Keys

| Key | Type | Default (`init`) | Notes |
|---|---|---|---|
| `public_url` | `string` | `http://127.0.0.1:<port>` | HTTPS origin, or HTTP loopback (`127.0.0.1` / `::1`). Used for agent card URLs and `Origin` header checks. |
| `port` | `int` | `8788` | API listener port (`1024..65535`, must differ from `peek_port`). |
| `peek_port` | `int` | `18787` | `/peek` listener port (`1024..65535`). |
| `cloudflare` | `bool` | `false` | Set `true` only behind a trusted Cloudflare connector that controls `CF-Connecting-IP`. |
| `mailbox` | `string` | `"muse"` | Path slug matching `[a-z0-9_-]{1,48}` (set via `bridge.py init --mailbox`). |
| `secret` | `string` | 64 lowercase hex chars | HMAC key for `/peek` activity markers. Must match `[0-9a-f]{64}`; placeholders and malformed values are rejected **before** binding listeners. |
| `peer` | `string` | `"hermes"` | Outbound remote A2A peer alias matching `[a-z0-9_-]{1,48}` (set via `bridge.py init --peer`, must differ from `mailbox`). |
| `peer_url` | `string` | `""` | Trusted remote JSON-RPC endpoint URL (HTTPS or loopback HTTP), not the agent card URL. |
| `lease_seconds` | `int` | `600` | Claim lease lifetime (`> 0`). No automatic lease renewal; increase for long-running research tasks. |
| `max_expiries` | `int` | `5` | Expired leases before task moves to `dead` (`TASK_STATE_FAILED`). |
| `retention_days` | `int` | `7` | Retention period for completed/dead `jobs` and confirmed `outgoing` rows (`result IS NOT NULL`) in `mail.db`. Unconfirmed `outgoing` rows (`result IS NULL`) are exempt from automatic expiry until explicit reconciliation (no message bodies retained). |
| `max_pending` | `int` | `1000` | Maximum active (`pending` + `claimed`) jobs in `mail.db` (`1..100000`; optional in legacy `0.1.0` configs). Idempotent retries still succeed when full; `/peek` is read-only and bounded by `max_pending`. |
| `local_inbox` | `object` | omitted | Optional canonical configuration for the opt-in persistent local inbox. |
| `director_inbox` | `object` | omitted | Optional legacy alias for `local_inbox`. Configure **only one** of `local_inbox` or `director_inbox`. |

## Stepwise Outbound Peer Setup

All `mcp` tokens on one bridge share a single inbound queue (not per-recipient isolation), and `local_inbox` is one-way durable storage (not another agent). Independent two-way initiation requires compatible receiving A2A endpoints on both sides. Connector-only MCP clients require a human-provisioned reachable HTTPS `/mcp` URL (matching `public_url` and `Origin` checks) plus secure out-of-band Bearer token injection — never cross-machine loopback.

1. **Confirm the trusted JSON-RPC endpoint:** Have the human operator independently verify the peer's receiving A2A JSON-RPC endpoint URL (`/agents/<mailbox>`, not the `agent-card.json` URL). It must use HTTPS, or plain HTTP on loopback (`127.0.0.1` / `::1`) only when both bridges run on the same host, with no embedded credentials, fragments, whitespace, or control characters.
2. **Provision the outbound Bearer token privately (`0600`):** Write the peer-issued token to `<MUSE_HOME>/peer.token` without putting it in shell history or printing it:

   ```bash
   (
     umask 077
     read -r -s -p "Outbound peer token: " PEER_TOKEN
     echo
     printf '%s\n' "$PEER_TOKEN" > "$MUSE_HOME/peer.token"
     unset PEER_TOKEN
   )
   chmod 600 "$MUSE_HOME/peer.token"
   ```

3. **Update `<MUSE_HOME>/config.json`:** Set `"peer"` (alias, e.g. `"hermes"`) and `"peer_url"` (trusted JSON-RPC endpoint), keeping file permissions `0600`.
4. **Restart `bridge.py serve`:** Configuration and `peer.token` are loaded at process startup.
5. **Verify locally (no network call):** Run `uv run --locked python -B bridge.py doctor --json` and confirm `"mailbox"`, `"peer"`, `"peer_ready": true`, and `"private_files": true`. (`peer_ready` verifies configuration presence only.)
6. **Send a synthetic check:** Call MCP `send_message` with `to=<peer>`, `effects="none"`, a unique `idempotencykey`, and synthetic text, then poll `get_task` with the returned `task.id`. Do not retry unconfirmed sends under a new key. (For `probe.py` against a bridge initialized with a custom `--peer`, pass `--actor <peer>` or let it default to `config.json` `peer`.)

## Opt-In `local_inbox` Keys

```json
"local_inbox": {
  "enabled": true,
  "alias": "local",
  "db_path": "local-inbox/inbox.db",
  "retention_days": 30,
  "max_messages": 1000,
  "max_text_bytes": 65536,
  "max_subject_bytes": 4096,
  "max_db_bytes": 10485760
}
```

| Key | Canonical Default | Legacy `director_inbox` Default | Allowed Range |
|---|---|---|---|
| `enabled` | `false` | `false` | strict boolean |
| `alias` | `"local"` | `"director"` | `[a-z0-9_-]{1,48}`, must differ from `peer` and `mailbox` |
| `db_path` | `"local-inbox/inbox.db"` | `"director-inbox/inbox.db"` | relative inside `MUSE_HOME` (no `..`) or explicit absolute private path; must differ from `mail.db` |
| `retention_days` | `30` | `30` | `1..3650` |
| `max_messages` | `1000` | `1000` | `1..100000` |
| `max_text_bytes` | `65536` | `65536` | `1..131072` (UTF-8 bytes) |
| `max_subject_bytes` | `4096` | `4096` | `1..16384` (serialized UTF-8 JSON bytes) |
| `max_db_bytes` | `10485760` | `10485760` | `16384..536870912` (serialized UTF-8 bytes and SQLite live bytes) |

When both `local_inbox` and `director_inbox` are present and non-null in `config.json`, startup and diagnostics fail closed.

## Unsupported Configurations

- Binding `0.0.0.0` directly on a host (non-container) or without `MUSE_ALLOW_CONTAINER_LISTEN=1`.
- Plain HTTP for non-loopback `public_url` or `peer_url`, or URLs with embedded credentials, fragments, whitespace, or control characters.
- Sharing one `MUSE_HOME` across multiple concurrent `bridge.py serve` processes.
- Sharing the same database file between `mail.db` and `local_inbox`.
- Enabling `cloudflare=true` without a trusted connector that overwrites `CF-Connecting-IP`.
- Symlinked or hardlinked state, database, token, or export files, or group/world-accessible directories/files.
- Configuring both `local_inbox` and `director_inbox` simultaneously.
