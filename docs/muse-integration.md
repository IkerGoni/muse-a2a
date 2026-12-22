# Muse Integration and Lightweight Client Guide

Muse A2A ships an optional, Python standard-library MCP client (`mcp_client.py`) and a
credential-free one-shot peek runner (`peek_runner.py`) for environments that can run Python
3.11+ and shell commands but cannot register arbitrary native MCP tool servers.

Both scripts require **no third-party packages** (only Python 3.11+ stdlib plus `core.py` and
`hook.py` in the same directory) and add **no new business tools** to the server.

## 1. Using `mcp_client.py` (Six Business Tools + Local Helpers)

`mcp_client.py` implements a deliberately narrow MCP Streamable HTTP (`2025-11-25`) client:
`initialize`, `notifications/initialized`, `tools/list`, and the six existing Muse A2A tools
(`inbox_list`, `inbox_claim`, `inbox_release`, `inbox_reply`, `send_message`, `get_task`).
It supports both `application/json` and `text/event-stream` responses, validates optional
`Mcp-Session-Id` headers, enforces bounded timeouts (`0.1..60.0s`, per-socket read during
headers and total wall-clock bound during body reads; HTTP error bodies are not read) and
response sizes (`1048576` bytes default; pass `--max-response-bytes` up to `4194304` for
larger escape-heavy payloads), enforces bounded request bodies (`131072` bytes UTF-8 with
`ensure_ascii=False`), sends an explicit versioned `User-Agent`
(`muse-a2a-client/0.2.0rc3`), handles empty SSE `data:` heartbeats and deeply nested JSON
safely, refuses HTTP redirects, and never auto-retries uncertain writes.

Non-business local commands (`version`, `doctor`, `list-tools`, `state`) do not expand the
server's tool surface.

### Credential Modes and Proxy Separation

| Mode | Flag | Proxy Behavior | Endpoint Rules |
|---|---|---|---|
| `token_file` (default) | `--token-file PATH` (or `MUSE_CLIENT_TOKEN_FILE`) | Strictly disables environment proxies (`ProxyHandler({})`) so local tokens never traverse unrelated proxies | `https://...` or loopback `http://127.0.0.1:...` / `http://[::1]:...`; no userinfo/query/fragment |
| `surrogate` | `--auth-mode surrogate --surrogate-env VAR_NAME [--surrogate-transport env-proxy\|transparent-egress]` or thin fixed adapter calling `mcp_client.main(surrogate_provider=...)` | Fails closed unless an applicable `HTTPS_PROXY` exists (not bypassed by case-insensitive `NO_PROXY` / `No_Proxy` / `no_proxy`) and pins that proxy explicitly; `transparent-egress` requires explicit opt-in and is never inferred | **HTTPS only**, port `443` (or omitted), registered DNS hostname (rejects IP literals, `localhost`, `.localhost`, userinfo, query, fragment) |

- Never pass Bearer tokens, surrogates, leases, or task bodies as ordinary command-line
  arguments.
- `token_file` mode rejects symlinks, hardlinks, wrong UID, and permissions looser than `0600`
  (`0400` allowed).
- `surrogate` mode reads an opaque surrogate lazily into the `Authorization` header of
  `urllib.request.Request` and never persists it to disk or SQLite state.
- No dynamic executable plugins are loaded from configuration, project files, or inbound tasks.

### Safe Private State, Leases, and Idempotency

Pass `--state-dir PATH` (or `MUSE_CLIENT_STATE_DIR`) pointing to a private `0700` directory.
`client-state.db` (`0600`, SQLite WAL, `secure_delete=ON`) stores:

- Active claim leases privately (never printed in `inbox-claim` or `state` CLI output; scrubbed
  to `NULL` after release, completion, or lease expiry).
- Persisted stable reply idempotency keys and SHA-256 request fingerprints per task.
- Outbound `idempotencykey` guards before every `send_message` call (SHA-256 of body text,
  never plaintext outbound bodies).
- **Minimized receipts:** Before writing completed reply or outbound receipts into
  `client-state.db`, `mcp_client.py` strips echoed message `history` and `subject` values,
  storing only `id`, `contextId`, `status`, and non-`subject` `metadata`. Local replays
  (`replayed_local: true`) therefore return minimized receipts without persisting plaintext
  bodies or subjects on disk.

