"""Real sockets and subprocesses. No external credentials or network needed."""

from __future__ import annotations

import asyncio
import errno
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import bridge
import peer
import probe
from core import Fault, Store
from hook import tick
from peer import outbound, rpc, safe_url


def _free_ports() -> tuple[int, int]:
    reserved = {8788, 18787, 28789}
    picked: list[int] = []
    socks: list[socket.socket] = []
    try:
        while len(picked) < 2:
            s = socket.socket()
            s.bind(('127.0.0.1', 0))
            port = int(s.getsockname()[1])
            if port in reserved or port in picked:
                s.close()
                continue
            picked.append(port)
            socks.append(s)
        return picked[0], picked[1]
    finally:
        for s in socks:
            s.close()


class Hook(unittest.TestCase):
    def test_schedule(self) -> None:
        state: dict[str, object] = {}

        def run(t: int, status: int = 200, text: str = 'a' * 64) -> str:
            return tick(state, t, status, text)[0]

        self.assertEqual([run(0), run(300), run(21600)], ['wake', 'silent', 'wake'])
        self.assertEqual(
            [run(t, 503) for t in (22000, 25600, 26000, 112000)],
            ['silent', 'wake', 'silent', 'wake'],
        )
        self.assertEqual(tick(state, 25600, 503, '')[1], None)
        state2: dict[str, object] = {}
        self.assertEqual(tick(state2, 0, 503, ''), ('silent', None))
        self.assertEqual(tick(state2, 3600, 503, ''), ('wake', 'mailbox unreachable'))
        self.assertEqual(run(112300, 200, 'empty'), 'silent')
        self.assertEqual(run(112600), 'wake')


