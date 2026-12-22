# Deployment, Service Lifecycle, Recovery, and Rollback

## Operational Checklist

Before running against real workloads:

1. Inspect existing listeners and services; choose non-conflicting loopback ports.
2. Keep `MUSE_HOME` on private local disk (`0700` dir, `0600` files) owned by the service user.
3. Run `uv run --locked python -B -m unittest -v` and `uv run --locked python -B bridge.py doctor --json`.
4. Provision distinct `mcp`, `a2a`, and `peer.token` credentials through secure local channels.
5. Test end-to-end with synthetic messages before sending real payloads.
6. Choose the appropriate topology in [docs/topologies.md](topologies.md). For remote Muse
   access (Topology C), allowlist **only** `POST /mcp` over HTTPS `:443` and keep `/peek`
   private (do not expose `/peek` publicly as a wake shortcut, and never wire an external wake
   adapter unless fail-closed so malformed/empty output cannot wake). **Never** expose the
   full API port, `/agents/*` (when loopback-only), or either agent runtime.

## Service Lifecycle

Do **not** assume that launching `bridge.py serve &` from an interactive or agent shell
survives after the parent terminal or command runner exits. Pick a lifecycle option that fits
your deployment:

### 1. Foreground Execution (Local Tests)

```bash
MUSE_HOME="$PWD/state" uv run --locked python -B bridge.py serve
```

Use `Ctrl-C` (`SIGINT`) for graceful shutdown.

### 2. Temporary Supervised Execution

For short-lived pilot sessions on macOS or Linux, run each bridge in its own dedicated
terminal window or multiplexer session (`tmux` / `screen`) so stdout/stderr stay visible and
you can stop cleanly with `Ctrl-C` or `SIGTERM`.

### 3. Optional Linux `systemd` User Services