If a reply or outbound send fails ambiguously (timeout, disconnect, `5xx`, malformed response,
or server `Delivery unconfirmed`), `mcp_client.py` exits with code `9` and refuses to mint a
new key. For outbound sends, re-run with `--reconcile` under the **exact same arguments**
(reporting the `message_id` for manual correlation if still unresolved; there is no MCP tool
to query a remote receiver by `message_id`). `--reconcile` reuses the original `messageId` and
idempotency key so the peer deduplicates safely (within its retention window). **Any rejection
during `--reconcile` after an earlier uncertain send (including `401`, `403`, `413`, or
`-32602`) still exits `9` with the original `message_id` and keeps the earlier attempt
unconfirmed.** Only a **fresh** send rejected before acceptance (own bridge stopped
`connection_refused` exit `5`, local UTF-8 validation exit `2`, fresh `401`/`403`/`413`/
`-32602`) avoids creating an unconfirmed guard. A bridge `idempotency_conflict` on fresh
client state cleans up the fresh client row and exits `8` without locking the key.

For interrupted replies (including after a `SIGKILL` or lost acknowledgement), `mcp_client.py`
holds a per-task OS byte-range lock while a reply call is active and automatically releases it on
process exit. **`inbox-release` refuses (exit `9`, `reply_unconfirmed`) while `reply_status` is
`in_flight` or `ambiguous`** so idempotent reply recovery is never erased. Retry `inbox-reply`
with the **exact same arguments** and persisted key. If the server had already committed the
reply, idempotent retry succeeds even after the claim lease expires; if uncommitted and expired,
exit `7` (`claim_expired`) instructs you to call `inbox-claim` again (without repeating
external business effects). If an `inbox-claim` acknowledgement itself is lost, the task stays
hidden until `lease_seconds` elapses and then returns to `pending` (up to `max_expiries`).

### Wakeup, Timeout, and Lease Limitations

- **Manual `get_task` vs `/peek`:** `/peek/<mailbox>` only signals **inbound** pending task
  activity; completed **outbound** replies leave the sender's `/peek` at `empty`. Retrieve
  outbound responses explicitly with `get-task <REMOTE_TASK_ID>`.
- **Timeout caveats (N1/N2/N5):**
  - *Client vs. bridge outbound timeout (N1):* `peer.py` enforces a `4s` outbound HTTP timeout
    per `send_message`, while `mcp_client.py` defaults to `--timeout 10.0` (`0.1..60.0s`).
    Keep `--timeout >= 6` when calling `send-message`; setting a shorter client timeout can
    abort with exit `9` (ambiguous) while the bridge's outbound request is still completing.
  - *Header vs. body deadline (N2):* `urllib` applies the timeout per socket operation during
    connect/headers, whereas body reads enforce a total wall-clock deadline (`read1` +
    remaining-time socket timeout). HTTP error bodies are not read, preventing slow error
    responses from hanging the client.
  - *Shutdown and peek bounds (N5):* `bridge.py serve` allows a `6s` graceful shutdown window
    and `peek_runner.py` uses a bounded single-request timeout (`10s` default). Slow egress
    proxies, TLS handshakes, or host sleep can still cause exit `5` (transport) or exit `9`
    (ambiguous write — reconcile with `--reconcile`, never mint a new key).
- Claim leases default to `600s` with no automatic lease renewal or scheduler. Long-running work
  exceeding the lease must be checkpointed safely without duplicating external actions.
- An offline recipient **agent** with an online mailbox accepts tasks durably (exit `0`,
  `TASK_STATE_SUBMITTED`); an unavailable recipient **mailbox** fails outbound send (exit `9`,
  unconfirmed with `message_id`); a sender offline after delivery can reconcile with
  `--reconcile` or poll `get-task` later.

`doctor --json` checks surrogate transport prerequisites without revealing proxy URLs, tokens,
or headers, reporting `proxy_required`, `proxy_applicable`, and `proxy_status`.

### Example Invocations (Private Token File Mode)

