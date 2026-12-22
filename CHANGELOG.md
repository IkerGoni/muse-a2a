# Changelog

All notable changes to Muse A2A are documented in this file.
This project follows PEP 440 / semantic-style versioning.

## [0.2.0rc3] - 2026-12-22 (Prerelease Candidate)

### Added
- Optional keyword-only `surrogate_provider` entry point on `mcp_client.main(..., surrogate_provider=...)` so thin fixed platform adapters reuse 100% of the official CLI, exit codes, fail-closed `env-proxy` checks, and state guards without duplicating dispatch or loading arbitrary dynamic plugins (`mcp_client.py`, `tests/test_mcp_client.py`).
- Public engineering roadmap (`ROADMAP.md`), light/dark-compatible technical architecture, How It Works, and pilot SVG diagrams (`docs/assets/hero-flow.svg`, `docs/assets/how-it-works-concept.svg`, `docs/assets/how-it-works-trust.svg`, `docs/assets/how-it-works-lifecycle.svg`, `docs/assets/pilot-topology.svg`), README launch presentation refinements (updated opening line, static How It Works visuals replacing Mermaid, and dual-source repository/ZIP setup prompt 2), and out-of-band checksum verification guidance.
- Release notes for `0.2.0rc3` (`docs/release-notes-0.2.0rc3.md`) and a step-by-step Topology C walkthrough in `docs/topologies.md`.

### Security / Breaking
- Enforced strict runtime private-storage checks across `core.py`, `bridge.py`, `local_inbox.py`, and `probe.py`: state and database directories must be exact `0700`, owned by the current UID, and must not be symlinks or traverse any symlinked ancestor directory; config, database, token, and SQLite sidecar files (`-wal`, `-shm`, rollback `-journal`) must be regular non-symlink, non-hardlinked (`st_nlink == 1`) files owned by the current UID with exact `0600` (or `0400` for read-only config/token files). Existing deployments with looser permissions or symlinked `MUSE_HOME` paths (such as macOS `/var -> /private/var`) must tighten permissions (`chmod 700` on directories, `chmod 600` on files) and use a canonical path (`realpath` or `pwd -P`) before starting `0.2.0rc3`.

### Fixed
- Resolved temporary directories canonically (`.resolve()`) in `demo.py` and test fixtures, updated `docs/manual-verification.md` to resolve `mktemp -d` via a fail-safe `pwd -P` sequence, and added a symlinked-`TMPDIR` `bridge.py demo` regression test so macOS `/var -> /private/var` works without weakening `core.py`'s strict no-symlink-ancestor enforcement.
- Handled `drop_before` explicitly in `tests/test_audit_remediation.py`'s `_make_scripted_proxy` helper instead of relying on an unhandled `ValueError` in the handler thread.

### Changed
- Refreshed `docs/assets/hero-flow.svg` and `docs/assets/pilot-topology.svg` for mobile-legible typography and cleaner layout.
- Updated English release docs (`README.md`, `AGENTS.md`, `docs/agent-onboarding.md`, `docs/muse-integration.md`, `docs/topologies.md`, `docs/installation.md`, `docs/deployment.md`, `docs/protocol.md`, `docs/troubleshooting.md`, `docs/local-inbox.md`, `docs/security.md`, `SECURITY.md`) to clarify exact `task_id` human-approval pauses (removing fixed 60s total caps across human pauses), minimized receipts in `client-state.db`, never releasing uncertain replies, N1/N2/N5 timeout caveats, macOS Python 3.11+ / `zsh` quoting notes, independent SHA-256 verification before extraction, stdlib client vs. bridge runtime profiles, native Hermes six-tool allowlist, POST-only HTTPS `/mcp`, Muse safe connector registration form, manual `get_task` vs. `/peek`, keeping `/peek` private, fail-closed external wake adapters (malformed/empty output must never wake), and honest verification scope (RC2 supervised synthetic `effects="none"` both directions reported with noted missing cross-side observation on Muse-side `get_task` read and untested live `inbox_release`; no automated wake, production, `launchd`, or live RC3 claim).
- Bumped package/client/service version strings to `0.2.0rc3` across `pyproject.toml`, `uv.lock` (package version only), `server.py`, `peer.py`, `mcp_client.py`, `peek_runner.py`, `demo.py`, `test_http.py`, `muse-a2a.service`, `.github/ISSUE_TEMPLATE/bug_report.md`, `scripts/extract_release_zip.py`, `scripts/build_release_zip.py`, and tests.

