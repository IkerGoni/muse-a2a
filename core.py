"""One durable mailbox per instance. All lease transitions use a write lock."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import stat
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path

STATE_LABELS = {
    'pending': 'SUBMITTED',
    'claimed': 'WORKING',
    'done': 'COMPLETED',
    'dead': 'FAILED',
}

_READ_CHUNK_SIZE = 65536
_DEFAULT_MAX_PRIVATE_FILE_BYTES = 1048576


class Fault(ValueError):
    """Domain error whose message is safe to return to callers."""


def check(ok: object, reason: str = 'Invalid parameters') -> None:
    if not ok:
        raise Fault(reason)


def uid() -> str:
    return str(uuid.uuid4())


def digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, allow_nan=False).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def has_control_chars(value: str, *, allow_whitespace: bool = False) -> bool:
    for ch in value:
        code = ord(ch)
        if allow_whitespace and ch in ('\t', '\n', '\r'):
            continue
        if code < 0x20 or code == 0x7F:
            return True
    return False


def _validate_text_id(value: object, reason: str = 'Invalid parameters') -> str:
    check(isinstance(value, str) and bool(value) and not has_control_chars(value), reason)
    assert isinstance(value, str)
    return value


def resolve_loopback_host(env: Mapping[str, str] | None = None) -> str:
    """Resolve MUSE_LISTEN_HOST to a local loopback address; reject external hosts."""
    source = os.environ if env is None else env
    raw = source.get('MUSE_LISTEN_HOST', '127.0.0.1').strip()
    host = raw or '127.0.0.1'
    if host in ('127.0.0.1', '0.0.0.0'):
        return '127.0.0.1'
    if host in ('::1', '::'):
        return '::1'
    raise Fault('Unsupported MUSE_LISTEN_HOST; use 127.0.0.1 or ::1')


def loopback_url(host: str, port: int, path: str) -> str:
    """Build a strictly loopback HTTP URL with bracketed IPv6 authority."""
    check(host in ('127.0.0.1', '::1'), 'Loopback host required')
    check(type(port) is int and 1024 <= port <= 65535, 'Invalid listener port')
    check(
        isinstance(path, str)
        and (path == '' or path.startswith('/'))
        and not has_control_chars(path)
        and not any(ch.isspace() for ch in path),
        'Invalid loopback path',
    )
    authority = f'[{host}]' if ':' in host else host
    return f'http://{authority}:{port}{path}'


def normalize_message(raw: object) -> dict[str, object]:
    check(isinstance(raw, Mapping))
    assert isinstance(raw, Mapping)
    message_id = _validate_text_id(raw.get('messageId'))
    role = raw.get('role')
    check(role in ('user', 'ROLE_USER') and not raw.get('taskId'))
    if 'metadata' in raw:
        check(isinstance(raw['metadata'], Mapping))
    if 'contextId' in raw:
        ctx = raw['contextId']
        check(isinstance(ctx, str) and not has_control_chars(ctx))
    raw_parts = raw.get('parts')
    check(isinstance(raw_parts, list) and len(raw_parts) > 0)
    assert isinstance(raw_parts, list)

    msg: dict[str, object] = dict(raw)
    msg.pop('kind', None)
    msg['messageId'] = message_id
    msg['role'] = 'ROLE_USER'
    if 'metadata' in raw:
        assert isinstance(raw['metadata'], Mapping)
        msg['metadata'] = dict(raw['metadata'])

    parts: list[dict[str, object]] = []
    for item in raw_parts:
        check(isinstance(item, Mapping))
        assert isinstance(item, Mapping)
        text = item.get('text')
        check(isinstance(text, str) and '\x00' not in text)
        part: dict[str, object] = dict(item)
        part.pop('kind', None)
        parts.append(part)
    msg['parts'] = parts
    return msg


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return value
    raise Fault('Corrupt stored task')


def _as_list(value: object) -> list[object]:
    if isinstance(value, list):
        return value
    raise Fault('Corrupt stored task')


def _apply_write_pragmas(db: sqlite3.Connection) -> None:
    db.execute('PRAGMA busy_timeout=5000')
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA synchronous=FULL')
    db.execute('PRAGMA wal_autocheckpoint=64')
    db.execute('PRAGMA secure_delete=ON')
    db.execute('PRAGMA temp_store=MEMORY')


def _apply_read_pragmas(db: sqlite3.Connection) -> None:
    db.execute('PRAGMA busy_timeout=5000')
    db.execute('PRAGMA query_only=ON')
    db.execute('PRAGMA temp_store=MEMORY')


def _check_no_symlink_ancestors(target: Path, label: str) -> None:
    """Reject any symlink component along target (including relative CWD ancestors)."""
    if target.is_absolute():
        cur = Path(target.anchor)
        parts = target.parts[1:]
    else:
        cwd = Path(os.getcwd())
        cur = Path(cwd.anchor)
        for part in cwd.parts[1:]:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                raise Fault(f'Missing {label}') from None
            except OSError:
                raise Fault(f'Cannot inspect {label}') from None
            if stat.S_ISLNK(st.st_mode):
                raise Fault(f'{label} must not traverse a symlinked directory')
        parts = target.parts
    for part in parts:
        if part == '.':
            continue
        if part == '..':
            cur = cur.parent
            continue
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            raise Fault(f'Missing {label}') from None
        except OSError:
            raise Fault(f'Cannot inspect {label}') from None
        if stat.S_ISLNK(st.st_mode):
            raise Fault(f'{label} must not traverse a symlinked directory')


def _open_private_dir_fd(
    path: str | Path,
    label: str = 'state directory',
) -> tuple[int, os.stat_result]:
    """Open path with O_DIRECTORY | O_NOFOLLOW after verifying no symlinked ancestors and 0700."""
    target = Path(path)
    _check_no_symlink_ancestors(target.parent, label)
    try:
        l_st = os.lstat(target)
    except FileNotFoundError:
        raise Fault(f'Missing {label}') from None
    except OSError:
        raise Fault(f'Cannot inspect {label}') from None
    if stat.S_ISLNK(l_st.st_mode) or not stat.S_ISDIR(l_st.st_mode):
        raise Fault(f'{label} must be a real non-symlink directory')
    if l_st.st_uid != os.geteuid():
        raise Fault(f'{label} must be owned by the current user')
    if stat.S_IMODE(l_st.st_mode) != 0o700:
        raise Fault(f'{label} must have private 0700 permissions')
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    try:
        dir_fd = os.open(target, flags)
    except FileNotFoundError:
        raise Fault(f'Missing {label}') from None
    except OSError:
        raise Fault(f'Cannot open {label}') from None
    try:
        f_st = os.fstat(dir_fd)
    except OSError:
        try:
            os.close(dir_fd)
        except OSError:
            pass
        raise Fault(f'Cannot inspect {label}') from None
    if (
        not stat.S_ISDIR(f_st.st_mode)
        or f_st.st_uid != os.geteuid()
        or stat.S_IMODE(f_st.st_mode) != 0o700
        or f_st.st_dev != l_st.st_dev
        or f_st.st_ino != l_st.st_ino
    ):
        try:
            os.close(dir_fd)
        except OSError:
            pass
        raise Fault(f'{label} changed or has invalid permissions')
    return dir_fd, f_st


def _check_regular_file_stat(
    st: os.stat_result,
    label: str,
    *,
    allow_readonly: bool,
) -> None:
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise Fault(f'Invalid {label}: expected a regular non-symlink file')
    if st.st_nlink != 1:
        raise Fault(f'{label} must not be hardlinked')
    if st.st_uid != os.geteuid():
        raise Fault(f'{label} must be owned by the current user')
    mode = stat.S_IMODE(st.st_mode)
    if allow_readonly:
        if mode not in (0o600, 0o400):
            raise Fault(f'{label} must have private 0600 or 0400 permissions')
    elif mode != 0o600:
        raise Fault(f'{label} must have private 0600 permissions')


def _validate_open_private_file_at(
    dir_fd: int,
    name: str,
    label: str,
    *,
    allow_readonly: bool,
) -> os.stat_result:
    """Validate file relative to dir_fd using lstat + O_NOFOLLOW + fstat."""
    try:
        l_st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        raise Fault(f'Missing {label}') from None
    except OSError:
        raise Fault(f'Cannot inspect {label}') from None
    _check_regular_file_stat(l_st, label, allow_readonly=allow_readonly)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        raise Fault(f'Missing {label}') from None
    except OSError:
        raise Fault(f'Cannot open {label}') from None
    try:
        try:
            f_st = os.fstat(fd)
        except OSError:
            raise Fault(f'Cannot inspect {label}') from None
        _check_regular_file_stat(f_st, label, allow_readonly=allow_readonly)
        if f_st.st_dev != l_st.st_dev or f_st.st_ino != l_st.st_ino:
            raise Fault(f'{label} changed during validation')
        return f_st
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _fchmod_new_sidecar_at(dir_fd: int, name: str) -> None:
    """Tighten a newly created WAL/SHM sidecar via O_NOFOLLOW + fstat + fchmod."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    except OSError:
        raise Fault(f'Cannot inspect {name}') from None
    try:
        try:
            f_st = os.fstat(fd)
        except OSError:
            raise Fault(f'Cannot inspect {name}') from None
        if (
            not stat.S_ISREG(f_st.st_mode)
            or f_st.st_nlink != 1
            or f_st.st_uid != os.geteuid()
        ):
            raise Fault(f'{name} is not a private regular file')
        if stat.S_IMODE(f_st.st_mode) != 0o600:
            try:
                os.fchmod(fd, 0o600)
                f_st = os.fstat(fd)
            except OSError:
                raise Fault(f'Cannot set private permissions on {name}') from None
            if stat.S_IMODE(f_st.st_mode) != 0o600:
                raise Fault(f'{name} must have private 0600 permissions')
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def validate_private_dir(path: str | Path, label: str = 'state directory') -> os.stat_result:
    """Verify path is a real 0700 directory owned by the current UID (no symlink ancestors)."""
    dir_fd, f_st = _open_private_dir_fd(path, label)
    try:
        return f_st
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def validate_private_regular_file(
    path: str | Path,
    label: str = 'file',
    *,
    allow_readonly: bool = True,
) -> os.stat_result:
    """Verify path is a regular non-symlink, non-hardlinked private file owned by current UID."""
    target = Path(path)
    _check_no_symlink_ancestors(target.parent, f'{label} directory')
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        raise Fault(f'Missing {label}') from None
    except OSError:
        raise Fault(f'Cannot inspect {label}') from None
    _check_regular_file_stat(st, label, allow_readonly=allow_readonly)
    return st


