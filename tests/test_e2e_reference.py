"""End-to-end 16-step reference scenario across two isolated bridges."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESERVED_PORTS = frozenset({8788, 18787, 28789})


def _pick_four_ports() -> tuple[int, int, int, int]:
    picked: list[int] = []
    socks: list[socket.socket] = []
    try:
        while len(picked) < 4:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(('127.0.0.1', 0))
            p = int(s.getsockname()[1])
            if p in RESERVED_PORTS or p in picked:
                s.close()
                continue
            picked.append(p)
            socks.append(s)
        return picked[0], picked[1], picked[2], picked[3]
    finally:
        for s in socks:
            s.close()


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(f'.{path.name}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _update_cfg(home: Path, updates: dict[str, object]) -> None:
    cfg_path = home / 'config.json'
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    assert isinstance(cfg, dict)
    cfg.update(updates)
    _write_private(cfg_path, json.dumps(cfg, indent=2) + '\n')


def _bridge_cli(home: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, MUSE_HOME=str(home))
    env.pop('MUSE_LISTEN_HOST', None)
    env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
    return subprocess.run(
        [sys.executable, '-B', str(ROOT / 'bridge.py'), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def _start_bridge(home: Path, peek_port: int, mailbox: str) -> subprocess.Popen[bytes]:
    env = dict(os.environ, MUSE_HOME=str(home))
    env.pop('MUSE_LISTEN_HOST', None)
    env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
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
            raise RuntimeError(err.decode(errors='replace'))
        try:
            conn = http.client.HTTPConnection('127.0.0.1', peek_port, timeout=1)
            try:
                conn.request('GET', f'/peek/{mailbox}')
                resp = conn.getresponse()
                resp.read()
                if resp.status == 200:
                    return proc
            finally:
                conn.close()
        except OSError:
            time.sleep(0.03)
    proc.terminate()
    proc.communicate(timeout=10)
    raise RuntimeError(f'{mailbox} startup timeout')


def _stop_bridge(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate(timeout=10)


def _raw_mcp_rpc(
    port: int,
    token: str,
    method: str,
    params: dict[str, object],
) -> dict[str, object]:
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=6)
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
    try:
        conn.request(
            'POST',
            '/mcp',
            body,
            {
                'Authorization': f'Bearer {token}',
                'Content-Type': 'application/json',
                'MCP-Protocol-Version': '2025-11-25',
                'Accept': 'application/json, text/event-stream',
            },
        )
        resp = conn.getresponse()
        assert resp.status == 200, f'HTTP {resp.status}'
        return dict(json.loads(resp.read())['result'])
    finally:
        conn.close()


def _raw_mcp_tool(
    port: int,
    token: str,
    name: str,
    arguments: dict[str, object],
) -> dict[str, object]:
    res = _raw_mcp_rpc(port, token, 'tools/call', {'name': name, 'arguments': arguments})
    assert not res.get('isError'), res
    content = res['structuredContent']
    assert isinstance(content, dict)
    return content


def _extract_reply_text(task: dict[str, object]) -> str:
    artifacts = task['artifacts']
    assert isinstance(artifacts, list) and artifacts
    first = artifacts[0]
    assert isinstance(first, dict)
    parts = first['parts']
    assert isinstance(parts, list) and parts
    part = parts[0]
    assert isinstance(part, dict)
    return str(part['text'])


class E2EReferenceScenarioTests(unittest.TestCase):
    def test_full_sixteen_step_reference_scenario(self) -> None:
        h_port, h_peek, m_port, m_peek = _pick_four_ports()
        with tempfile.TemporaryDirectory(prefix='muse-a2a-e2e-') as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            home_h = base / 'hermes-home'
            home_m = base / 'muse-home'
            client_state = base / 'muse-client-state'
            peek_state_h = base / 'peek-h' / 'state.json'
            peek_state_m = base / 'peek-m' / 'state.json'
            quarantine = base / 'quarantine'
            quarantine.mkdir(mode=0o700)
            os.chmod(quarantine, 0o700)

            # Parameterized init on both isolated bridges (no manual alias editing!)
            self.assertEqual(
                _bridge_cli(
                    home_h,
                    [
                        'init',
                        '--non-interactive',
                        '--mailbox',
                        'hermes',
                        '--peer',
                        'muse',
                        '--port',
                        str(h_port),
                        '--peek-port',
                        str(h_peek),
                        '--json',
                    ],
                ).returncode,
                0,
            )
            self.assertEqual(
                _bridge_cli(
                    home_m,
                    [
                        'init',
                        '--non-interactive',
                        '--mailbox',
                        'muse',
                        '--peer',
                        'hermes',
                        '--port',
                        str(m_port),
                        '--peek-port',
                        str(m_peek),
                        '--json',
                    ],
                ).returncode,
                0,
            )

            _write_private(
                home_h / 'peer.token',
                (home_m / 'hermes.a2a.token').read_text(encoding='utf-8'),
            )
            _write_private(
                home_m / 'peer.token',
                (home_h / 'muse.a2a.token').read_text(encoding='utf-8'),
            )
            _update_cfg(
                home_h,
                {'peer_url': f'http://127.0.0.1:{m_port}/agents/muse', 'lease_seconds': 1},
            )
            _update_cfg(
                home_m,
                {'peer_url': f'http://127.0.0.1:{h_port}/agents/hermes', 'lease_seconds': 1},
            )

            h_mcp_token = (home_h / 'hermes.mcp.token').read_text(encoding='utf-8').strip()
            m_common = [
                '--endpoint',
                f'http://127.0.0.1:{m_port}/mcp',
                '--token-file',
                str(home_m / 'muse.mcp.token'),
                '--state-dir',
                str(client_state),
                '--json',
            ]

            def m_cli(
                args: list[str],
                *,
                stdin_text: str | None = None,
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, '-B', str(ROOT / 'mcp_client.py'), *args, *m_common],
                    input=stdin_text,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )

            def peek(port: int, mailbox: str, sfile: Path) -> dict[str, object]:
                res = subprocess.run(
                    [
                        sys.executable,
                        '-B',
                        str(ROOT / 'peek_runner.py'),
                        '--url',
                        f'http://127.0.0.1:{port}/peek/{mailbox}',
                        '--state-file',
                        str(sfile),
                        '--json',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                return dict(json.loads(res.stdout))

            proc_h: subprocess.Popen[bytes] | None = None
            proc_m: subprocess.Popen[bytes] | None = None
            try:
                # 1. Start both bridges
                proc_h = _start_bridge(home_h, h_peek, 'hermes')
                proc_m = _start_bridge(home_m, m_peek, 'muse')

                # 2. Verify health
                self.assertEqual(_bridge_cli(home_h, ['healthcheck', '--json']).returncode, 0)
                self.assertEqual(_bridge_cli(home_m, ['healthcheck', '--json']).returncode, 0)

                # 3. Verify MCP tool discovery on both sides
                m_tools = m_cli(['list-tools'])
                self.assertEqual(m_tools.returncode, 0, m_tools.stderr)
                self.assertEqual(json.loads(m_tools.stdout)['tool_count'], 6)
                h_tools = _raw_mcp_rpc(h_port, h_mcp_token, 'tools/list', {})['tools']
                assert isinstance(h_tools, list)
                self.assertEqual(len(h_tools), 6)

                # 4. Initiate synthetic task Muse -> Hermes via official client
                m2h = m_cli(
                    [
                        'send-message',
                        '--to',
                        'hermes',
                        '--idempotency-key',
                        'e2e-m2h-1',
                        '--text-stdin',
                    ],
                    stdin_text='E2E task M->H',
                )
                self.assertEqual(m2h.returncode, 0, m2h.stderr)
                m2h_id = str(json.loads(m2h.stdout)['receipt']['task']['id'])

                # 5. Observe activity on Hermes via peek_runner.py
                pk_h = peek(h_peek, 'hermes', peek_state_h)
                self.assertEqual((pk_h['decision'], pk_h['wake']), ('wake', True))

                # 6. Hermes retrieves and claims via raw MCP consumer
                h_ids = _raw_mcp_tool(h_port, h_mcp_token, 'inbox_list', {})['task_ids']
                assert isinstance(h_ids, list)
                self.assertIn(m2h_id, h_ids)
                h_claim = _raw_mcp_tool(h_port, h_mcp_token, 'inbox_claim', {'task_id': m2h_id})
                # 7. Hermes produces synthetic reply
                _raw_mcp_tool(
                    h_port,
                    h_mcp_token,
                    'inbox_reply',
                    {
                        'task_id': m2h_id,
                        'lease': str(h_claim['lease']),
                        'text': 'E2E reply H->M',
                        'idempotencykey': 'e2e-reply-h-1',
                    },
                )
                # 8. Muse retrieves completed result via mcp_client.py
                m_got = m_cli(['get-task', m2h_id])
                self.assertEqual(m_got.returncode, 0, m_got.stderr)
                m_task = json.loads(m_got.stdout)['task']
                self.assertEqual(m_task['status']['state'], 'TASK_STATE_COMPLETED')
                self.assertEqual(_extract_reply_text(m_task), 'E2E reply H->M')

                # 9. Initiate distinct task Hermes -> Muse via raw MCP
                h2m_receipt = _raw_mcp_tool(
                    h_port,
                    h_mcp_token,
                    'send_message',
                    {
                        'to': 'muse',
                        'text': 'E2E task H->M',
                        'idempotencykey': 'e2e-h2m-1',
                        'effects': 'none',
                    },
                )
                h2m_task = h2m_receipt['task']
                assert isinstance(h2m_task, dict)
                h2m_id = str(h2m_task['id'])

                # 10. Muse peeks, lists, claims, replies via mcp_client.py; Hermes polls
                self.assertEqual(peek(m_peek, 'muse', peek_state_m)['decision'], 'wake')
                self.assertIn(h2m_id, json.loads(m_cli(['inbox-list']).stdout)['task_ids'])
                self.assertEqual(m_cli(['inbox-claim', h2m_id]).returncode, 0)
                self.assertEqual(
                    m_cli(
                        ['inbox-reply', h2m_id, '--text-stdin'],
                        stdin_text='E2E reply M->H',
                    ).returncode,
                    0,
                )
                h_got = _raw_mcp_tool(h_port, h_mcp_token, 'get_task', {'task_id': h2m_id})
                h_status = h_got['status']
                assert isinstance(h_status, dict)
                self.assertEqual(h_status['state'], 'TASK_STATE_COMPLETED')
                self.assertEqual(_extract_reply_text(h_got), 'E2E reply M->H')

                # 11. Recipient temporarily unavailable -> ambiguous exit 9 with message_id
                _stop_bridge(proc_h)
                proc_h = None
                unavail = m_cli(
                    [
                        'send-message',
                        '--to',
                        'hermes',
                        '--idempotency-key',
                        'e2e-down-1',
                        '--text-stdin',
                    ],
                    stdin_text='Sent while down',
                )
                self.assertEqual(unavail.returncode, 9)
                self.assertIn('reconciliation_required', unavail.stderr)
                self.assertIn('message_id', unavail.stderr)
                # Restart Hermes bridge; plain retry stays blocked, --reconcile recovers cleanly
                proc_h = _start_bridge(home_h, h_peek, 'hermes')
                blocked = m_cli(
                    [
                        'send-message',
                        '--to',
                        'hermes',
                        '--idempotency-key',
                        'e2e-down-1',
                        '--text-stdin',
                    ],
                    stdin_text='Sent while down',
                )
                self.assertEqual(blocked.returncode, 9)
                recovered = m_cli(
                    [
                        'send-message',
                        '--to',
                        'hermes',
                        '--idempotency-key',
                        'e2e-down-1',
                        '--text-stdin',
                        '--reconcile',
                    ],
                    stdin_text='Sent while down',
                )
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                down_task = json.loads(recovered.stdout)['receipt']['task']
                down_id = str(down_task['id'])
                inbox_after = _raw_mcp_tool(h_port, h_mcp_token, 'inbox_list', {})
                inbox_ids = inbox_after['task_ids']
                assert isinstance(inbox_ids, list)
                self.assertIn(down_id, inbox_ids)
                down_claim = _raw_mcp_tool(h_port, h_mcp_token, 'inbox_claim', {'task_id': down_id})
                _raw_mcp_tool(
                    h_port,
                    h_mcp_token,
                    'inbox_reply',
                    {
                        'task_id': down_id,
                        'lease': str(down_claim['lease']),
                        'text': 'Recovered after downtime',
                        'idempotencykey': 'e2e-down-reply-1',
                    },
                )
                down_got = m_cli(['get-task', down_id])
                self.assertEqual(down_got.returncode, 0, down_got.stderr)
                self.assertEqual(
                    json.loads(down_got.stdout)['task']['status']['state'],
                    'TASK_STATE_COMPLETED',
                )

                # 12. Bridge restart persistence & 13. Retry safety (completed replay)
                replay_ok = m_cli(
                    [
                        'send-message',
                        '--to',
                        'hermes',
                        '--idempotency-key',
                        'e2e-m2h-1',
                        '--text-stdin',
                    ],
                    stdin_text='E2E task M->H',
                )
                self.assertEqual(replay_ok.returncode, 0)
                self.assertTrue(json.loads(replay_ok.stdout)['replayed_local'])
                # Restart Muse bridge and verify completed task persists
                _stop_bridge(proc_m)
                proc_m = _start_bridge(home_m, m_peek, 'muse')
                self.assertEqual(m_cli(['get-task', m2h_id]).returncode, 0)

                # 14. Incomplete claim recovery (release + expired lease)
                rec_receipt = _raw_mcp_tool(
                    h_port,
                    h_mcp_token,
                    'send_message',
                    {
                        'to': 'muse',
                        'text': 'Recover claim',
                        'idempotencykey': 'e2e-rec-1',
                        'effects': 'none',
                    },
                )
                rec_task = rec_receipt['task']
                assert isinstance(rec_task, dict)
                rec_id = str(rec_task['id'])
                self.assertEqual(m_cli(['inbox-claim', rec_id]).returncode, 0)
                self.assertEqual(m_cli(['inbox-release', rec_id]).returncode, 0)
                self.assertEqual(m_cli(['inbox-claim', rec_id]).returncode, 0)
                time.sleep(1.2)
                expired_reply = m_cli(
                    ['inbox-reply', rec_id, '--text-stdin'],
                    stdin_text='Late reply',
                )
                self.assertEqual(expired_reply.returncode, 7)
                # After expiry, task is back in inbox_list and can be re-claimed & completed
                self.assertIn(rec_id, json.loads(m_cli(['inbox-list']).stdout)['task_ids'])
                self.assertEqual(m_cli(['inbox-claim', rec_id]).returncode, 0)
                self.assertEqual(
                    m_cli(
                        ['inbox-reply', rec_id, '--text-stdin'],
                        stdin_text='Recovered OK',
                    ).returncode,
                    0,
                )

                # 15. Safe disposable credential revocation & replacement on Muse bridge
                old_tok = (home_m / 'muse.mcp.token').read_text(encoding='utf-8').strip()
                rev_res = _bridge_cli(home_m, ['token', 'revoke', 'muse', 'mcp', '--json'])
                self.assertEqual(rev_res.returncode, 0)
                shutil.move(str(home_m / 'muse.mcp.token'), str(quarantine / 'muse.mcp.token.old'))
                add_res = _bridge_cli(home_m, ['token', 'add', 'muse', 'mcp', '--json'])
                self.assertEqual(add_res.returncode, 0)
                # Old token rejected with HTTP 401 (exit 4)
                old_file = quarantine / 'muse.mcp.token.old'
                old_check = subprocess.run(
                    [
                        sys.executable,
                        '-B',
                        str(ROOT / 'mcp_client.py'),
                        'inbox-list',
                        '--endpoint',
                        f'http://127.0.0.1:{m_port}/mcp',
                        '--token-file',
                        str(old_file),
                        '--state-dir',
                        str(client_state),
                        '--json',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(old_check.returncode, 4)
                self.assertNotIn(old_tok, old_check.stderr)
                # New token works immediately
                new_check = m_cli(['inbox-list'])
                self.assertEqual(new_check.returncode, 0, new_check.stderr)
                # Unrelated Hermes bridge still healthy
                self.assertEqual(_bridge_cli(home_h, ['healthcheck', '--json']).returncode, 0)
            finally:
                # 16. Clean shutdown of all ephemeral processes
                _stop_bridge(proc_h)
                _stop_bridge(proc_m)
