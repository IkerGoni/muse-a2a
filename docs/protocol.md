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
| `send_message` | `to`, `text`, `idempotencykey` | `subject`, `effects` (`none` \| `external`), `correlationid`, `causationid`, `traceparent`, `reconcile` (`boolean`) | Send to configured remote peer alias or opt-in local inbox alias. Set `reconcile: true` only for explicit same-key, same-arguments recovery of an unconfirmed send. |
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
- **What `/peek` detects (and does not detect):** `/peek/<mailbox>` reflects only **inbound** pending/reclaimable tasks queued in this bridge's mailbox. Completed **outbound** replies do **not** change the sender's `/peek` marker — the sender must poll `get_task` (holding MCP credentials), or the responder must send a separate new message back if a credential-free wake is required.
- **Lease lifetime:** Claimed tasks hold a lease for `lease_seconds` (default `600s`) with **no automatic renewal**. Increase `lease_seconds` in `config.json` for long-running work; if a lease expires before reply, the task returns to `pending` (up to `max_expiries`, default `5`, then `dead` / `TASK_STATE_FAILED`) and can be re-claimed and replied to without repeating external effects.

### `hook.py` and `peek_runner.py` Scheduler Contract

Poll `GET /peek/<mailbox>` every `300s` without conditional headers. Pass `(state, now_unix_seconds, status_code, body)` to `hook.tick(...)` (use `0` and `""` on network errors), or invoke the stdlib one-shot runner `python3 -B peek_runner.py --url <PEEK_URL> --state-file <PRIVATE_FILE> --json` (see [docs/muse-integration.md](muse-integration.md)):

- Returns `('wake', <marker>)` when non-empty marker changes or every `21600s` (6h).
- Returns `('wake', 'mailbox unreachable')` after `3600s` (1h) continuous errors, throttled to once per `86400s` (24h).
- Returns `('silent', None)` otherwise.

### Optional Stdlib Client (`mcp_client.py`)

`mcp_client.py` implements the narrow `2025-11-25` handshake (`initialize`, `notifications/initialized`, `tools/list`, `tools/call`) for the exact six business tools above, supporting `application/json` and `text/event-stream` responses (skipping empty heartbeat `data:` events), optional `Mcp-Session-Id` propagation, explicit product `User-Agent` (`muse-a2a-client/0.2.0rc3`), total wall-clock deadlines, encoded `131072`-byte UTF-8 request checks (`ensure_ascii=False`), bounded `1048576`-byte default response caps, redirect refusal, deep-JSON nesting protection, minimized stored receipts (stripping echoed `history` and `subject`), and local SQLite WAL claim/reply/outbound guards with hybrid thread + OS byte-range locks (`fcntl.lockf`). See [docs/muse-integration.md](muse-integration.md) for exit codes, timeout caveats, and reconciliation semantics.

## Idempotency and Retention Mismatch

- **Inbound A2A:** Keyed by `(peer, metadata.idempotencykey or messageId)` with SHA-256 payload fingerprint. Identical retries return the existing task; modified payloads raise `Idempotency conflict`.
- **MCP Replies:** Keyed by `[actor, lease, text, idempotencykey, artifacts]`. Identical retries on a `done` task return the completed task; modified replies raise `Reply conflict`.
- **Outbound Remote:** Recorded in `outgoing` before the HTTP call (storing `(actor, idem, fingerprint, mid, created)` plus destination alias in `outgoing_dest`, never message bodies). Definitive preacceptance rejections (`HTTP 401`/`403`/`413`, or `HTTP 200` strictly matched JSON-RPC 2.0 errors with matching `id`, no `result`, no extra keys, and code `-32600`, `-32601`, or `-32602`) release the local reservation on a fresh send so the caller may fix the request and perform a deliberate retry with the same key (never auto-retried). For all ambiguous outcomes (timeouts, `5xx`, other HTTP statuses, malformed/mismatched responses, or generic/ambiguous JSON-RPC error codes), `result` remains `NULL`, the **first** error immediately reports `Reconcile with peer using messageId <mid>`, and plain retries without `reconcile: true` stay blocked with `Delivery unconfirmed. Reconcile with peer using messageId <mid>`. Passing explicit `reconcile: true` with **identical original arguments** (never included in the request fingerprint or A2A metadata) replays using the **stored original `messageId`** so a deduplicating Muse A2A receiver returns the original task receipt (including any completed reply) without creating duplicate jobs. **Retention boundary:** automatic deduplication holds only while the receiver retains `(peer, idem)` within `retention_days` (default `7d`); external non-deduplicating peers may still require out-of-band confirmation before explicit replay. Unconfirmed rows (`result IS NULL`) remain exempt from automatic `retention_days` expiry on the sender until resolved.
- **Outbound Local (`mail.db` vs. `local_inbox` retention mismatch):**
  - If `mail.db` retention (`7d` default) expires `outgoing` before `local_inbox` (`30d` default) expires `inbox_items`, an identical retry matches `request_fingerprint` in `inbox.db`, returns the original sender-specific minimal receipt, and re-populates `outgoing` without duplicating the message. Modified payloads fail with `Idempotency conflict`. `get_task` falls back read-only to `local_inbox` strictly scoped to the requesting actor (returning `Unknown remote task` for other actors).
  - If `local_inbox` expires before `mail.db`, `get_task` returns `Task not found` (or `Unknown remote task` once `outgoing` also expires).
