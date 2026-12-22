# Release Notes — Muse A2A `0.2.0rc1`

**Status:** Public preview release candidate (pre-`1.0.0`).
**License:** [PolyForm Noncommercial License 1.0.0](../LICENSE) (`Copyright 2026 Iker Goni`) — source-available, non-OSI.

## Highlights

- **Opt-in persistent local inbox (`local_inbox.py`):** Persist `effects="none"` UTF-8 text messages in an isolated private SQLite WAL database (`<MUSE_HOME>/local-inbox/inbox.db`) with zero extra listeners or public HTTP routes. Preserves backwards compatibility with legacy `director_inbox` configuration, wrapper imports (`director_inbox.py`), and 11-column databases.
- **Hardened reliability and async SQLite:** Offloads all SQLite calls in `server.py` and `peer.py` to worker threads (`asyncio.to_thread`), uses read-only lookups for authentication and `/peek`, bounds active `mail.db` jobs by `max_pending` (default `1000`, preserving idempotent replays when full), validates 64-lowercase-hex `/peek` `secret` values before binding sockets, pre-binds both listener sockets atomically on `serve`, supports IPv6 loopback (`::1`) healthchecks and probes, and enforces explicit per-connection SQLite PRAGMAs (`busy_timeout=5000`, `foreign_keys=ON`, `synchronous=FULL`, `wal_autocheckpoint=64`, `secure_delete=ON`, `temp_store=MEMORY`).
- **Read-only diagnostics:** `bridge.py doctor` and `local_inbox.py status` / `list` / `show` open SQLite read-only (`?mode=ro`, `PRAGMA query_only=ON`), refuse insecurely permissioned databases before opening, and never write rows, alter schemas, expire leases, or create directories or database files (on a writable directory, SQLite's WAL reader may create or map `0600` `-shm`/`-wal` sidecars for a cleanly closed WAL database).
- **Safer outbound accounting, idempotency, and exports:** Enforces serialized UTF-8 byte accounting plus post-insert SQLite live-page verification in `local_inbox.py`; releases outbound reservations only on definitive pre-acceptance rejections (`HTTP 401`/`403` or strictly matched JSON-RPC 2.0 `-32600`/`-32601`/`-32602` errors) while preserving unconfirmed `outgoing` rows (`result IS NULL`, metadata and SHA-256 fingerprint only) across `retention_days` expiry until explicitly reconciled; preserves sender-specific receipts across `mail.db` / `local_inbox` retention mismatches; rejects symlinks and hardlinks across storage and exports (including `--force`); and defaults exports to minimal headers with SHA-256-tagged boundary delimiters.
- **Developer experience and reproducible distribution:** Adds `bridge.py demo` (`demo.py`) exercising real processes on dynamic free loopback ports with verified temporary directory cleanup, `bridge.py healthcheck`, `probe.py` safe missing-config/token checks, manifest-locked `scripts/build_release_zip.py` sourcing committed `HEAD` blobs in Git checkouts (never untracked files or uncommitted edits) with symlink rejection, comprehensive English documentation under `docs/`, isolated PEP 735 dev tooling (`ruff`, `mypy`, `coverage`), and `workflow_dispatch` GitHub Actions CI pinned to full commit SHAs.
- **Agent-first onboarding (docs-first):** Expands [AGENTS.md](../AGENTS.md) as the universal agent entry point, adds three copy-paste prompts to [README.md](../README.md#let-your-ai-agent-set-it-up), introduces [docs/agent-onboarding.md](agent-onboarding.md) (pinned URL, no-Git ZIP with pre-extraction validation, connector-only non-secret handoff, human-verified endpoint/`peer.token` pairing, existing setup and missing-dependency handling, and config/token rollback), and adds an isolated two-bridge reciprocal loopback verification test.
- **Container hardening:** Digest-pinned `python:3.12-slim` base image, hash-verified locked runtime dependencies extracted from `uv.lock` (`--no-deps --require-hashes`), build-time `test_core` and `test_http` execution as non-root `10001:10001`, explicit 1-for-1 `Dockerfile` `COPY` and `.dockerignore` allowlist, and isolated `compose.yaml` with container-only listen guard, loopback-only `127.0.0.1` host port mappings, private named volume, read-only root filesystem, `cap_drop: [ALL]`, non-exec `/tmp`, stdlib healthcheck, and no bundled tunnel container.

## Operational Notes and Known Limits

1. **Vulnerability reporting (launch verification condition):** Security reports are accepted exclusively through **GitHub Private Vulnerability Reporting** via the repository's **Security** tab ([SECURITY.md](../SECURITY.md)), conditional on enabling and verifying that repository setting at public launch. Do not open public issues, pull requests, or discussions for security vulnerabilities.
2. **Manual CI trigger:** `.github/workflows/ci.yml` uses manual `workflow_dispatch` execution with read-only permissions; run the local verification suite before opening pull requests.
3. **Protocol and storage limits:** Asynchronous text subset only (`128 KiB` inbound cap, `512 KiB` outbound cap, `4s` outbound timeout, no streaming, push notifications, task continuation, binary attachments, or automatic outbound retry); unconfirmed `outgoing` rows (`result IS NULL`, no message bodies) do not auto-expire until explicitly reconciled ([docs/deployment.md](deployment.md#periodic-maintenance)); SQLite databases are plaintext on disk protected by `0700`/`0600` permissions.

## Verification Commands

```bash
uv lock --check
uv sync --locked --python 3.12
uv run --locked python -B -m unittest discover -v
uv run --locked ruff check .
uv run --locked mypy --strict .
uv run --locked coverage run -m unittest
uv run --locked coverage report
uv run --locked python -B bridge.py demo
uv run --locked python -B scripts/build_release_zip.py --checksum --json
git diff --check
```
