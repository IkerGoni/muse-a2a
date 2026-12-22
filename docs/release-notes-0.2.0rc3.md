# Release Notes — Muse A2A `0.2.0rc3`

**Status:** Public preview prerelease (`0.2.0rc3`, pre-`1.0.0`, prepared from audited `0.2.0rc2`).
Not yet production-proven.
**License:** [PolyForm Noncommercial License 1.0.0](../LICENSE) (`Copyright 2026 Iker Goni`) —
source-available, non-OSI.

## Security / Breaking

- **Runtime private-storage enforcement (`core.py`, `bridge.py`, `local_inbox.py`, `probe.py`):**
  Runtime commands now fail closed unless `MUSE_HOME` and database directories are exact `0700`,
  owned by the current UID, and neither symlinks nor traversing any symlinked ancestor directory;
  and config, SQLite database, token, and sidecar files (`-wal`, `-shm`, rollback `-journal`)
  are regular, non-symlink, non-hardlinked (`st_nlink == 1`) files owned by the current UID with
  exact `0600` (or `0400` for read-only config/token files).
  - **Upgrade action if upgrading an existing `MUSE_HOME`:** run `chmod 700` on `<MUSE_HOME>`
    (and any `local-inbox` / `director-inbox` subdirectory), `chmod 600` on `config.json`,
    `mail.db*`, `inbox.db*`, and `*.token` files, and resolve `MUSE_HOME` to a canonical path
    with `realpath` or `cd ... && pwd -P` if it traverses a symlink (for example, macOS
    `/var -> /private/var`).

## What Changed Since `0.2.0rc2`

- **Minimal safe Muse CLI integration (`mcp_client.py`, `tests/test_mcp_client.py`):**
  Added an optional keyword-only `surrogate_provider` parameter to
  `mcp_client.main(argv, surrogate_provider=...)` so a thin fixed platform adapter (~12 lines)
  can reuse 100% of the official `mcp_client.py` CLI, exit codes, fail-closed `env-proxy`
  enforcement, and private SQLite state guards with zero duplicated subcommand dispatch, zero
  arbitrary plugins, and zero dynamic untrusted imports. Enforces `env-proxy` unconditionally
  and rejects `--surrogate-transport transparent-egress` (even with repeated options),
  `--auth-mode token-file`, `--token-file`, `MUSE_CLIENT_TOKEN_FILE`, or `--surrogate-env`
  with exit `3` (`conflicting_auth_options`) before invoking the provider.
- **Fail-closed digest enforcement (`scripts/extract_release_zip.py`, `docs/installation.md`):**
  Both the canonical shell procedure and `scripts/extract_release_zip.py` (API and CLI) now
  require an explicitly supplied `expected_sha256` / `--sha256` digest before extraction
  and reject a companion `.sha256` sidecar file alone (sidecar is optional secondary
  cross-check only). Note that a `.sha256` file or digest hosted alongside the ZIP on the
  same release page detects accidental corruption and enforces fail-closed local extraction,
  not independent origin authentication unless cross-checked via a separate channel (such as
  repository tag/commit history, a verified release announcement, or an out-of-band operator
  channel).
- **Public presentation and roadmap (`README.md`, `ROADMAP.md`, `docs/assets/`):**
  Added [ROADMAP.md](../ROADMAP.md) detailing current capabilities, supervised RC2 pilot
  results, next priorities, and known limitations, alongside a mobile-legible refresh of the
  light/dark-compatible SVG architecture and pilot diagrams (`docs/assets/hero-flow.svg`,
  `docs/assets/pilot-topology.svg`).
- **macOS symlinked `TMPDIR` compatibility (`demo.py`, `docs/manual-verification.md`, tests):**
  Resolved temporary directories canonically in `demo.py` and test fixtures and updated the
  manual verification walkthrough to resolve `mktemp -d` via a fail-safe `pwd -P` sequence, keeping `bridge.py demo`
  and the test suite passing under symlinked `TMPDIR` (such as macOS `/var -> /private/var`)
  without weakening `core.py`'s strict no-symlink-ancestor enforcement.
- **Test helper fix (`tests/test_audit_remediation.py`):** Handled `drop_before` explicitly in
  `_make_scripted_proxy` so the proxy closes the connection cleanly before forwarding rather
  than relying on an unhandled `ValueError` in the handler thread.