## [0.2.0rc2] - 2026-12-22 (Supervised Pilot Candidate)

### Added
- Optional lightweight stdlib MCP Streamable HTTP (`2025-11-25`) client (`mcp_client.py`) covering the exact six existing business tools, JSON and SSE responses, `Mcp-Session-Id`, strict timeouts and response caps, redirect refusal, separate `token_file` (`ProxyHandler({})`) and `surrogate` (`ProxyHandler()`, HTTPS DNS port `443` only) authorization boundaries, private WAL lease/reply/outbound guards, and reconciliation (`--reconcile`).
- Optional credential-free one-shot `/peek` runner (`peek_runner.py`) reusing `hook.tick(...)` with `flock` locking, atomic `0600` state persistence, `--dry-run`, redirect refusal, and deterministic clock support.
- Parameterized `bridge.py init --mailbox <M> --peer <P>` with strict identity validation, conflict checks (including `local` with `--enable-local-inbox`), refusal to overwrite existing state, and atomic cleanup of partial initialization artifacts.
- Optional `--actor` flag on `probe.py` (defaults to configured `peer`).
- Canonical pure-Python fail-closed ZIP verifier and extractor (`scripts/extract_release_zip.py`) supporting independent `--sha256` and exact-filename `--checksum-file`, clearing inherited SGID bits, enforcing `0700` dirs / `0600` files (`0700` on executable `scripts/*`), and avoiding nested roots.
- Documentation for deployment topologies including Topology C (`docs/topologies.md`), Muse integration and unresolved native platform requirements (`docs/muse-integration.md`), service lifecycle (foreground, supervised, optional macOS `launchd`, Linux `systemd`), and `0.2.0rc2` release notes (`docs/release-notes-0.2.0rc2.md`).
- Acceptance and end-to-end tests: `tests/test_mcp_client.py`, `tests/test_bridge_init.py`, `tests/test_peek_runner.py`, `tests/test_e2e_reference.py`, and `tests/test_audit_remediation.py`.

### Fixed (Audit Remediation R1)
- Enabled explicit same-key, same-arguments outbound recovery (`send_message` optional `reconcile` boolean, excluded from request fingerprint and A2A metadata) reusing the stored original `messageId` for receiver-offline and lost-response reconciliation, and reported `messageId` on the first ambiguous failure (`peer.py`, `server.py`, `mcp_client.py`).
- Added hybrid thread + OS byte-range operation locks (`fcntl.lockf`, auto-released on `SIGKILL`) so interrupted replies recover safely on identical retry (`mcp_client.py`).
- Enforced encoded UTF-8 `131072`-byte request sizing (`ensure_ascii=False`), raised default client response cap to `1048576` bytes with `ensure_ascii=False` server `content` text, initialized sessions before reserving fresh outbound/reply state, and treated HTTP `413` and `connection_refused` as definitive preacceptance failures.
- Made `SurrogateConnectorAuthorizer` default `env_proxy` mode fail closed (`EXIT_CONFIG` / `proxy_required`) when `HTTPS_PROXY` is missing or bypassed by `NO_PROXY`, adding explicit `--surrogate-transport transparent-egress` opt-in and non-secret `doctor` proxy diagnostics.
- Added explicit product `User-Agent` headers (`muse-a2a-client/0.2.0rc2`, `muse-a2a-bridge/0.2.0rc2`, `muse-a2a-peek/0.2.0rc2`) and updated HTTP `403` diagnostics to mention server or edge proxy.
- Enforced total wall-clock read deadlines (`read1` + socket timeout update), caught JSON `RecursionError`, skipped empty SSE heartbeat `data:` events, updated `.github/ISSUE_TEMPLATE/bug_report.md` to `0.2.0rc2`, and documented `/peek` outbound-reply and `lease_seconds` limits.

