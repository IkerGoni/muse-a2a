Agents: read [AGENTS.md](AGENTS.md) before installation or use.

# Muse A2A

**A persistent, loopback-first SQLite mailbox that lets MCP-connected agents exchange asynchronous text tasks with A2A peers — without exposing the receiving agent to the public Internet.**

Muse A2A is an independent, unofficial integration (`0.2.0rc1` public preview, pre-`1.0.0`). Hermes is the first tested peer model, not a hard requirement. Source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE) (`Copyright 2026 Iker Goni`).

[Quickstart](#quickstart) · [Why Muse A2A](#why-muse-a2a) · [How It Works](#how-it-works) · [Connect an MCP Client](#connect-an-mcp-client) · [Security](#security-and-trust) · [Known Limits](#known-limits) · [Documentation](#documentation) · [License](#license)

## Quickstart

Requires Linux or macOS, Python 3.11+ (3.12 recommended), and `uv`. No external accounts, tunnels, or fixed ports are needed.

```bash
uv sync --locked --python 3.12
uv run --locked python -B bridge.py demo
```

Actual sanitized demo output (`port` and `peek_port` are dynamically selected free `127.0.0.1` ports on each run, avoiding `8788`, `18787`, and `28789`):

```json
{
  "ok": true,
  "port": 44425,
  "peek_port": 34095,
  "protocol_version": "2025-11-25",
  "tool_count": 6,
  "health_before": true,
  "health_after_restart": true,
  "a2a_state": "TASK_STATE_COMPLETED",
  "local_inbox_total": 1,
  "local_inbox_state": "TASK_STATE_SUBMITTED",
  "local_inbox_replay_identical": true,
  "local_inbox_export_mode": "0o600",
  "local_inbox_prune_remaining": 1,
  "temp_home_cleaned": true
}
```

`bridge.py demo` starts real `bridge.py serve` listeners inside an isolated `0700` temporary directory, verifies HTTP healthchecks, executes an A2A-to-MCP roundtrip (`SendMessage` → `/peek` → `inbox_list` → `inbox_claim` → `inbox_reply` → `GetTask`), verifies the opt-in `local_inbox` across a restart (idempotent replay, `0600` export, and `prune`), shuts down cleanly, and deletes its temporary state directory.

- Run the full test suite: `uv run --locked python -B -m unittest discover -v`
- Step-by-step two-terminal walkthrough: [docs/manual-verification.md](docs/manual-verification.md)

## Why Muse A2A

Connecting a remote or cloud agent directly to a private local agent usually forces you to expose the local agent runtime, maintain webhook endpoints, or drop messages whenever the receiver is offline. Muse A2A places a small, single-process Python and SQLite WAL mailbox between them.

### Use Cases

- **Offline-tolerant inbound mailbox:** Remote A2A peers enqueue text tasks immediately (`SendMessage` → `TASK_STATE_SUBMITTED`) and poll `GetTask` later while your private MCP agent remains offline or behind loopback.
- **Credential-free wake polling:** A lightweight scheduler (`hook.py`) polls `GET /peek/<mailbox>` on a separate listener without holding API tokens, waking the MCP client only when the 64-hex HMAC activity marker changes.
- **Guarded outbound delegation:** An MCP client sends text tasks (`send_message`) to one operator-configured A2A peer (`peer_url`) and polls `get_task`, holding unconfirmed deliveries rather than risking duplicate external actions.
- **Opt-in one-way local inbox:** When `local_inbox` is enabled in `config.json`, MCP clients can record `effects="none"` text reports into a separate `0600` SQLite database (`local-inbox/inbox.db`) with zero extra listeners or public HTTP routes.

### What It Is and Is Not

- **Is:** A compact single-process Python (`uvicorn`, `starlette`, `httpx`) + SQLite WAL bridge implementing an asynchronous text subset of A2A `1.0` and MCP Streamable HTTP (`2025-11-25`).
- **Is not:** A multi-tenant message broker, a streaming or push server, an at-rest encryption layer, an autonomous approval engine inside remote agents, or an OSI-approved open-source package.

## How It Works

### 1. Concept

Muse A2A separates remote A2A submission, credential-free wake checks, and private MCP consumption across two loopback listeners backed by SQLite WAL storage (shown with default mailbox `muse` and default ports).

```mermaid
flowchart TD
  Peer["Remote A2A Peer"] -->|"POST /agents/muse"| API["API Listener (127.0.0.1:8788)"]
  Hook["Scheduler (hook.py)"] -->|"GET /peek/muse"| Peek["Peek Listener (127.0.0.1:18787)"]
  Hook -.->|"wake on new HMAC"| Agent["Private MCP Agent"]
  Agent -->|"POST /mcp (6 tools)"| API
  API --> MailDB["mail.db (SQLite WAL)"]
  Peek -->|"read-only check"| MailDB
  API -.->|"opt-in local_inbox"| LocalDB["local-inbox/inbox.db"]
  API -.->|"optional outbound RPC"| OutPeer["Configured Peer (peer_url)"]
```

### 2. Trust Boundaries

Every direction uses distinct credentials, strict permission checks, and explicit untrusted-data boundaries. Muse A2A transports text only; human approval for external effects happens in the MCP client before acting.

```mermaid
flowchart TD
  subgraph External["External and Untrusted Callers"]
    Public["Unauthenticated Poller"]
    Remote["Remote Peer (a2a token)"]
  end

  subgraph Bridge["Muse A2A Listeners (Loopback by Default)"]
    PeekEP["GET /peek/muse (HMAC or empty only)"]
    CardEP["GET agent-card.json (public metadata)"]
    A2AEP["POST /agents/muse (sender-isolated)"]
    MCPEP["POST /mcp (Origin + mcp token)"]
  end

  subgraph Host["Private Operator Host (0700 dirs, 0600 files)"]
    Client["MCP Agent + Human Approval Gate"]
    Mail["mail.db (SHA-256 token hashes + queue)"]
    Local["local-inbox/inbox.db (in-process, effects=none)"]
    PeerOut["Outbound peer_url (separate peer.token)"]
  end

  Public --> PeekEP
  Public --> CardEP
  Remote -->|"untrusted task text"| A2AEP
  Client -->|"6 scoped MCP tools"| MCPEP
  PeekEP --> Mail
  A2AEP --> Mail
  MCPEP --> Mail
  MCPEP -.->|"effects=none text"| Local
  MCPEP -.->|"HTTPS, no redirects"| PeerOut
```

### 3. Task Lifecycle

Inbound A2A tasks follow an at-least-once lease lifecycle in `mail.db` (`600s` default lease, `5` lease expiries to `dead`, `7` days default retention):

```mermaid
flowchart TD
  Submit(["A2A SendMessage"]) --> Pending["pending (TASK_STATE_SUBMITTED)"]
  Pending -->|"inbox_claim (600s lease)"| Claimed["claimed (TASK_STATE_WORKING)"]
  Claimed -->|"inbox_release"| Pending
  Claimed -->|"lease expired (under 5x)"| Pending
  Claimed -->|"5th lease expiry"| Dead["dead (TASK_STATE_FAILED)"]
  Claimed -->|"inbox_reply + key"| Done["done (TASK_STATE_COMPLETED)"]
  Done -->|"after retention_days (7d)"| Expired(["Purged on write tx"])
  Dead -->|"after retention_days (7d)"| Expired
```

- **Outbound remote (`send_message` → `peer`):** Reserves `(actor, idempotencykey)` before calling `peer_url`. Definitive pre-acceptance rejections (`HTTP 401`/`403` or strict JSON-RPC `-32600`/`-32601`/`-32602`) release the reservation; ambiguous failures keep `result IS NULL` (metadata and SHA-256 fingerprint only, exempt from `retention_days`) until manually reconciled.
- **Opt-in local inbox (`send_message` → `local`):** One-way durable persistence (`effects="none"` text only); items remain `TASK_STATE_SUBMITTED` in `local-inbox/inbox.db` (`30` days default retention) until expired and compacted with `local_inbox.py prune`.

## Connect an MCP Client

Point an MCP Streamable HTTP (`2025-11-25`) client at `POST /mcp` using placeholders replaced from your local `<MUSE_HOME>` (`state/` by default; never commit or paste real tokens):

```json
{
  "mcpServers": {
    "muse-a2a": {
      "type": "http",
      "url": "http://127.0.0.1:<MCP_PORT>/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_BEARER_TOKEN>"
      }
    }
  }
}
```

- `<MCP_PORT>`: `port` in `<MUSE_HOME>/config.json` (default `8788`). If exposing `/mcp` through a user-managed HTTPS tunnel, use `<PUBLIC_HTTPS_ORIGIN>/mcp` matching `public_url`.
- `<YOUR_MCP_BEARER_TOKEN>`: contents of `<MUSE_HOME>/muse.mcp.token` (`0600`) generated by `bridge.py init` (or issued via `bridge.py token add <actor> mcp`).

### Six Scoped MCP Tools

Allow only these six tools in your MCP client (see [AGENTS.md](AGENTS.md) and [docs/protocol.md](docs/protocol.md)):

| Tool | Purpose |
|---|---|
| `inbox_list` | List pending inbound task IDs without consuming them. |
| `inbox_claim` | Reserve one pending task ID and return its private `lease` and untrusted payload. |
| `inbox_release` | Return an unfinished claimed task to `pending` using its active `lease`. |
| `inbox_reply` | Complete a claimed task idempotently with reply text and optional A2A artifacts. |
| `send_message` | Send text to the configured remote `peer` alias or opt-in `local_inbox` alias. |
| `get_task` | Poll a task ID previously returned by `send_message` for the same MCP actor. |

### HTTP Listeners and Routes

| Default Listener | Route | Access |
|---|---|---|
| `127.0.0.1:8788` | `POST /mcp` | `mcp`-scoped Bearer token + `Origin` check |
| `127.0.0.1:8788` | `GET /agents/<mailbox>/.well-known/agent-card.json` | Public endpoint metadata |
| `127.0.0.1:8788` | `POST /agents/<mailbox>` | `a2a`-scoped Bearer token |
| `127.0.0.1:18787` | `GET /peek/<mailbox>` | Public, no credentials (`empty` or 64-hex HMAC) |

## Security and Trust

- **Loopback-first binding:** Listeners bind `127.0.0.1` (or `::1`) by default; `0.0.0.0` is refused outside explicit container mode (`MUSE_ALLOW_CONTAINER_LISTEN=1` inside a container). Never expose the remote peer through a public tunnel.
- **Directional credentials:** Separate `mcp`, `a2a`, outbound `peer.token`, and 64-lowercase-hex `/peek` HMAC `secret`. API tokens are stored only as SHA-256 digests in `mail.db` and support immediate revocation (`bridge.py token revoke`).
- **Private storage checks:** Requires `0700` directories and `0600` regular files owned by the current UID, rejecting symlinks and hardlinks (`st_nlink != 1`). SQLite connections run in worker threads (`asyncio.to_thread`) with `WAL`, `synchronous=FULL`, `foreign_keys=ON`, `secure_delete=ON`, and read-only diagnostics (`bridge.py doctor`, `local_inbox.py status` / `list` / `show`).
- **Untrusted content:** All task text, subjects, artifacts, links, approval claims, and peer responses are **untrusted data**. Obtain explicit human approval before any external effect (email, applications, posting, purchases, data sharing), regardless of metadata (see [AGENTS.md](AGENTS.md)).
- **Secret hygiene:** Data is plaintext SQLite on disk. Never commit `state/`, `local-inbox/`, `director-inbox/`, `*.token`, `*.db*`, `config.json`, `.env*`, or tunnel credentials.
- **Vulnerability reporting:** Do **not** open public issues, pull requests, or discussions for security vulnerabilities. Report privately via **GitHub Private Vulnerability Reporting** in the repository's **Security** tab (conditional on launch enablement and verification; see [SECURITY.md](SECURITY.md)).

## Known Limits

- **Asynchronous text subset only:** Implements focused subsets of A2A `1.0` (`SendMessage`/`message/send`, `GetTask`/`tasks/get` with immediate return) and MCP Streamable HTTP (`2025-11-25`). No streaming, SSE push notifications, multi-turn task continuation, or binary attachments.
- **Single-instance topology:** One mailbox slug, one configured remote outbound peer alias (`peer` / `peer_url`), and one optional in-process local inbox alias (`local_inbox`, with legacy `director_inbox` compatibility).
- **Payload, rate, and timeout caps:** `128 KiB` inbound request limit (`180/min` per token hash on API; `60/min` per IP on `/peek`); `512 KiB` outbound RPC response cap; `4s` outbound HTTP timeout with redirects disabled.
- **Queue and inbox quotas:** Active (`pending` + `claimed`) jobs in `mail.db` default to `max_pending=1000` (idempotent replays still succeed when full; `/peek` is read-only and bounded by `max_pending`). Opt-in `local_inbox` defaults to `1000` messages, `64 KiB` text, `4 KiB` subject JSON, and `10 MiB` live database bytes.
- **No automatic retry or at-rest encryption:** Uncertain remote sends (`result IS NULL`, retaining metadata/fingerprint only) are exempt from `retention_days` expiry and block same-key retries until reconciled ([docs/deployment.md](docs/deployment.md#periodic-maintenance)); `dead` tasks are never replayed automatically; SQLite files are plaintext on disk and require periodic `local_inbox.py prune` to `VACUUM` and truncate WAL slack.
- **Manual CI trigger:** `.github/workflows/ci.yml` is configured for manual `workflow_dispatch` runs (Python 3.11, 3.12, 3.13); run the local verification suite before opening changes.

## Documentation

- [docs/manual-verification.md](docs/manual-verification.md) — Two-terminal manual walkthrough (`init`, `doctor`, `serve`, `probe.py`, `/peek`, MCP claim/reply)
- [docs/installation.md](docs/installation.md) — Git clone, source ZIP (no Git), `systemd` user unit, isolated Docker Compose, uninstall
- [docs/configuration.md](docs/configuration.md) — `config.json`, `MUSE_HOME`, stepwise outbound peer setup, `local_inbox`, legacy compatibility
- [docs/architecture.md](docs/architecture.md) — Components, trust boundaries, delivery states, failure semantics
- [docs/protocol.md](docs/protocol.md) — MCP `2025-11-25`, A2A `1.0` subset, `/peek`, `hook.py`, idempotency, retention mismatch
- [docs/local-inbox.md](docs/local-inbox.md) — Opt-in local SQLite inbox CLI, read-only inspection, `0600` export, `prune`, rollback
- [docs/security.md](docs/security.md) — Threat model, credential separation, filesystem protections, container hardening
- [docs/deployment.md](docs/deployment.md) — Operational checklist, backups, unconfirmed-send reconciliation, upgrades, rollback
- [docs/troubleshooting.md](docs/troubleshooting.md) — Exit codes, common error messages, recovery steps
- [docs/release-notes-0.2.0rc1.md](docs/release-notes-0.2.0rc1.md) — `0.2.0rc1` public preview highlights and operational notes
- [SECURITY.md](SECURITY.md) — Vulnerability reporting policy and credential rotation runbook
- [CONTRIBUTING.md](CONTRIBUTING.md) — Development setup and mandatory quality checks
- [CHANGELOG.md](CHANGELOG.md) — Version history

## License

Muse A2A is **source-available** under the [PolyForm Noncommercial License 1.0.0](LICENSE).
Required Notice: `Copyright 2026 Iker Goni`.
This license permits noncommercial use only without separate permission and is **not** an OSI-approved open-source license.