def read_private_regular_file(
    path: str | Path,
    label: str,
    *,
    max_bytes: int = _DEFAULT_MAX_PRIVATE_FILE_BYTES,
    check_parent: bool = True,
) -> bytes:
    """Read a private regular file via validated dir_fd + O_NOFOLLOW + fstat."""
    target = Path(path)
    if check_parent:
        dir_fd, _ = _open_private_dir_fd(target.parent, f'{label} directory')
    else:
        _check_no_symlink_ancestors(target.parent, f'{label} directory')
        dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        try:
            dir_fd = os.open(target.parent, dir_flags)
        except FileNotFoundError:
            raise Fault(f'Missing {label} directory') from None
        except OSError:
            raise Fault(f'Cannot open {label} directory') from None
    fd = -1
    try:
        try:
            st = os.lstat(target.name, dir_fd=dir_fd)
        except FileNotFoundError:
            raise Fault(f'Missing {label}') from None
        except OSError:
            raise Fault(f'Cannot inspect {label}') from None
        _check_regular_file_stat(st, label, allow_readonly=True)
        if st.st_size > max_bytes:
            raise Fault(f'{label} exceeds maximum allowed size')
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(target.name, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            raise Fault(f'Missing {label}') from None
        except OSError:
            raise Fault(f'Cannot open {label}') from None
        try:
            f_st = os.fstat(fd)
        except OSError:
            raise Fault(f'Cannot read {label}') from None
        if (
            not stat.S_ISREG(f_st.st_mode)
            or f_st.st_nlink != 1
            or f_st.st_uid != os.geteuid()
            or f_st.st_dev != st.st_dev
            or f_st.st_ino != st.st_ino
        ):
            raise Fault(f'{label} changed during read')
        if stat.S_IMODE(f_st.st_mode) not in (0o600, 0o400):
            raise Fault(f'{label} must have private 0600 or 0400 permissions')
        chunks: list[bytes] = []
        total = 0
        try:
            with os.fdopen(fd, 'rb') as handle:
                fd = -1
                while True:
                    block = handle.read(_READ_CHUNK_SIZE)
                    if not block:
                        break
                    total += len(block)
                    if total > max_bytes:
                        raise Fault(f'{label} exceeds maximum allowed size')
                    chunks.append(block)
        except OSError:
            raise Fault(f'Cannot read {label}') from None
        return b''.join(chunks)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(dir_fd)
        except OSError:
            pass


def read_private_text_file(
    path: str | Path,
    label: str,
    *,
    max_bytes: int = _DEFAULT_MAX_PRIVATE_FILE_BYTES,
    check_parent: bool = True,
) -> str:
    """Read a UTF-8 private regular file with strict permission and link validation."""
    raw = read_private_regular_file(
        path,
        label,
        max_bytes=max_bytes,
        check_parent=check_parent,
    )
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        raise Fault(f'Cannot decode {label}') from None


class Store:
    def __init__(
        self,
        path: str | Path,
        ttl: int = 600,
        attempts: int = 5,
        days: int = 7,
        clock: Callable[[], float] = time.time,
        *,
        initialize: bool = True,
        max_pending: int = 1000,
    ) -> None:
        self.path = Path(path)
        check(type(ttl) is int and ttl > 0, 'Invalid lease_seconds')
        check(type(attempts) is int and attempts > 0, 'Invalid max_expiries')
        check(type(days) is int and days > 0, 'Invalid retention_days')
        check(type(max_pending) is int and 1 <= max_pending <= 100000, 'Invalid max_pending')
        self.ttl = ttl
        self.attempts = attempts
        self.clock = clock
        self.keep = days * 86400
        self.max_pending = max_pending
        if initialize:
            pre_existing_sidecars = {
                suffix
                for suffix in ('-wal', '-shm')
                if os.path.lexists(self.path.parent / (self.path.name + suffix))
            }
            with closing(self._connect(readonly=False)) as db:
                db.executescript(
                    """
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE IF NOT EXISTS jobs(
                      id TEXT PRIMARY KEY, peer TEXT, idem TEXT, fingerprint TEXT,
                      task TEXT, state TEXT DEFAULT 'pending', owner TEXT, lease TEXT,
                      expires REAL, failures INTEGER DEFAULT 0, reply TEXT, ended REAL,
                      UNIQUE(peer,idem));
                    CREATE INDEX IF NOT EXISTS queue ON jobs(state,expires);
                    CREATE TABLE IF NOT EXISTS outgoing(
                      actor TEXT, idem TEXT, fingerprint TEXT, mid TEXT, result TEXT,
                      remote TEXT, created REAL, PRIMARY KEY(actor,idem));
                    CREATE TABLE IF NOT EXISTS outgoing_dest(
                      actor TEXT, idem TEXT, dest TEXT NOT NULL,
                      PRIMARY KEY(actor,idem));
                    CREATE TABLE IF NOT EXISTS tokens(
                      hash TEXT PRIMARY KEY, actor TEXT, scope TEXT);
                    """
                )
            dir_fd, _ = _open_private_dir_fd(self.path.parent, 'database directory')
            try:
                for suffix in ('-wal', '-shm'):
                    if suffix not in pre_existing_sidecars:
                        _fchmod_new_sidecar_at(dir_fd, self.path.name + suffix)
            finally:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass

    def _connect(
        self,
        *,
        readonly: bool = False,
        require_private: bool = True,
    ) -> sqlite3.Connection:
        parent = self.path.parent
        if readonly:
            if not require_private:
                _check_no_symlink_ancestors(parent, 'database directory')
                try:
                    st = os.lstat(self.path)
                except FileNotFoundError:
                    raise Fault(f'Missing {self.path.name}') from None
                except OSError:
                    raise Fault(f'Cannot inspect {self.path.name}') from None
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise Fault(f'Invalid {self.path.name}: expected a regular non-symlink file')
                uri = f'{Path(os.path.abspath(self.path)).as_uri()}?mode=ro'
                db = sqlite3.connect(uri, uri=True, timeout=5.0)
                db.row_factory = sqlite3.Row
                _apply_read_pragmas(db)
                return db
            dir_fd, dir_st = _open_private_dir_fd(parent, 'database directory')
            try:
                db_st = _validate_open_private_file_at(
                    dir_fd, self.path.name, self.path.name, allow_readonly=False
                )
                expected_db_id = (db_st.st_dev, db_st.st_ino)
                for suffix in ('-wal', '-shm'):
                    name = self.path.name + suffix
                    try:
                        os.lstat(name, dir_fd=dir_fd)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        raise Fault(f'Cannot inspect {name}') from None
                    try:
                        _validate_open_private_file_at(dir_fd, name, name, allow_readonly=False)
                    except Fault as exc:
                        if str(exc) == f'Missing {name}':
                            continue
                        raise
                uri = f'{Path(os.path.abspath(self.path)).as_uri()}?mode=ro'
                db = sqlite3.connect(uri, uri=True, timeout=5.0)
                try:
                    db.row_factory = sqlite3.Row
                    _apply_read_pragmas(db)
                    dir_st_after = validate_private_dir(parent, 'database directory')
                    if (
                        dir_st_after.st_dev != dir_st.st_dev
                        or dir_st_after.st_ino != dir_st.st_ino
                    ):
                        raise Fault('database directory changed during open')
                    after_db_st = _validate_open_private_file_at(
                        dir_fd, self.path.name, self.path.name, allow_readonly=False
                    )
                    if (after_db_st.st_dev, after_db_st.st_ino) != expected_db_id:
                        raise Fault(f'{self.path.name} changed during open')
                    for suffix in ('-wal', '-shm'):
                        name = self.path.name + suffix
                        try:
                            os.lstat(name, dir_fd=dir_fd)
                        except FileNotFoundError:
                            continue
                        except OSError:
                            raise Fault(f'Cannot inspect {name}') from None
                        try:
                            _validate_open_private_file_at(
                                dir_fd, name, name, allow_readonly=False
                            )
                        except Fault as exc:
                            if str(exc) == f'Missing {name}':
                                continue
                            raise
                except BaseException:
                    db.close()
                    raise
                return db
            finally:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass

        dir_fd, dir_st = _open_private_dir_fd(parent, 'database directory')
        try:
            expected_db_id_opt: tuple[int, int] | None = None
            existed_before: set[str] = set()
            for suffix in ('', '-wal', '-shm'):
                name = self.path.name + suffix
                try:
                    os.lstat(name, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    raise Fault(f'Cannot inspect {name}') from None
                try:
                    st = _validate_open_private_file_at(dir_fd, name, name, allow_readonly=False)
                except Fault as exc:
                    if suffix != '' and str(exc) == f'Missing {name}':
                        continue
                    raise
                if suffix == '':
                    expected_db_id_opt = (st.st_dev, st.st_ino)
                existed_before.add(name)

            if self.path.name not in existed_before:
                flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
                try:
                    fd = os.open(self.path.name, flags, 0o600, dir_fd=dir_fd)
                except FileExistsError:
                    st = _validate_open_private_file_at(
                        dir_fd, self.path.name, self.path.name, allow_readonly=False
                    )
                    expected_db_id_opt = (st.st_dev, st.st_ino)
                    existed_before.add(self.path.name)
                except OSError:
                    raise Fault(f'Cannot create {self.path.name}') from None
                else:
                    try:
                        os.fchmod(fd, 0o600)
                        f_st = os.fstat(fd)
                        expected_db_id_opt = (f_st.st_dev, f_st.st_ino)
                    except OSError:
                        raise Fault(f'Cannot create {self.path.name}') from None
                    finally:
                        try:
                            os.close(fd)
                        except OSError:
                            pass

            assert expected_db_id_opt is not None
            db = sqlite3.connect(self.path, timeout=5.0)
            try:
                db.row_factory = sqlite3.Row
                _apply_write_pragmas(db)
                dir_st_after = validate_private_dir(parent, 'database directory')
                if (
                    dir_st_after.st_dev != dir_st.st_dev
                    or dir_st_after.st_ino != dir_st.st_ino
                ):
                    raise Fault('database directory changed during open')
                after_db_st = _validate_open_private_file_at(
                    dir_fd, self.path.name, self.path.name, allow_readonly=False
                )
                if (after_db_st.st_dev, after_db_st.st_ino) != expected_db_id_opt:
                    raise Fault(f'{self.path.name} changed during open')
                for suffix in ('-wal', '-shm'):
                    name = self.path.name + suffix
                    if name in existed_before:
                        try:
                            os.lstat(name, dir_fd=dir_fd)
                        except FileNotFoundError:
                            continue
                        except OSError:
                            raise Fault(f'Cannot inspect {name}') from None
                        try:
                            _validate_open_private_file_at(
                                dir_fd, name, name, allow_readonly=False
                            )
                        except Fault as exc:
                            if str(exc) == f'Missing {name}':
                                continue
                            raise
                    else:
                        _fchmod_new_sidecar_at(dir_fd, name)
            except BaseException:
                db.close()
                raise
            return db
        finally:
            try:
                os.close(dir_fd)
            except OSError:
                pass

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect(readonly=True)) as db:
            db.execute('BEGIN DEFERRED')
            try:
                yield db
            finally:
                if db.in_transaction:
                    db.rollback()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect(readonly=False)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            now = self.clock()
            expired = db.execute(
                "SELECT id, failures FROM jobs WHERE state='claimed' AND expires<=?",
                (now,),
            ).fetchall()
            for row in expired:
                dead = int(row['failures']) + 1 >= self.attempts
                db.execute(
                    """UPDATE jobs SET failures=failures+1,state=?,lease=NULL,
                       owner=NULL,ended=? WHERE id=?""",
                    ('dead' if dead else 'pending', now if dead else None, row['id']),
                )
            cutoff = now - self.keep
            db.execute('DELETE FROM jobs WHERE ended<?', (cutoff,))
            db.execute(
                'DELETE FROM outgoing WHERE result IS NOT NULL AND created<?',
                (cutoff,),
            )
            db.execute(
                'DELETE FROM outgoing_dest WHERE NOT EXISTS '
                '(SELECT 1 FROM outgoing o WHERE o.actor=outgoing_dest.actor '
                'AND o.idem=outgoing_dest.idem)'
            )
            yield db

    def inspect(self, *, require_private: bool = False) -> dict[str, object]:
        """Return database health metrics without writing rows, schemas, or leases."""
        empty: dict[str, object] = {
            'exists': False,
            'wal': False,
            'integrity': 'missing',
            'scopes': {},
            'queue': {},
            'unconfirmed': 0,
        }
        try:
            st = os.lstat(self.path)
        except OSError:
            return empty
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return {
                'exists': True,
                'wal': False,
                'integrity': 'invalid_file',
                'scopes': {},
                'queue': {},
                'unconfirmed': 0,
            }
        if st.st_nlink != 1:
            return {
                'exists': True,
                'wal': False,
                'integrity': 'insecure_file',
                'scopes': {},
                'queue': {},
                'unconfirmed': 0,
            }
        if require_private:
            try:
                dir_fd, _ = _open_private_dir_fd(self.path.parent, 'database directory')
                try:
                    _validate_open_private_file_at(
                        dir_fd, self.path.name, self.path.name, allow_readonly=False
                    )
                    for suffix in ('-wal', '-shm'):
                        name = self.path.name + suffix
                        try:
                            os.lstat(name, dir_fd=dir_fd)
                        except FileNotFoundError:
                            continue
                        _validate_open_private_file_at(
                            dir_fd, name, name, allow_readonly=False
                        )
                finally:
                    try:
                        os.close(dir_fd)
                    except OSError:
                        pass
            except (Fault, OSError):
                return {
                    'exists': True,
                    'wal': False,
                    'integrity': 'insecure_permissions',
                    'scopes': {},
                    'queue': {},
                    'unconfirmed': 0,
                }
        else:
            try:
                _check_no_symlink_ancestors(self.path.parent, 'database directory')
            except Fault:
                return {
                    'exists': True,
                    'wal': False,
                    'integrity': 'invalid_file',
                    'scopes': {},
                    'queue': {},
                    'unconfirmed': 0,
                }
        try:
            with closing(self._connect(readonly=True, require_private=require_private)) as db:
                wal_row = db.execute('PRAGMA journal_mode').fetchone()
                wal = wal_row is not None and str(wal_row[0]).lower() == 'wal'
                check_row = db.execute('PRAGMA quick_check').fetchone()
                integrity = str(check_row[0]) if check_row is not None else 'error'
                if integrity != 'ok':
                    return {
                        'exists': True,
                        'wal': wal,
                        'integrity': integrity,
                        'scopes': {},
                        'queue': {},
                        'unconfirmed': 0,
                    }
                tables = {
                    str(r[0])
                    for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if not {'tokens', 'jobs', 'outgoing'}.issubset(tables):
                    return {
                        'exists': True,
                        'wal': wal,
                        'integrity': 'missing_schema',
                        'scopes': {},
                        'queue': {},
                        'unconfirmed': 0,
                    }
                scopes = {
                    str(r[0]): int(r[1])
                    for r in db.execute(
                        'SELECT scope, COUNT(*) FROM tokens GROUP BY scope'
                    ).fetchall()
                }
                queue = {
                    str(r[0]): int(r[1])
                    for r in db.execute(
                        'SELECT state, COUNT(*) FROM jobs GROUP BY state'
                    ).fetchall()
                }
                unconfirmed_row = db.execute(
                    'SELECT COUNT(*) FROM outgoing WHERE result IS NULL'
                ).fetchone()
                unconfirmed = int(unconfirmed_row[0]) if unconfirmed_row is not None else 0
                return {
                    'exists': True,
                    'wal': wal,
                    'integrity': integrity,
                    'scopes': scopes,
                    'queue': queue,
                    'unconfirmed': unconfirmed,
                }
        except sqlite3.Error:
            return {
                'exists': True,
                'wal': False,
                'integrity': 'error',
                'scopes': {},
                'queue': {},
                'unconfirmed': 0,
            }

    def lookup_token(self, token_hash: str) -> tuple[str, str] | None:
        with self.read_tx() as db:
            row = db.execute(
                'SELECT actor, scope FROM tokens WHERE hash=?',
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        return str(row['actor']), str(row['scope'])

    @staticmethod
    def render(row: sqlite3.Row | None) -> dict[str, object]:
        check(row is not None, 'Task not found')
        assert row is not None
        task = _as_dict(json.loads(str(row['task'])))
        state = str(row['state'])
        task['status'] = {'state': 'TASK_STATE_' + STATE_LABELS[state]}
        return task

    @staticmethod
    def build_task(msg: Mapping[str, object]) -> tuple[str, str, str, dict[str, object], str]:
        raw_meta = msg.get('metadata')
        meta_in: dict[str, object] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        message_id = _validate_text_id(msg.get('messageId'))
        key = meta_in.get('idempotencykey', message_id)
        key_str = _validate_text_id(key)
        fingerprint = digest(msg)
        raw_ctx = msg.get('contextId')
        ctx = raw_ctx if isinstance(raw_ctx, str) and raw_ctx else uid()
        tid = uid()
        meta: dict[str, object] = dict(meta_in, idempotencykey=key_str)
        meta.setdefault('correlationid', ctx)
        meta.setdefault('causationid', message_id)
        history_item = dict(msg, taskId=tid, contextId=ctx)
        task: dict[str, object] = {
            'id': tid,
            'contextId': ctx,
            'metadata': meta,
            'history': [history_item],
        }
        task_json = json.dumps(task, ensure_ascii=False)
        return tid, key_str, fingerprint, task, task_json

    def receive_in_tx(
        self,
        db: sqlite3.Connection,
        peer: str,
        msg: Mapping[str, object],
    ) -> dict[str, object]:
        tid, key, fingerprint, _task, task_json = self.build_task(msg)
        row = db.execute(
            'SELECT * FROM jobs WHERE peer=? AND idem=?',
            (peer, key),
        ).fetchone()
        if row is not None:
            check(str(row['fingerprint']) == fingerprint, 'Idempotency conflict')
            return self.render(row)
        active_count = int(
            db.execute(
                "SELECT COUNT(*) FROM jobs WHERE state IN ('pending', 'claimed')"
            ).fetchone()[0]
        )
        check(active_count < self.max_pending, 'Mailbox pending limit reached')
        db.execute(
            'INSERT INTO jobs(id,peer,idem,fingerprint,task) VALUES(?,?,?,?,?)',
            (tid, peer, key, fingerprint, task_json),
        )
        return self.render(db.execute('SELECT * FROM jobs WHERE id=?', (tid,)).fetchone())

    def receive(self, peer: str, msg: Mapping[str, object]) -> dict[str, object]:
        with self.tx() as db:
            return self.receive_in_tx(db, peer, msg)

    def get(self, peer: str, tid: str) -> dict[str, object]:
        with self.tx() as db:
            row = db.execute(
                'SELECT * FROM jobs WHERE peer=? AND id=?',
                (peer, tid),
            ).fetchone()
            return self.render(row)

    def peek_ids(self) -> list[str]:
        """Read-only, bounded pending ID query for /peek without taking a write lock."""
        now = self.clock()
        with self.read_tx() as db:
            rows = db.execute(
                """SELECT id FROM jobs
                   WHERE state = 'pending'
                      OR (state = 'claimed' AND expires <= ? AND failures + 1 < ?)
                   ORDER BY rowid
                   LIMIT ?""",
                (now, self.attempts, self.max_pending),
            ).fetchall()
            return [str(r[0]) for r in rows]

    def list(self, offset: int = 0, limit: int = 20) -> list[str]:
        with self.tx() as db:
            rows = db.execute(
                "SELECT id FROM jobs WHERE state='pending' ORDER BY rowid LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return [str(r[0]) for r in rows]

    def claim(self, actor: str, task_id: str) -> dict[str, object]:
        with self.tx() as db:
            lease = secrets.token_urlsafe(24)
            expiry = self.clock() + self.ttl
            changed = db.execute(
                """UPDATE jobs SET state='claimed',owner=?,lease=?,expires=?
                   WHERE id=? AND state='pending'""",
                (actor, lease, expiry, task_id),
            ).rowcount
            check(changed, 'Task unavailable')
            row = db.execute('SELECT * FROM jobs WHERE id=?', (task_id,)).fetchone()
            assert row is not None
            return {
                'lease': lease,
                'expires': expiry,
                'sender': str(row['peer']),
                'task': self.render(row),
            }

    def release(self, actor: str, task_id: str, lease: str) -> dict[str, object]:
        with self.tx() as db:
            changed = db.execute(
                """UPDATE jobs SET state='pending',owner=NULL,lease=NULL
                   WHERE id=? AND state='claimed' AND owner=? AND lease=?""",
                (task_id, actor, lease),
            ).rowcount
            check(changed, 'Invalid or expired lease')
            return {'released': True}

    def finish(
        self,
        actor: str,
        task_id: str,
        lease: str,
        text: str,
        idempotencykey: str,
        artifacts: Sequence[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        signature = digest([actor, lease, text, idempotencykey, artifacts])
        with self.tx() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (task_id,)).fetchone()
            check(row is not None, 'Task not found')
            assert row is not None
            if row['state'] == 'done':
                check(str(row['reply']) == signature, 'Reply conflict')
                return self.render(row)
            check(
                row['state'] == 'claimed' and row['owner'] == actor and row['lease'] == lease,
                'Invalid or expired lease',
            )
            task = self.render(row)
            history = _as_list(task['history'])
            first_msg = _as_dict(history[0])
            task_meta = _as_dict(task['metadata'])
            parts: list[dict[str, object]] = [{'text': text}]
            history.append(
                {
                    'role': 'ROLE_AGENT',
                    'messageId': uid(),
                    'parts': parts,
                    'taskId': task_id,
                    'contextId': task['contextId'],
                    'metadata': {
                        'idempotencykey': idempotencykey,
                        'correlationid': task_meta['correlationid'],
                        'causationid': first_msg['messageId'],
                    },
                }
            )
            extra_artifacts: list[object] = list(artifacts) if artifacts else []
            task['artifacts'] = [{'artifactId': uid(), 'parts': parts}, *extra_artifacts]
            db.execute(
                """UPDATE jobs SET state='done',reply=?,task=?,lease=NULL,ended=?
                   WHERE id=?""",
                (signature, json.dumps(task, ensure_ascii=False), self.clock(), task_id),
            )
            updated = db.execute('SELECT * FROM jobs WHERE id=?', (task_id,)).fetchone()
            return self.render(updated)
