# Release Notes — Muse A2A `0.2.0rc2`

**Status:** Provisional release candidate (`0.2.0rc2`, pre-`1.0.0`, prepared for independent
external audit). Not publicly released or production-proven.
**License:** [PolyForm Noncommercial License 1.0.0](../LICENSE) (`Copyright 2026 Iker Goni`) —
source-available, non-OSI.

## What Changed Since `0.2.0rc1`

- **Optional lightweight stdlib MCP client (`mcp_client.py`):** Python 3.11+ standard-library
  client (`core.py` only, no extra packages) exposing the exact six existing MCP business tools
  plus local `version`, `doctor`, `list-tools`, and metadata-only `state` helpers. Supports
  JSON and SSE (`text/event-stream`), `Mcp-Session-Id`, strict timeouts and response caps,
  redirect refusal, private `0600` token files (`ProxyHandler({})`), and a separate surrogate
  connector authorization boundary (`ProxyHandler()`, HTTPS DNS port `443` only). Persists
  private leases, stable reply keys, and outbound SHA-256 send guards in `0600` SQLite WAL
  storage with reconciliation (`--reconcile`) and zero automatic write retries.
- **Credential-free one-shot peek runner (`peek_runner.py`):** Reuses `hook.tick(...)` with
  bounded HTTPS/loopback `GET`, redirect refusal, strict marker validation, `flock` locking,
  atomic `0600` state updates, `--dry-run`, deterministic clock testing support, and structured
  wake/silent/error JSON output.
- **Parameterized, atomic bridge initialization (`bridge.py init`):** Adds `--mailbox` (default
  `muse`) and `--peer` (default `hermes`) with identity validation, conflict detection (including
  `local` when `--enable-local-inbox` is set), refusal to overwrite existing state directories,
  and cleanup of newly created partial artifacts on initialization failure. `bridge.py doctor`
  now includes non-secret `mailbox` and `peer` fields. `probe.py` adds `--actor` (defaulting to
  configured `peer`).
- **Canonical fail-closed release ZIP verification and extraction
  (`scripts/extract_release_zip.py`):** Pure-Python verifier/extractor requiring an expected
  digest (`--sha256` and/or `--checksum-file` matching the exact archive filename), validating
  archive root, forbidden names, symlinks, encrypted entries, duplicates, and case/Unicode
  collisions before extracting, clearing inherited SGID bits, enforcing exact `0700` dirs /
  `0600` files (`0700` for executable `scripts/*`), and avoiding nested roots.
- **Agent-first documentation and reference topology:** Updates `AGENTS.md`, `README.md` (four
  copyable prompts including troubleshooting), `docs/installation.md` (canonical ZIP procedure,
  minimal `uv` bootstrap, Python download notes, runtime-only vs client-only vs dev installs),
  `docs/agent-onboarding.md`, `docs/deployment.md` (service lifecycle including foreground,
  temporary supervision, optional macOS `launchd` and Linux `systemd` user services, and
  8-step safe credential recovery), `docs/topologies.md` (priority Topology C remote mailbox
  with strict `POST /mcp` path allowlist), and `docs/muse-integration.md` (honest platform
  boundary and remaining live Muse integration requirements).
- **Acceptance and end-to-end tests:** Adds `tests/test_mcp_client.py`,
  `tests/test_bridge_init.py`, `tests/test_peek_runner.py`, `tests/test_e2e_reference.py`, and
  `tests/test_audit_remediation.py` (real dual-bridge loopback workflow with `mcp_client.py`,
  raw MCP consumer, `peek_runner.py`, offline/lost-response `--reconcile` recovery,
  `SIGKILL` reply recovery, UTF-8 encoded sizing and `413` preacceptance handling, fail-closed
  surrogate proxy enforcement, `User-Agent`, slow-drip total deadline, deep JSON protection,
  unavailability, restart persistence, claim release/expiry, and disposable credential
  revocation/replacement).
