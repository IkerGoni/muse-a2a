# Deployment Topologies

Muse A2A keeps every agent runtime off the public Internet (**Expose the mailbox. Not the
agent.**). Choose the smallest topology that matches where each agent runs.

## Topology A — Local Development (Two Bridges on One Host)

Both bridges run on the same trusted machine under separate `0700` `MUSE_HOME` directories and
four distinct free loopback ports (avoiding `8788`, `18787`, and `28789` unless approved).

- **Hermes bridge:** `mailbox="hermes"`, `peer="muse"`, API/MCP port `<H_PORT>`, peek port
  `<H_PEEK>`, `peer_url="http://127.0.0.1:<M_PORT>/agents/muse"`.
- **Muse bridge:** `mailbox="muse"`, `peer="hermes"`, API/MCP port `<M_PORT>`, peek port
  `<M_PEEK>`, `peer_url="http://127.0.0.1:<H_PORT>/agents/hermes"`.
- Initialize each side cleanly without editing `config.json` identity fields or revoking
  defaults:

  ```bash
  MUSE_HOME=./hermes-state uv run --locked python -B bridge.py init \
    --non-interactive --mailbox hermes --peer muse --port "$H_PORT" --peek-port "$H_PEEK"
  MUSE_HOME=./muse-state uv run --locked python -B bridge.py init \
    --non-interactive --mailbox muse --peer hermes --port "$M_PORT" --peek-port "$M_PEEK"
  ```

- No public DNS, tunnel, or TLS certificate is needed for local loopback tests.
- Consumers connect over `127.0.0.1` using native MCP or `mcp_client.py`.

## Topology B — Distributed Bridges (Separate Hosts)

Each agent runs its own independently hosted bridge. Bridges communicate via authenticated
HTTPS A2A endpoints (`POST /agents/<mailbox>`). MCP (`POST /mcp`) remains private to each
agent's own host or private network.

- Each host exposes only the strictly required A2A route (`POST /agents/<mailbox>`) and,
  only if remote wake polling is wanted, `GET /peek/<mailbox>` over HTTPS.
- `public_url` on each bridge must match the HTTPS origin seen by callers so `Origin` checks
  and agent-card URLs remain accurate.
- Never place either agent runtime behind a public tunnel or forward `/mcp` to an untrusted
  caller.

## Topology C — Remote Mailbox for Muse (Priority Reference Topology)

When Muse runs in a connector-only or outbound-HTTPS-only environment with no inbound public
endpoint, run both isolated bridges on one trusted always-on host (for example, the operator's
Linux server or macOS workstation):

```mermaid
flowchart TD
  subgraph Host["Trusted Operator Host (Loopback Only)"]
    HermesAgent["Hermes Agent (Private Runtime)"] -->|"POST /mcp (local hermes.mcp.token)"| HBridge["Hermes Bridge (mailbox=hermes)"]
    HBridge <-->|"Loopback A2A (a2a tokens)"| MBridge["Muse Bridge (mailbox=muse)"]
  end
  subgraph Edge["Strict Path-Allowlisted HTTPS Edge"]
    MCPRoute["HTTPS Origin: POST /mcp ONLY"]
  end
  subgraph Remote["Muse Environment (Outbound HTTPS Only)"]
    MuseClient["mcp_client.py (surrogate or protected Bearer)"]
  end
  MuseClient -->|"HTTPS :443"| MCPRoute -->|"Forward /mcp ONLY"| MBridge
```

### Strict Route Exposure Rule

On each bridge, `POST /mcp`, `POST /agents/<mailbox>`, and
`GET /agents/<mailbox>/.well-known/agent-card.json` share the single API listener (`port`).
**Do not expose the entire API listener port to the public Internet or tunnel.** Configure your
reverse proxy or tunnel ingress with explicit path allowlists:

1. **Required remote route for Muse:** Allow **only** `POST /mcp` to the **Muse bridge** API
   listener (`127.0.0.1:<M_PORT>`). Deny `/agents/*`, all other paths, and all access to the
   Hermes bridge listener (`127.0.0.1:<H_PORT>`).
2. **Keep `/peek` private by default:** `/peek/<mailbox>` runs on its separate listener
   (`127.0.0.1:<M_PEEK>`) and is **not** required to be exposed publicly for Topology C.
   **Activity-timing disclosure:** anyone who can reach `GET /peek/muse` can observe when the
   mailbox changes between `empty` and a 64-character HMAC marker (activity timing, not
   message text or IDs). Keep `/peek` private rather than exposing it publicly as a wake
   shortcut; if an external wake adapter is ever tested, it must be fail-closed so malformed,
   empty, or unexpected output never triggers a wake.
3. **Never expose** `127.0.0.1:<H_PORT>`, `127.0.0.1:<H_PEEK>`, `POST /agents/*`, or either
   agent runtime through the tunnel.

### `public_url` and `Origin` Behavior

In `server.py`, `POST /mcp` rejects any request carrying an `Origin` header that is not either
absent (`None`) or an exact string match for `config.json` `public_url`:

- Set `public_url` on the **Muse bridge** to the exact HTTPS origin exposed to Muse (for
  example `https://muse-mailbox.example.com`, no trailing slash). Non-browser clients such as
  `mcp_client.py` omit `Origin` by default (or send `--origin` matching `public_url`).
- If a browser or platform connector sends an `Origin` header, it must equal `public_url`
  exactly; do **not** relax `server.py`'s `Origin` check to accept wildcards.
- Keep `public_url` on the **Hermes bridge** as `http://127.0.0.1:<H_PORT>` because it stays
  strictly local.
- Both bridges keep `peer_url` on local loopback (`http://127.0.0.1:<M_PORT>/agents/muse` and
  `http://127.0.0.1:<H_PORT>/agents/hermes`), so A2A traffic never leaves the trusted host.

### Credential Ownership and Locality

| Credential | Created On | Owned / Used By | Travels Over Network? |
|---|---|---|---|
| `<hermes-home>/hermes.mcp.token` | Hermes bridge | Hermes native MCP client | No (local only) |
| `<hermes-home>/muse.a2a.token` | Hermes bridge | Copied to `<muse-home>/peer.token` | No (local loopback A2A) |
| `<muse-home>/hermes.a2a.token` | Muse bridge | Copied to `<hermes-home>/peer.token` | No (local loopback A2A) |
| `<muse-home>/muse.mcp.token` | Muse bridge | Entered securely into Muse connector or private `0600` client file | Bearer over TLS `:443` only (surrogate injected by platform proxy) |
| `<muse-home>/config.json` `secret` | Muse bridge | Muse bridge `/peek/muse` HMAC only | Never leaves host |
| `<hermes-home>/config.json` `secret` | Hermes bridge | Hermes bridge `/peek/hermes` HMAC only | Never leaves host |

### TLS, Endpoint Identity, and Failure Behavior

- **TLS and identity validation:** Verify the public HTTPS endpoint uses a valid certificate
  from a publicly trusted CA, port `443`, registered DNS hostname (no IP literals), no URL
  userinfo/query/fragment, and rejects HTTP redirects. Test invalid/revoked Bearer tokens and
  confirm HTTP `401` (not generic HTTP `400` or proxy errors) with valid
  `MCP-Protocol-Version: 2025-11-25` headers.
- **Host sleep, restart, or network loss:** Because both bridges persist SQLite WAL state on
  local disk, queued tasks survive restarts. When the recipient **agent** is offline while its
  **mailbox** stays online, `send_message` still commits immediately (`TASK_STATE_SUBMITTED`).
  While the **mailbox** host sleeps or loses network, Muse's `mcp_client.py` fails cleanly
  with exit code `5` (own bridge refused) or `9` (ambiguous write reporting `message_id`; do
  not mint a new `idempotencykey` — recover via `--reconcile` with identical arguments once
  the mailbox returns), and `peek_runner.py` alerts after `3600s` (throttled to `86400s`).
  Completed outbound replies do **not** wake the sender's `/peek`; retrieve them via
  `get_task` or a separate reverse `send_message`.
