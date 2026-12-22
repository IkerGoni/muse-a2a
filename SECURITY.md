# Security Policy

## Supported Versions

Muse A2A is currently a `0.2.0rc3` public preview pre-release. Security fixes apply only to the latest code on the default branch.

## Reporting a Vulnerability

**Do not open a public issue, pull request, or public discussion for a security vulnerability.**

Report suspected vulnerabilities exclusively through **GitHub Private Vulnerability Reporting** via this repository's **Security** tab (**Security → Advisories → Report a vulnerability**). No email address or alternate external security contact is published for this project.

> **Launch verification condition:** Public vulnerability intake is conditional on GitHub Private Vulnerability Reporting being enabled and verified on the repository's **Security** tab at public launch. If the **Report a vulnerability** control is not yet visible or is temporarily unavailable pending launch verification, do **not** fall back to opening a public issue, pull request, or discussion; wait until Private Vulnerability Reporting is active on the **Security** tab.

Please include in any report:

- Affected file(s) and commit SHA or version.
- Minimal reproduction steps or proof of concept using synthetic data only.
- Expected versus actual security behavior and potential impact.
- Any suggested fix or mitigation (optional).

**Never include real tokens, credentials, private keys, production `config.json` files, tunnel configurations, or real user task payloads in a report.**

Reports are handled on a best-effort basis. Please allow reasonable time to investigate and prepare a fix before public disclosure.

## Scope and Trust Boundaries

In-scope security reports include:

- Authentication or authorization flaws (`mcp` vs. `a2a` token scope checks, Bearer token verification, token revocation, or `Origin` enforcement).
- Outbound URL validation, redirect handling, or SSRF bypasses in `peer.py`, `mcp_client.py`, or `peek_runner.py`.
- Credential/proxy-boundary leaks or lease/secret exposure in `mcp_client.py`, `bridge.py` diagnostics, or CLI errors.
- Unintended data disclosure on unauthenticated routes (`/peek/<mailbox>` or `/.well-known/agent-card.json`).
- Lease isolation, idempotency, retention-mismatch routing, or SQLite handling flaws in `core.py` and `local_inbox.py`.
- Filesystem permission, symlink, or hardlink bypasses in `MUSE_HOME`, `local-inbox/`, client state, export paths, or `scripts/extract_release_zip.py`.
- Container listen-host overrides, `Dockerfile` / `.dockerignore` allowlist leaks, `.gitignore` gaps, or release ZIP archive leaks.

Operator and client responsibilities (outside bridge-side enforcement):

- The bridge transports text tasks only and cannot enforce approval policies inside remote agents. Treat all task content, artifacts, links, and peer responses as untrusted input, and require explicit human approval for external effects (see [AGENTS.md](AGENTS.md)).
- State files (`mail.db`, `local-inbox/inbox.db`, `client-state.db`, `config.json`, `*.token`) are stored in **plaintext on disk**. Protect host permissions, backups, TLS termination, and loopback-only bindings.
- Any caller who can reach `GET /peek/<mailbox>` can observe activity timing (`empty` vs. 64-hex HMAC marker), though not message contents or IDs. Restrict or omit `/peek` if timing metadata is sensitive.
- Enable `cloudflare=true` only behind a trusted Cloudflare connector that controls `CF-Connecting-IP`. Never expose the remote peer or full API port in Topology C through a public tunnel.

## Safe Credential Recovery Runbook

If a Bearer token, `peer.token`, `/peek` HMAC `secret`, or tunnel credential may have been exposed:

1. **Obtain explicit human authorization** before revoking or replacing credentials.
2. **Revoke the affected credential immediately:**
   - `uv run --locked python -B bridge.py token revoke <actor> <scope> --json`
3. **Privately quarantine the stale `.token` file** by moving it outside `MUSE_HOME` into a `0700` quarantine directory (required before `bridge.py token add` can reissue the same filename and to keep `private_files: true`).
4. **Issue a replacement securely:**
   - `uv run --locked python -B bridge.py token add <actor> <scope> --json`
   - Never display, echo, or paste the generated secret into chat, logs, or prompts.
5. **Verify behavior using private credential loading** (reading the `0600` file directly in the client or injecting it into a secure connector store).
6. **Verify the revoked credential is rejected with HTTP `401`** while sending valid protocol headers (`Content-Type: application/json`, `MCP-Protocol-Version: 2025-11-25`). Do **not** treat a generic HTTP `400`, malformed-JSON error, or proxy failure as proof of authentication rejection.
7. **Verify the replacement credential succeeds** on the intended endpoint.
8. **Confirm unrelated state, databases, and unaffected credentials are preserved intact.**

If `config.json` (including the `/peek` HMAC `secret`), `peer.token`, or external tunnel credentials are exposed, rotate them locally with the same private handling and restart the service. **Never restore a compromised credential as rollback.**

Never commit `state/`, `local-inbox/`, `director-inbox/`, `*.token`, `.env*`, `*.db*`, `*.sqlite*`, `*.pem`, `*.key`, or tunnel credentials/configuration.

See [docs/security.md](docs/security.md) for the full threat model and hardening controls.
