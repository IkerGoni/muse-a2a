# Deployment, Maintenance, and Rollback

## Operational Checklist

Before running against real workloads:

1. Inspect existing listeners and services; choose non-conflicting loopback ports.
2. Keep `MUSE_HOME` on private local disk (`0700` dir, `0600` files) owned by the service user.
3. Run `uv run --locked python -B -m unittest -v` and `uv run --locked python -B bridge.py doctor --json`.
4. Provision distinct `mcp`, `a2a`, and `peer.token` credentials through secure local channels.
5. Test end-to-end with synthetic messages before sending real payloads.
6. If using an external HTTPS tunnel, publish separate stable origins for `/mcp` and `/agents/<mailbox>` + `/peek/<mailbox>`, disable edge caching on `/peek`, and **never** expose the remote peer.

## Backups and Restore

Because `mail.db` and `local-inbox/inbox.db` use SQLite WAL mode, copy them safely using SQLite's backup API (or while the service is stopped):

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

Repeat for `local-inbox/inbox.db` (if enabled) and copy `config.json` and token files with `chmod 0600`. To restore, stop the bridge, restore into a `0700` directory with `0600` files (removing any stale `-wal`/`-shm` files from the old database), run `bridge.py doctor --json` (and `local_inbox.py status --json`), then restart.

## Periodic Maintenance

- **Bridge health:** `uv run --locked python -B bridge.py doctor --json` (read-only: never writes rows, alters schemas, expires leases, or creates directories/DBs; refuses insecurely permissioned DBs before opening. Note: SQLite's WAL reader may create/map `0600` `-shm`/`-wal` sidecars on a writable directory for a cleanly closed WAL DB, or return `integrity: error` on a read-only mount if `-shm` is absent).
- **Local inbox compaction:** `uv run --locked python -B local_inbox.py prune --json` periodically removes expired messages and always runs `VACUUM` + `PRAGMA wal_checkpoint(TRUNCATE)` to reclaim disk space and scrub residual deleted bytes.
- **Unconfirmed sends (retention exception):** `outgoing` rows with `result IS NULL` are **exempt from `retention_days` expiry** so the duplicate-send guard and `unconfirmed` count survive cleanup and restarts. Only metadata and the SHA-256 request fingerprint are kept (no message bodies). Operationally, unresolved entries keep their idempotency key blocked, keep `doctor --json` `unconfirmed > 0`, and accumulate small guard rows until explicitly reconciled. To reconcile: (1) check the remote peer for the reported `messageId`; (2) issue a fresh `idempotencykey` only after confirming the peer did not accept or execute the original request; and (3) once resolved, stop `bridge.py serve`, back up `mail.db`, delete the reconciled `result IS NULL` row by `mid` from `outgoing` and its matching `outgoing_dest` row, verify `bridge.py doctor --json`, and restart.
- **Dead tasks:** Monitor `queue.dead` in `doctor --json`; dead tasks are never replayed automatically.

## Upgrades

1. Stop `bridge.py serve`.
2. Back up `MUSE_HOME` (databases, `config.json`, tokens).
3. Update source code and run `uv sync --locked`.
4. Run `uv run --locked python -B -m unittest -v`.
5. Run `uv run --locked python -B bridge.py doctor --json` (non-mutating).
6. Start `bridge.py serve` and verify `bridge.py healthcheck --json`.

When upgrading an existing `0.1.0` or legacy `director_inbox` state directory, `Store` preserves the exact 7-column `outgoing` table and adds `outgoing_dest`, and `LocalInbox` additively appends nullable `stored_bytes` and `request_fingerprint` columns on first writable open.

## Rollback

- **Disable opt-in local inbox on `0.2.0rc1`:** Set `"enabled": false` or remove `local_inbox` / `director_inbox` in `config.json` and restart. Prior local task IDs recorded in `outgoing_dest` stay safely blocked (`Destination unavailable`) rather than leaking to `peer_url` (and expired ones return `Unknown remote task`).
- **Revert application code to `0.1.0` (routing caveat):** `outgoing` keeps its original 7-column schema and `inbox_items` additions are nullable, so reverting code needs no schema downgrade. **However, `0.1.0` does not read the `outgoing_dest` side table:** if local-inbox task IDs remain in `outgoing`, a `0.1.0` `get_task` call would forward those task IDs to `peer_url`. Before downgrading to `0.1.0`, stop the bridge, back up `mail.db`, and either wait for `retention_days` expiry or delete local-destination rows identified by `outgoing_dest` (or restore a pre-upgrade `mail.db` backup).
- **Full state rollback:** Stop the bridge, restore the pre-upgrade `0700` backup directory, run `doctor --json`, and restart.
