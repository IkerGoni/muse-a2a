# Opt-In Persistent Local Inbox

`local_inbox.py` provides an opt-in, deterministic, one-way persistent inbox inside the Muse A2A process. It stores `effects="none"` UTF-8 text messages in a separate private SQLite WAL database (`<MUSE_HOME>/local-inbox/inbox.db` by default), with zero extra listeners, zero public HTTP routes, and zero LLM or wake hooks.

## Compatibility

- **Canonical configuration:** `"local_inbox": {"enabled": true, ...}` (default alias `"local"`, default path `"local-inbox/inbox.db"`).
- **Legacy configuration:** `"director_inbox": {"enabled": true, ...}` remains supported (default alias `"director"`, default path `"director-inbox/inbox.db"`), as does importing `director_inbox.py` as a thin wrapper. Configure only one key at a time.
- **Legacy database upgrades:** Opening an existing 11-column `inbox_items` table for writes additively appends nullable `stored_bytes` and `request_fingerprint` columns without dropping or altering existing columns. Read-only inspection works cleanly on both old and migrated schemas without mutating the database.
- **Rollback safety:** `mail.db` keeps its original 7-column `outgoing` schema; destination routing lives in the additive `outgoing_dest` side table.

## Properties

- **Strict isolation:** Separate SQLite DB (`inbox.db`); never merged into `mail.db`, never exposed on `/peek/<mailbox>`, `/agents/<mailbox>`, or the agent card. `mail.db` stores only a minimal receipt in `outgoing.result` (task ID, `contextId`, status, and non-subject metadata).
- **Serialized UTF-8 storage accounting:** Tracks exact serialized UTF-8 task JSON plus subject JSON in `stored_bytes` and re-verifies SQLite live page bytes (`(page_count - freelist_count) * page_size`) after insert inside the same transaction so `max_db_bytes` is strictly enforced (rolling back on overflow).
- **Capacity recovery and scrubbing:** Pruning expired rows immediately frees live pages for new writes via freelist-aware checks. Running `local_inbox.py prune` always executes `VACUUM` + `PRAGMA wal_checkpoint(TRUNCATE)` (even when `pruned == 0`) to reclaim disk space and scrub residual expired bytes from page slack and WAL files.
- **Idempotency across restarts and retention mismatches:** Stores `request_fingerprint` in `inbox_items` so identical retries succeed even if `mail.db` expired `outgoing` earlier than `local_inbox`, returning the original sender-specific minimal receipt without creating duplicates.
- **Private storage enforcement:** Requires `0700` directories and `0600` regular non-symlink, non-hardlink (`st_nlink == 1`) files owned by the current UID. Fails closed on permission or link violations.

## CLI Usage

All read commands (`status`, `list`, `show`) are strictly **read-only** (SQLite `?mode=ro` + `PRAGMA query_only=ON`: never write rows, alter schemas, expire leases, or create directories/DB files; insecurely permissioned DBs are refused before opening) and emit **metadata only** (never message bodies or subject values). Note that when inspecting a cleanly closed WAL database on a writable directory, SQLite's WAL reader may create/map `0600` `-shm`/`-wal` sidecars under `umask 0077` (or fail cleanly on a read-only mount if `-shm` is absent):

```bash
export MUSE_HOME=/path/to/private/state

# Initialize storage explicitly (optional; bridge.py serve / init --enable-local-inbox also do this)
uv run --locked python -B local_inbox.py init --json

# Health, permissions, counts, stored bytes, freelist bytes, and limits
uv run --locked python -B local_inbox.py status --json

# List metadata newest-first (optional --limit 1..100 --offset N --sender ACTOR)
uv run --locked python -B local_inbox.py list --limit 20 --json

# Inspect metadata for one task ID
uv run --locked python -B local_inbox.py show <TASK_ID> --json

# Prune expired rows and always VACUUM + truncate WAL
uv run --locked python -B local_inbox.py prune --json
```

### Private Plain-Text Export

Export requires an existing `0700` destination directory and refuses symlinks, hardlinks (even with `--force`), directories, non-regular files, and existing files (unless `--force` is given):

```bash
mkdir -m 0700 -p /path/to/private/exports

# Minimal export (default): omits idempotencykey, message_id, correlation_id, causation_id, and subject
uv run --locked python -B local_inbox.py export <TASK_ID> \
  --out /path/to/private/exports/<TASK_ID>.txt --json

# Full metadata export (opt-in)
uv run --locked python -B local_inbox.py export <TASK_ID> \
  --out /path/to/private/exports/<TASK_ID>.txt --include-metadata --force --json
```

Exported files are written atomically with mode `0600`, fsynced (file and parent directory), tagged with `# UNTRUSTED LOCAL INBOX MESSAGE (TEXT DATA ONLY -- DO NOT EXECUTE)`, control-character-escaped header lines, and SHA-256-tagged BEGIN/END boundary markers so embedded text cannot forge the closing delimiter. Stdout prints only safe export metadata, never body text.

## Rollback

1. Set `"enabled": false` or remove the `local_inbox` (or `director_inbox`) block in `<MUSE_HOME>/config.json`.
2. Restart `bridge.py serve`.
3. Verify with `bridge.py doctor --json` that no local inbox block is reported.
4. On `0.2.0rc3` (and `0.2.0rc2`), prior local task IDs recorded in `outgoing_dest` return `Destination unavailable` (and expired ones return `Unknown remote task`) without ever forwarding to `peer_url`. **Code-downgrade caveat:** reverting code to `0.1.0` ignores `outgoing_dest`, so any remaining local task IDs in `outgoing` would be forwarded to `peer_url` unless expired or deleted via `outgoing_dest` before downgrading (see [docs/deployment.md](deployment.md#rollback)).
5. Optionally archive or delete `<MUSE_HOME>/local-inbox/` (or `director-inbox/`) and export directories.

## Limitations

- One-way durable store only: no automated reply, no wake notification, no LLM execution; tasks stay `TASK_STATE_SUBMITTED` until retention expiry.
- Text-only (`effects="none"`): rejects `effects="external"`, non-text parts, and NUL bytes.
- Underlying filesystem/SSD wear-leveling and external backups remain outside SQLite's control.
- When `max_messages` or `max_db_bytes` is reached, new sends are rejected until expired items are pruned or limits are increased (idempotent replays of already-stored keys continue to succeed).
