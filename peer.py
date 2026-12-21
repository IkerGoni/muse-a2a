"""Outbound A2A to one operator-configured peer. Never follow user-supplied URLs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from core import Fault, Store, check, digest, has_control_chars, uid

RPC_TIMEOUT = 4.0
_PREACCEPTANCE_RPC_CODES = frozenset({-32600, -32601, -32602})


class _PreacceptanceRejection(Fault):
    """Definitive peer rejection before task acceptance."""


def _preacceptance_rpc_code(data: object, rid: str) -> int | None:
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
    return code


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
            response.raise_for_status()
            body = bytearray()
            async for block in response.aiter_bytes():
                body.extend(block)
                check(len(body) <= 524288)
            data = json.loads(body)
            if response.status_code == 200:
                code = _preacceptance_rpc_code(data, rid)
                if code is not None:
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
    req_fp = digest(args)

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
                if not local:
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

    existed, mid, cached_result = await asyncio.to_thread(_reserve)
    if cached_result is not None:
        return cached_result

    metadata: dict[str, object] = {k: v for k, v in args.items() if k not in ('to', 'text')}
    metadata.setdefault('correlationid', mid)
    metadata.setdefault('causationid', mid)
    metadata.setdefault('effects', 'none')
    message: dict[str, object] = {
        'messageId': mid,
        'role': 'ROLE_USER',
        'metadata': metadata,
        'parts': [{'text': args['text']}],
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
        except _PreacceptanceRejection:
            if not existed:
                await asyncio.to_thread(_cleanup_failed_reservation)
            raise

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
            updated = conn.execute(
                'UPDATE outgoing SET mid=?, result=?, remote=? WHERE actor=? AND idem=?',
                (delivered_mid, result_json, remote_id, actor, key),
            ).rowcount
            if not updated:
                conn.execute(
                    'INSERT INTO outgoing VALUES(?,?,?,?,?,?,?)',
                    (actor, key, req_fp, delivered_mid, result_json, remote_id, db.clock()),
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