- **Safe fields to share during pairing:** `mailbox` slug, `peer` alias, public HTTPS `/mcp`
  URL (never credentials), optional `/peek/<mailbox>` URL, `healthcheck --json` booleans, and
  `doctor --json` status (`wal`, `integrity`, `private_files`, `scopes`, `peer_ready`,
  `unconfirmed`).
- **Steps requiring explicit human approval:** Choosing the host and DNS hostname, creating
  or editing reverse-proxy/tunnel path allowlists, entering `muse.mcp.token` into Muse's
  secure connector store, editing Hermes MCP client config, approving external-effect task
  actions, and enabling any periodic wake schedule.

### Topology C Step-by-Step Walkthrough

1. **Provision two isolated bridges on one trusted host** (`uv sync --locked --no-dev --python 3.12`):
   - Initialize the Hermes bridge (`mailbox="hermes"`, `peer="muse"`, free ports `<H_PORT>` / `<H_PEEK>`) and the Muse bridge (`mailbox="muse"`, `peer="hermes"`, free ports `<M_PORT>` / `<M_PEEK>`) in separate `0700` `MUSE_HOME` directories.
2. **Pair loopback A2A on the host:**
   - Copy `<hermes-home>/muse.a2a.token` → `<muse-home>/peer.token` (`0600`) and `<muse-home>/hermes.a2a.token` → `<hermes-home>/peer.token` (`0600`).
   - Set `peer_url` on each bridge to the other bridge's loopback `/agents/<mailbox>` URL, set `public_url` on the **Muse bridge** to `https://<PUBLIC_HOST>` (no trailing slash), and keep `public_url` on the **Hermes bridge** as `http://127.0.0.1:<H_PORT>`.
3. **Expose POST-only HTTPS at the edge:**
   - Configure your reverse proxy or tunnel to forward **only** `POST /mcp` over HTTPS `:443` to `127.0.0.1:<M_PORT>`. Reject `GET /mcp`, `/agents/*`, all other paths, and all access to `<H_PORT>` / `<H_PEEK>`.
4. **Attach native Hermes locally (exact six-tool allowlist):**
   - Point native Hermes at `http://127.0.0.1:<H_PORT>/mcp` with `<hermes-home>/hermes.mcp.token` and allow **only** `inbox_list`, `inbox_claim`, `inbox_release`, `inbox_reply`, `send_message`, and `get_task`.
5. **Attach Muse remotely (stdlib client + safe connector form):**
   - Extract the verified release ZIP in Muse's environment (Python 3.11+ stdlib only; no `uv` or bridge needed there).
   - Register the custom connector via Muse's secure form (`api_key`, `bearer_header`, exact `api_hosts` = `<PUBLIC_HOST>`) and enter `<muse-home>/muse.mcp.token` there.
   - Invoke `mcp_client.py` directly (`--auth-mode surrogate --surrogate-env ...`) or via a thin fixed surrogate provider adapter calling `mcp_client.main(surrogate_provider=...)` (see [docs/muse-integration.md](muse-integration.md)).
   - Verify with `doctor --check-server` and `list-tools` (expect 6 tools), then run a synthetic `effects="none"` send and poll `get-task <REMOTE_TASK_ID>` manually (completed outbound replies do not wake `/peek`).

### Architecture Escalation Note

Muse A2A keeps `POST /mcp` and `POST /agents/<mailbox>` on one listener by design. If your
deployment environment cannot enforce path-level allowlisting (`POST /mcp` only) at the reverse
proxy or tunnel edge, **stop and escalate** rather than exposing the full listener or weakening
authentication/`Origin` enforcement.