class UrlAndRedirectSafety(unittest.TestCase):
    def test_safe_url_rejects_bad_inputs(self) -> None:
        self.assertTrue(safe_url('https://example.com/agents/muse'))
        self.assertTrue(safe_url('http://127.0.0.1:9999/agents/muse'))
        self.assertTrue(safe_url('http://[::1]:9999/agents/muse'))
        for bad in (
            'http://example.com/agents/muse',
            'https://user:pass@example.com/a',
            'https://example.com/a#frag',
            'https://example.com/a b',
            'https://example.com/a\n',
            'https://example.com:notaport/a',
            '',
        ):
            self.assertFalse(safe_url(bad), bad)

    def test_rpc_does_not_follow_redirects(self) -> None:
        hit_target = {'count': 0}

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                if self.path == '/redirect':
                    self.send_response(302)
                    self.send_header('Location', '/target')
                    self.end_headers()
                    return
                hit_target['count'] += 1
                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        server = HTTPServer(('127.0.0.1', 0), RedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_address[1])
            cfg: dict[str, object] = {
                'peer_url': f'http://127.0.0.1:{port}/redirect',
                'peer_token': 'synthetic-peer-token',
            }
            with self.assertRaises(Fault):
                asyncio.run(rpc(cfg, 'GetTask', {'id': 't1'}, 'r1'))
            self.assertEqual(hit_target['count'], 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class TokenCrashSafety(unittest.TestCase):
    def test_token_add_unlinks_file_on_db_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            db = Store(home / 'mail.db')
            with (
                mock.patch.object(db, 'tx', side_effect=Fault('db failure')),
                self.assertRaises(Fault),
            ):
                bridge.token(db, 'tester', 'mcp', home=home)
            self.assertFalse((home / 'tester.mcp.token').exists())


class Wire(unittest.TestCase):
    def cli(self, *args: str, expect_ok: bool = True) -> dict[str, object]:
        proc = subprocess.run(
            [sys.executable, '-B', 'bridge.py', *args, '--json'],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if expect_ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        if isinstance(data, dict):
            return data
        return {'items': data}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        os.chmod(home, 0o700)
        self.home = home
        self.env = dict(os.environ, MUSE_HOME=str(home))
        self.port, self.peek = _free_ports()
        self.cli(
            'init',
            '--non-interactive',
            '--port',
            str(self.port),
            '--peek-port',
            str(self.peek),
        )
        self.mcp = (home / 'muse.mcp.token').read_text(encoding='utf-8').strip()
        self.a2a = (home / 'hermes.a2a.token').read_text(encoding='utf-8').strip()
        path = home / 'config.json'
        cfg = json.loads(path.read_text(encoding='utf-8'))
        url = f'http://127.0.0.1:{self.port}'
        cfg.update(
            lease_seconds=1,
            public_url=url,
            peer_url=url + '/agents/muse',
        )
        path.write_text(json.dumps(cfg), encoding='utf-8')
        os.chmod(path, 0o600)
        peer_tok = home / 'peer.token'
        peer_tok.write_text(self.a2a, encoding='utf-8')
        os.chmod(peer_tok, 0o600)
        self.start()

    def start(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, '-B', 'bridge.py', 'serve'],
            env=self.env,
            stderr=subprocess.PIPE,
        )
        self.proc = proc

        def cleanup() -> None:
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)

        self.addCleanup(cleanup)
        for _ in range(150):
            if proc.poll() is not None:
                err = proc.stderr.read().decode() if proc.stderr is not None else ''
                self.fail(err)
            try:
                self.http('/peek/muse')
                return
            except OSError:
                time.sleep(0.03)
        self.fail('startup timeout')

    def http(
        self,
        path: str,
        body: dict[str, object] | None = None,
        token: str | None = None,
        drop: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes, str | None]:
        port = self.peek if path.startswith('/peek') else self.port
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=6)
        headers: dict[str, str] = dict(extra_headers) if extra_headers else {}
        try:
            if token:
                headers['Authorization'] = 'Bearer ' + token
            headers.update(
                {
                    'Content-Type': 'application/json',
                    'MCP-Protocol-Version': '2025-11-25',
                    'Accept': 'application/json, text/event-stream',
                }
            )
            conn.request(
                'POST' if body is not None else 'GET',
                path,
                json.dumps(body) if body is not None else None,
                headers,
            )
            if drop:
                assert conn.sock is not None
                conn.sock.shutdown(socket.SHUT_WR)
                return 0, b'', None
            res = conn.getresponse()
            raw = res.read()
            return res.status, raw, res.getheader('ETag')
        finally:
            conn.close()

    def rpc(
        self,
        method: str,
        params: dict[str, object],
        peer: bool = False,
        drop: bool = False,
    ) -> dict[str, object]:
        body: dict[str, object] = {'jsonrpc': '2.0', 'method': method, 'params': params, 'id': 1}
        res = self.http(
            '/agents/muse' if peer else '/mcp',
            body,
            self.a2a if peer else self.mcp,
            drop,
        )
        if drop:
            return {}
        self.assertEqual(res[0], 200)
        payload = json.loads(res[1])
        assert isinstance(payload, dict)
        result = payload['result']
        assert isinstance(result, dict)
        return result

    def tool(
        self,
        name: str,
        arguments: dict[str, object] | None = None,
        *,
        drop: bool = False,
    ) -> dict[str, object]:
        result = self.rpc('tools/call', {'name': name, 'arguments': arguments or {}}, drop=drop)
        if drop:
            return {}
        self.assertFalse(result.get('isError'), result)
        content = result['structuredContent']
        assert isinstance(content, dict)
        return content

    def send(self) -> str:
        res = self.rpc(
            'SendMessage',
            {
                'message': {
                    'role': 'ROLE_USER',
                    'messageId': 'demo',
                    'parts': [{'text': 'Prepare a draft'}],
                },
                'configuration': {'returnImmediately': True},
            },
            True,
        )
        task = res['task']
        assert isinstance(task, dict)
        return str(task['id'])

    def test_muse_raw(self) -> None:
        result = self.rpc(
            'initialize',
            {
                'protocolVersion': '2025-11-25',
                'capabilities': {},
                'clientInfo': {'name': 'test', 'version': '0.2.0rc3'},
            },
        )
        self.assertEqual(result['protocolVersion'], '2025-11-25')
        self.assertEqual(
            self.http(
                '/mcp',
                {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                self.mcp,
            )[0],
            202,
        )
        tools = self.rpc('tools/list', {})['tools']
        assert isinstance(tools, list)
        self.assertEqual(len(tools), 6)
        self.assertEqual(self.tool('inbox_list')['task_ids'], [])
        self.assertEqual(self.http('/mcp', {'id': 1}, self.a2a)[0], 403)
        self.cli('token', 'revoke', 'muse', 'mcp')
        self.assertEqual(self.http('/mcp', {'id': 1}, self.mcp)[0], 401)

    def test_restart_pending(self) -> None:
        tid = self.send()
        self.proc.kill()
        self.proc.wait()
        self.start()
        self.assertEqual(self.tool('inbox_list')['task_ids'], [tid])
        lease = str(self.tool('inbox_claim', {'task_id': tid})['lease'])
        args: dict[str, object] = {
            'lease': lease,
            'task_id': tid,
            'text': 'Draft only',
            'idempotencykey': 'reply1',
        }
        self.assertEqual(self.tool('inbox_reply', args), self.tool('inbox_reply', args))
        result = self.rpc('GetTask', {'id': tid}, True)
        status = result['status']
        artifacts = result['artifacts']
        assert isinstance(status, dict) and isinstance(artifacts, list)
        self.assertEqual(status['state'], 'TASK_STATE_COMPLETED')
        first_art = artifacts[0]
        assert isinstance(first_art, dict)
        parts = first_art['parts']
        assert isinstance(parts, list)
        self.assertEqual(parts[0]['text'], 'Draft only')

    def test_disconnect(self) -> None:
        tid = self.send()
        self.tool('inbox_claim', {'task_id': tid}, drop=True)
        for _ in range(20):
            if not self.tool('inbox_list')['task_ids']:
                break
            time.sleep(0.02)
        else:
            self.fail('claim never committed')
        time.sleep(1.1)
        self.assertEqual(self.tool('inbox_list')['task_ids'], [tid])

    def test_loopback(self) -> None:
        args: dict[str, object] = {
            'to': 'hermes',
            'text': 'Demo Studio',
            'subject': {'type': 'company'},
            'idempotencykey': 'demo1',
        }
        result = self.tool('send_message', args)
        self.assertEqual(result, self.tool('send_message', args))
        task = result['task']
        assert isinstance(task, dict)
        tid = str(task['id'])
        status, value, tag = self.http('/peek/muse')
        self.assertEqual((status, len(value)), (200, 64))
        assert tag is not None
        self.assertEqual(self.http('/peek/muse', extra_headers={'If-None-Match': tag})[0], 304)
        self.assertEqual(self.tool('get_task', {'task_id': tid})['id'], tid)
        legacy = self.rpc('tasks/get', {'id': tid}, True)
        legacy_status = legacy['status']
        assert isinstance(legacy_status, dict)
        self.assertEqual(legacy_status['state'], 'submitted')
        self.assertTrue(self.cli('doctor')['wal'])

    def test_legacy_and_validation_edges(self) -> None:
        card = json.loads(self.http('/agents/muse/.well-known/agent-card.json')[1])
        self.assertEqual(card['supportedInterfaces'][0]['protocolBinding'], 'JSONRPC')
        task = self.rpc(
            'message/send',
            {
                'message': {
                    'role': 'user',
                    'kind': 'message',
                    'messageId': 'abc',
                    'parts': [{'kind': 'text', 'text': 'test'}],
                }
            },
            True,
        )
        tid = str(task['id'])
        lease = str(self.tool('inbox_claim', {'task_id': tid})['lease'])
        self.assertTrue(self.tool('inbox_release', {'task_id': tid, 'lease': lease})['released'])

        # Invalid historyLength rejected with JSON-RPC -32602
        status, raw, _ = self.http(
            '/agents/muse',
            {
                'jsonrpc': '2.0',
                'method': 'GetTask',
                'params': {'id': tid, 'historyLength': -1},
                'id': 2,
            },
            self.a2a,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['error']['code'], -32602)

        # Oversized POST body rejected with HTTP 413
        status_413, _, _ = self.http(
            '/mcp',
            {'jsonrpc': '2.0', 'method': 'ping', 'params': {'pad': 'x' * 140000}, 'id': 3},
            self.mcp,
        )
        self.assertEqual(status_413, 413)

        # Control character in idempotencykey rejected
        err_res = self.rpc(
            'tools/call',
            {
                'name': 'send_message',
                'arguments': {'to': 'hermes', 'text': 'hi', 'idempotencykey': 'bad\nkey'},
            },
        )
        self.assertTrue(err_res.get('isError'))

    def test_manual_probe_claim_reply_pong_flow(self) -> None:
        submit = subprocess.run(
            [sys.executable, '-B', 'probe.py'],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(submit.returncode, 0, submit.stderr)
        tid = str(json.loads(submit.stdout)['id'])
        status, marker, _ = self.http('/peek/muse')
        self.assertEqual((status, len(marker)), (200, 64))
        lease = str(self.tool('inbox_claim', {'task_id': tid})['lease'])
        self.tool(
            'inbox_reply',
            {'task_id': tid, 'lease': lease, 'text': 'PONG', 'idempotencykey': 'pong-manual-1'},
        )
        get_proc = subprocess.run(
            [sys.executable, '-B', 'probe.py', '--get', tid],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(get_proc.returncode, 0, get_proc.stderr)
        result = json.loads(get_proc.stdout)
        self.assertEqual(result['status'], 'TASK_STATE_COMPLETED')
        self.assertTrue(result['pong'])
        self.assertEqual(self.http('/peek/muse')[:2], (200, b'empty'))

    def test_doctor_non_mutating_on_missing_db(self) -> None:
        port, peek_port = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            cfg = {
                'public_url': f'http://127.0.0.1:{port}',
                'port': port,
                'peek_port': peek_port,
                'cloudflare': False,
                'mailbox': 'muse',
                'secret': 'b' * 64,
                'peer': 'hermes',
                'peer_url': '',
                'lease_seconds': 600,
                'max_expiries': 5,
                'retention_days': 7,
            }
            cfg_path = home / 'config.json'
            cfg_path.write_text(json.dumps(cfg), encoding='utf-8')
            os.chmod(cfg_path, 0o600)
            proc = subprocess.run(
                [sys.executable, '-B', 'bridge.py', 'doctor', '--json'],
                env=dict(os.environ, MUSE_HOME=str(home)),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertEqual(data['integrity'], 'missing')
            self.assertFalse((home / 'mail.db').exists())


class CliHardeningRegressions(unittest.TestCase):
    def test_rejects_placeholder_and_malformed_secret_before_binding(self) -> None:
        bad_secrets = (
            'REPLACE_WITH_64_HEX_CHARS_GENERATED_BY_BRIDGE_INIT',
            'a' * 63,
            'A' * 64,
            'z' * 64,
            '',
        )
        for bad_secret in bad_secrets:
            port, peek_port = _free_ports()
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                os.chmod(home, 0o700)
                cfg = {
                    'public_url': f'http://127.0.0.1:{port}',
                    'port': port,
                    'peek_port': peek_port,
                    'cloudflare': False,
                    'mailbox': 'muse',
                    'secret': bad_secret,
                    'peer': 'hermes',
                    'peer_url': '',
                    'lease_seconds': 600,
                    'max_expiries': 5,
                    'retention_days': 7,
                }
                cfg_path = home / 'config.json'
                cfg_path.write_text(json.dumps(cfg), encoding='utf-8')
                os.chmod(cfg_path, 0o600)
                env = dict(os.environ, MUSE_HOME=str(home))
                for cmd in ('doctor', 'serve'):
                    proc = subprocess.run(
                        [sys.executable, '-B', 'bridge.py', cmd, '--json'],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 1, cmd)
                    self.assertIn('64 lowercase hex', proc.stderr)
                    self.assertNotIn('Traceback', proc.stderr)
                # Confirm neither listener was ever bound
                for candidate in (port, peek_port):
                    with socket.socket() as probe_sock:
                        self.assertNotEqual(probe_sock.connect_ex(('127.0.0.1', candidate)), 0)

    def test_serve_bind_conflict_reports_clean_error_and_leaves_other_port_closed(self) -> None:
        port, peek_port = _free_ports()
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as blocker:
            blocker.bind(('127.0.0.1', port))
            blocker.listen(1)
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            env = dict(os.environ, MUSE_HOME=str(home))
            init = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    'bridge.py',
                    'init',
                    '--non-interactive',
                    '--port',
                    str(port),
                    '--peek-port',
                    str(peek_port),
                    '--json',
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            proc = subprocess.run(
                [sys.executable, '-B', 'bridge.py', 'serve'],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            err = json.loads(proc.stderr)
            self.assertIn(f'Cannot bind listener on 127.0.0.1:{port}', str(err['error']))
            self.assertNotIn('Traceback', proc.stderr)
            with socket.socket() as check_peek:
                self.assertNotEqual(check_peek.connect_ex(('127.0.0.1', peek_port)), 0)

    def test_probe_handles_missing_config_and_token_cleanly(self) -> None:
        port, peek_port = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            env = dict(os.environ, MUSE_HOME=str(home))
            missing_cfg = subprocess.run(
                [sys.executable, '-B', 'probe.py'],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(missing_cfg.returncode, 0)
            self.assertIn('Missing config.json', missing_cfg.stderr)
            self.assertNotIn('Traceback', missing_cfg.stderr)

            init = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    'bridge.py',
                    'init',
                    '--non-interactive',
                    '--port',
                    str(port),
                    '--peek-port',
                    str(peek_port),
                    '--json',
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            tok_path = home / 'hermes.a2a.token'
            tok_path.unlink()
            missing_tok = subprocess.run(
                [sys.executable, '-B', 'probe.py'],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(missing_tok.returncode, 0)
            self.assertIn('Missing hermes.a2a.token', missing_tok.stderr)
            self.assertNotIn('Traceback', missing_tok.stderr)

            tok_path.write_text('   \n', encoding='utf-8')
            os.chmod(tok_path, 0o600)
            empty_tok = subprocess.run(
                [sys.executable, '-B', 'probe.py'],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(empty_tok.returncode, 0)
            self.assertIn('Missing or empty hermes.a2a.token', empty_tok.stderr)
            self.assertNotIn('Traceback', empty_tok.stderr)


class OutgoingUnconfirmedRetention(unittest.TestCase):
    def test_unconfirmed_guard_survives_retention_and_restart_without_resend(self) -> None:
        reserved = {8788, 18787, 28789}
        sent_requests: list[dict[str, str]] = []
        fail_keys: set[str] = {'idem-unconfirmed'}
        lock = threading.Lock()

        class PeerHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get('Content-Length', '0'))
                payload = json.loads(self.rfile.read(length))
                rid = str(payload.get('id', ''))
                params = payload.get('params', {})
                msg = params.get('message', {}) if isinstance(params, dict) else {}
                meta = msg.get('metadata', {}) if isinstance(msg, dict) else {}
                idem = str(meta.get('idempotencykey', '')) if isinstance(meta, dict) else ''
                mid = str(msg.get('messageId', '')) if isinstance(msg, dict) else ''
                with lock:
                    sent_requests.append({'idem': idem, 'mid': mid})
                    should_fail = idem in fail_keys
                if should_fail:
                    self.send_response(503)
                    self.end_headers()
                    return
                body = json.dumps(
                    {
                        'jsonrpc': '2.0',
                        'id': rid,
                        'result': {
                            'task': {
                                'id': f'remote-{idem}',
                                'status': {'state': 'TASK_STATE_SUBMITTED'},
                            }
                        },
                    }
                ).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        server = HTTPServer(('127.0.0.1', 0), PeerHandler)
        while int(server.server_address[1]) in reserved:
            server.server_close()
            server = HTTPServer(('127.0.0.1', 0), PeerHandler)
        peer_port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        port, peek_port = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            env = dict(os.environ, MUSE_HOME=str(home))
            init = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    'bridge.py',
                    'init',
                    '--non-interactive',
                    '--port',
                    str(port),
                    '--peek-port',
                    str(peek_port),
                    '--json',
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            cfg_path = home / 'config.json'
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            cfg['peer_url'] = f'http://127.0.0.1:{peer_port}/agents/peer'
            cfg_path.write_text(json.dumps(cfg), encoding='utf-8')
            os.chmod(cfg_path, 0o600)
            peer_tok_path = home / 'peer.token'
            peer_tok_path.write_text('synthetic-peer-token', encoding='utf-8')
            os.chmod(peer_tok_path, 0o600)
            cfg['peer_token'] = 'synthetic-peer-token'

            now = 1_700_000_000.0
            db_path = home / 'mail.db'
            db = Store(db_path, days=7, clock=lambda: now)

            secret_body = 'SYNTHETIC-UNCONFIRMED-BODY-NO-STORE'
            args_unconfirmed: dict[str, object] = {
                'to': 'hermes',
                'text': secret_body,
                'idempotencykey': 'idem-unconfirmed',
            }
            args_completed: dict[str, object] = {
                'to': 'hermes',
                'text': 'SYNTHETIC-COMPLETED-BODY',
                'idempotencykey': 'idem-completed',
            }

            with self.assertRaises(Fault):
                asyncio.run(outbound(db, cfg, 'muse', args_unconfirmed))
            self.assertEqual(len(sent_requests), 1)
            mid_initial = sent_requests[0]['mid']

            completed = asyncio.run(outbound(db, cfg, 'muse', args_completed))
            task_obj = completed['task']
            assert isinstance(task_obj, dict)
            self.assertEqual(task_obj['id'], 'remote-idem-completed')
            self.assertEqual(len(sent_requests), 2)

            # Confirm unconfirmed body text is never stored in outgoing or mail.db files
            with db.read_tx() as conn:
                out_rows = conn.execute('SELECT * FROM outgoing').fetchall()
                dest_rows = conn.execute('SELECT * FROM outgoing_dest').fetchall()
            self.assertNotIn(secret_body, json.dumps([dict(r) for r in out_rows]))
            self.assertNotIn(secret_body, json.dumps([dict(r) for r in dest_rows]))
            for candidate in (db_path, home / 'mail.db-wal'):
                if candidate.exists():
                    self.assertNotIn(secret_body.encode('utf-8'), candidate.read_bytes())

            # Advance past 7-day retention and run cleanup
            now += 8 * 86400
            with db.tx():
                pass
            with db.read_tx() as conn:
                remaining = conn.execute('SELECT idem, mid, result FROM outgoing').fetchall()
                remaining_dest = conn.execute('SELECT idem FROM outgoing_dest').fetchall()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]['idem'], 'idem-unconfirmed')
            self.assertEqual(remaining[0]['mid'], mid_initial)
            self.assertIsNone(remaining[0]['result'])
            self.assertEqual([r['idem'] for r in remaining_dest], ['idem-unconfirmed'])

            # Simulate restart and verify doctor still reports unconfirmed == 1
            del db
            restarted_db = Store(db_path, days=7, clock=lambda: now)
            doctor = subprocess.run(
                [sys.executable, '-B', 'bridge.py', 'doctor', '--json'],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(doctor.returncode, 0, doctor.stderr)
            doc_data = json.loads(doctor.stdout)
            self.assertEqual(doc_data['integrity'], 'ok')
            self.assertTrue(doc_data['wal'])
            self.assertEqual(doc_data['unconfirmed'], 1)

            # Peer is now healthy; retry must still be refused with zero fresh network sends
            with lock:
                fail_keys.clear()
                before = len(sent_requests)
            with self.assertRaises(Fault) as retry_ctx:
                asyncio.run(outbound(restarted_db, cfg, 'muse', args_unconfirmed))
            self.assertEqual(
                str(retry_ctx.exception),
                'Delivery unconfirmed. Reconcile with peer using messageId ' + mid_initial,
            )
            self.assertEqual(len(sent_requests), before)

            with self.assertRaises(Fault) as conflict_ctx:
                asyncio.run(
                    outbound(restarted_db, cfg, 'muse', {**args_unconfirmed, 'text': 'modified'})
                )
            self.assertIn('Idempotency conflict', str(conflict_ctx.exception))
            self.assertEqual(len(sent_requests), before)

            doctor_after = subprocess.run(
                [sys.executable, '-B', 'bridge.py', 'doctor', '--json'],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(doctor_after.returncode, 0, doctor_after.stderr)
            self.assertEqual(json.loads(doctor_after.stdout)['unconfirmed'], 1)

            # Ordinary completed outgoing retention still works after restart
            args_completed_2: dict[str, object] = {
                'to': 'hermes',
                'text': 'SYNTHETIC-COMPLETED-BODY-2',
                'idempotencykey': 'idem-completed-2',
            }
            completed_2 = asyncio.run(outbound(restarted_db, cfg, 'muse', args_completed_2))
            task_2 = completed_2['task']
            assert isinstance(task_2, dict)
            self.assertEqual(task_2['id'], 'remote-idem-completed-2')
            now += 8 * 86400
            with restarted_db.tx():
                pass
            with restarted_db.read_tx() as conn:
                after_rows = conn.execute('SELECT idem, mid, result FROM outgoing').fetchall()
            self.assertEqual(len(after_rows), 1)
            self.assertEqual(after_rows[0]['idem'], 'idem-unconfirmed')
            self.assertEqual(after_rows[0]['mid'], mid_initial)
            self.assertIsNone(after_rows[0]['result'])
            final_info = Store(db_path, days=7, clock=lambda: now, initialize=False).inspect()
            self.assertEqual(final_info['unconfirmed'], 1)


class OutgoingPreacceptanceRejection(unittest.TestCase):
    def _start_peer(
        self,
        responder: dict[str, tuple[int, bytes, float]],
    ) -> tuple[str, list[dict[str, str]]]:
        reserved = {8788, 18787, 28789}
        requests_seen: list[dict[str, str]] = []
        lock = threading.Lock()

        class FakePeer(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get('Content-Length', '0'))
                payload = json.loads(self.rfile.read(length))
                rid = str(payload.get('id', ''))
                params = payload.get('params', {})
                msg = params.get('message', {}) if isinstance(params, dict) else {}
                meta = msg.get('metadata', {}) if isinstance(msg, dict) else {}
                idem = str(meta.get('idempotencykey', '')) if isinstance(meta, dict) else ''
                mid = str(msg.get('messageId', '')) if isinstance(msg, dict) else ''
                with lock:
                    requests_seen.append({'idem': idem, 'mid': mid, 'rid': rid})
                    spec = responder.get(idem)
                if spec is None:
                    body = json.dumps(
                        {
                            'jsonrpc': '2.0',
                            'id': rid,
                            'result': {
                                'task': {
                                    'id': f'remote-{idem}',
                                    'status': {'state': 'TASK_STATE_SUBMITTED'},
                                }
                            },
                        }
                    ).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                status, raw_body, delay = spec
                if delay > 0:
                    time.sleep(delay)
                try:
                    if b'__RID__' in raw_body:
                        raw_body = raw_body.replace(b'__RID__', rid.encode('utf-8'))
                    self.send_response(status)
                    if status == 302:
                        self.send_header('Location', '/other')
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(raw_body)))
                    self.end_headers()
                    if raw_body:
                        self.wfile.write(raw_body)
                except OSError:
                    pass

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        class _Server(ThreadingHTTPServer):
            daemon_threads = True

        server = _Server(('127.0.0.1', 0), FakePeer)
        while int(server.server_address[1]) in reserved:
            server.server_close()
            server = _Server(('127.0.0.1', 0), FakePeer)
        peer_port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{peer_port}/agents/peer', requests_seen

    def test_definitive_preacceptance_rejections_release_for_deliberate_same_key_retry(
        self,
    ) -> None:
        cases: list[tuple[str, tuple[int, bytes, float]]] = [
            ('rej-http-401', (401, b'', 0.0)),
            ('rej-http-403', (403, b'', 0.0)),
            (
                'rej-rpc-32600',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":-32600,"message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'rej-rpc-32601',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":-32601,"message":"No"}}',
                    0.0,
                ),
            ),
            (
                'rej-rpc-32602',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":-32602,"message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'rej-rpc-32602-data',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":'
                    b'{"code":-32602,"message":"Bad","data":{"field":"text"}}}',
                    0.0,
                ),
            ),
        ]
        responder = dict(cases)
        peer_url, seen = self._start_peer(responder)
        cfg: dict[str, object] = {
            'peer': 'hermes',
            'peer_url': peer_url,
            'peer_token': 'synthetic-peer-token',
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp).resolve() / 'mail.db'
            db = Store(db_path, days=7)
            for idem, _spec in cases:
                before = len(seen)
                args: dict[str, object] = {
                    'to': 'hermes',
                    'text': f'synthetic-{idem}',
                    'idempotencykey': idem,
                }
                with self.assertRaises(Fault) as ctx:
                    asyncio.run(outbound(db, cfg, 'muse', args))
                self.assertIn('rejected request', str(ctx.exception))
                self.assertEqual(len(seen), before + 1)
                with db.read_tx() as conn:
                    self.assertEqual(
                        conn.execute(
                            'SELECT COUNT(*) FROM outgoing WHERE idem=?', (idem,)
                        ).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        conn.execute(
                            'SELECT COUNT(*) FROM outgoing_dest WHERE idem=?', (idem,)
                        ).fetchone()[0],
                        0,
                    )
                self.assertEqual(Store(db_path, initialize=False).inspect()['unconfirmed'], 0)

                # Deliberate retry under the same key succeeds once peer accepts
                responder.pop(idem)
                receipt = asyncio.run(outbound(db, cfg, 'muse', args))
                task = receipt['task']
                assert isinstance(task, dict)
                self.assertEqual(task['id'], f'remote-{idem}')
                self.assertEqual(len(seen), before + 2)

                # Subsequent identical retry returns cached receipt with zero network calls
                cached = asyncio.run(outbound(db, cfg, 'muse', args))
                self.assertEqual(cached, receipt)
                self.assertEqual(len(seen), before + 2)

    def test_ambiguous_malformed_mismatched_timeout_and_5xx_preserve_unconfirmed_guard(
        self,
    ) -> None:
        cases: list[tuple[str, tuple[int, bytes, float]]] = [
            ('amb-500', (500, b'', 0.0)),
            ('amb-502', (502, b'', 0.0)),
            ('amb-503', (503, b'', 0.0)),
            ('amb-400', (400, b'', 0.0)),
            ('amb-404', (404, b'', 0.0)),
            ('amb-429', (429, b'', 0.0)),
            ('amb-302', (302, b'', 0.0)),
            ('amb-timeout', (200, b'{"jsonrpc":"2.0","id":"__RID__","result":{}}', 0.4)),
            ('amb-non-json', (200, b'not-json', 0.0)),
            (
                'amb-wrong-id',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"wrong-id","error":{"code":-32602,"message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'amb-null-id',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":null,"error":{"code":-32602,"message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'amb-missing-id',
                (200, b'{"jsonrpc":"2.0","error":{"code":-32602,"message":"Bad"}}', 0.0),
            ),
            (
                'amb-missing-jsonrpc',
                (200, b'{"id":"__RID__","error":{"code":-32602,"message":"Bad"}}', 0.0),
            ),
            (
                'amb-wrong-jsonrpc',
                (
                    200,
                    b'{"jsonrpc":"1.0","id":"__RID__","error":{"code":-32602,"message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'amb-dual-result-error',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","result":{},'
                    b'"error":{"code":-32602,"message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'amb-extra-top-key',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","extra":1,'
                    b'"error":{"code":-32602,"message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'amb-str-code',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":"-32602","message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'amb-bool-code',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":true,"message":"Bad"}}',
                    0.0,
                ),
            ),
            (
                'amb-empty-msg',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":-32602,"message":"  "}}',
                    0.0,
                ),
            ),
            (
                'amb-extra-err-key',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":'
                    b'{"code":-32602,"message":"Bad","extra":true}}',
                    0.0,
                ),
            ),
            (
                'amb-rpc-32603',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":-32603,"message":"Err"}}',
                    0.0,
                ),
            ),
            (
                'amb-rpc-32700',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":-32700,"message":"Parse"}}',
                    0.0,
                ),
            ),
            (
                'amb-rpc-32000',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":-32000,"message":"Server"}}',
                    0.0,
                ),
            ),
            (
                'amb-rpc-32001',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":-32001,"message":"Missing"}}',
                    0.0,
                ),
            ),
            (
                'amb-rpc-500',
                (
                    200,
                    b'{"jsonrpc":"2.0","id":"__RID__","error":{"code":500,"message":"Custom"}}',
                    0.0,
                ),
            ),
        ]
        responder = dict(cases)
        peer_url, seen = self._start_peer(responder)
        cfg: dict[str, object] = {
            'peer': 'hermes',
            'peer_url': peer_url,
            'peer_token': 'synthetic-peer-token',
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp).resolve() / 'mail.db'
            db = Store(db_path, days=7)
            for idem, _spec in cases:
                before = len(seen)
                args: dict[str, object] = {
                    'to': 'hermes',
                    'text': f'synthetic-{idem}',
                    'idempotencykey': idem,
                }
                timeout = 0.15 if idem == 'amb-timeout' else peer.RPC_TIMEOUT
                with mock.patch.object(peer, 'RPC_TIMEOUT', timeout):
                    with self.assertRaises(Fault) as ctx:
                        asyncio.run(outbound(db, cfg, 'muse', args))
                mid = seen[-1]['mid']
                self.assertEqual(
                    str(ctx.exception),
                    'Peer unavailable or invalid response. Check peer before retry. '
                    f'Reconcile with peer using messageId {mid}',
                    idem,
                )
                self.assertEqual(len(seen), before + 1, idem)
                with db.read_tx() as conn:
                    row = conn.execute(
                        'SELECT mid, result FROM outgoing WHERE idem=?', (idem,)
                    ).fetchone()
                self.assertIsNotNone(row, idem)
                assert row is not None
                self.assertEqual(row['mid'], mid, idem)
                self.assertIsNone(row['result'], idem)

                # Flip peer to healthy; retry must stay blocked with zero fresh network sends
                responder.pop(idem)
                with self.assertRaises(Fault) as retry_ctx:
                    asyncio.run(outbound(db, cfg, 'muse', args))
                self.assertEqual(
                    str(retry_ctx.exception),
                    'Delivery unconfirmed. Reconcile with peer using messageId ' + mid,
                    idem,
                )
                self.assertEqual(len(seen), before + 1, idem)

            self.assertEqual(Store(db_path, initialize=False).inspect()['unconfirmed'], len(cases))


