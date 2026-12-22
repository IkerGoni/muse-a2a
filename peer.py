"""Outbound A2A to one operator-configured peer. Never follow user-supplied URLs."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import stat
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from core import Fault, Store, check, digest, has_control_chars, uid

RPC_TIMEOUT = 4.0
BRIDGE_USER_AGENT = 'muse-a2a-bridge/0.2.0rc3'
_PREACCEPTANCE_RPC_CODES = frozenset({-32600, -32601, -32602})
_SEND_LOCKS_GUARD = threading.Lock()
_ASYNC_LOCKS: dict[tuple[int, str, int], tuple[asyncio.Lock, int]] = {}
_INPROC_HELD: set[tuple[str, int]] = set()
_LOCK_FDS: dict[str, tuple[int, int]] = {}


def _open_private_lock_fd(lock_path: Path) -> int:
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise Fault('Outbound lock file must be a private regular file')
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


@asynccontextmanager
async def _serialize_outbound(db: Store, actor: str, key: str) -> AsyncIterator[None]:
    """Serialize outbound attempts per (actor, idempotencykey) across tasks and processes."""
    lock_path = db.path.resolve().parent / f'.{db.path.name}.outbound.lock'
    db_key = str(lock_path)
    offset = (int(digest(['outbound', actor, key])[:8], 16) % (2**30)) + 1
    loop_key = (id(asyncio.get_running_loop()), db_key, offset)

    with _SEND_LOCKS_GUARD:
        entry = _ASYNC_LOCKS.get(loop_key)
        if entry is None:
            async_lock = asyncio.Lock()
            _ASYNC_LOCKS[loop_key] = (async_lock, 1)
        else:
            async_lock, count = entry
            _ASYNC_LOCKS[loop_key] = (async_lock, count + 1)

    try:
        async with async_lock:
            delay = 0.005
            held_fd: int | None = None
            while held_fd is None:
                with _SEND_LOCKS_GUARD:
                    if (db_key, offset) not in _INPROC_HELD:
                        fd_entry = _LOCK_FDS.get(db_key)
                        if fd_entry is None:
                            fd = _open_private_lock_fd(lock_path)
                            active = 0
                        else:
                            fd, active = fd_entry
                        try:
                            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset)
                        except BlockingIOError:
                            if active == 0:
                                os.close(fd)
                        else:
                            _LOCK_FDS[db_key] = (fd, active + 1)
                            _INPROC_HELD.add((db_key, offset))
                            held_fd = fd
                if held_fd is None:
                    await asyncio.sleep(delay)
                    delay = min(delay * 1.5, 0.025)
            try:
                yield
            finally:
                with _SEND_LOCKS_GUARD:
                    try:
                        fcntl.lockf(held_fd, fcntl.LOCK_UN, 1, offset)
                    except OSError:
                        pass
                    _INPROC_HELD.discard((db_key, offset))
                    cur_entry = _LOCK_FDS.get(db_key)
                    if cur_entry is not None:
                        cur_fd, cur_active = cur_entry
                        if cur_active <= 1:
                            _LOCK_FDS.pop(db_key, None)
                            os.close(cur_fd)
                        else:
                            _LOCK_FDS[db_key] = (cur_fd, cur_active - 1)
    finally:
        with _SEND_LOCKS_GUARD:
            cur_loop_entry = _ASYNC_LOCKS.get(loop_key)
            if cur_loop_entry is not None:
                cur_lock, cur_count = cur_loop_entry
                if cur_count <= 1:
                    _ASYNC_LOCKS.pop(loop_key, None)
                else:
                    _ASYNC_LOCKS[loop_key] = (cur_lock, cur_count - 1)


class _PreacceptanceRejection(Fault):
    """Definitive peer rejection before task acceptance."""


def _preacceptance_rpc_error(data: object, rid: str) -> tuple[int, str] | None:
    if not isinstance(data, dict) or set(data.keys()) != {'jsonrpc', 'id', 'error'}:
        return None
    if data.get('jsonrpc') != '2.0' or data.get('id') != rid:
        return None
    err = data.get('error')
    if not isinstance(err, dict) or not (set(err.keys()) <= {'code', 'message', 'data'}):
        return None
    code = err.get('code')
    msg = err.get('message')
    if type(code) is not int or code not in _PREACCEPTANCE_RPC_CODES:
        return None
    if not isinstance(msg, str) or not msg.strip():
        return None
    return code, msg.strip()


class LocalInboxProtocol(Protocol):
    alias: str

    def validate_send_args(self, args: Mapping[str, object]) -> None: ...

    def deliver(
        self,
        actor: str,
        message: Mapping[str, object],
        *,
        request_fingerprint: str | None = None,
    ) -> dict[str, object]: ...

    def get_task(self, actor: str, task_id: str) -> dict[str, object]: ...


def safe_url(url: object) -> bool:
    if not isinstance(url, str) or not url:
        return False
    if has_control_chars(url) or any(ch.isspace() for ch in url):
        return False
    parsed = urlsplit(url)
    try:
        _ = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.hostname
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and (
            parsed.scheme == 'https'
            or (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', '::1'))
        )
    )


async def rpc(
    cfg: Mapping[str, object],
    method: str,
    params: dict[str, object],
    rid: str,
) -> dict[str, object]:
    url = cfg.get('peer_url', '')
    token = cfg.get('peer_token')
    check(safe_url(url) and isinstance(token, str) and bool(token), 'Peer not configured')
    assert isinstance(url, str) and isinstance(token, str)
    headers = {
        'Authorization': 'Bearer ' + token,
        'A2A-Version': '1.0',
        'Idempotency-Key': rid,
        'User-Agent': BRIDGE_USER_AGENT,
    }
    try:
        async with (
            asyncio.timeout(RPC_TIMEOUT),
            httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
            client.stream(
                'POST',
                url,
                headers=headers,
                json={'jsonrpc': '2.0', 'method': method, 'params': params, 'id': rid},
            ) as response,
        ):
            if response.status_code in (401, 403):
                raise _PreacceptanceRejection(
                    f'Peer rejected request (HTTP {response.status_code}). '
                    'Check peer credentials and authorization before retry.'
                )
            if response.status_code == 413:
                raise _PreacceptanceRejection(
                    'Peer rejected request (HTTP 413). Reduce message size before retry.'
                )
            response.raise_for_status()
            body = bytearray()
            async for block in response.aiter_bytes():
                body.extend(block)
                check(len(body) <= 524288)
            data = json.loads(body)
            if response.status_code == 200:
                rpc_err = _preacceptance_rpc_error(data, rid)
                if rpc_err is not None:
                    code, err_msg = rpc_err
                    if code == -32602 and 'idempotency conflict' in err_msg.lower():
                        raise _PreacceptanceRejection(
                            'Peer rejected request due to idempotency conflict (JSON-RPC -32602); '
                            'key was already accepted with a different messageId or payload. '
                            'Reconcile before retrying.'
                        )
                    raise _PreacceptanceRejection(
                        f'Peer rejected request before acceptance (JSON-RPC {code}). '
                        'Fix request or peer state before retry.'
                    )
            check(
                isinstance(data, dict)
                and data.get('id') == rid
                and 'error' not in data
                and isinstance(data.get('result'), dict)
            )
            result = data['result']
            assert isinstance(result, dict)
            return result
    except _PreacceptanceRejection:
        raise
    except (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError):
        raise Fault('Peer unavailable or invalid response. Check peer before retry.') from None


def _local_receipt(result: Mapping[str, object]) -> dict[str, object]:
    raw_task = result.get('task')
    check(isinstance(raw_task, Mapping), 'Invalid local inbox response')
    assert isinstance(raw_task, Mapping)
    raw_meta = raw_task.get('metadata')
    meta: dict[str, object] = {}
    if isinstance(raw_meta, Mapping):
        meta = {str(k): v for k, v in raw_meta.items() if k != 'subject'}
    return {
        'task': {
            'id': raw_task['id'],
            'contextId': raw_task['contextId'],
            'metadata': meta,
            'status': raw_task['status'],
        }
    }


def _extract_delivered_mid(result: Mapping[str, object], fallback: str) -> str:
    raw_task = result.get('task')
    if not isinstance(raw_task, Mapping):
        return fallback
    history = raw_task.get('history')
    if isinstance(history, list) and history and isinstance(history[0], Mapping):
        mid = history[0].get('messageId')
        if isinstance(mid, str) and mid:
            return mid
    return fallback


async def outbound(
    db: Store,
    cfg: Mapping[str, object],
    actor: str,
    args: Mapping[str, object],
    local_inbox: LocalInboxProtocol | None = None,
    *,
    director: LocalInboxProtocol | None = None,
) -> dict[str, object]:
    inbox = local_inbox if local_inbox is not None else director
    dest = args['to']
    check(isinstance(dest, str) and bool(dest), 'Unknown destination')
    assert isinstance(dest, str)
    local = inbox is not None and dest == inbox.alias
    check(local or dest == cfg['peer'], 'Unknown destination')
    if local:
        assert inbox is not None
        inbox.validate_send_args(args)
    else:
        peer_token = cfg.get('peer_token')
        check(
            safe_url(cfg.get('peer_url', '')) and isinstance(peer_token, str) and bool(peer_token),
            'Peer not configured',
        )

    key = args['idempotencykey']
    check(isinstance(key, str) and bool(key), 'Invalid parameters')
    assert isinstance(key, str)
    raw_reconcile = args.get('reconcile', False)
    check(type(raw_reconcile) is bool, 'Invalid parameters')
    assert type(raw_reconcile) is bool
    reconcile = raw_reconcile
    canonical_args: dict[str, object] = {k: v for k, v in args.items() if k != 'reconcile'}
    text_val = canonical_args.get('text')
    check(isinstance(text_val, str), 'Invalid parameters')
    try:
        json.dumps(canonical_args, ensure_ascii=False).encode('utf-8')
    except (TypeError, ValueError, UnicodeEncodeError):
        raise Fault('Invalid parameters') from None
    req_fp = digest(canonical_args)

    def _reserve() -> tuple[bool, str, dict[str, object] | None]:
        with db.tx() as conn:
            row = conn.execute(
                'SELECT * FROM outgoing WHERE actor=? AND idem=?',
                (actor, key),
            ).fetchone()
            if row is not None:
                check(str(row['fingerprint']) == req_fp, 'Idempotency conflict')
                if row['result']:
                    cached = json.loads(str(row['result']))
                    check(isinstance(cached, dict), 'Corrupt cached receipt')
                    assert isinstance(cached, dict)
                    return True, str(row['mid']), cached
                if not local and not reconcile:
                    raise Fault(
                        'Delivery unconfirmed. Reconcile with peer using messageId '
                        + str(row['mid'])
                    )
                return True, str(row['mid']), None
            new_mid = uid()
            conn.execute(
                'INSERT INTO outgoing VALUES(?,?,?,?,NULL,NULL,?)',
                (actor, key, req_fp, new_mid, db.clock()),
            )
            conn.execute(
                'INSERT OR REPLACE INTO outgoing_dest(actor,idem,dest) VALUES(?,?,?)',
                (actor, key, dest),
            )
            return False, new_mid, None

    async with _serialize_outbound(db, actor, key):
        existed, mid, cached_result = await asyncio.to_thread(_reserve)
        if cached_result is not None:
            return cached_result

        metadata: dict[str, object] = {
            k: v for k, v in canonical_args.items() if k not in ('to', 'text')
        }
        metadata.setdefault('correlationid', mid)
        metadata.setdefault('causationid', mid)
        metadata.setdefault('effects', 'none')
        message: dict[str, object] = {
            'messageId': mid,
            'role': 'ROLE_USER',
            'metadata': metadata,
            'parts': [{'text': canonical_args['text']}],
        }

        def _cleanup_failed_reservation() -> None:
            with db.tx() as conn:
                conn.execute(
                    'DELETE FROM outgoing WHERE actor=? AND idem=? AND mid=? AND result IS NULL',
                    (actor, key, mid),
                )
                conn.execute(
                    'DELETE FROM outgoing_dest WHERE NOT EXISTS '
                    '(SELECT 1 FROM outgoing o WHERE o.actor=outgoing_dest.actor '
                    'AND o.idem=outgoing_dest.idem)'
                )

        delivered_mid = mid
        if local:
            assert inbox is not None
            try:
                raw_result = await asyncio.to_thread(
                    inbox.deliver,
                    actor,
                    message,
                    request_fingerprint=req_fp,
                )
            except Fault:
                if not existed:
                    await asyncio.to_thread(_cleanup_failed_reservation)
                raise
            delivered_mid = _extract_delivered_mid(raw_result, mid)
            result = _local_receipt(raw_result)
        else:
            try:
                result = await rpc(
                    cfg,
                    'SendMessage',
                    {'message': message, 'configuration': {'returnImmediately': True}},
                    mid,
                )
            except _PreacceptanceRejection as exc:
                if not existed:
                    await asyncio.to_thread(_cleanup_failed_reservation)
                    raise
                raise Fault(
                    f'{exc} Earlier attempt is still unconfirmed. '
                    f'Reconcile with peer using messageId {mid}'
                ) from None
            except Fault as exc:
                raise Fault(f'{exc} Reconcile with peer using messageId {mid}') from None

        task_obj = result.get('task', result)
        remote = task_obj.get('id') if isinstance(task_obj, Mapping) else None
        check(
            (isinstance(remote, str) and bool(remote)) or 'message' in result,
            'Missing task or message',
        )
        remote_id = remote if isinstance(remote, str) and remote else None
        result_json = json.dumps(result)

        def _finalize() -> None:
            with db.tx() as conn:
                now = db.clock()
                updated = conn.execute(
                    'UPDATE outgoing SET mid=?, result=?, remote=?, created=? '
                    'WHERE actor=? AND idem=?',
                    (delivered_mid, result_json, remote_id, now, actor, key),
                ).rowcount
                if not updated:
                    conn.execute(
                        'INSERT INTO outgoing VALUES(?,?,?,?,?,?,?)',
                        (actor, key, req_fp, delivered_mid, result_json, remote_id, now),
                    )
                conn.execute(
                    'INSERT OR REPLACE INTO outgoing_dest(actor,idem,dest) VALUES(?,?,?)',
                    (actor, key, dest),
                )

        await asyncio.to_thread(_finalize)
        return result


async def poll(
    db: Store,
    cfg: Mapping[str, object],
    actor: str,
    task_id: str,
    local_inbox: LocalInboxProtocol | None = None,
    *,
    director: LocalInboxProtocol | None = None,
) -> dict[str, object]:
    inbox = local_inbox if local_inbox is not None else director

    def _lookup_dest() -> tuple[bool, str | None]:
        cutoff = db.clock() - db.keep
        with db.read_tx() as conn:
            row = conn.execute(
                'SELECT d.dest FROM outgoing o '
                'LEFT JOIN outgoing_dest d ON d.actor=o.actor AND d.idem=o.idem '
                'WHERE o.actor=? AND o.remote=? AND o.created >= ?',
                (actor, task_id, cutoff),
            ).fetchone()
        if row is None:
            return False, None
        return True, (str(row['dest']) if row['dest'] is not None else None)

    found, dest = await asyncio.to_thread(_lookup_dest)
    if not found:
        if inbox is not None:
            try:
                return await asyncio.to_thread(inbox.get_task, actor, task_id)
            except Fault as exc:
                if str(exc) == 'Task not found':
                    raise Fault('Unknown remote task') from None
                raise
        raise Fault('Unknown remote task')
    if inbox is not None and dest == inbox.alias:
        return await asyncio.to_thread(inbox.get_task, actor, task_id)
    check(dest in (None, cfg['peer']), 'Destination unavailable')
    return await rpc(cfg, 'GetTask', {'id': task_id}, uid())
