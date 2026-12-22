"""Self-contained dynamic loopback demo exercising real Muse A2A components."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RESERVED_PORTS = frozenset({8788, 18787, 28789})
ROOT = Path(__file__).resolve().parent


def _pick_ports() -> tuple[int, int]:
    selected: list[int] = []
    sockets: list[socket.socket] = []
    try:
        while len(selected) < 2:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(('127.0.0.1', 0))
            port = int(sock.getsockname()[1])
            if port in RESERVED_PORTS or port in selected:
                sock.close()
                continue
            selected.append(port)
            sockets.append(sock)
        return selected[0], selected[1]
    finally:
        for sock in sockets:
            sock.close()


def _run_cli(
    script: str,
    args: list[str],
    env: dict[str, str],
) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, '-B', str(ROOT / script), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f'{script} {args} failed with exit {proc.returncode}: {proc.stderr}')
    parsed = json.loads(proc.stdout)
    if isinstance(parsed, dict):
        return parsed
    return {'items': parsed}


def _http_request(
    port: int,
    path: str,
    body: dict[str, object] | None = None,
    token: str | None = None,
) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=6)
    headers = {
        'Content-Type': 'application/json',
        'MCP-Protocol-Version': '2025-11-25',
        'Accept': 'application/json, text/event-stream',
    }
    if token:
        headers['Authorization'] = 'Bearer ' + token
    try:
        conn.request(
            'POST' if body is not None else 'GET',
            path,
            json.dumps(body) if body is not None else None,
            headers,
        )
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _rpc(
    port: int,
    path: str,
    method: str,
    params: dict[str, object],
    token: str,
) -> dict[str, object]:
    status, raw = _http_request(
        port,
        path,
        {'jsonrpc': '2.0', 'method': method, 'params': params, 'id': 1},
        token,
    )
    if status != 200:
        raise RuntimeError(f'RPC {method} returned HTTP {status}')
    payload = json.loads(raw)
    if not isinstance(payload, dict) or 'result' not in payload:
        raise RuntimeError(f'RPC {method} returned unexpected response')
    result = payload['result']
    if not isinstance(result, dict):
        raise RuntimeError(f'RPC {method} returned non-object result')
    return result


def _tool_call(
    port: int,
    token: str,
    name: str,
    arguments: dict[str, object],
) -> dict[str, object]:
    result = _rpc(port, '/mcp', 'tools/call', {'name': name, 'arguments': arguments}, token)
    if result.get('isError'):
        raise RuntimeError(f'MCP tool {name} returned error')
    content = result.get('structuredContent')
    if not isinstance(content, dict):
        raise RuntimeError(f'MCP tool {name} missing structuredContent')
    return content


def _start_server(env: dict[str, str], peek_port: int) -> subprocess.Popen[bytes]:
    proc = subprocess.Popen(
        [sys.executable, '-B', str(ROOT / 'bridge.py'), 'serve'],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    for _ in range(150):
        if proc.poll() is not None:
            _out, err = proc.communicate()
            raise RuntimeError(f'bridge serve exited early: {err.decode(errors="replace")}')
        try:
            status, _body = _http_request(peek_port, '/peek/muse')
            if status == 200:
                return proc
        except OSError:
            time.sleep(0.03)
    proc.terminate()
    proc.communicate(timeout=10)
    raise RuntimeError('bridge serve startup timeout')


def _stop_server(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate(timeout=10)


def run_demo() -> dict[str, object]:
    port, peek_port = _pick_ports()
    proc: subprocess.Popen[bytes] | None = None
    home_path: Path | None = None
    summary: dict[str, object]
    with tempfile.TemporaryDirectory(prefix='muse-a2a-demo-') as tmp_dir:
        home = Path(tmp_dir).resolve()
        home_path = home
        os.chmod(home, 0o700)
        env = dict(os.environ, MUSE_HOME=str(home))
        env.pop('MUSE_LISTEN_HOST', None)
        env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
        try:
            _run_cli(
                'bridge.py',
                [
                    'init',
                    '--non-interactive',
                    '--port',
                    str(port),
                    '--peek-port',
                    str(peek_port),
                    '--enable-local-inbox',
                    '--json',
                ],
                env,
            )
            doctor = _run_cli('bridge.py', ['doctor', '--json'], env)
            if not (doctor.get('wal') and doctor.get('integrity') == 'ok'):
                raise RuntimeError('doctor check failed before start')
            mcp_token = (home / 'muse.mcp.token').read_text(encoding='utf-8').strip()
            a2a_token = (home / 'hermes.a2a.token').read_text(encoding='utf-8').strip()

            proc = _start_server(env, peek_port)
            health_before = _run_cli('bridge.py', ['healthcheck', '--json'], env)

            # 1. A2A -> MCP roundtrip
            send_res = _rpc(
                port,
                '/agents/muse',
                'SendMessage',
                {
                    'configuration': {'returnImmediately': True},
                    'message': {
                        'messageId': 'demo-a2a-msg-1',
                        'role': 'ROLE_USER',
                        'metadata': {'effects': 'none'},
                        'parts': [{'text': 'Synthetic demo task. Reply PONG.'}],
                    },
                },
                a2a_token,
            )
            a2a_task = send_res['task']
            assert isinstance(a2a_task, dict)
            a2a_task_id = str(a2a_task['id'])

            peek_status, peek_body = _http_request(peek_port, '/peek/muse')
            if peek_status != 200 or len(peek_body.decode('utf-8')) != 64:
                raise RuntimeError('unexpected /peek marker after enqueue')

            init_res = _rpc(
                port,
                '/mcp',
                'initialize',
                {
                    'protocolVersion': '2025-11-25',
                    'capabilities': {},
                    'clientInfo': {'name': 'demo', 'version': '0.2.0rc3'},
                },
                mcp_token,
            )
            tools = _rpc(port, '/mcp', 'tools/list', {}, mcp_token)['tools']
            assert isinstance(tools, list) and len(tools) == 6

            listed = _tool_call(port, mcp_token, 'inbox_list', {})
            if listed['task_ids'] != [a2a_task_id]:
                raise RuntimeError('demo task missing from inbox_list')
            claimed = _tool_call(port, mcp_token, 'inbox_claim', {'task_id': a2a_task_id})
            lease = str(claimed['lease'])
            _tool_call(
                port,
                mcp_token,
                'inbox_reply',
                {
                    'task_id': a2a_task_id,
                    'lease': lease,
                    'text': 'PONG',
                    'idempotencykey': 'demo-reply-1',
                },
            )
            completed = _rpc(port, '/agents/muse', 'GetTask', {'id': a2a_task_id}, a2a_token)
            completed_status = completed['status']
            assert isinstance(completed_status, dict)
            if completed_status['state'] != 'TASK_STATE_COMPLETED':
                raise RuntimeError('A2A task did not reach TASK_STATE_COMPLETED')

            # 2. Opt-in local inbox delivery, idempotency, restart persistence, export, prune
            local_text = 'Synthetic local inbox report.\nNo real data.'
            send_args: dict[str, object] = {
                'to': 'local',
                'text': local_text,
                'idempotencykey': 'demo-local-1',
                'subject': {'kind': 'synthetic-demo'},
                'effects': 'none',
            }
            receipt = _tool_call(port, mcp_token, 'send_message', send_args)
            replay = _tool_call(port, mcp_token, 'send_message', send_args)
            if replay != receipt:
                raise RuntimeError('local inbox idempotent replay mismatch')
            local_task = receipt['task']
            assert isinstance(local_task, dict)
            local_task_id = str(local_task['id'])

            _stop_server(proc)
            proc = _start_server(env, peek_port)
            health_after = _run_cli('bridge.py', ['healthcheck', '--json'], env)
            polled = _tool_call(port, mcp_token, 'get_task', {'task_id': local_task_id})
            if polled['id'] != local_task_id:
                raise RuntimeError('local inbox task missing after restart')

            items = _run_cli('local_inbox.py', ['list', '--json'], env)
            shown = _run_cli('local_inbox.py', ['show', local_task_id, '--json'], env)
            export_dir = home / 'exports'
            export_dir.mkdir(mode=0o700)
            os.chmod(export_dir, 0o700)
            export_path = export_dir / f'{local_task_id}.txt'
            exported = _run_cli(
                'local_inbox.py',
                ['export', local_task_id, '--out', str(export_path), '--json'],
                env,
            )
            export_mode = stat.S_IMODE(os.lstat(export_path).st_mode)
            expected_sha = hashlib.sha256(local_text.encode('utf-8')).hexdigest()
            if export_mode != 0o600 or exported['text_sha256'] != expected_sha:
                raise RuntimeError('export permissions or checksum mismatch')
            pruned = _run_cli('local_inbox.py', ['prune', '--json'], env)

            summary = {
                'ok': True,
                'port': port,
                'peek_port': peek_port,
                'protocol_version': init_res['protocolVersion'],
                'tool_count': len(tools),
                'health_before': bool(health_before['ok']),
                'health_after_restart': bool(health_after['ok']),
                'a2a_state': completed_status['state'],
                'local_inbox_total': items['total'],
                'local_inbox_state': shown['state'],
                'local_inbox_replay_identical': replay == receipt,
                'local_inbox_export_mode': oct(export_mode),
                'local_inbox_prune_remaining': pruned['remaining'],
            }
        finally:
            if proc is not None:
                _stop_server(proc)
    cleaned = home_path is not None and not home_path.exists()
    summary['temp_home_cleaned'] = cleaned
    if not cleaned:
        summary['ok'] = False
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='Run the isolated dynamic loopback Muse A2A demo.')
    parser.add_argument('--json', action='store_true', help='Compact JSON output')
    args = parser.parse_args(argv)
    summary = run_demo()
    print(json.dumps(summary, indent=None if args.json else 2))


if __name__ == '__main__':
    main()