- **Independent audit remediation (R1):** Adds explicit `reconcile` boolean support to
  `send_message` (`peer.py`, `server.py`, `mcp_client.py`) reusing the stored original
  `messageId` without polluting request fingerprints or A2A metadata; reports `messageId` on
  the first ambiguous failure; recovers interrupted/killed replies via hybrid thread + OS
  byte-range locks (`fcntl.lockf`); enforces encoded `131072`-byte UTF-8 request sizing and
  `ensure_ascii=False` responses (`1048576`-byte default client cap); classifies HTTP `413`
  and unreachable own bridge (`connection_refused`) as definitive preacceptance failures;
  fails closed in surrogate `env_proxy` mode without silent direct fallback (adding explicit
  `transparent_egress` opt-in); sends explicit versioned `User-Agent` headers; enforces total
  wall-clock read deadlines; catches JSON `RecursionError`; skips empty SSE `data:` events;
- **Independent re-audit remediation (R2):** Serializes `peer.outbound` per
  `(actor, idempotencykey)` in-process (refcounted `asyncio.Lock` + `_INPROC_HELD`) and
  across processes (refcounted private `0600` `fcntl.lockf` byte-range lock file) so late
  rejections cannot delete an overlapping reconcile's reservation; preserves exit `9` and the
  original `messageId` on any failed reconcile (`401`/`403`/`413`/`-32602`/etc.) while
  keeping fresh preacceptance rejections clean; clarifies receiver `Idempotency conflict`
  means the key was already accepted; refuses `inbox-release` (exit `9`) while
  `reply_status` is `in_flight` or `ambiguous`; refreshes `outgoing.created` when finalizing
  late reconciles; cleans up fresh client rows on bridge `idempotency_conflict` (exit `8`);
  matches mixed-case `No_Proxy` via `urllib.request.getproxies_environment()`; avoids
  reading slow HTTP error bodies in `mcp_client.py`; documents `--max-response-bytes` in
  `response_too_large` errors; rejects un-encodable UTF-8 / lone surrogates before
  reservation in `peer.outbound`; and documents lost `inbox-claim` ACK behavior, header vs
  body timeout bounds, and accurate no-`message_id`-lookup guidance.

## Upgrading from `0.2.0rc1`

No database schema migration or third-party dependency change is required:

1. Stop the running `0.2.0rc1` bridge process.
2. Back up `<MUSE_HOME>` (`mail.db`, optional `local-inbox/inbox.db`, `config.json`, `*.token`)
   using SQLite's backup API with `0700`/`0600` permissions.
3. Verify and extract the `0.2.0rc2` ZIP into a fresh `0700` directory.
4. Sync the environment (`uv sync --locked --python 3.12`, or `--no-dev` for runtime-only).
5. Run `uv run --locked python -B bridge.py doctor --json` against the existing `MUSE_HOME`
   (existing `config.json`, databases, identities, and tokens are preserved without re-running
   `init`).
6. Start `bridge.py serve` and verify `bridge.py healthcheck --json`.

See [docs/release-notes-0.2.0rc1.md](release-notes-0.2.0rc1.md) for historical `0.2.0rc1`
notes.

## Known Limits and Deferred Live Gates

- `SurrogateConnectorAuthorizer` is tested against a synthetic local CONNECT egress proxy;
  live Muse connector registration, exact platform surrogate injection, and native Muse hook
  handoff remain unverified (see [docs/muse-integration.md](muse-integration.md)).
- Native Hermes MCP client attachment and macOS `launchd` execution require live verification
  on the operator's macOS host.
- Server security policy (`POST /mcp` and `POST /agents/<mailbox>` on one listener, strict
  `Origin`, scoped Bearer auth) is unchanged; Topology C relies on strict edge path
  allowlisting (`POST /mcp` only) and never exposing the full API port.
- No new runtime or dev dependencies were added; only `muse-a2a`'s version string changed in
  `pyproject.toml` and `uv.lock`.

## Verification Commands

```bash
uv lock --check
uv sync --locked --python 3.12
uv run --locked ruff check .
uv run --locked mypy --strict .
uv run --locked coverage run -m unittest
uv run --locked coverage report
uv run --locked python -B -m unittest discover -v
uv run --locked python -B demo.py --json
git diff --check
```
