"""CLI entrypoint and dual-listener server for Muse A2A."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn

from core import (
    Fault,
    Store,
    check,
    digest,
    loopback_url,
    read_private_text_file,
    resolve_loopback_host,
    validate_private_dir,
)
from peer import LocalInboxProtocol, safe_url
from server import INFO, apps

HOME = Path(os.getenv('MUSE_HOME', 'state'))
CONFIG = HOME / 'config.json'
IDENTITY_RE = re.compile(r'^[a-z0-9_-]{1,48}$')
_EXISTING_STATE_NAMES = frozenset(
    {'mail.db', 'mail.db-wal', 'mail.db-shm', 'local-inbox', 'director-inbox'}
)


def _validate_identity(value: object, label: str) -> str:
    check(isinstance(value, str) and bool(IDENTITY_RE.fullmatch(value)), f'Invalid {label}')
    assert isinstance(value, str)
    return value


def _check_init_home(home: Path, config_path: Path) -> None:
    if not os.path.lexists(home):
        return
    st = os.lstat(home)
    check(
        not stat.S_ISLNK(st.st_mode)
        and stat.S_ISDIR(st.st_mode)
        and stat.S_IMODE(st.st_mode) == 0o700
        and st.st_uid == os.geteuid(),
        'State directory must be a private 0700 directory owned by the current user',
    )
    check(not os.path.lexists(config_path), 'Already initialized')
    for entry in home.iterdir():
        if entry.name in _EXISTING_STATE_NAMES or entry.name.endswith('.token'):
            raise Fault(
                'State directory already contains existing runtime files; '
                'inspect with doctor or use a fresh directory'
            )


def _cleanup_init_artifacts(
    home: Path,
    before_entries: set[str],
    *,
    created_home: bool,
) -> None:
    if not os.path.lexists(home):
        return
    try:
        for entry in list(home.iterdir()):
            if entry.name in before_entries:
                continue
            try:
                st = os.lstat(entry)
                if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass
    if created_home:
        try:
            home.rmdir()
        except OSError:
            pass


def private(path: Path, data: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write((data + '\n').encode('utf-8'))
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _home_files_private(home: Path) -> bool:
    try:
        validate_private_dir(home, 'state directory')
    except Fault:
        return False
    writable_db_names = frozenset({'mail.db', 'mail.db-wal', 'mail.db-shm'})
    try:
        for entry in home.iterdir():
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode) or st.st_uid != os.geteuid():
                return False
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISDIR(st.st_mode):
                if mode != 0o700:
                    return False
            elif stat.S_ISREG(st.st_mode):
                if st.st_nlink != 1:
                    return False
                if entry.name in writable_db_names:
                    if mode != 0o600:
                        return False
                elif mode not in (0o600, 0o400):
                    return False
            else:
                return False
    except OSError:
        return False
    return True


def token(
    db: Store,
    actor: str,
    scope: str,
    revoke: bool = False,
    *,
    home: Path | None = None,
) -> dict[str, object]:
    _validate_identity(actor, 'actor')
    check(scope in ('mcp', 'a2a'), 'Invalid scope')
    base = HOME if home is None else home
    check(
        _home_files_private(base),
        'State directory and runtime files must have private 0700/0600 permissions',
    )
    path = base / f'{actor}.{scope}.token'
    if revoke:
        with db.tx() as conn:
            conn.execute('DELETE FROM tokens WHERE actor=? AND scope=?', (actor, scope))
        return {'actor': actor, 'scope': scope, 'revoked': True, 'path': str(path)}
    check(not os.path.lexists(path), 'Move the previous credential file before issuing another')
    value = secrets.token_urlsafe(32)
    private(path, value)
    try:
        with db.tx() as conn:
            conn.execute('INSERT INTO tokens VALUES(?,?,?)', (digest(value), actor, scope))
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {'actor': actor, 'scope': scope, 'revoked': False, 'path': str(path)}


def resolve_listen_host(
    env: Mapping[str, str] | None = None,
    *,
    in_container: bool | None = None,
) -> str:
    source = os.environ if env is None else env
    raw_host = source.get('MUSE_LISTEN_HOST', '127.0.0.1').strip()
    host = raw_host or '127.0.0.1'
    if host in ('127.0.0.1', '::1'):
        return host
    if host == '0.0.0.0':
        detected = (
            Path('/.dockerenv').exists() or Path('/run/.containerenv').exists()
            if in_container is None
            else in_container
        )
        check(
            source.get('MUSE_ALLOW_CONTAINER_LISTEN') == '1' and detected,
            'Non-loopback listen host is restricted to explicit container mode',
        )
        return host
    raise Fault('Unsupported MUSE_LISTEN_HOST; use 127.0.0.1 or ::1')


def _inbox_enabled_raw(cfg: Mapping[str, object]) -> tuple[str | None, bool]:
    has_local = cfg.get('local_inbox') is not None
    has_legacy = cfg.get('director_inbox') is not None
    if has_local and has_legacy:
        raise Fault('Configure only one of local_inbox or legacy director_inbox')
    if not has_local and not has_legacy:
        return None, False
    key = 'local_inbox' if has_local else 'director_inbox'
    raw = cfg.get(key)
    check(isinstance(raw, Mapping), f'Invalid {key} configuration')
    assert isinstance(raw, Mapping)
    enabled = raw.get('enabled', False)
    check(type(enabled) is bool, f'Invalid {key}.enabled')
    assert type(enabled) is bool
    return key, enabled


def load_local_inbox(
    cfg: Mapping[str, object],
    home: Path,
    *,
    strict: bool = True,
) -> LocalInboxProtocol | None:
    _key, enabled = _inbox_enabled_raw(cfg)
    if not enabled:
        return None
    try:
        from local_inbox import open_local_inbox
    except ModuleNotFoundError as exc:
        if exc.name == 'local_inbox':
            raise Fault('Local inbox module is not installed') from None
        raise
    return open_local_inbox(cfg, home, strict=strict)


def inspect_configured_local_inbox(
    cfg: Mapping[str, object],
    home: Path,
) -> dict[str, object] | None:
    _key, enabled = _inbox_enabled_raw(cfg)
    if not enabled:
        return None
    try:
        from local_inbox import inspect_local_inbox
    except ModuleNotFoundError as exc:
        if exc.name == 'local_inbox':
            raise Fault('Local inbox module is not installed') from None
        raise
    return inspect_local_inbox(cfg, home)


def _load_validated_config(home: Path) -> dict[str, object]:
    config_path = home / 'config.json'
    check(os.path.lexists(home), 'Run init first')
    validate_private_dir(home, 'state directory')
    check(os.path.lexists(config_path), 'Run init first')
    raw = json.loads(read_private_text_file(config_path, 'config.json', check_parent=False))
    check(isinstance(raw, dict), 'Invalid configuration')
    assert isinstance(raw, dict)
    check(
        safe_url(raw.get('public_url'))
        and isinstance(raw.get('mailbox'), str)
        and re.fullmatch(r'[a-z0-9_-]+', str(raw['mailbox']))
    )
    port = raw.get('port')
    peek_port = raw.get('peek_port')
    check(
        type(port) is int
        and type(peek_port) is int
        and port != peek_port
        and 1024 <= port <= 65535
        and 1024 <= peek_port <= 65535,
        'Invalid listener ports',
    )
    peer_url = raw.get('peer_url', '')
    check(isinstance(peer_url, str), 'Invalid peer_url')
    if peer_url:
        check(safe_url(peer_url), 'Use HTTPS or loopback for peer')
    check(isinstance(raw.get('peer'), str) and bool(raw['peer']), 'Invalid peer')
    secret = raw.get('secret')
    check(
        isinstance(secret, str) and bool(re.fullmatch(r'[0-9a-f]{64}', secret)),
        'Invalid secret: expected 64 lowercase hex characters',
    )
    max_pending = raw.get('max_pending', 1000)
    check(type(max_pending) is int and 1 <= max_pending <= 100000, 'Invalid max_pending')
    raw['max_pending'] = max_pending
    for key in ('lease_seconds', 'max_expiries', 'retention_days'):
        val = raw.get(key)
        check(type(val) is int and val > 0, f'Invalid {key}')
    peer_token_path = home / 'peer.token'
    if os.path.lexists(peer_token_path):
        raw['peer_token'] = read_private_text_file(
            peer_token_path, 'peer.token', max_bytes=4096, check_parent=False
        ).strip()
    return raw


def _http_get_status(
    port: int,
    path: str,
    *,
    host: str = '127.0.0.1',
    timeout: float = 3.0,
) -> int:
    url = loopback_url(host, port, path)
    parsed = urlsplit(url)
    assert (
        parsed.scheme == 'http'
        and parsed.hostname in ('127.0.0.1', '::1')
        and parsed.port == port
    )
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        conn.request('GET', parsed.path)
        response = conn.getresponse()
        response.read()
        return response.status
    except OSError:
        return 0
    finally:
        conn.close()


def healthcheck(
    cfg: Mapping[str, object],
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    target = resolve_loopback_host(env)
    port = cfg['port']
    peek_port = cfg['peek_port']
    mailbox = str(cfg['mailbox'])
    assert isinstance(port, int) and isinstance(peek_port, int)
    api_status = _http_get_status(
        port,
        f'/agents/{mailbox}/.well-known/agent-card.json',
        host=target,
    )
    peek_status = _http_get_status(peek_port, f'/peek/{mailbox}', host=target)
    ok = api_status == 200 and peek_status == 200
    return {'ok': ok, 'api_status': api_status, 'peek_status': peek_status}


class Listener(uvicorn.Server):
    # Both listeners share one signal handler.
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _bind_socket(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        sock.setblocking(False)
        return sock
    except OSError:
        sock.close()
        raise Fault(f'Cannot bind listener on {host}:{port}') from None


async def serve(
    db: Store,
    cfg: Mapping[str, object],
    local_inbox: LocalInboxProtocol | None = None,
    *,
    host: str = '127.0.0.1',
) -> None:
    check(
        _home_files_private(db.path.parent),
        'State directory and runtime files must have private 0700/0600 permissions',
    )
    port = cfg['port']
    peek_port = cfg['peek_port']
    assert isinstance(port, int) and isinstance(peek_port, int)
    api_sock = _bind_socket(host, port)
    try:
        peek_sock = _bind_socket(host, peek_port)
    except BaseException:
        api_sock.close()
        raise
    try:
        api_app, peek_app = apps(db, cfg, local_inbox=local_inbox)
        listeners = [
            Listener(
                uvicorn.Config(
                    app,
                    host=host,
                    port=listen_port,
                    proxy_headers=False,
                    access_log=False,
                    ws='none',
                    timeout_graceful_shutdown=6,
                )
            )
            for app, listen_port in ((api_app, port), (peek_app, peek_port))
        ]

        def stop() -> None:
            for server in listeners:
                server.should_exit = True

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop)
        async with asyncio.TaskGroup() as group:
            group.create_task(listeners[0].serve(sockets=[api_sock]))
            group.create_task(listeners[1].serve(sockets=[peek_sock]))
    finally:
        api_sock.close()
        peek_sock.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Muse A2A asynchronous mailbox bridge.')
    actions = parser.add_subparsers(dest='action', required=True)
    for name in ('init', 'doctor', 'serve', 'token', 'healthcheck', 'demo'):
        p = actions.add_parser(name)
        p.add_argument('--json', action='store_true')
        if name == 'init':
            p.add_argument('--non-interactive', action='store_true')
            p.add_argument('--public-url')
            p.add_argument('--port', type=int, default=8788)
            p.add_argument('--peek-port', type=int, default=18787)
            p.add_argument('--mailbox', default='muse')
            p.add_argument('--peer', default='hermes')
            p.add_argument('--enable-local-inbox', action='store_true')
        if name == 'token':
            p.add_argument('op', choices=['add', 'revoke'])
            p.add_argument('actor')
            p.add_argument('scope', choices=['mcp', 'a2a'])
    return parser


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)
    args = _build_parser().parse_args(argv)
    if args.action == 'demo':
        from demo import run_demo

        summary = run_demo()
        print(json.dumps(summary, indent=None if args.json else 2))
        if not summary.get('ok'):
            sys.exit(1)
        return

    home = HOME
    config_path = home / 'config.json'
    if args.action == 'init':
        mailbox = _validate_identity(args.mailbox, 'mailbox')
        peer = _validate_identity(args.peer, 'peer')
        check(mailbox != peer, 'Mailbox and peer identities must differ')
        if args.enable_local_inbox:
            check(
                'local' not in (mailbox, peer),
                'Local inbox default alias conflicts with mailbox or peer',
            )
        check(
            args.port != args.peek_port
            and 1024 <= args.port <= 65535
            and 1024 <= args.peek_port <= 65535,
            'Invalid listener ports',
        )
        default_url = loopback_url(resolve_loopback_host(), args.port, '')
        url = (
            str(args.public_url)
            if args.public_url
            else (default_url if args.non_interactive else input('Public HTTPS origin: '))
        )
        check(safe_url(url), 'Use HTTPS or loopback')
        _check_init_home(home, config_path)
        created_home = not os.path.lexists(home)
        before_entries = set() if created_home else {entry.name for entry in home.iterdir()}
        init_cfg: dict[str, object] = {
            'public_url': url.rstrip('/'),
            'port': args.port,
            'peek_port': args.peek_port,
            'cloudflare': False,
            'mailbox': mailbox,
            'secret': secrets.token_hex(32),
            'peer': peer,
            'peer_url': '',
            'lease_seconds': 600,
            'max_expiries': 5,
            'retention_days': 7,
            'max_pending': 1000,
        }
        if args.enable_local_inbox:
            init_cfg['local_inbox'] = {'enabled': True}
        try:
            if created_home:
                home.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(home, 0o700)
            private(config_path, json.dumps(init_cfg, indent=2))
            cfg = _load_validated_config(home)
            lease_seconds = cfg['lease_seconds']
            max_expiries = cfg['max_expiries']
            retention_days = cfg['retention_days']
            max_pending = cfg['max_pending']
            assert (
                isinstance(lease_seconds, int)
                and isinstance(max_expiries, int)
                and isinstance(retention_days, int)
                and isinstance(max_pending, int)
            )
            db = Store(
                home / 'mail.db',
                lease_seconds,
                max_expiries,
                retention_days,
                initialize=True,
                max_pending=max_pending,
            )
            output_init = [
                token(db, mailbox, 'mcp', home=home),
                token(db, peer, 'a2a', home=home),
            ]
            if args.enable_local_inbox:
                load_local_inbox(cfg, home, strict=True)
        except BaseException:
            _cleanup_init_artifacts(home, before_entries, created_home=created_home)
            raise
        print(json.dumps(output_init, indent=None if args.json else 2))
        return

    cfg = _load_validated_config(home)
    if args.action == 'healthcheck':
        health = healthcheck(cfg)
        print(json.dumps(health, indent=None if args.json else 2))
        if not health['ok']:
            sys.exit(1)
        return

    lease_seconds = cfg['lease_seconds']
    max_expiries = cfg['max_expiries']
    retention_days = cfg['retention_days']
    max_pending = cfg['max_pending']
    assert (
        isinstance(lease_seconds, int)
        and isinstance(max_expiries, int)
        and isinstance(retention_days, int)
        and isinstance(max_pending, int)
    )

    if args.action == 'doctor':
        private_files = _home_files_private(home)
        if private_files:
            mail_info = Store(
                home / 'mail.db',
                lease_seconds,
                max_expiries,
                retention_days,
                initialize=False,
                max_pending=max_pending,
            ).inspect(require_private=True)
            inbox_info = inspect_configured_local_inbox(cfg, home)
        else:
            mail_path = home / 'mail.db'
            if not os.path.lexists(mail_path):
                mail_exists = False
                mail_integrity = 'missing'
            else:
                mail_exists = True
                try:
                    mst = os.lstat(mail_path)
                except OSError:
                    mail_integrity = 'invalid_file'
                else:
                    if stat.S_ISLNK(mst.st_mode) or not stat.S_ISREG(mst.st_mode):
                        mail_integrity = 'invalid_file'
                    elif mst.st_nlink != 1:
                        mail_integrity = 'insecure_file'
                    else:
                        mail_integrity = 'insecure_permissions'
            mail_info = {
                'exists': mail_exists,
                'wal': False,
                'integrity': mail_integrity,
                'scopes': {},
                'queue': {},
                'unconfirmed': 0,
            }
            inbox_info = None
        scopes = mail_info['scopes']
        assert isinstance(scopes, dict)
        result: dict[str, object] = {
            **INFO,
            'mailbox': str(cfg['mailbox']),
            'peer': str(cfg['peer']),
            'wal': mail_info['wal'],
            'integrity': mail_info['integrity'],
            'scopes': scopes,
            'queue': mail_info['queue'],
            'unconfirmed': mail_info['unconfirmed'],
            'max_pending': max_pending,
            'peer_ready': bool(cfg['peer_url'] and cfg.get('peer_token')),
            'private_files': private_files,
        }
        if inbox_info is not None:
            result['local_inbox'] = inbox_info
            if inbox_info.get('config_key') == 'director_inbox':
                result['director_inbox'] = inbox_info
        print(json.dumps(result, indent=None if args.json else 2))
        ok = bool(
            mail_info['wal']
            and mail_info['integrity'] == 'ok'
            and private_files
            and set(scopes) == {'mcp', 'a2a'}
            and (inbox_info is None or bool(inbox_info['ok']))
        )
        if not ok:
            sys.exit(1)
        return

    check(
        _home_files_private(home),
        'State directory and runtime files must have private 0700/0600 permissions',
    )
    db = Store(
        home / 'mail.db',
        lease_seconds,
        max_expiries,
        retention_days,
        initialize=True,
        max_pending=max_pending,
    )
    if args.action == 'serve':
        listen_host = resolve_listen_host()
        inbox = load_local_inbox(cfg, home, strict=True)
        asyncio.run(serve(db, cfg, local_inbox=inbox, host=listen_host))
        return

    output = token(db, args.actor, args.scope, args.op == 'revoke', home=home)
    print(json.dumps(output, indent=None if args.json else 2))


if __name__ == '__main__':
    try:
        main()
    except Fault as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        print('{"error":"Check configuration and local file permissions"}', file=sys.stderr)
        sys.exit(1)
