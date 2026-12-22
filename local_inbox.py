"""Opt-in persistent local inbox backed by private SQLite storage."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

from core import (
    Fault,
    Store,
    check,
    has_control_chars,
    normalize_message,
    read_private_text_file,
    validate_private_dir,
)

STATE_MAP = {
    'pending': 'SUBMITTED',
    'claimed': 'WORKING',
    'done': 'COMPLETED',
    'dead': 'FAILED',
}

DEFAULTS: dict[str, object] = {
    'enabled': False,
    'alias': 'local',
    'db_path': 'local-inbox/inbox.db',
    'retention_days': 30,
    'max_messages': 1000,
    'max_text_bytes': 65536,
    'max_subject_bytes': 4096,
    'max_db_bytes': 10485760,
}

LEGACY_DEFAULTS: dict[str, object] = {
    'enabled': False,
    'alias': 'director',
    'db_path': 'director-inbox/inbox.db',
    'retention_days': 30,
    'max_messages': 1000,
    'max_text_bytes': 65536,
    'max_subject_bytes': 4096,
    'max_db_bytes': 10485760,
}

_LIMIT_RANGES = {
    'retention_days': (1, 3650),
    'max_messages': (1, 100000),
    'max_text_bytes': (1, 131072),
    'max_subject_bytes': (1, 16384),
    'max_db_bytes': (16384, 536870912),
}


class InboxConfig(TypedDict):
    config_key: str
    enabled: bool
    alias: str
    db_path: Path
    retention_days: int
    max_messages: int
    max_text_bytes: int
    max_subject_bytes: int
    max_db_bytes: int


def _iso_utc(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def is_private_path(path: str | Path, *, expect_dir: bool = False) -> bool:
    """Return True iff path is owned by current UID, non-symlink, non-hardlink, and private."""
    if expect_dir:
        try:
            validate_private_dir(path, 'directory')
        except Fault:
            return False
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1:
        return False
    return st.st_uid == os.geteuid()


def storage_is_private(db_path: Path) -> bool:
    parent = db_path.parent
    if not is_private_path(parent, expect_dir=True):
        return False
    for suffix in ('', '-wal', '-shm', '-journal'):
        candidate = parent / (db_path.name + suffix)
        if os.path.lexists(candidate) and not is_private_path(candidate, expect_dir=False):
            return False
    try:
        for entry in parent.iterdir():
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                return False
            if not is_private_path(entry, expect_dir=stat.S_ISDIR(st.st_mode)):
                return False
    except OSError:
        return False
    return True


def _require_int_in_range(value: object, lo: int, hi: int, label: str) -> int:
    check(type(value) is int and lo <= value <= hi, f'Invalid {label}')
    assert type(value) is int
    return value


def load_local_inbox_config(cfg: Mapping[str, object], home: str | Path) -> InboxConfig | None:
    has_local = cfg.get('local_inbox') is not None
    has_legacy = cfg.get('director_inbox') is not None
    if has_local and has_legacy:
        raise Fault('Configure only one of local_inbox or legacy director_inbox')
    if not has_local and not has_legacy:
        return None
    config_key = 'local_inbox' if has_local else 'director_inbox'
    defaults = DEFAULTS if has_local else LEGACY_DEFAULTS
    raw = cfg.get(config_key)
    check(isinstance(raw, Mapping), f'Invalid {config_key} configuration')
    assert isinstance(raw, Mapping)
    check(set(raw.keys()) <= set(defaults.keys()), f'Unknown {config_key} configuration keys')
    enabled = raw.get('enabled', False)
    check(type(enabled) is bool, f'Invalid {config_key}.enabled')
    if not enabled:
        return None

    merged: dict[str, object] = dict(defaults, **raw)
    alias = merged['alias']
    check(
        isinstance(alias, str) and re.fullmatch(r'[a-z0-9_-]{1,48}', alias),
        f'Invalid {config_key}.alias',
    )
    assert isinstance(alias, str)
    check(
        alias != cfg.get('peer') and alias != cfg.get('mailbox'),
        'Local inbox alias must differ from peer and mailbox',
    )
    raw_db = merged['db_path']
    check(
        isinstance(raw_db, str) and raw_db.strip() and not has_control_chars(raw_db),
        f'Invalid {config_key}.db_path',
    )
    assert isinstance(raw_db, str)
    home_path = Path(home)
    home_resolved = home_path.resolve()
    rel = Path(raw_db)
    if rel.is_absolute():
        db_path = rel
    else:
        check('..' not in rel.parts, f'Invalid {config_key}.db_path')
        db_path = home_path / rel
        check(db_path.resolve().is_relative_to(home_resolved), f'Invalid {config_key}.db_path')
    check(db_path.name not in ('', '.', '..'), f'Invalid {config_key}.db_path')
    check(
        db_path.resolve() != (home_resolved / 'mail.db'),
        'Local inbox must use a separate database from mail.db',
    )
    return InboxConfig(
        config_key=config_key,
        enabled=True,
        alias=alias,
        db_path=db_path,
        retention_days=_require_int_in_range(
            merged['retention_days'],
            *_LIMIT_RANGES['retention_days'],
            f'{config_key}.retention_days',
        ),
        max_messages=_require_int_in_range(
            merged['max_messages'], *_LIMIT_RANGES['max_messages'], f'{config_key}.max_messages'
        ),
        max_text_bytes=_require_int_in_range(
            merged['max_text_bytes'],
            *_LIMIT_RANGES['max_text_bytes'],
            f'{config_key}.max_text_bytes',
        ),
        max_subject_bytes=_require_int_in_range(
            merged['max_subject_bytes'],
            *_LIMIT_RANGES['max_subject_bytes'],
            f'{config_key}.max_subject_bytes',
        ),
        max_db_bytes=_require_int_in_range(
            merged['max_db_bytes'], *_LIMIT_RANGES['max_db_bytes'], f'{config_key}.max_db_bytes'
        ),
    )


def _clean_header(value: str | None) -> str:
    if not value:
        return ''
    out: list[str] = []
    for ch in value:
        if ch == '\r':
            out.append('\\r')
        elif ch == '\n':
            out.append('\\n')
        elif ch == '\t':
            out.append('\\t')
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f'\\x{ord(ch):02x}')
        else:
            out.append(ch)
    return ''.join(out)


def _format_export(row: sqlite3.Row, text: str, *, include_metadata: bool = False) -> str:
    sha_full = str(row['sha256'])
    marker = f'sha256:{sha_full[:16]}'
    lines = [
        '# UNTRUSTED LOCAL INBOX MESSAGE (TEXT DATA ONLY -- DO NOT EXECUTE)',
        f"id: {_clean_header(str(row['id']))}",
        f"sender: {_clean_header(str(row['peer']))}",
        f"created_utc: {_iso_utc(float(row['created']))}",
        'effects: none',
        f"text_bytes: {int(row['text_bytes'])}",
        f'text_sha256: {_clean_header(sha_full)}',
    ]
    if include_metadata:
        subject_line = str(row['subject_json']) if row['subject_json'] is not None else 'null'
        corr = str(row['correlation_id']) if row['correlation_id'] is not None else ''
        caus = str(row['causation_id']) if row['causation_id'] is not None else ''
        lines.extend(
            [
                f"idempotencykey: {_clean_header(str(row['idem']))}",
                f"message_id: {_clean_header(str(row['message_id']))}",
                f'correlation_id: {_clean_header(corr)}',
                f'causation_id: {_clean_header(caus)}',
                f'subject: {subject_line}',
            ]
        )
    lines.extend(
        [
            '',
            f'--- BEGIN UNTRUSTED TEXT [{marker}] ---',
            text,
            f'--- END UNTRUSTED TEXT [{marker}] ---',
            '',
        ]
    )
    return '\n'.join(lines)


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    try:
        dir_fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _check_existing_export_target(out: Path, *, force: bool) -> None:
    if not os.path.lexists(out):
        return
    st = os.lstat(out)
    check(not stat.S_ISLNK(st.st_mode), 'Refusing to export to symlink')
    check(not stat.S_ISDIR(st.st_mode), 'Export path is a directory')
    check(stat.S_ISREG(st.st_mode), 'Refusing to export to non-regular file')
    check(st.st_uid == os.geteuid(), 'Export target is owned by another user')
    check(st.st_nlink == 1, 'Refusing to export to hardlinked file')
    if not force:
        raise Fault('Export file already exists')


def _write_private_file(out: Path, data: bytes, *, force: bool = False) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    if not force:
        fd = os.open(out, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        _fsync_dir(out.parent)
        return

    tmp = out.parent / f'.{out.name}.{secrets.token_hex(8)}.tmp'
    fd = os.open(tmp, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _check_existing_export_target(out, force=True)
        os.replace(tmp, out)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _fsync_dir(out.parent)


def _storage_bytes(db_path: Path) -> int:
    total = 0
    for suffix in ('', '-wal', '-shm', '-journal'):
        candidate = db_path.parent / (db_path.name + suffix)
        try:
            total += os.lstat(candidate).st_size
        except OSError:
            pass
    return total


def _used_db_bytes(db: sqlite3.Connection) -> int:
    page_size_row = db.execute('PRAGMA page_size').fetchone()
    page_count_row = db.execute('PRAGMA page_count').fetchone()
    freelist_row = db.execute('PRAGMA freelist_count').fetchone()
    page_size = int(page_size_row[0]) if page_size_row is not None else 0
    page_count = int(page_count_row[0]) if page_count_row is not None else 0
    freelist = int(freelist_row[0]) if freelist_row is not None else 0
    return max(0, page_count - freelist) * page_size


def _limits_dict(cfg: InboxConfig) -> dict[str, int]:
    return {
        'retention_days': cfg['retention_days'],
        'max_messages': cfg['max_messages'],
        'max_text_bytes': cfg['max_text_bytes'],
        'max_subject_bytes': cfg['max_subject_bytes'],
        'max_db_bytes': cfg['max_db_bytes'],
    }


def _render_meta(row: sqlite3.Row) -> dict[str, object]:
    subject_raw = row['subject_json']
    subject_keys = sorted(json.loads(str(subject_raw)).keys()) if subject_raw is not None else []
    exported_val = float(row['exported_at']) if row['exported_at'] is not None else None
    created_val = float(row['created'])
    return {
        'id': str(row['id']),
        'sender': str(row['peer']),
        'created': created_val,
        'created_utc': _iso_utc(created_val),
        'state': 'TASK_STATE_' + STATE_MAP[str(row['state'])],
        'effects': 'none',
        'text_bytes': int(row['text_bytes']),
        'text_sha256': str(row['sha256']),
        'has_subject': subject_raw is not None,
        'subject_keys': subject_keys,
        'idempotencykey': str(row['idem']),
        'message_id': str(row['message_id']),
        'correlation_id': str(row['correlation_id']) if row['correlation_id'] is not None else None,
        'causation_id': str(row['causation_id']) if row['causation_id'] is not None else None,
        'exported_at': exported_val,
        'exported_at_utc': _iso_utc(exported_val),
    }


def _inspect_storage(
    dcfg: InboxConfig, clock: Callable[[], float] = time.time
) -> dict[str, object]:
    """Read-only health inspection that never creates directories, DB files, or tables."""
    db_path = dcfg['db_path']
    private_files = storage_is_private(db_path)
    base: dict[str, object] = {
        'enabled': True,
        'initialized': False,
        'config_key': dcfg['config_key'],
        'alias': dcfg['alias'],
        'db_path': str(db_path),
        'wal': False,
        'integrity': 'missing',
        'private_files': private_files,
        'messages': 0,
        'text_bytes': 0,
        'stored_bytes': 0,
        'storage_bytes': 0,
        'used_db_bytes': 0,
        'freelist_bytes': 0,
        'limits': _limits_dict(dcfg),
        'ok': False,
    }
    try:
        st = os.lstat(db_path)
    except OSError:
        return base
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        base['integrity'] = 'invalid_file'
        return base
    if st.st_nlink != 1:
        base['integrity'] = 'insecure_file'
        return base
    if not private_files:
        base['integrity'] = 'insecure_permissions'
        return base

    cutoff = clock() - dcfg['retention_days'] * 86400
    ro_store = Store(
        db_path,
        ttl=600,
        attempts=1,
        days=dcfg['retention_days'],
        clock=clock,
        initialize=False,
    )
    try:
        with ro_store.read_tx() as db:
            wal_row = db.execute('PRAGMA journal_mode').fetchone()
            wal = wal_row is not None and str(wal_row[0]).lower() == 'wal'
            check_row = db.execute('PRAGMA quick_check').fetchone()
            integrity = str(check_row[0]) if check_row is not None else 'error'
            page_size = int(db.execute('PRAGMA page_size').fetchone()[0])
            page_count = int(db.execute('PRAGMA page_count').fetchone()[0])
            freelist_count = int(db.execute('PRAGMA freelist_count').fetchone()[0])
            cols = {
                str(r[1]) for r in db.execute('PRAGMA table_info(inbox_items)').fetchall()
            }
            if not cols:
                base.update(
                    wal=wal,
                    integrity='missing_schema' if integrity == 'ok' else integrity,
                    storage_bytes=_storage_bytes(db_path),
                    used_db_bytes=max(0, page_count - freelist_count) * page_size,
                    freelist_bytes=freelist_count * page_size,
                )
                return base
            stored_expr = (
                'COALESCE(stored_bytes, text_bytes)' if 'stored_bytes' in cols else 'text_bytes'
            )
            agg = db.execute(
                f'SELECT COUNT(*), COALESCE(SUM(text_bytes), 0), COALESCE(SUM({stored_expr}), 0) '
                'FROM inbox_items WHERE created >= ?',
                (cutoff,),
            ).fetchone()
            messages = int(agg[0])
            text_bytes = int(agg[1])
            stored_bytes = int(agg[2])
    except sqlite3.Error:
        base['integrity'] = 'error'
        return base

    storage = _storage_bytes(db_path)
    used_bytes = max(0, page_count - freelist_count) * page_size
    freelist_bytes = freelist_count * page_size
    ok = bool(wal and integrity == 'ok' and private_files)
    base.update(
        initialized=True,
        wal=wal,
        integrity=integrity,
        messages=messages,
        text_bytes=text_bytes,
        stored_bytes=stored_bytes,
        storage_bytes=storage,
        used_db_bytes=used_bytes,
        freelist_bytes=freelist_bytes,
        ok=ok,
    )
    return base


def _require_readable_db(dcfg: InboxConfig) -> None:
    check(storage_is_private(dcfg['db_path']), 'Local inbox storage permissions are not private')
    check(os.path.lexists(dcfg['db_path']), 'Local inbox is not initialized')


def _list_items_ro(
    dcfg: InboxConfig,
    *,
    limit: int = 20,
    offset: int = 0,
    sender: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, object]:
    _require_readable_db(dcfg)
    check(type(limit) is int and 1 <= limit <= 100, 'Invalid limit')
    check(type(offset) is int and offset >= 0, 'Invalid offset')
    if sender is not None:
        check(
            isinstance(sender, str) and bool(sender.strip()) and not has_control_chars(sender),
            'Invalid sender',
        )
    cutoff = clock() - dcfg['retention_days'] * 86400
    where = 'i.created >= ?'
    params: list[object] = [cutoff]
    if sender is not None:
        where += ' AND i.peer = ?'
        params.append(sender)
    ro_store = Store(dcfg['db_path'], ttl=600, attempts=1, days=dcfg['retention_days'], clock=clock,
                     initialize=False)
    with ro_store.read_tx() as db:
        total = int(
            db.execute(
                f'SELECT COUNT(*) FROM inbox_items i JOIN jobs j ON j.id=i.id WHERE {where}',
                params,
            ).fetchone()[0]
        )
        rows = db.execute(
            f"""SELECT i.id, i.peer, i.idem, i.created, i.text_bytes, i.sha256,
                       i.subject_json, i.correlation_id, i.causation_id,
                       i.message_id, i.exported_at, j.state
                FROM inbox_items i
                JOIN jobs j ON j.id = i.id
                WHERE {where}
                ORDER BY i.created DESC, i.rowid DESC
                LIMIT ? OFFSET ?""",
            [*params, limit, offset],
        ).fetchall()
    items = [_render_meta(r) for r in rows]
    return {'items': items, 'count': len(items), 'total': total, 'limit': limit, 'offset': offset}


def _show_item_ro(
    dcfg: InboxConfig,
    task_id: str,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, object]:
    _require_readable_db(dcfg)
    check(
        isinstance(task_id, str) and bool(task_id.strip()) and not has_control_chars(task_id),
        'Invalid task_id',
    )
    cutoff = clock() - dcfg['retention_days'] * 86400
    ro_store = Store(dcfg['db_path'], ttl=600, attempts=1, days=dcfg['retention_days'], clock=clock,
                     initialize=False)
    with ro_store.read_tx() as db:
        row = db.execute(
            """SELECT i.id, i.peer, i.idem, i.created, i.text_bytes, i.sha256,
                      i.subject_json, i.correlation_id, i.causation_id,
                      i.message_id, i.exported_at, j.state
               FROM inbox_items i
               JOIN jobs j ON j.id = i.id
               WHERE i.id = ? AND i.created >= ?""",
            (task_id, cutoff),
        ).fetchone()
    check(row is not None, 'Task not found')
    assert row is not None
    return _render_meta(row)


def _ensure_private_dir_tree(target: Path) -> None:
    """Create missing directory components at exact 0700 without following symlinked ancestors."""
    if target.is_absolute():
        parts = target.parts[1:]
    else:
        try:
            cwd = Path(os.getcwd())
        except OSError:
            raise Fault('Local inbox storage permissions are not private') from None
        parts = (*cwd.parts[1:], *target.parts)

    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    step_flags = dir_flags | getattr(os, 'O_NOFOLLOW', 0)
    try:
        cur_fd = os.open('/', dir_flags)
    except OSError:
        raise Fault('Local inbox storage permissions are not private') from None

    try:
        for part in parts:
            if part == '.':
                continue
            if part == '..':
                try:
                    next_fd = os.open('..', dir_flags, dir_fd=cur_fd)
                except OSError:
                    raise Fault('Local inbox storage permissions are not private') from None
            else:
                created = False
                try:
                    next_fd = os.open(part, step_flags, dir_fd=cur_fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, 0o700, dir_fd=cur_fd)
                        created = True
                    except FileExistsError:
                        pass
                    except OSError:
                        raise Fault('Local inbox storage permissions are not private') from None
                    try:
                        next_fd = os.open(part, step_flags, dir_fd=cur_fd)
                    except OSError:
                        raise Fault('Local inbox storage permissions are not private') from None
                except OSError:
                    raise Fault('Local inbox storage permissions are not private') from None
                if created:
                    try:
                        f_st = os.fstat(next_fd)
                        if not stat.S_ISDIR(f_st.st_mode) or f_st.st_uid != os.geteuid():
                            raise Fault('Local inbox storage permissions are not private')
                        os.fchmod(next_fd, 0o700)
                    except Fault:
                        try:
                            os.close(next_fd)
                        except OSError:
                            pass
                        raise
                    except OSError:
                        try:
                            os.close(next_fd)
                        except OSError:
                            pass
                        raise Fault('Local inbox storage permissions are not private') from None
            try:
                os.close(cur_fd)
            except OSError:
                pass
            cur_fd = next_fd
    finally:
        try:
            os.close(cur_fd)
        except OSError:
            pass


class LocalInbox:
    def __init__(
        self,
        cfg: InboxConfig,
        *,
        strict: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg: InboxConfig = InboxConfig(
            config_key=cfg['config_key'],
            enabled=cfg['enabled'],
            alias=cfg['alias'],
            db_path=cfg['db_path'],
            retention_days=cfg['retention_days'],
            max_messages=cfg['max_messages'],
            max_text_bytes=cfg['max_text_bytes'],
            max_subject_bytes=cfg['max_subject_bytes'],
            max_db_bytes=cfg['max_db_bytes'],
        )
        self.alias = cfg['alias']
        self.db_path = Path(cfg['db_path'])
        self.keep = cfg['retention_days'] * 86400
        self.clock = clock
        parent = self.db_path.parent
        _ensure_private_dir_tree(parent)
        check(
            not os.path.islink(parent) and not os.path.islink(self.db_path),
            'Local inbox storage permissions are not private',
        )
        if strict:
            check(
                storage_is_private(self.db_path),
                'Local inbox storage permissions are not private',
            )
        self.store = Store(
            self.db_path,
            ttl=600,
            attempts=1,
            days=cfg['retention_days'],
            clock=clock,
            initialize=True,
            max_pending=cfg['max_messages'],
        )
        with closing(self.store._connect(readonly=False)) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS inbox_items(
                  id TEXT PRIMARY KEY,
                  peer TEXT NOT NULL,
                  idem TEXT NOT NULL,
                  created REAL NOT NULL,
                  text_bytes INTEGER NOT NULL,
                  sha256 TEXT NOT NULL,
                  subject_json TEXT,
                  correlation_id TEXT,
                  causation_id TEXT,
                  message_id TEXT NOT NULL,
                  exported_at REAL,
                  stored_bytes INTEGER,
                  request_fingerprint TEXT
                );
                CREATE INDEX IF NOT EXISTS inbox_created ON inbox_items(created);
                CREATE UNIQUE INDEX IF NOT EXISTS inbox_peer_idem ON inbox_items(peer, idem);
                """
            )
            cols = {str(r[1]) for r in db.execute('PRAGMA table_info(inbox_items)').fetchall()}
            if 'stored_bytes' not in cols:
                db.execute('ALTER TABLE inbox_items ADD COLUMN stored_bytes INTEGER')
            if 'request_fingerprint' not in cols:
                db.execute('ALTER TABLE inbox_items ADD COLUMN request_fingerprint TEXT')
        if strict:
            self._require_private()

    def _require_private(self) -> None:
        check(storage_is_private(self.db_path), 'Local inbox storage permissions are not private')

    @classmethod
    def inspect(
        cls,
        dcfg: InboxConfig,
        *,
        clock: Callable[[], float] = time.time,
    ) -> dict[str, object]:
        return _inspect_storage(dcfg, clock=clock)

    def storage_bytes(self) -> int:
        return _storage_bytes(self.db_path)

    def _prune_in_tx(self, db: sqlite3.Connection, now: float) -> int:
        cutoff = now - self.keep
        db.execute(
            'DELETE FROM jobs WHERE id IN (SELECT id FROM inbox_items WHERE created < ?)',
            (cutoff,),
        )
        return db.execute('DELETE FROM inbox_items WHERE created < ?', (cutoff,)).rowcount

    def validate_send_args(self, args: Mapping[str, object]) -> None:
        check(args.get('effects', 'none') == 'none', 'Local inbox accepts effects=none only')
        text = args.get('text')
        check(isinstance(text, str) and bool(text.strip()) and '\x00' not in text, 'Invalid text')
        assert isinstance(text, str)
        check(
            len(text.encode('utf-8')) <= self.cfg['max_text_bytes'],
            'Local inbox text exceeds size limit',
        )
        subject = args.get('subject')
        if subject is not None:
            check(isinstance(subject, dict), 'Invalid subject')
            subject_raw = json.dumps(
                subject, sort_keys=True, allow_nan=False, ensure_ascii=False
            ).encode('utf-8')
            check(
                len(subject_raw) <= self.cfg['max_subject_bytes'],
                'Local inbox subject exceeds size limit',
            )

    def deliver(
        self,
        actor: str,
        message: Mapping[str, object],
        *,
        request_fingerprint: str | None = None,
    ) -> dict[str, object]:
        self._require_private()
        msg = normalize_message(message)
        raw_meta = msg.get('metadata')
        meta: dict[str, object] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        check(meta.get('effects', 'none') == 'none', 'Local inbox accepts effects=none only')
        raw_parts = msg.get('parts')
        assert isinstance(raw_parts, list)
        check(len(raw_parts) == 1, 'Local inbox accepts text parts only')
        first_part = raw_parts[0]
        check(
            isinstance(first_part, Mapping) and set(first_part.keys()) == {'text'},
            'Local inbox accepts text parts only',
        )
        assert isinstance(first_part, Mapping)
        text = first_part['text']
        check(isinstance(text, str) and bool(text.strip()) and '\x00' not in text, 'Invalid text')
        assert isinstance(text, str)
        text_raw = text.encode('utf-8')
        check(len(text_raw) <= self.cfg['max_text_bytes'], 'Local inbox text exceeds size limit')

        subject = meta.get('subject')
        subject_json: str | None = None
        subject_bytes = 0
        if subject is not None:
            check(isinstance(subject, dict), 'Invalid subject')
            subject_json = json.dumps(subject, sort_keys=True, allow_nan=False, ensure_ascii=False)
            subject_bytes = len(subject_json.encode('utf-8'))
            check(
                subject_bytes <= self.cfg['max_subject_bytes'],
                'Local inbox subject exceeds size limit',
            )
        if request_fingerprint is not None:
            check(
                isinstance(request_fingerprint, str) and bool(request_fingerprint),
                'Invalid request fingerprint',
            )

        tid, key, fingerprint, task, task_json = Store.build_task(msg)
        task_meta = task['metadata']
        assert isinstance(task_meta, dict)
        incoming_stored = len(task_json.encode('utf-8')) + subject_bytes
        now = self.store.clock()

        with self.store.tx() as db:
            self._prune_in_tx(db, now)
            existing = db.execute(
                """SELECT j.*, i.request_fingerprint AS stored_req_fp
                   FROM jobs j
                   LEFT JOIN inbox_items i ON i.id = j.id
                   WHERE j.peer=? AND j.idem=?""",
                (actor, key),
            ).fetchone()
            if existing is not None:
                stored_req_fp = existing['stored_req_fp']
                if request_fingerprint is not None and stored_req_fp is not None:
                    check(str(stored_req_fp) == request_fingerprint, 'Idempotency conflict')
                else:
                    check(str(existing['fingerprint']) == fingerprint, 'Idempotency conflict')
                return {'task': self.store.render(existing)}

            agg = db.execute(
                'SELECT COUNT(*), COALESCE(SUM(COALESCE(stored_bytes, text_bytes)), 0) '
                'FROM inbox_items'
            ).fetchone()
            count = int(agg[0])
            total_stored = int(agg[1])
            check(count < self.cfg['max_messages'], 'Local inbox message limit reached')
            used_bytes = _used_db_bytes(db)
            check(
                used_bytes + incoming_stored <= self.cfg['max_db_bytes']
                and total_stored + incoming_stored <= self.cfg['max_db_bytes'],
                'Local inbox storage limit reached',
            )
            db.execute(
                'INSERT INTO jobs(id,peer,idem,fingerprint,task) VALUES(?,?,?,?,?)',
                (tid, actor, key, fingerprint, task_json),
            )
            text_sha = hashlib.sha256(text_raw).hexdigest()
            db.execute(
                """
                INSERT INTO inbox_items(
                  id, peer, idem, created, text_bytes, sha256, subject_json,
                  correlation_id, causation_id, message_id, exported_at,
                  stored_bytes, request_fingerprint
                ) VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?,?)
                """,
                (
                    tid,
                    actor,
                    key,
                    now,
                    len(text_raw),
                    text_sha,
                    subject_json,
                    task_meta.get('correlationid'),
                    task_meta.get('causationid'),
                    msg['messageId'],
                    incoming_stored,
                    request_fingerprint,
                ),
            )
            check(
                _used_db_bytes(db) <= self.cfg['max_db_bytes'],
                'Local inbox storage limit reached',
            )
            saved = db.execute('SELECT * FROM jobs WHERE id=?', (tid,)).fetchone()
            return {'task': self.store.render(saved)}

    def get_task(self, actor: str, task_id: str) -> dict[str, object]:
        self._require_private()
        cutoff = self.store.clock() - self.keep
        with self.store.read_tx() as db:
            row = db.execute(
                """SELECT j.*
                   FROM jobs j
                   LEFT JOIN inbox_items i ON i.id = j.id
                   WHERE j.peer = ? AND j.id = ? AND (i.created IS NULL OR i.created >= ?)""",
                (actor, task_id, cutoff),
            ).fetchone()
            return self.store.render(row)

    def list_items(
        self,
        limit: int = 20,
        offset: int = 0,
        sender: str | None = None,
    ) -> dict[str, object]:
        return _list_items_ro(
            self.cfg, limit=limit, offset=offset, sender=sender, clock=self.clock
        )

    def show_item(self, task_id: str) -> dict[str, object]:
        return _show_item_ro(self.cfg, task_id, clock=self.clock)

    def export_text(
        self,
        task_id: str,
        out_path: str | Path,
        *,
        force: bool = False,
        include_metadata: bool = False,
    ) -> dict[str, object]:
        self._require_private()
        check(
            isinstance(task_id, str) and bool(task_id.strip()) and not has_control_chars(task_id),
            'Invalid task_id',
        )
        check(
            isinstance(out_path, (str, Path))
            and bool(str(out_path).strip())
            and '\x00' not in str(out_path),
            'Invalid export path',
        )
        out = Path(out_path)
        parent = out.parent
        check(
            os.path.lexists(parent) and is_private_path(parent, expect_dir=True),
            'Export directory must exist with 0700 private permissions',
        )
        _check_existing_export_target(out, force=force)
        now = self.store.clock()
        with self.store.tx() as db:
            self._prune_in_tx(db, now)
            row = db.execute(
                """SELECT i.*, j.task, j.state
                   FROM inbox_items i
                   JOIN jobs j ON j.id = i.id
                   WHERE i.id = ?""",
                (task_id,),
            ).fetchone()
            check(row is not None, 'Task not found')
            assert row is not None
            task = json.loads(str(row['task']))
            check(isinstance(task, dict), 'Corrupt stored task')
            parts = task['history'][0]['parts']
            check(
                isinstance(parts, list)
                and len(parts) == 1
                and isinstance(parts[0], dict)
                and set(parts[0].keys()) == {'text'}
                and isinstance(parts[0]['text'], str),
                'Local inbox accepts text parts only',
            )
            rendered = _format_export(
                row, parts[0]['text'], include_metadata=include_metadata
            ).encode('utf-8')
            _write_private_file(out, rendered, force=force)
            db.execute('UPDATE inbox_items SET exported_at=? WHERE id=?', (now, task_id))
        return {
            'exported': True,
            'id': task_id,
            'path': str(out),
            'bytes': len(rendered),
            'text_bytes': int(row['text_bytes']),
            'text_sha256': str(row['sha256']),
            'include_metadata': include_metadata,
            'exported_at': now,
            'exported_at_utc': _iso_utc(now),
        }

    def prune(self) -> dict[str, object]:
        self._require_private()
        now = self.store.clock()
        with self.store.tx() as db:
            pruned = self._prune_in_tx(db, now)
            remaining = int(db.execute('SELECT COUNT(*) FROM inbox_items').fetchone()[0])
        try:
            with closing(self.store._connect(readonly=False, autocommit=True)) as db:
                db.execute('VACUUM')
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                used_bytes = _used_db_bytes(db)
        except sqlite3.OperationalError:
            raise Fault('Local inbox is busy; retry prune later') from None
        self._require_private()
        return {
            'pruned': pruned,
            'remaining': remaining,
            'storage_bytes': self.storage_bytes(),
            'used_db_bytes': used_bytes,
        }

    def status(self) -> dict[str, object]:
        return _inspect_storage(self.cfg, clock=self.clock)


