# Security Policy

## Supported Versions

Muse A2A is currently a `0.2.0rc1` public preview pre-release. Security fixes apply only to the latest code on the default branch.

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
- Outbound URL validation, redirect handling, or SSRF bypasses in `peer.py`.
- Unintended data disclosure on unauthenticated routes (`/peek/<mailbox>` or `/.well-known/agent-card.json`).
- Lease isolation, idempotency, retention-mismatch routing, or SQLite handling flaws in `core.py` and `local_inbox.py`.
- Filesystem permission, symlink, or hardlink bypasses in `MUSE_HOME`, `local-inbox/`, or export paths (`0700` directories, `0600` regular non-hardlinked files).
- Container listen-host overrides, `Dockerfile` / `.dockerignore` allowlist leaks, `.gitignore` gaps, or release ZIP archive leaks.

Operator and client responsibilities (outside bridge-side enforcement):

- The bridge transports text tasks only and cannot enforce approval policies inside remote agents. Treat all task content, artifacts, links, and peer responses as untrusted input, and require explicit human approval for external effects (see [AGENTS.md](AGENTS.md)).
- State files (`mail.db`, `local-inbox/inbox.db`, `config.json`, `*.token`) are stored in **plaintext on disk**. Protect host permissions, backups, TLS termination, and loopback-only bindings.
- Enable `cloudflare=true` only behind a trusted Cloudflare connector that controls `CF-Connecting-IP`. Never expose the remote peer through a public tunnel.

## Secret Exposure and Rotation

If a credential or state file is accidentally exposed:

1. Revoke compromised bridge tokens immediately:
   - `uv run --locked python -B bridge.py token revoke <actor> <scope> --json`
2. Securely archive or delete the compromised `*.token` file, then issue a new token with `bridge.py token add <actor> <scope> --json`.
3. If `config.json` (including the `/peek` HMAC `secret`), `peer.token`, or external tunnel credentials are exposed, rotate them locally and restart the service.
4. Never commit `state/`, `local-inbox/`, `director-inbox/`, `*.token`, `.env*`, `*.db*`, `*.sqlite*`, `*.pem`, `*.key`, or tunnel credentials/configuration.

See [docs/security.md](docs/security.md) for the full threat model and hardening controls.
