# Architecture

Muse A2A is a single-process, dual-listener Python bridge designed to keep private agents off the public Internet while enabling asynchronous text messaging over A2A `1.0` and MCP Streamable HTTP (`2025-11-25`).

## Components

```mermaid
flowchart TB
  subgraph External["External / Tunnel Edge"]
    A2AClient["Remote A2A Peer"]
    MCPClient["MCP Client"]
    Cron["Scheduler Polling /peek"]
  end

  subgraph Bridge["Muse A2A Process (bridge.py)"]
    API["API Listener (port 8788)"]
    PEEK["Peek Listener (port 18787)"]
    Core["core.Store (mail.db)"]
    PeerMod["peer.py (outbound RPC)"]
    LocalMod["local_inbox.py (opt-in, in-process)"]
  end

  subgraph Storage["Private State Directory (0700)"]
    MailDB["mail.db (0600, SQLite WAL)"]
    LocalDB["local-inbox/inbox.db (0600, SQLite WAL)"]
    Cfg["config.json + *.token (0600)"]
  end

  A2AClient -->|"POST /agents/mailbox (a2a Bearer)"| API
  MCPClient -->|"POST /mcp (mcp Bearer)"| API
  Cron -->|"GET /peek/mailbox (no auth)"| PEEK
  API --> Core
  PEEK --> Core
  API --> PeerMod
  API --> LocalMod
  Core --> MailDB
  LocalMod --> LocalDB
  Bridge -.-> Cfg
```

- `bridge.py`: CLI entrypoint (`init`, `doctor`, `serve`, `token`, `healthcheck`, `demo`), configuration validation, container listen-host guard, and dual Uvicorn listener supervision sharing one signal handler (`SIGINT`, `SIGTERM`).
- `server.py`: Starlette HTTP routes for `/mcp`, `/agents/<mailbox>`, agent card, and `/peek/<mailbox>`. Validates tool arguments strictly and offloads all SQLite work to worker threads via `asyncio.to_thread`.
- `core.py`: SQLite WAL mailbox (`jobs`, `outgoing`, `outgoing_dest`, `tokens`), message normalization, lease transitions, retention expiry, and non-mutating `inspect()`.
- `peer.py`: Outbound A2A JSON-RPC client (`trust_env=False`, `follow_redirects=False`, 4s timeout, 512 KiB response cap) and routing between the configured remote peer and the opt-in local inbox.
- `local_inbox.py`: Opt-in private local SQLite inbox (separate DB, `effects="none"` text only, serialized UTF-8 byte bounds, freelist-aware accounting, `prune` compaction, minimal private export, and read-only inspection CLI).
- `director_inbox.py`: Thin backwards-compatibility wrapper re-exporting `local_inbox` under the legacy module and symbol names.
- `hook.py`: Portable scheduler state machine consuming `/peek/<mailbox>` responses without credentials.
- `peek_runner.py`: Optional stdlib one-shot `/peek` runner wrapping `hook.tick(...)` with `flock` locking, atomic `0600` state writes, redirect refusal, and `--dry-run`.
- `mcp_client.py`: Optional stdlib MCP Streamable HTTP (`2025-11-25`) client exposing the exact six business tools with separate `token_file` and `surrogate` auth/proxy boundaries and private WAL state.
- `probe.py`: Minimal synthetic loopback A2A client for manual checks (supports `--actor`).
- `scripts/extract_release_zip.py`: Canonical pure-Python fail-closed ZIP verifier and atomic `0700`/`0600` extractor.
- `demo.py`: Self-contained dynamic loopback demonstration exercising real processes and temporary storage.

## Trust Boundaries

