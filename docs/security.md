# Security Model and Hardening

This document summarizes the threat model, controls, and operator responsibilities for Muse A2A `0.2.0rc3`. For reporting vulnerabilities and the 8-step safe credential recovery runbook, see [SECURITY.md](../SECURITY.md).

## Threat Model

| Threat | Mitigation | Residual Risk / Operator Duty |
|---|---|---|
| Unauthorized API access | Separate `mcp` and `a2a` Bearer tokens stored as SHA-256 digests (`tokens` table); immediate revocation; `Origin` header check. | Static Bearer tokens must be stored securely in client config and rotated if leaked. |
| Cross-sender data leakage | A2A `GetTask` and MCP `get_task` filter strictly by authenticated actor; `/peek` emits HMAC marker only. | All `mcp` tokens share one mailbox queue by design; `/peek` still reveals activity timing to reachable callers. |
| Credential/proxy mix-up (`mcp_client.py`) | `token_file` disables env proxies (`ProxyHandler({})`); `surrogate` preserves platform egress proxy (`ProxyHandler()`) and enforces HTTPS DNS port `443` only; redirects refused. | Do not disable platform egress proxies or persist platform surrogates on disk. |
| Diagnostic/CLI secret exposure | `doctor`, `healthcheck`, `init`, `token`, `mcp_client.py`, and `peek_runner.py` never output tokens, token prefixes/suffixes, `secret`, Authorization headers, leases, or task bodies. | Never pass secrets or message bodies as CLI process arguments; use `--token-file`, `--text-stdin`, or `0600` `--text-file`. |
| Prompt injection via tasks | `AGENTS.md`, tool descriptions, and export headers label all task payloads untrusted data only. | Bridge cannot enforce approval policies inside remote LLM agents; clients must enforce human approval for external effects. |
| SSRF / redirect abuse | Outbound `peer_url` requires HTTPS or loopback HTTP, no userinfo/fragments/whitespace/control chars; `httpx.AsyncClient(trust_env=False, follow_redirects=False)`. | Operator must verify the trusted peer endpoint before setting `peer_url`. |
| Local file disclosure or link attacks | `0700` dirs, `0600` regular files, `UMask=0077`, `O_CREAT \| O_EXCL \| O_NOFOLLOW`, `fchmod`, rejection of symlinks and hardlinks (`st_nlink != 1`), UID ownership checks. | SQLite files and `config.json` are plaintext on disk; encrypt host volumes and backups. |
| Residual expired payload bytes | Per-connection `PRAGMA secure_delete=ON`; `local_inbox.py prune` always runs `VACUUM` + `PRAGMA wal_checkpoint(TRUNCATE)`. | OS page cache, filesystem journaling, SSD wear-leveling, and external backups are outside SQLite's control. |
| Public exposure of private agent | Default bind `127.0.0.1`; `0.0.0.0` rejected unless explicit container flag + container marker exist; Compose exposes dynamic `127.0.0.1` ports only and bundles no tunnel. | Never place the remote agent behind a public tunnel. |
| Accidental leaks in git, Docker, or ZIPs | Hardened `.gitignore`, deny-by-default `.dockerignore` synced 1-for-1 with `Dockerfile` `COPY`, allowlisted `scripts/build_release_zip.py`, automated checks in `tests/test_release.py`. | Inspect diffs and build artifacts before publishing. |

## Credential Separation

Use distinct credentials for every direction and principal:

- `<actor>.mcp.token` (`scope=mcp`): authenticates an MCP client to `POST /mcp`.
- `<actor>.a2a.token` (`scope=a2a`): authenticates a remote A2A peer to `POST /agents/<mailbox>`.
- `peer.token`: authenticates outbound requests from Muse A2A to `peer_url`.
- `config.json` `secret`: HMAC key for `/peek` activity markers only.

`token add` writes the secret file exclusively (`O_EXCL | O_NOFOLLOW`, `0600`, `fsync`) before inserting the hash into SQLite and unlinks the file if the database insert fails.

## Request Handling and Error Sanitization

- Unauthenticated requests without `Bearer ` return `401` before reading any body bytes.
- Wrong `Origin` returns `403`; wrong `MCP-Protocol-Version` returns `400`; `Content-Length > 131072` returns `413`.
- Streamed request bodies cap at `131072` bytes (`413`). JSON parsing occurs only after auth, scope, and rate-limit checks.
- Client mid-body disconnect returns `499` cleanly without logging tracebacks.
- CLI and JSON-RPC error messages never include tokens, stack traces, SQLite internals, message text, or subject values.

## Container Hardening

`Dockerfile` and `compose.yaml` apply least-privilege defaults (running `test_core` and `test_http` at image build time as non-root `10001:10001`):

- Official `python:3.12-slim` base image pinned by verified multi-arch OCI digest (`sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`).
- Locked transitive runtime dependencies extracted from `uv.lock` and installed via `pip install --no-deps --require-hashes`.
- Consistent non-root UID/GID `10001:10001` (`muse`) with no host UID override so `/var/lib/muse-a2a` (`0700`) and the named volume `muse_state` stay ownership-matched.
- Read-only root filesystem, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `init: true`.
- Writable `tmpfs` mounted at `/tmp` with `noexec,nosuid,size=16m`.
- Persistent private named volume at `/var/lib/muse-a2a`.
- `MUSE_LISTEN_HOST=0.0.0.0` allowed only because `MUSE_ALLOW_CONTAINER_LISTEN=1` is set inside a container environment.
- Published ports pinned to `127.0.0.1` on the host.
- Stdlib HTTP healthcheck without `curl` or extra packages.