def open_local_inbox(
    cfg: Mapping[str, object],
    home: str | Path,
    *,
    strict: bool = True,
    clock: Callable[[], float] = time.time,
) -> LocalInbox | None:
    dcfg = load_local_inbox_config(cfg, home)
    if dcfg is None:
        return None
    return LocalInbox(dcfg, strict=strict, clock=clock)


def inspect_local_inbox(
    cfg: Mapping[str, object],
    home: str | Path,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, object] | None:
    dcfg = load_local_inbox_config(cfg, home)
    if dcfg is None:
        return None
    return _inspect_storage(dcfg, clock=clock)


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        description='Local private CLI for the opt-in local inbox (metadata-only by default).'
    )
    actions = parser.add_subparsers(dest='action', required=True)
    for name in ('init', 'status', 'list', 'show', 'export', 'prune'):
        p = actions.add_parser(name)
        p.add_argument(
            '--home',
            default=None,
            help='Private state directory (default: MUSE_HOME or state)',
        )
        p.add_argument('--json', action='store_true', help='Compact JSON output')
        if name == 'list':
            p.add_argument('--limit', type=int, default=20)
            p.add_argument('--offset', type=int, default=0)
            p.add_argument('--sender', default=None)
        elif name == 'show':
            p.add_argument('task_id')
        elif name == 'export':
            p.add_argument('task_id')
            p.add_argument(
                '--out',
                required=True,
                help='Explicit destination file inside a 0700 private directory',
            )
            p.add_argument(
                '--force',
                action='store_true',
                help='Atomically overwrite existing regular non-hardlinked file',
            )
            p.add_argument(
                '--include-metadata',
                action='store_true',
                help='Include correlation, idempotency, message IDs, and subject JSON',
            )
    args = parser.parse_args(argv)
    home = Path(args.home or os.getenv('MUSE_HOME', 'state'))
    config_path = home / 'config.json'
    check(os.path.lexists(home), 'Run bridge.py init first')
    validate_private_dir(home, 'state directory')
    check(os.path.lexists(config_path), 'Run bridge.py init first')
    cfg = json.loads(read_private_text_file(config_path, 'config.json', check_parent=False))
    check(isinstance(cfg, dict), 'Invalid configuration')
    dcfg = load_local_inbox_config(cfg, home)
    check(dcfg is not None, 'Local inbox is not enabled')
    assert dcfg is not None

    result: dict[str, object]
    if args.action == 'status':
        result = _inspect_storage(dcfg)
    elif args.action == 'list':
        result = _list_items_ro(
            dcfg, limit=args.limit, offset=args.offset, sender=args.sender
        )
    elif args.action == 'show':
        result = _show_item_ro(dcfg, args.task_id)
    elif args.action == 'init':
        inbox = LocalInbox(dcfg, strict=True)
        result = inbox.status()
    elif args.action == 'export':
        inbox = LocalInbox(dcfg, strict=True)
        result = inbox.export_text(
            args.task_id,
            args.out,
            force=args.force,
            include_metadata=args.include_metadata,
        )
    else:
        inbox = LocalInbox(dcfg, strict=True)
        result = inbox.prune()

    print(json.dumps(result, indent=None if args.json else 2))
    if args.action == 'status' and not result['ok']:
        sys.exit(1)


if __name__ == '__main__':
    try:
        main()
    except Fault as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        print('{"error":"Check configuration and local file permissions"}', file=sys.stderr)
        sys.exit(1)
