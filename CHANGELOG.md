# Changelog

All notable changes to Muse A2A are documented in this file.
This project follows PEP 440 / semantic-style versioning.

## [0.2.0rc1] - Unreleased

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