def _ipv6_available() -> bool:
    """Narrow capability probe: can we open AF_INET6 and bind ::1?

    Closes its socket on every path, including failure, so it never leaks
    a descriptor and never masks a real error beyond reporting unavailability.
    """
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(('::1', 0))
        return True
    except OSError as e:
        if e.errno in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL):
            return False
        raise


def _free_ports_v6() -> tuple[int, int]:
    reserved = {8788, 18787, 28789}
    picked: list[int] = []
    socks: list[socket.socket] = []
    try:
        while len(picked) < 2:
            s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            try:
                s.bind(('::1', 0))
            except Exception:
                s.close()
                raise
            port = int(s.getsockname()[1])
            if port in reserved or port in picked:
                s.close()
                continue
            picked.append(port)
            socks.append(s)
        return picked[0], picked[1]
    finally:
        for s in socks:
            s.close()


class LoopbackIPv6AndExternalGuardTests(unittest.TestCase):
    def _wait_ready(self, host: str, peek_port: int, proc: subprocess.Popen[bytes]) -> None:
        for _ in range(150):
            if proc.poll() is not None:
                err = proc.stderr.read().decode() if proc.stderr is not None else ''
                self.fail(err)
            conn = http.client.HTTPConnection(host, peek_port, timeout=1)
            try:
                conn.request('GET', '/peek/muse')
                resp = conn.getresponse()
                resp.read()
                if resp.status == 200:
                    return
            except OSError:
                time.sleep(0.03)
            finally:
                conn.close()
        self.fail('startup timeout')

    def _start_bridge(self, env: dict[str, str], host: str, peek_port: int) -> None:
        proc = subprocess.Popen(
            [sys.executable, '-B', 'bridge.py', 'serve'],
            env=env,
            stderr=subprocess.PIPE,
        )

        def cleanup() -> None:
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)

        self.addCleanup(cleanup)
        self._wait_ready(host, peek_port, proc)

    @unittest.skipUnless(_ipv6_available(), 'IPv6 family or ::1 unavailable')
    def test_ipv6_loopback_serve_healthcheck_probe_and_wildcard_mapping(self) -> None:
        port, peek_port = _free_ports_v6()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            env_v6 = dict(os.environ, MUSE_HOME=str(home), MUSE_LISTEN_HOST='::1')
            init = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    'bridge.py',
                    'init',
                    '--non-interactive',
                    '--port',
                    str(port),
                    '--peek-port',
                    str(peek_port),
                    '--json',
                ],
                env=env_v6,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            cfg = json.loads((home / 'config.json').read_text(encoding='utf-8'))
            self.assertEqual(cfg['public_url'], f'http://[::1]:{port}')
            self._start_bridge(env_v6, '::1', peek_port)

            for listen_env in ('::1', '::'):
                hc = subprocess.run(
                    [sys.executable, '-B', 'bridge.py', 'healthcheck', '--json'],
                    env=dict(env_v6, MUSE_LISTEN_HOST=listen_env),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(hc.returncode, 0, hc.stderr or hc.stdout)
                self.assertTrue(json.loads(hc.stdout)['ok'])

            submit = subprocess.run(
                [sys.executable, '-B', 'probe.py'],
                env=dict(env_v6, MUSE_LISTEN_HOST='::1', HTTP_PROXY='http://127.0.0.1:1'),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(submit.returncode, 0, submit.stderr)
            tid = str(json.loads(submit.stdout)['id'])

            get_proc = subprocess.run(
                [sys.executable, '-B', 'probe.py', '--get', tid],
                env=dict(env_v6, MUSE_LISTEN_HOST='::'),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(get_proc.returncode, 0, get_proc.stderr)
            polled = json.loads(get_proc.stdout)
            self.assertEqual(polled['id'], tid)
            self.assertEqual(polled['status'], 'TASK_STATE_SUBMITTED')

    def test_wildcard_ipv4_maps_to_loopback_for_healthcheck_and_probe(self) -> None:
        port, peek_port = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            env_v4 = dict(os.environ, MUSE_HOME=str(home), MUSE_LISTEN_HOST='127.0.0.1')
            init = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    'bridge.py',
                    'init',
                    '--non-interactive',
                    '--port',
                    str(port),
                    '--peek-port',
                    str(peek_port),
                    '--json',
                ],
                env=env_v4,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            self._start_bridge(env_v4, '127.0.0.1', peek_port)

            env_wild = dict(env_v4, MUSE_LISTEN_HOST='0.0.0.0')
            hc = subprocess.run(
                [sys.executable, '-B', 'bridge.py', 'healthcheck', '--json'],
                env=env_wild,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(hc.returncode, 0, hc.stderr or hc.stdout)
            self.assertTrue(json.loads(hc.stdout)['ok'])

            submit = subprocess.run(
                [sys.executable, '-B', 'probe.py'],
                env=env_wild,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(submit.returncode, 0, submit.stderr)
            self.assertEqual(json.loads(submit.stdout)['status'], 'TASK_STATE_SUBMITTED')

    def test_healthcheck_and_probe_reject_external_hosts_without_sending_credentials(self) -> None:
        port, peek_port = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            env = dict(os.environ, MUSE_HOME=str(home))
            init = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    'bridge.py',
                    'init',
                    '--non-interactive',
                    '--port',
                    str(port),
                    '--peek-port',
                    str(peek_port),
                    '--json',
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            cfg = json.loads((home / 'config.json').read_text(encoding='utf-8'))

            for bad_host in ('example.invalid', '192.0.2.10', '127.0.0.1@example.invalid'):
                bad_env = dict(env, MUSE_LISTEN_HOST=bad_host)
                for cmd in (['bridge.py', 'healthcheck', '--json'], ['probe.py']):
                    proc = subprocess.run(
                        [sys.executable, '-B', *cmd],
                        env=bad_env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0, (bad_host, cmd))
                    self.assertIn('Unsupported MUSE_LISTEN_HOST', proc.stderr)
                    self.assertNotIn('Traceback', proc.stderr)

                with mock.patch('http.client.HTTPConnection') as mock_conn:
                    with self.assertRaises(Fault):
                        bridge.healthcheck(cfg, env={'MUSE_LISTEN_HOST': bad_host})
                    with (
                        mock.patch.dict(os.environ, bad_env, clear=False),
                        self.assertRaises(SystemExit),
                    ):
                        probe.main([])
                    mock_conn.assert_not_called()
