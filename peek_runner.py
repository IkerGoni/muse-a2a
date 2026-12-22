#!/usr/bin/env python3
"""Credential-free one-shot /peek runner reusing hook.tick policy."""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import secrets
import ssl
import stat
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit

from core import has_control_chars
from hook import tick

EXIT_OK = 0
EXIT_PEEK_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFIG = 3

DEFAULT_TIMEOUT = 5.0
MIN_TIMEOUT = 0.1
MAX_TIMEOUT = 30.0
MAX_PEEK_BYTES = 1024
USER_AGENT = 'muse-a2a-peek/0.2.0rc3'
_MARKER_RE = re.compile(r'^(?:empty|[0-9a-f]{64})$')


class PeekConfigError(ValueError):
    """Configuration or filesystem permission error."""


class _RedirectRefused(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f'HTTP redirect refused (status {status})')
        self.status = status


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> urllib.request.Request | None:
        del req, fp, msg, headers, newurl
        raise _RedirectRefused(int(code))


def validate_peek_url(url: str) -> str:
    if not isinstance(url, str) or not url:
        raise PeekConfigError('Peek URL is required')
    if has_control_chars(url) or any(ch.isspace() for ch in url):
        raise PeekConfigError('Peek URL must not contain whitespace or control characters')
    parsed = urlsplit(url)
    try:
        _ = parsed.port
    except ValueError:
        raise PeekConfigError('Invalid peek URL port') from None
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or '?' in url
        or '#' in url
    ):
        raise PeekConfigError('Peek URL must not contain credentials, query, or fragment')
    if not (
        parsed.scheme == 'https'
        or (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', '::1'))
    ):
        raise PeekConfigError('Peek URL must use HTTPS or loopback HTTP (127.0.0.1 / ::1)')
    return url


def _validate_private_dir(parent: Path, *, create: bool) -> None:
    if not os.path.lexists(parent):
        if not create:
            return
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
    st = os.lstat(parent)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PeekConfigError('State parent must be a real non-symlink directory')
    if st.st_uid != os.geteuid() or (st.st_mode & 0o077):
        raise PeekConfigError('State parent directory must be private 0700 owned by current user')


def _check_existing_private_file(path: Path) -> bool:
    if not os.path.lexists(path):
        return False
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PeekConfigError('State file must be a regular non-symlink file')
    if st.st_nlink != 1 or st.st_uid != os.geteuid() or (st.st_mode & 0o177):
        raise PeekConfigError('State file must be private 0600 with a single link')
    return True


def _load_state(path: Path) -> dict[str, object]:
    if not _check_existing_private_file(path):
        return {}
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
            raise PeekConfigError('State file changed during read')
        if st.st_mode & 0o177:
            raise PeekConfigError('State file must be private 0600')
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            fd = -1
            raw = handle.read(65536)
    except (OSError, UnicodeDecodeError):
        raise PeekConfigError('Cannot read peek state file') from None
    finally:
        if fd >= 0:
            os.close(fd)
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise PeekConfigError('Peek state file is corrupt JSON') from None
    if not isinstance(data, dict):
        raise PeekConfigError('Peek state file must contain a JSON object')
    return dict(data)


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


def _write_state_atomic(path: Path, state: dict[str, object]) -> None:
    data = (json.dumps(state, sort_keys=True) + '\n').encode('utf-8')
    tmp = path.parent / f'.{path.name}.{secrets.token_hex(8)}.tmp'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _check_existing_private_file(path)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        if fd >= 0:
            os.close(fd)
    _fsync_dir(path.parent)


def _fetch_peek(
    url: str,
    *,
    timeout: float,
    use_env_proxy: bool,
    ssl_context: ssl.SSLContext | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> tuple[int, str]:
    built = (
        opener
        if opener is not None
        else urllib.request.build_opener(
            urllib.request.ProxyHandler() if use_env_proxy else urllib.request.ProxyHandler({}),
            urllib.request.HTTPHandler(),
            urllib.request.HTTPSHandler(
                context=ssl_context if ssl_context is not None else ssl.create_default_context()
            ),
            _NoRedirectHandler(),
        )
    )
    req = urllib.request.Request(url, method='GET')
    req.add_header('Cache-Control', 'no-cache')
    req.add_header('User-Agent', USER_AGENT)
    deadline = time.monotonic() + timeout
    try:
        with built.open(req, timeout=timeout) as resp:
            status = int(resp.getcode())
            buf = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 0, ''
                fp = getattr(resp, 'fp', None)
                raw_fp = getattr(fp, 'raw', None)
                sock = getattr(raw_fp, '_sock', None)
                if sock is not None and hasattr(sock, 'settimeout'):
                    sock.settimeout(remaining)
                chunk = resp.read1(MAX_PEEK_BYTES + 1)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > MAX_PEEK_BYTES:
                    return status, ''
            try:
                return status, buf.decode('utf-8')
            except UnicodeDecodeError:
                return status, ''
    except _RedirectRefused as exc:
        return exc.status, ''
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        exc.close()
        return code, ''
    except (
        urllib.error.URLError,
        TimeoutError,
        http.client.HTTPException,
        OSError,
    ):
        return 0, ''


def run_peek(
    url: str,
    state_file: str | Path,
    *,
    dry_run: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    use_env_proxy: bool = False,
    clock: Callable[[], float] = time.time,
    ssl_context: ssl.SSLContext | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> dict[str, object]:
    """Execute one bounded credential-free peek check and return machine-readable output."""
    checked_url = validate_peek_url(url)
    if not (MIN_TIMEOUT <= timeout <= MAX_TIMEOUT):
        raise PeekConfigError(f'Timeout must be between {MIN_TIMEOUT} and {MAX_TIMEOUT} seconds')
    path = Path(state_file)
    if path.name in ('', '.', '..'):
        raise PeekConfigError('Invalid state file path')
    _validate_private_dir(path.parent, create=not dry_run)
    _check_existing_private_file(path)

    status, body = _fetch_peek(
        checked_url,
        timeout=timeout,
        use_env_proxy=use_env_proxy,
        ssl_context=ssl_context,
        opener=opener,
    )
    now = int(clock())
    cleaned = body.strip()
    valid_marker = bool(status == 200 and _MARKER_RE.fullmatch(cleaned))

    state_updated = False
    if dry_run:
        state_copy = _load_state(path) if os.path.lexists(path.parent) else {}
        hook_action, hook_value = tick(state_copy, now, status, body)
    else:
        lock_path = path.parent / f'.{path.name}.lock'
        _check_existing_private_file(lock_path)
        lock_flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        lock_fd = os.open(lock_path, lock_flags, 0o600)
        try:
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            state = _load_state(path)
            hook_action, hook_value = tick(state, now, status, body)
            _write_state_atomic(path, state)
            state_updated = True
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)

    if not valid_marker:
        decision = 'error'
        alert = hook_action == 'wake'
        reason = 'mailbox_unreachable' if alert else 'peek_error'
        marker: str | None = None
    elif hook_action == 'wake':
        decision = 'wake'
        alert = False
        reason = 'activity_detected'
        marker = cleaned
    else:
        decision = 'silent'
        alert = False
        reason = 'empty' if cleaned == 'empty' else 'unchanged'
        marker = cleaned

    return {
        'ok': valid_marker,
        'decision': decision,
        'hook_action': hook_action,
        'wake': hook_action == 'wake',
        'reason': reason,
        'alert': alert,
        'marker': marker,
        'http_status': status,
        'dry_run': dry_run,
        'state_updated': state_updated,
        'now': now,
        'detail': hook_value if alert else None,
    }


def _emit(payload: dict[str, object], *, compact: bool, stream: TextIO) -> None:
    print(json.dumps(payload, indent=None if compact else 2), file=stream)


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        description='One-shot credential-free /peek runner for Muse A2A.',
        allow_abbrev=False,
    )
    parser.add_argument('--url', required=True, help='HTTPS or loopback HTTP /peek/<mailbox> URL')
    parser.add_argument('--state-file', required=True, help='Private 0600 JSON state file path')
    parser.add_argument('--dry-run', action='store_true', help='Do not create or modify state')
    parser.add_argument(
        '--timeout',
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f'Request timeout in seconds ({MIN_TIMEOUT}..{MAX_TIMEOUT})',
    )
    parser.add_argument(
        '--use-env-proxy',
        action='store_true',
        help='Allow environment HTTPS/HTTP proxy variables (off by default)',
    )
    parser.add_argument('--json', action='store_true', help='Compact JSON output')
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    try:
        result = run_peek(
            args.url,
            args.state_file,
            dry_run=bool(args.dry_run),
            timeout=float(args.timeout),
            use_env_proxy=bool(args.use_env_proxy),
        )
    except PeekConfigError as exc:
        _emit(
            {'ok': False, 'decision': 'error', 'error': str(exc)},
            compact=bool(args.json),
            stream=sys.stderr,
        )
        return EXIT_CONFIG
    except (OSError, ValueError, TypeError):
        _emit(
            {'ok': False, 'decision': 'error', 'error': 'Check peek state file permissions'},
            compact=bool(args.json),
            stream=sys.stderr,
        )
        return EXIT_CONFIG

    _emit(result, compact=bool(args.json), stream=sys.stdout)
    return EXIT_OK if bool(result['ok']) else EXIT_PEEK_ERROR


if __name__ == '__main__':
    sys.exit(main())