Copy `muse-a2a.service` into `~/.config/systemd/user/` for a single bridge (see
[docs/installation.md](installation.md#4-linux-systemd-user-unit)). For two isolated bridges on
one Linux host (Topology A or C), create two separate unit files (for example
`muse-a2a-hermes.service` and `muse-a2a-muse.service`) with distinct `Environment=MUSE_HOME=...`
paths and separate ports. Enable lingering (`loginctl enable-linger "$USER"`) only with
operator approval if the services must persist across logout.

### 4. Optional macOS `launchd` LaunchAgent (Not Executed on Linux)

The template below is a documented macOS deployment pattern. It has **not** been executed on
Linux. Do not install it automatically; propose it for operator approval first. Save a
separate plist per bridge in `~/Library/LaunchAgents/` (with `0600` permissions, replacing
placeholders with absolute paths inside your private `0700` install):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.muse-a2a.hermes</string>
  <key>WorkingDirectory</key><string>/path/to/muse-a2a-0.2.0rc3</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/muse-a2a-0.2.0rc3/.venv/bin/python</string>
    <string>-B</string>
    <string>bridge.py</string>
    <string>serve</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>MUSE_HOME</key><string>/path/to/hermes-state</string>
  </dict>
  <key>Umask</key><integer>63</integer>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
```

`Umask` `63` is octal `0077`. Load/unload only with operator approval (`launchctl bootstrap
gui/$(id -u) <plist>` / `launchctl bootout gui/$(id -u) <plist>`).

### Graceful Shutdown, Restart, and Health Verification

- `bridge.py serve` shares one signal handler across both listeners (`SIGINT` / `SIGTERM`)
  with a 6-second graceful shutdown window (`timeout_graceful_shutdown=6`).
- All queued tasks, leases, outgoing guards, and token hashes persist in SQLite WAL storage
  across restarts; existing `MUSE_HOME` directories are never overwritten on start.
- After any restart, verify:
  1. `MUSE_HOME=<dir> uv run --locked python -B bridge.py healthcheck --json` exits `0` with
     `"ok": true`, `"api_status": 200`, and `"peek_status": 200`.
  2. `MUSE_HOME=<dir> uv run --locked python -B bridge.py doctor --json` exits `0` with
     `"wal": true`, `"integrity": "ok"`, `"private_files": true`, and expected `"scopes"`.

## Backups and Restore

Because `mail.db` and `local-inbox/inbox.db` use SQLite WAL mode, copy them safely using
SQLite's backup API (or while the service is stopped):

```bash
export MUSE_HOME=/path/to/private/state
export BACKUP_DIR=/path/to/private/backup
mkdir -m 0700 -p "$BACKUP_DIR"

python3 -c '
import os, sqlite3
from pathlib import Path
src = sqlite3.connect(Path(os.environ["MUSE_HOME"]) / "mail.db")
dst_path = Path(os.environ["BACKUP_DIR"]) / "mail.db"
dst = sqlite3.connect(dst_path)
src.backup(dst)
dst.close(); src.close()
os.chmod(dst_path, 0o600)
'
```

Repeat for `local-inbox/inbox.db` (if enabled) and copy `config.json` and token files with
`chmod 0600`. To restore, stop the bridge, restore into a `0700` directory with `0600` files
(removing any stale `-wal`/`-shm` files from the old database), run `bridge.py doctor --json`
(and `local_inbox.py status --json`), then restart.

## Periodic Maintenance

- **Bridge health:** `uv run --locked python -B bridge.py doctor --json` (read-only: never
  writes rows, alters schemas, expires leases, or creates directories/DBs; refuses insecurely
  permissioned DBs before opening; returns non-secret `mailbox`, `peer`, `scopes`, `queue`,
  `unconfirmed`, `peer_ready`, and `private_files` only).
- **Local inbox compaction:** `uv run --locked python -B local_inbox.py prune --json`
  periodically removes expired messages and always runs `VACUUM` +
  `PRAGMA wal_checkpoint(TRUNCATE)` to reclaim disk space and scrub residual deleted bytes.
- **Unconfirmed sends (retention exception and supported reconciliation):** `outgoing` rows
  with `result IS NULL` are **exempt from `retention_days` expiry** so the duplicate-send
  guard and `unconfirmed` count survive cleanup and restarts. Only metadata and the SHA-256
  request fingerprint are kept (no message bodies). The **first** ambiguous failure reports
  `Reconcile with peer using messageId <mid>`. To reconcile **without editing SQLite**:
  1. Confirm the remote peer is reachable (there is no MCP tool to look up a remote task by
     `<mid>`; preserve `<mid>` for operator log correlation).
  2. Re-run `send_message` with `reconcile: true` (`mcp_client.py send-message --reconcile`)
     and the **exact same original arguments** (the client validates the SHA-256 fingerprint
     and the bridge serializes per `(actor, idempotencykey)` across processes and replays
     using the **stored original `messageId`**). Any rejection during `--reconcile` still
     preserves exit `9` and the original `<mid>` so the earlier attempt remains unconfirmed.
  3. On a deduplicating Muse A2A receiver within `retention_days` (default `7d`), the replay
     returns the original task receipt (including any completed reply) with zero duplicate
     jobs and clears `unconfirmed` back to `0`.
  4. **Recovery boundary:** Automatic deduplication cannot be guaranteed beyond the receiver's
     `retention_days` window or on external peers that do not deduplicate by `(peer, idem)`.
     Only after verifying out of band that a send is permanently unrecoverable outside
     retention should an operator stop `bridge.py serve`, back up `mail.db`, and clear the
     stale guard row.
- **Offline agent vs. unavailable mailbox & long-running tasks:** When a recipient **agent**
  is offline while its **mailbox** is online, sends commit durably (`TASK_STATE_SUBMITTED`).
  Only an unavailable recipient **mailbox** produces exit `9` / `unconfirmed`. Completed
  outbound replies do **not** trigger the sender's `/peek` (poll `get_task` or send a new
  message back). Claim leases last `lease_seconds` (default `600s`) with no auto-renewal;
  if an `inbox-claim` acknowledgement is lost, the task stays hidden (`claimed`) until
  `lease_seconds` elapses and then returns to `pending` (up to `max_expiries`). Raise
  `lease_seconds` in `config.json` for long-running work.
- **Dead tasks:** Monitor `queue.dead` in `doctor --json`; dead tasks are never replayed
  automatically.

## Upgrades

### Upgrading from `0.2.0rc1` or `0.2.0rc2` to `0.2.0rc3`

1. Stop `bridge.py serve`.
2. Back up `MUSE_HOME` (databases, `config.json`, tokens) into a `0700` backup directory.
3. Verify an independent SHA-256 digest and extract `muse-a2a-0.2.0rc3.zip` using the canonical procedure in
   [docs/installation.md](installation.md#2-source-zip-archive-no-git-required).
4. Sync the environment (`uv sync --locked --python 3.12`, or `--no-dev` for runtime-only).
5. Run `uv run --locked python -B -m unittest -v`.
6. Run `uv run --locked python -B bridge.py doctor --json` against the existing `MUSE_HOME`
   (no schema changes or `init` re-run needed; existing identities and tokens are preserved).
7. Start `bridge.py serve` and verify `bridge.py healthcheck --json`.

When upgrading an older `0.1.0` or legacy `director_inbox` state directory, `Store` preserves
the exact 7-column `outgoing` table and adds `outgoing_dest`, and `LocalInbox` additively
appends nullable `stored_bytes` and `request_fingerprint` columns on first writable open.

## Safe Credential Recovery and Rollback

If a credential is exposed or suspected compromised, execute the **8-step safe recovery
procedure** in [SECURITY.md](../SECURITY.md#safe-credential-recovery-runbook):

1. Obtain explicit human authorization before revoking or replacing credentials.
2. Revoke the affected credential (`bridge.py token revoke <actor> <scope> --json`).
3. Privately quarantine the stale `.token` file outside `MUSE_HOME` (`0700` quarantine dir)
   before issuing a replacement.
4. Issue a replacement securely (`bridge.py token add <actor> <scope> --json` — never print
   the secret during generation or verification).
5. Verify behavior using private credential loading (file path or secure store).
6. Verify the **revoked credential is rejected with HTTP `401`** while sending valid protocol
   headers (`Content-Type: application/json`, `MCP-Protocol-Version: 2025-11-25`) — do **not**
   treat a generic `400` or malformed-request error as proof of authentication rejection.
7. Verify the **replacement credential succeeds**.
8. Confirm unrelated state, databases, and unaffected credentials are preserved intact.

**Never restore a compromised credential as rollback.**

## Rollback

- **Code rollback (`0.2.0rc3` -> `0.2.0rc2` or `0.2.0rc1`):** Stop `bridge.py serve`, point the runtime back
  at the verified `0.2.0rc2` (or `0.2.0rc1`) directory, run `doctor --json` (compatible schema;
  note `0.2.0rc2` preserves `mcp_client.py` and `peek_runner.py` while `0.2.0rc1` omits them),
  and restart.
- **Config restore and post-revocation token handling:** Keep a `0600` backup of `config.json`
  before non-security pairing changes. To roll back a pairing or custom token setup: stop
  `bridge.py serve`, run `bridge.py token revoke <actor> <scope> --json`, move or securely
  delete revoked `.token` files (and `peer.token` when unpairing) outside `MUSE_HOME`, restore
  the backed-up `0600` `config.json`, verify `bridge.py doctor --json`, and restart if needed.
- **Disable opt-in local inbox:** Set `"enabled": false` or remove `local_inbox` /
  `director_inbox` in `config.json` and restart. Prior local task IDs recorded in
  `outgoing_dest` stay safely blocked (`Destination unavailable`) rather than leaking to
  `peer_url` (and expired ones return `Unknown remote task`).
- **Revert application code to `0.1.0` (routing caveat):** `outgoing` keeps its original
  7-column schema and `inbox_items` additions are nullable, so reverting code needs no schema
  downgrade. **However, `0.1.0` does not read `outgoing_dest`:** if local-inbox task IDs
  remain in `outgoing`, a `0.1.0` `get_task` call would forward them to `peer_url`. Before
  downgrading to `0.1.0`, stop the bridge, back up `mail.db`, and either wait for
  `retention_days` expiry or delete local-destination rows identified by `outgoing_dest` (or
  restore a pre-upgrade `mail.db` backup).
- **Full state rollback:** Stop the bridge, restore the pre-upgrade `0700` backup directory,
  run `doctor --json`, and restart.