1. **Public unauthenticated routes:** `GET /peek/<mailbox>` reveals only `empty` or a 64-char HMAC-SHA256 marker (never task text or IDs). `GET /agents/<mailbox>/.well-known/agent-card.json` exposes only public endpoint metadata. Neither route exposes the opt-in local inbox.
2. **Inbound A2A boundary (`a2a` token):** Authenticated senders may submit `SendMessage` (`message/send`) and query only their own submitted task IDs via `GetTask` (`tasks/get`). They cannot read other senders' tasks, claim inbox items, or access the local inbox.
3. **MCP client boundary (`mcp` token):** Authenticated MCP clients share the mailbox queue (`inbox_list`, `inbox_claim`, `inbox_release`, `inbox_reply`) and maintain actor-scoped outbound history (`send_message`, `get_task`).
4. **Local inbox boundary (in-process):** Never opens an HTTP listener, never appears in `/peek` or the agent card, and rejects `effects="external"` and non-text parts. `mail.db` stores only a minimal receipt (no local body text or subject values).
5. **Untrusted content boundary:** All message text, subjects, artifacts, links, and peer responses are untrusted data. The bridge transports text only and never executes task content or enforces remote agent approvals.

## Delivery Semantics

It is critical to distinguish four separate states:

1. **Accepted:** The HTTP request passed auth, scope, origin, size, and schema validation.
2. **Stored:** SQLite committed the row (`TASK_STATE_SUBMITTED` in `jobs` or `inbox_items`).
3. **Claimed / Processing:** An MCP client received a private lease (`TASK_STATE_WORKING`). At-least-once delivery means expired leases return to `pending` up to `max_expiries`, then move to `dead` (`TASK_STATE_FAILED`).
4. **Completed / Responded:** An MCP client called `inbox_reply` with the active lease and idempotency key (`TASK_STATE_COMPLETED`). The opt-in local inbox is one-way durable storage: stored items stay `TASK_STATE_SUBMITTED` until retention expiry or manual `prune`.

## Failure Scenarios

- **Receiving MCP client offline:** Remote A2A `SendMessage` requests still accept and persist in `mail.db`; `/peek/<mailbox>` stays non-empty until the client returns and claims them.
- **Bridge offline:** Inbound senders receive connection errors and must retry using the same `messageId` / `idempotencykey`. Outbound callers receive an error and must reconcile before retrying under any new key.
- **Mailbox full (`max_pending`):** New inbound `SendMessage` submissions are rejected with `Mailbox pending limit reached` once active (`pending` + `claimed`) jobs reach `max_pending` (default `1000`). Idempotent replays of already-stored keys continue to succeed.
- **Uncertain outbound delivery:** Definitive fresh pre-acceptance rejections (`HTTP 401`/`403`/`413` and strictly matched JSON-RPC 2.0 `-32600`/`-32601`/`-32602` errors with matching `id`) release the fresh reservation for deliberate same-key retry. Outbound sends and reconciles are serialized per `(actor, idempotencykey)` in-process and across processes using a private `0600` byte-range lock file so a late rejection from an earlier attempt cannot delete an overlapping reconcile's reservation. A receiver `Idempotency conflict` (`-32602`) means the key was **already accepted** with a different `messageId` or payload — not rejected before acceptance. For any ambiguous failure (timeout, `5xx`, disconnect, or invalid/mismatched JSON) after reservation — or any rejection during `reconcile: true` after an earlier uncertain send — `outgoing.result` remains `NULL`, unconfirmed metadata/SHA-256 guards survive `retention_days` expiry until reconciliation, and errors report `Reconcile with peer using messageId <mid>`. Un-encodable UTF-8 text (such as lone surrogates) is rejected before reserving.
- **Lost `inbox_claim` acknowledgement:** If the bridge commits a claim lease but the acknowledgement is lost, the task stays hidden (`claimed`) until `lease_seconds` elapses, then returns to `pending` (up to `max_expiries`).
- **Local inbox quota failure:** Quota errors during a new local send roll back the inbox insert and delete the unconfirmed reservation in `mail.db` so no orphan record remains.
- **Crash between local inbox commit and `mail.db` receipt update:** Retrying `send_message` with identical arguments matches `request_fingerprint` in `local-inbox/inbox.db`, returns the original minimal receipt, and finishes updating `mail.db` without creating duplicates.
- **Process crash mid-claim:** Unfinished claims remain `claimed` until `lease_seconds` elapses, then recover lazily on the next write transaction.