### Changed
- Added non-secret `mailbox` and `peer` routing metadata fields to `bridge.py doctor --json`.
- Updated `AGENTS.md`, `README.md` (four copyable prompts including troubleshooting), `docs/installation.md` (canonical ZIP procedure, minimal `uv` bootstrap, Python download note, client-only vs runtime-only vs dev profiles), `docs/agent-onboarding.md`, `SECURITY.md` (8-step safe credential recovery runbook), `docs/security.md`, `docs/deployment.md`, `docs/configuration.md`, `docs/protocol.md`, `docs/architecture.md`, `docs/troubleshooting.md`, `docs/local-inbox.md`, `pyproject.toml`, `uv.lock` (package version only), `server.py`, `demo.py`, and `muse-a2a.service` to `0.2.0rc2`.
- Added `mcp_client.py` and `peek_runner.py` to `Dockerfile` and `.dockerignore` (preserving exact 1-for-1 allowlist sync) and expanded `RELEASE_MANIFEST` in `scripts/build_release_zip.py`.

## [0.2.0rc1] - 2026-12-21 (Internal Preview Candidate)

### Added
- Generic opt-in persistent local inbox (`local_inbox.py`) backed by a separate private SQLite WAL store, with backwards-compatible `director_inbox.py` wrapper and legacy configuration/database migration support.
- `bridge.py init` options `--port`, `--peek-port`, and `--enable-local-inbox`.
- `bridge.py healthcheck` stdlib HTTP healthcheck for loopback and container probes.
- `demo.py` and `bridge.py demo` self-contained dynamic loopback demonstration.
- Manifest-locked source ZIP builder (`scripts/build_release_zip.py`) with strict `RELEASE_MANIFEST`, committed `HEAD` blob sourcing in Git repos (never untracked files or dirty edits), symlink rejection, and optional `.sha256` generation.
- `max_pending` active queue bound (default `1000`) in `mail.db` and read-only `Store.peek_ids()` bounded by `max_pending`.
- Isolated PEP 735 `dev` dependency group (`ruff`, `mypy`, `coverage`) in `pyproject.toml` and `uv.lock` without modifying pinned runtime dependencies.
- Manual `workflow_dispatch`-only GitHub Actions CI (`.github/workflows/ci.yml`) with pinned full commit SHAs and least-privilege permissions.
- Documentation suite under `docs/`, `SECURITY.md`, `CONTRIBUTING.md`, `.editorconfig`, and GitHub issue/PR templates.

