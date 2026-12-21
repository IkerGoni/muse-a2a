# Protocol Reference

Muse A2A implements small, deterministic subsets of MCP Streamable HTTP (`2025-11-25`) and A2A (`1.0`). Do not assume full specification conformance beyond what is listed here.

## MCP Endpoint (`POST /mcp`)

- Requires `Authorization: Bearer <mcp-token>`.
- Enforces `Origin` header (`None` or exact `public_url`), `MCP-Protocol-Version: 2025-11-25` (when provided), `128 KiB` request body cap, and `180/min` per-token rate limit.
- Half-closed connections are drained before threaded token lookup so complete submitted requests still commit cleanly; mid-body disconnects return HTTP `499`.
- Supported methods: `initialize`, `ping`, `tools/list`, `tools/call`, and `notifications/*` without `id` (`202`).

### Six Exposed Tools

| Tool | Required Args | Optional Args | Purpose |
|---|---|---|---|
| `inbox_list` | — | `offset`, `limit` (`1..100`) | List pending task IDs without consuming. |
| `inbox_claim` | `task_id` | — | Reserve one pending task and return private `lease`. |
| `inbox_release` | `task_id`, `lease` | — | Return an unfinished task to `pending`. |
| `inbox_reply` | `task_id`, `lease`, `text`, `idempotencykey` | `artifacts` | Complete a claim idempotently. |
| `send_message` | `to`, `text`, `idempotencykey` | `subject`, `effects` (`none` \| `external`), `correlationid`, `causationid`, `traceparent` | Send to configured remote peer alias or opt-in local inbox alias. |
| `get_task` | `task_id` | — | Poll a task ID previously returned by `send_message` for the same actor. |

String identifiers disallow ASCII control characters. `text` disallows NUL bytes (`\x00`). `subject` must be a JSON object serializable with `allow_nan=False`.

## A2A Endpoint (`POST /agents/<mailbox>`)

- Requires `Authorization: Bearer <a2a-token>`.
- Supports `SendMessage` (legacy alias `message/send`) and `GetTask` (legacy alias `tasks/get`).
- Enforces `max_pending` (default `1000` active `pending` + `claimed` jobs) on new submissions; idempotent replays still succeed when full.
- All sends return immediately (`TASK_STATE_SUBMITTED`), even if a caller requests blocking behavior.
- No streaming, task continuation, or push notifications.
- `historyLength` (when supplied) must be a non-negative integer.
- Each `a2a` actor can query only its own submissions.

## Agent Card and Peek Endpoints

- `GET /agents/<mailbox>/.well-known/agent-card.json`: Public metadata listing endpoint URL, protocol version (`1.0`), `streaming: false`, `pushNotifications: false`, and Bearer security scheme.
- `GET /peek/<mailbox>` (separate `peek_port`): Unauthenticated endpoint returning `empty` or a 64-character lowercase hex HMAC-SHA256 marker computed over a read-only, `max_pending`-bounded query (including expired claims with remaining attempts, without taking a write lock). Supports `ETag` / `If-None-Match` (`304`), `Cache-Control: private, no-cache`, and `60/min` per-IP rate limiting.

### `hook.py` Scheduler Contract

Poll `GET /peek/<mailbox>` every `300s` without conditional headers. Pass `(state, now_unix_seconds, status_code, body)` to `hook.tick(...)` (use `0` and `""` on network errors). Persist `state`:

- Returns `('wake', <marker>)` when non-empty marker changes or every `21600s` (6h).
- Returns `('wake', 'mailbox unreachable')` after `3600s` (1h) continuous errors, throttled to once per `86400s` (24h).
- Returns `('silent', None)` otherwise.

## Idempotency and Retention Mismatch

- **Inbound A2A:** Keyed by `(peer, metadata.idempotencykey or messageId)` with SHA-256 payload fingerprint. Identical retries return the existing task; modified payloads raise `Idempotency conflict`.
- **MCP Replies:** Keyed by `[actor, lease, text, idempotencykey, artifacts]`. Identical retries on a `done` task return the completed task; modified replies raise `Reply conflict`.
- **Outbound Remote:** Recorded in `outgoing` before the HTTP call (storing `(actor, idem, fingerprint, mid, created)` plus destination alias in `outgoing_dest`, never message bodies). Definitive preacceptance rejections (`HTTP 401`/`403`, or `HTTP 200` strictly matched JSON-RPC 2.0 errors with matching `id`, no `result`, no extra keys, and code `-32600`, `-32601`, or `-32602`) release the local reservation so the caller may perform a deliberate retry with the same key after fixing the cause (never auto-retried). For all ambiguous outcomes (timeouts, `5xx`, other HTTP statuses, malformed/mismatched responses, or generic/ambiguous JSON-RPC error codes), `result` remains `NULL` and retries under the same key fail with `Delivery unconfirmed. Reconcile with peer using messageId <mid>`. **Retention exception:** unconfirmed rows (`result IS NULL`) are exempt from automatic `retention_days` expiry so the uncertainty guard and `doctor --json` `unconfirmed` count persist across cleanup and restarts until explicit reconciliation (confirmed rows with `result IS NOT NULL` still expire normally). Operationally, the key remains blocked, `unconfirmed` stays non-zero, and unresolved guard rows accumulate until reconciled. Never retry unconfirmed sends under a new key; reconcile with the peer first.
- **Outbound Local (`mail.db` vs. `local_inbox` retention mismatch):**
  - If `mail.db` retention (`7d` default) expires `outgoing` before `local_inbox` (`30d` default) expires `inbox_items`, an identical retry matches `request_fingerprint` in `inbox.db`, returns the original sender-specific minimal receipt, and re-populates `outgoing` without duplicating the message. Modified payloads fail with `Idempotency conflict`. `get_task` falls back read-only to `local_inbox` strictly scoped to the requesting actor (returning `Unknown remote task` for other actors).
  - If `local_inbox` expires before `mail.db`, `get_task` returns `Task not found` (or `Unknown remote task` once `outgoing` also expires).