- **English documentation and onboarding clarifications:**
  - Replaced the fixed `60s` total cap across human-approval pauses with bounded per-request
    calls and an explicit pause for human approval of exact synthetic `task_id`s before
    calling `inbox_claim`.
  - Documented minimized receipts in `client-state.db` (echoed `history` and `subject` values
    stripped before persisting; local replays return minimized receipts).
  - Reinforced that `inbox_release` must never be called while an `inbox_reply` outcome is
    uncertain (`in_flight` / `ambiguous`; retry the identical `inbox_reply` first).
  - Added N1/N2/N5 timeout caveats (`--timeout >= 6` vs. `4s` `peer.py` outbound timeout,
    per-socket header vs. total wall-clock body deadline, `6s` bridge shutdown and `peek_runner`
    bounds).
  - Added macOS Python 3.11+ (`/usr/bin/python3` is often 3.9) and `zsh` quoting notes.
  - Emphasized independent out-of-band SHA-256 verification before ZIP extraction, stdlib
    client-only vs. bridge runtime profiles, native Hermes six-tool allowlist, step-by-step
    Topology C walkthrough (`POST /mcp` only over HTTPS `:443`), Muse safe connector
    registration form, and manual `get_task` polling vs. `/peek`.
  - Updated version references to `0.2.0rc3` across runtime, lockfile (package version only),
    service, issue template, build/extract scripts, and tests.

## Verification Scope and Honest Limits

- **Verified locally for `0.2.0rc3`:** `uv lock --check`, `ruff check .`, `mypy --strict .`,
  full `unittest` suite (including real loopback dual-bridge tests, audit remediation tests,
  and synthetic CONNECT egress proxy tests for `mcp_client.main(surrogate_provider=...)`),
  `demo.py --json`, reproducible manifest-locked ZIP build, `sha256sum -c`, and `gitleaks`.
- **Historical supervised pilot scope (RC2 only, synthetic `effects="none"`):** User pilot
  reports for `0.2.0rc2` (Topology C, `POST /mcp`-only HTTPS edge, private `/peek`, no
  automated wake) recorded supervised synthetic `PING`/`PONG` completion in **both directions**:
  - *Muse → Hermes:* Muse sent synthetic `PING` and native Hermes persisted `PONG` (missing
    cross-side observation noted separately: Muse reported `get_task` retrieval of `PONG`,
    while the host-side audit verified persisted completion without independently observing
    that Muse-side `get_task` read).
  - *Hermes → Muse:* Native Hermes sent synthetic `PING`, Muse claimed and replied `PONG`
    under explicit human approval, and Hermes retrieved `PONG` via `get_task`.
  - Live `inbox_release` was not exercised.
- **No live or production claim is made for:**
  - live `0.2.0rc3` execution,
  - automated wake / live scheduled polling hooks (keep `/peek` private; never enable an
    unsafe external wake adapter where malformed, empty, or unexpected output could trigger a
    wake),
  - production readiness (availability, load, failover, or external business effects), or
  - macOS `launchd` execution.

## Upgrading from `0.2.0rc1` or `0.2.0rc2`

No database schema migration or third-party dependency change is required:

1. Stop the running `bridge.py serve` process.
2. Back up `<MUSE_HOME>` (`mail.db`, optional `local-inbox/inbox.db`, `config.json`, `*.token`)
   using SQLite's backup API with `0700`/`0600` permissions.
3. Verify the SHA-256 digest (cross-checking via a separate channel when threat-modeling
   distribution tampering; a co-hosted `.sha256` file detects accidental corruption, not
   independent origin authentication) and extract `muse-a2a-0.2.0rc3.zip` into a fresh `0700`
   directory using [docs/installation.md](installation.md#2-source-zip-archive-no-git-required).
4. Sync the environment (`uv sync --locked --python 3.12`, or `--no-dev` for runtime-only;
   skip `uv` for stdlib client-only usage).
5. Ensure `<MUSE_HOME>` satisfies the new runtime private-storage checks before starting:
   canonicalize `MUSE_HOME` with `realpath` or `pwd -P` if it traverses a symlink, and enforce
   `chmod 700` on `<MUSE_HOME>` (and any `local-inbox` subdirectory) and `chmod 600` on
   `config.json`, `mail.db*`, `inbox.db*`, and `*.token` files.
6. Run `uv run --locked python -B bridge.py doctor --json` against the existing `MUSE_HOME`
   (existing `config.json`, databases, identities, and tokens are preserved without re-running
   `init`).
7. Start `bridge.py serve` and verify `bridge.py healthcheck --json`.

See [docs/release-notes-0.2.0rc2.md](release-notes-0.2.0rc2.md) and
[docs/release-notes-0.2.0rc1.md](release-notes-0.2.0rc1.md) for historical notes.

## Verification Commands

```bash
uv lock --check
uv sync --locked --python 3.12
uv run --locked ruff check .
uv run --locked mypy --strict .
uv run --locked python -B -m unittest discover -v
uv run --locked python -B demo.py --json
git diff --check
```