### Changed
- Offloaded SQLite operations across `server.py` and `peer.py` via `asyncio.to_thread` to avoid blocking the event loop; token lookups use read-only transactions.
- Enforced per-connection SQLite PRAGMAs (`busy_timeout=5000`, `foreign_keys=ON`, `synchronous=FULL`, `wal_autocheckpoint=64`, `secure_delete=ON`, `temp_store=MEMORY` for writes; `query_only=ON` for reads).
- Made diagnostics (`bridge.py doctor`, `Store.inspect()`, `local_inbox.py status` / `list` / `show`) read-only (`?mode=ro`, `PRAGMA query_only=ON`); they refuse insecurely permissioned DBs before opening and never write rows/schemas/leases or create DBs/directories (SQLite's WAL reader may still create/map `0600` `-shm`/`-wal` sidecars on a writable directory for a cleanly closed WAL DB).
- Hardened `compose.yaml` to an isolated non-root `10001:10001` bridge service (no host UID override on named volume), container-only listen override (`MUSE_ALLOW_CONTAINER_LISTEN=1`), dynamic `127.0.0.1` host ports, private named volume, writable non-exec `/tmp`, stdlib healthcheck, and no bundled tunnel service.
- Pinned `Dockerfile` base image `python:3.12-slim` by verified OCI digest, installed locked transitive runtime deps from `uv.lock` with `--no-deps --require-hashes`, and expanded `Dockerfile` / `.dockerignore` explicit allowlists to include `uv.lock`, `LICENSE`, `local_inbox.py`, `director_inbox.py`, and `demo.py`, running as non-root `10001:10001`.
- Required exact 64 lowercase hex characters for `/peek` `secret` before binding listeners, rejecting placeholder and malformed values.
- Pre-bound both `serve` listener sockets cleanly with atomic cleanup and JSON `Fault` on bind conflict; hardened `probe.py` missing config/token/connection handling; verified `demo.py` cleanup truthfully after exiting its temp directory context.
- Changed `hook.py` unreachable alert message to English (`mailbox unreachable`).
- Updated `probe.py` to guard CLI execution inside `if __name__ == '__main__':`.

### Fixed
- Serialized UTF-8 storage accounting (`stored_bytes`) and post-insert SQLite live-page enforcement in `local_inbox.py`.
- Capacity recovery on retention expiry (freelist-aware accounting) and unconditional `VACUUM` + `wal_checkpoint(TRUNCATE)` in `local_inbox.py prune`.
- Sender-specific receipts and idempotency across `mail.db` / `local_inbox` retention mismatches using `request_fingerprint` and read-only fallback lookup.
- Hardlink (`st_nlink != 1`) and symlink rejection across storage inspection, initialization, token writes, and exports (including `--force`).
- Minimal default exports omitting `idempotencykey`, `message_id`, `correlation_id`, `causation_id`, and `subject` unless `--include-metadata` is passed, with SHA-256-tagged boundary markers and full ASCII control-char escaping.
- Crash-window cleanup for failed local reservations and failed `token add` inserts.
- Disabled outbound HTTP redirects (`follow_redirects=False`) and rejected whitespace/control characters in `safe_url`.
- Handled `ClientDisconnect` cleanly (`499`) and preserved half-closed request body processing before yielding to threaded token lookup.
- Kept exact 7-column `outgoing` schema via additive `outgoing_dest` table (blocking prior local task IDs on `0.2.0rc1` config rollback; docs clarify `0.1.0` code-downgrade routing caveat).
- Preserved unconfirmed `outgoing` rows (`result IS NULL`, metadata/fingerprint only — no message bodies) across `retention_days` expiry in `Store.tx()` until explicit reconciliation while continuing to expire confirmed rows (`result IS NOT NULL`).
- Distinguished definitive preacceptance peer rejections (`HTTP 401`/`403` and strictly matched JSON-RPC 2.0 `-32600`/`-32601`/`-32602` with matching `id`) from ambiguous outcomes in `peer.py`, releasing the reservation only on definitive rejection for deliberate same-key retry (never auto-retried).
- Added bracketed IPv6 loopback (`::1`) URL support, wildcard-to-loopback mapping (`0.0.0.0` → `127.0.0.1`, `::` → `::1`), and external-host rejection to `bridge.py` (`init` default URL, `healthcheck`) and `probe.py` before reading or sending credentials.

### Security
- Pre-publication `SECURITY.md` notes private owner contact for collaborators while private and requires enabling a public private-reporting intake channel before publication.
- Expanded `.gitignore` to exclude runtime state, `local-inbox/`, `director-inbox/`, databases, tokens, keys, tunnel configs, logs, and build artifacts.

## [0.1.0] - 2026-12-18

### Added
- Initial preview release with dual loopback listeners (`8788` API, `18787` `/peek`), 6 MCP tools (`2025-11-25`), asynchronous A2A `1.0` text subset with legacy aliases, SQLite WAL mailbox, `hook.py`, `probe.py`, `Dockerfile`, `compose.yaml`, `muse-a2a.service`, `AGENTS.md`, and `PolyForm Noncommercial License 1.0.0`.