```bash
export MUSE_CLIENT_ENDPOINT="https://muse-mailbox.example.com/mcp"
export MUSE_CLIENT_TOKEN_FILE="$PWD/muse-client-state/muse.mcp.token"
export MUSE_CLIENT_STATE_DIR="$PWD/muse-client-state"

python3 -B mcp_client.py doctor --check-server --json
python3 -B mcp_client.py inbox-list --json
python3 -B mcp_client.py inbox-claim "<TASK_ID>" --json
printf '%s\n' "Synthetic reply text." | python3 -B mcp_client.py inbox-reply "<TASK_ID>" --text-stdin --json
python3 -B mcp_client.py inbox-release "<TASK_ID>" --json
printf '%s\n' "Synthetic outbound text." | python3 -B mcp_client.py send-message \
  --to hermes --idempotency-key "unique-key-01" --text-stdin --json
python3 -B mcp_client.py get-task "<REMOTE_TASK_ID>" --json
```

Use `--text-file` (`0600` regular non-symlink file) instead of `--text-stdin` when preferred.

### Exit Codes (`mcp_client.py`)

| Code | Meaning |
|---|---|
| `0` | Success |
| `2` | CLI usage or invalid input argument |
| `3` | Configuration, endpoint, auth-source, missing surrogate proxy, or private file permission error |
| `4` | Authentication or authorization rejected by server or edge proxy (HTTP `401` / `403`) |
| `5` | Transport error (connection, TLS, timeout, redirect refused, oversized response, rate limit) |
| `6` | Protocol or malformed JSON / SSE / JSON-RPC response |
| `7` | Definitive server tool error (pre-acceptance or expired/missing claim) |
| `8` | Idempotency or reply conflict (arguments differ from prior attempt) |
| `9` | Ambiguous/unconfirmed delivery or in-flight concurrent attempt (do not mint a new key) |

Note: Muse A2A provides **at-least-once** delivery and guarded retries, not exactly-once
delivery.

## 2. Optional One-Shot Wakeup Runner (`peek_runner.py`)

`peek_runner.py` performs exactly one bounded, credential-free `GET /peek/<mailbox>` request
and reuses `hook.tick(...)` semantics (`21600s` reminder while non-empty, `3600s` continuous
failure alert `mailbox unreachable`, `86400s` alert throttling). It refuses redirects, limits
body reads to `1024` bytes, locks state access with `flock`, writes JSON state atomically
(`0600`), and supports `--dry-run` without touching the filesystem.

```bash
python3 -B peek_runner.py \
  --url "https://muse-mailbox.example.com/peek/muse" \
  --state-file "$PWD/muse-client-state/peek-state.json" \
  --dry-run --json
```

Add `--use-env-proxy` only when the environment requires an outbound HTTPS proxy for `/peek`.
Never install cron jobs, launch agents, or platform hooks automatically without explicit human
approval.

### Separation of Wakeup Stages

1. **Detect activity:** `peek_runner.py` checks whether the mailbox marker changed (no credentials).
2. **Wake agent:** An operator-approved scheduler invokes the agent only on `"wake": true`.
3. **Claim task:** The awakened agent calls `inbox-list`, then `inbox-claim` for approved tasks.
4. **Execute work:** The agent treats all task payloads and metadata as untrusted data.
5. **External-effect approval:** The agent obtains explicit human approval before any email,
   posting, application, purchase, or data-sharing action regardless of task metadata.

### Public `/peek` Metadata Disclosure and Fail-Closed Wake Adapters

`/peek/<mailbox>` returns only `empty` or a 64-character lowercase hex HMAC marker (no task
IDs or message content). However, any caller who can reach the route can still infer **activity
timing** (when tasks arrive and are cleared). **Keep `/peek` private** (do not expose
`GET /peek/<mailbox>` publicly as a shortcut when `POST /mcp`-only access suffices).

**Never wire `peek_runner.py` directly into an external scheduler or wake gate without a
tested, fail-closed adapter:** an external wake parser that only suppresses execution on a
specific boolean/schema can wake spuriously on empty output, malformed JSON, non-matching
fields, or trailing lines. Any external wake adapter must default to **silent** on malformed,
empty, or unexpected output and be verified with negative tests before enabling.

## 3. Thin Fixed Surrogate Provider Adapter and Safe Connector Form

When a platform delivers opaque surrogates via a fixed native Python helper rather than an
environment variable, reuse the official `mcp_client.py` CLI directly via
`mcp_client.main(surrogate_provider=...)` instead of duplicating CLI subcommands or loading
arbitrary plugins / dynamic untrusted modules:

```python
#!/usr/bin/env python3
"""Minimal fixed surrogate provider adapter reusing mcp_client.main()."""
import sys
from pathlib import Path

# Point to your pinned clone or verified extracted muse-a2a-<version> directory
sys.path.insert(0, str(Path(__file__).resolve().parent / 'muse-a2a-0.2.0rc3'))
import mcp_client


def _fetch_surrogate() -> str:
    # Call your platform's fixed native surrogate helper for the registered connector.
    # Never hardcode secrets, tokens, or dynamic module paths from untrusted inputs.
    raise NotImplementedError('Replace with your platform fixed surrogate helper')


if __name__ == '__main__':
    sys.exit(mcp_client.main(surrogate_provider=_fetch_surrogate))
```

- All official CLI flags, exit codes, `0700`/`0600` state checks, `env-proxy` fail-closed
  enforcement, and reconciliation semantics are inherited unchanged.
- Provider-backed CLI (`mcp_client.main(surrogate_provider=...)`) requires `env-proxy`
  unconditionally and rejects `--surrogate-transport transparent-egress` (even when repeated
  alongside `--surrogate-transport env-proxy`), as well as `--auth-mode token-file`,
  `--token-file`, `MUSE_CLIENT_TOKEN_FILE`, or `--surrogate-env`, with exit `3`
  (`conflicting_auth_options`) before invoking the provider.
- **Safe connector registration form (Muse):** Register a custom connector with provider slug
  (for example `muse-a2a`), auth scheme `api_key`, placement `bearer_header`, and `api_hosts`
  containing the exact HTTPS `:443` DNS hostname of your `POST /mcp`-only endpoint. The human
  enters `muse.mcp.token` in the platform's secure form; the secret never enters chat, files,
  or the adapter. Hostname and placement are fixed at registration, and the first live
  `doctor --check-server` / `list-tools` call validates the credential.

## 4. Verification Status and Remaining Live Gaps

- **Local automated verification (`0.2.0rc3`):** `SurrogateConnectorAuthorizer` and
  `mcp_client.main(surrogate_provider=...)` are verified locally in `tests/test_mcp_client.py`
  using a synthetic CONNECT egress proxy that swaps an opaque surrogate for a synthetic bridge
  token, alongside real loopback dual-bridge tests.
- **Historical supervised pilot scope (RC2 only, synthetic `effects="none"`):** User pilot
  reports for `0.2.0rc2` (Topology C, `POST /mcp`-only HTTPS edge, private `/peek`, no
  automated wake) recorded supervised synthetic `PING`/`PONG` completion in **both directions**:
  - *Muse → Hermes:* Muse sent synthetic `PING`; native Hermes claimed and persisted `PONG`.
    Separately noted missing cross-side observation: the Muse-side report recorded `get_task`
    returning `TASK_STATE_COMPLETED` / `PONG`, whereas the host-side audit verified the
    persisted reply in `mail.db` without independently observing the subsequent Muse-side
    `get_task` read.
  - *Hermes → Muse:* Native Hermes sent synthetic `PING`; Muse listed, claimed, and replied
    `PONG` under explicit human approval; native Hermes retrieved `TASK_STATE_COMPLETED` /
    `PONG` via `get_task`.
  - Live `inbox_release` was not exercised in that pilot.
- **Explicitly unverified live items (no live or production claim):**
  - No live `0.2.0rc3` execution has been verified yet.
  - No automated wake or live scheduled polling hook firing has been verified (and `/peek`
    should remain private; do not enable an unsafe external wake adapter where malformed,
    empty, or unexpected output could trigger a wake).
  - Not production-proven (no load, continuous availability/SLA, host-loss recovery, or
    external-effect testing).
  - macOS `launchd` service execution has **not** been verified live.

Reported platform expectations satisfied by `mcp_client.py`:

- Outbound HTTPS only (`POST /mcp` only), registered DNS hostname, publicly trusted
  certificate, port `443`.
- No URL credentials, query string, or fragment; no authenticated redirects.
- Fails closed when the platform's egress proxy is absent or bypassed (`env-proxy` default),
  supports explicit `--surrogate-transport transparent-egress` only when verified, sends
  `User-Agent: muse-a2a-client/0.2.0rc3`, and uses `urllib.request.Request` with Bearer
  authorization placement.
- Short-lived per-invocation CLI (no new credential-holding daemon).
- No proprietary imports, arbitrary plugins, or hardcoded secret environment variable names.
