"""Acceptance tests for the optional lightweight stdlib MCP client (mcp_client.py)."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import mcp_client
from mcp_client import (
    ALLOWED_TOOLS,
    EXIT_AMBIGUOUS,
    EXIT_AUTH,
    EXIT_CONFIG,
    EXIT_CONFLICT,
    EXIT_OK,
    EXIT_PROTOCOL,
    EXIT_TOOL_ERROR,
    EXIT_TRANSPORT,
    EXIT_USAGE,
    ClientError,
    ClientStateStore,
    McpSession,
    MuseMcpClient,
    SurrogateConnectorAuthorizer,
    TokenFileAuthorizer,
    validate_endpoint_url,
)

ROOT = Path(__file__).resolve().parent.parent
RESERVED_PORTS = frozenset({8788, 18787, 28789})


def _free_port() -> int:
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('127.0.0.1', 0))
            port = int(s.getsockname()[1])
            if port not in RESERVED_PORTS:
                return port


def _free_pair() -> tuple[int, int]:
    p1 = _free_port()
    while True:
        p2 = _free_port()
        if p2 != p1:
            return p1, p2


def _write_private(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(content)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _make_self_signed_cert(cert_dir: Path, hostname: str) -> tuple[Path, Path]:
    openssl = shutil.which('openssl')
    if not openssl:
        raise unittest.SkipTest('openssl unavailable for local synthetic TLS proxy test')
    cert = cert_dir / 'proxy.pem'
    key = cert_dir / 'proxy.key'
    ext = cert_dir / 'san.cnf'
    ext.write_text(
        '[req]\n'
        'distinguished_name=dn\n'
        'x509_extensions=v3_req\n'
        'prompt=no\n'
        '[dn]\n'
        f'CN={hostname}\n'
        '[v3_req]\n'
        f'subjectAltName=DNS:{hostname}\n',
        encoding='utf-8',
    )
    subprocess.run(
        [
            openssl,
            'req',
            '-x509',
            '-newkey',
            'rsa:2048',
            '-nodes',
            '-keyout',
            str(key),
            '-out',
            str(cert),
            '-days',
            '1',
            '-config',
            str(ext),
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    os.chmod(cert, 0o600)
    os.chmod(key, 0o600)
    return cert, key


class _LoopbackBridge:
    def __init__(self, tmp: Path, *, lease_seconds: int = 60, enable_local: bool = True) -> None:
        self.home = tmp / 'bridge-home'
        self.home.mkdir(mode=0o700)
        os.chmod(self.home, 0o700)
        self.port, self.peek_port = _free_pair()
        self.env = dict(os.environ, MUSE_HOME=str(self.home))
        self.env.pop('MUSE_LISTEN_HOST', None)
        self.env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
        args = [
            sys.executable,
            '-B',
            str(ROOT / 'bridge.py'),
            'init',
            '--non-interactive',
            '--port',
            str(self.port),
            '--peek-port',
            str(self.peek_port),
            '--json',
        ]
        if enable_local:
            args.append('--enable-local-inbox')
        proc = subprocess.run(args, cwd=ROOT, env=self.env, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr)
        cfg_path = self.home / 'config.json'
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        cfg['lease_seconds'] = lease_seconds
        cfg['peer_url'] = f'http://127.0.0.1:{self.port}/agents/muse'
        _write_private(cfg_path, json.dumps(cfg, indent=2) + '\n')
        self.a2a_token = (self.home / 'hermes.a2a.token').read_text(encoding='utf-8').strip()
        self.mcp_token_path = self.home / 'muse.mcp.token'
        self.mcp_token = self.mcp_token_path.read_text(encoding='utf-8').strip()
        _write_private(self.home / 'peer.token', self.a2a_token + '\n')
        self.endpoint = f'http://127.0.0.1:{self.port}/mcp'
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, '-B', str(ROOT / 'bridge.py'), 'serve'],
            cwd=ROOT,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(150):
            if self.proc.poll() is not None:
                _out, err = self.proc.communicate()
                raise RuntimeError(err.decode(errors='replace'))
            try:
                conn = http.client.HTTPConnection('127.0.0.1', self.peek_port, timeout=1)
                try:
                    conn.request('GET', '/peek/muse')
                    resp = conn.getresponse()
                    resp.read()
                    if resp.status == 200:
                        return
                finally:
                    conn.close()
            except OSError:
                time.sleep(0.03)
        self.stop()
        raise RuntimeError('bridge startup timeout')

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate(timeout=10)
        self.proc = None

    def enqueue_a2a(self, mid: str, text: str) -> str:
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        payload = json.dumps(
            {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'SendMessage',
                'params': {
                    'configuration': {'returnImmediately': True},
                    'message': {
                        'messageId': mid,
                        'role': 'ROLE_USER',
                        'metadata': {'effects': 'none'},
                        'parts': [{'text': text}],
                    },
                },
            }
        )
        try:
            conn.request(
                'POST',
                '/agents/muse',
                payload,
                {
                    'Authorization': f'Bearer {self.a2a_token}',
                    'Content-Type': 'application/json',
                    'A2A-Version': '1.0',
                },
            )
            resp = conn.getresponse()
            data = json.loads(resp.read())
        finally:
            conn.close()
        return str(data['result']['task']['id'])


class McpClientValidationAndBoundaryTests(unittest.TestCase):
    def test_endpoint_validation_token_vs_surrogate(self) -> None:
        self.assertEqual(
            validate_endpoint_url('http://127.0.0.1:9000/mcp', auth_mode='token_file'),
            'http://127.0.0.1:9000/mcp',
        )
        self.assertEqual(
            validate_endpoint_url('http://[::1]:9000/mcp', auth_mode='token_file'),
            'http://[::1]:9000/mcp',
        )
        self.assertEqual(
            validate_endpoint_url('https://mcp.example.com/mcp', auth_mode='surrogate'),
            'https://mcp.example.com/mcp',
        )
        self.assertEqual(
            validate_endpoint_url('https://mcp.example.com:443/mcp', auth_mode='surrogate'),
            'https://mcp.example.com:443/mcp',
        )
        for bad_tok in (
            'http://example.com/mcp',
            'https://user:pass@example.com/mcp',
            'https://example.com/mcp?foo=bar',
            'https://example.com/mcp#frag',
            'https://example.com/../mcp',
            'https://example.com/mcp ',
            '',
        ):
            with self.assertRaises(ClientError, msg=bad_tok):
                validate_endpoint_url(bad_tok, auth_mode='token_file')
        for bad_sur in (
            'http://127.0.0.1:9000/mcp',
            'https://127.0.0.1/mcp',
            'https://[::1]/mcp',
            'https://localhost/mcp',
            'https://sub.localhost/mcp',
            'https://mcp.example.com:8443/mcp',
            'https://mcp.example.com/mcp?x=1',
            'https://mcp.example.com/mcp#f',
            'https://user@mcp.example.com/mcp',
            'https://singlelabel/mcp',
        ):
            with self.assertRaises(ClientError, msg=bad_sur):
                validate_endpoint_url(bad_sur, auth_mode='surrogate')

    def test_invalid_credential_sources_and_no_secret_cli_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            state_dir = base / 'state'

            # Missing token file
            with self.assertRaises(ClientError) as ctx:
                TokenFileAuthorizer(base / 'missing.token').validate()
            self.assertEqual(ctx.exception.exit_code, EXIT_CONFIG)

            # Loose 0644 token file
            loose = base / 'loose.token'
            loose.write_text('synthetic-tok\n', encoding='utf-8')
            os.chmod(loose, 0o644)
            with self.assertRaises(ClientError) as ctx:
                TokenFileAuthorizer(loose).validate()
            self.assertEqual(ctx.exception.exit_code, EXIT_CONFIG)

            # Hardlinked token file
            priv = base / 'priv.token'
            _write_private(priv, 'synthetic-tok\n')
            hard = base / 'hard.token'
            os.link(priv, hard)
            with self.assertRaises(ClientError) as ctx:
                TokenFileAuthorizer(priv).validate()
            self.assertEqual(ctx.exception.exit_code, EXIT_CONFIG)
            hard.unlink()

            # Symlink token file
            sym = base / 'sym.token'
            os.symlink(priv, sym)
            with self.assertRaises(ClientError) as ctx:
                TokenFileAuthorizer(sym).validate()
            self.assertEqual(ctx.exception.exit_code, EXIT_CONFIG)

            # Conflicting/missing surrogate config
            with self.assertRaises(ClientError):
                SurrogateConnectorAuthorizer()
            with self.assertRaises(ClientError):
                SurrogateConnectorAuthorizer(env_var='SYNTH_SUR', surrogate_provider=lambda: 'x')
            with self.assertRaises(ClientError):
                SurrogateConnectorAuthorizer(env_var='bad-name')

            # CLI refuses secret-bearing flags (--token, --text, --surrogate, --lease)
            for forbidden_flag in ('--token', '--text', '--surrogate', '--lease'):
                proc = subprocess.run(
                    [
                        sys.executable,
                        '-B',
                        str(ROOT / 'mcp_client.py'),
                        'inbox-list',
                        '--endpoint',
                        'http://127.0.0.1:9999/mcp',
                        '--state-dir',
                        str(state_dir),
                        forbidden_flag,
                        'should-be-rejected',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(proc.returncode, EXIT_USAGE, forbidden_flag)

            # Loose permissions on --text-file rejected
            loose_text = base / 'msg.txt'
            loose_text.write_text('hello', encoding='utf-8')
            os.chmod(loose_text, 0o644)
            proc_text = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    str(ROOT / 'mcp_client.py'),
                    'send-message',
                    '--endpoint',
                    'http://127.0.0.1:9999/mcp',
                    '--token-file',
                    str(priv),
                    '--state-dir',
                    str(state_dir),
                    '--to',
                    'hermes',
                    '--idempotency-key',
                    'k1',
                    '--text-file',
                    str(loose_text),
                    '--json',
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc_text.returncode, EXIT_CONFIG)


class McpClientRealBridgeTests(unittest.TestCase):
    def _cli(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, '-B', str(ROOT / 'mcp_client.py'), *args, '--json'],
            input=stdin_text,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_all_six_tools_aliases_no_secret_or_lease_leak_and_proxy_bypass(self) -> None:
        trap_hits = 0

        class TrapProxy(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                nonlocal trap_hits
                trap_hits += 1
                self.send_response(502)
                self.end_headers()

            def do_CONNECT(self) -> None:
                nonlocal trap_hits
                trap_hits += 1
                self.send_response(502)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        trap = ThreadingHTTPServer(('127.0.0.1', 0), TrapProxy)
        trap_port = int(trap.server_address[1])
        trap_thread = threading.Thread(target=trap.serve_forever, daemon=True)
        trap_thread.start()
        self.addCleanup(trap.server_close)
        self.addCleanup(trap_thread.join, 5)
        self.addCleanup(trap.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            bridge = _LoopbackBridge(base, lease_seconds=60, enable_local=True)
            bridge.start()
            self.addCleanup(bridge.stop)
            state_dir = base / 'client-state'
            common = [
                '--endpoint',
                bridge.endpoint,
                '--token-file',
                str(bridge.mcp_token_path),
                '--state-dir',
                str(state_dir),
            ]
            # Point HTTP_PROXY/HTTPS_PROXY/ALL_PROXY at trap; token_file MUST bypass!
            proxy_env = {
                'HTTP_PROXY': f'http://127.0.0.1:{trap_port}',
                'HTTPS_PROXY': f'http://127.0.0.1:{trap_port}',
                'ALL_PROXY': f'http://127.0.0.1:{trap_port}',
                'http_proxy': f'http://127.0.0.1:{trap_port}',
                'https_proxy': f'http://127.0.0.1:{trap_port}',
                'no_proxy': '',
                'NO_PROXY': '',
            }

            doc = self._cli(['doctor', '--check-server', *common], env_extra=proxy_env)
            self.assertEqual(doc.returncode, EXIT_OK, doc.stderr)
            doc_data = json.loads(doc.stdout)
            self.assertEqual(set(doc_data['server']['tools']), ALLOWED_TOOLS)
            self.assertEqual(doc_data['server']['unexpected_tools'], [])
            self.assertNotIn(bridge.mcp_token, doc.stdout)
            self.assertNotIn(bridge.mcp_token[:8], doc.stdout)

            tools = self._cli(['list-tools', *common], env_extra=proxy_env)
            self.assertEqual(tools.returncode, EXIT_OK, tools.stderr)
            self.assertEqual(json.loads(tools.stdout)['tool_count'], 6)

            # Enqueue inbound task, list, claim, release, re-claim, reply
            tid = bridge.enqueue_a2a('client-test-1', 'Synthetic inbound message')
            listed = self._cli(['inbox-list', *common], env_extra=proxy_env)
            self.assertEqual(listed.returncode, EXIT_OK, listed.stderr)
            self.assertEqual(json.loads(listed.stdout)['task_ids'], [tid])

            claimed1 = self._cli(['inbox-claim', tid, *common], env_extra=proxy_env)
            self.assertEqual(claimed1.returncode, EXIT_OK, claimed1.stderr)
            c1_data = json.loads(claimed1.stdout)
            self.assertNotIn('lease', c1_data)
            self.assertTrue(c1_data['lease_stored'])
            self.assertTrue(c1_data['untrusted'])

            # State output must NOT expose raw lease
            db_conn = sqlite3.connect(state_dir / 'client-state.db')
            raw_lease = str(
                db_conn.execute('SELECT lease FROM claims WHERE task_id=?', (tid,)).fetchone()[0]
            )
            db_conn.close()
            self.assertNotIn(raw_lease, claimed1.stdout)

            state_out = self._cli(['state', *common], env_extra=proxy_env)
            self.assertEqual(state_out.returncode, EXIT_OK, state_out.stderr)
            self.assertNotIn(raw_lease, state_out.stdout)

            rel = self._cli(['inbox-release', tid, *common], env_extra=proxy_env)
            self.assertEqual(rel.returncode, EXIT_OK, rel.stderr)
            self.assertTrue(json.loads(rel.stdout)['released'])

            claimed2 = self._cli(['inbox-claim', tid, *common], env_extra=proxy_env)
            self.assertEqual(claimed2.returncode, EXIT_OK, claimed2.stderr)

            # Reply via private 0600 file + stable key replay across subprocess restart
            reply_file = base / 'reply.txt'
            _write_private(reply_file, 'Synthetic reply OK.\n')
            rep1 = self._cli(
                ['inbox-reply', tid, '--text-file', str(reply_file), *common],
                env_extra=proxy_env,
            )
            self.assertEqual(rep1.returncode, EXIT_OK, rep1.stderr)
            rep2 = self._cli(
                ['inbox-reply', tid, '--text-file', str(reply_file), *common],
                env_extra=proxy_env,
            )
            self.assertEqual(rep2.returncode, EXIT_OK, rep2.stderr)
            self.assertTrue(json.loads(rep2.stdout)['replayed_local'])
            # Different reply after completion -> EXIT_CONFLICT
            rep_bad = self._cli(
                ['inbox-reply', tid, '--text-stdin', *common],
                stdin_text='Different text',
                env_extra=proxy_env,
            )
            self.assertEqual(rep_bad.returncode, EXIT_CONFLICT)

            # Outbound send to peer alias ('hermes') and local alias ('local')
            secret_body = 'SYNTHETIC-SECRET-OUTBOUND-BODY-DO-NOT-STORE'
            send_peer = self._cli(
                [
                    'send-message',
                    '--to',
                    'hermes',
                    '--idempotency-key',
                    'cli-peer-1',
                    '--text-stdin',
                    *common,
                ],
                stdin_text=secret_body,
                env_extra=proxy_env,
            )
            self.assertEqual(send_peer.returncode, EXIT_OK, send_peer.stderr)
            remote_tid = str(json.loads(send_peer.stdout)['receipt']['task']['id'])

            # Confirm outbound body and reply text are NOT persisted in client-state.db
            db_bytes = (state_dir / 'client-state.db').read_bytes()
            self.assertNotIn(secret_body.encode('utf-8'), db_bytes)
            self.assertNotIn(b'Synthetic reply OK.', db_bytes)

            # Idempotent replay across fresh subprocess invocation
            send_replay = self._cli(
                [
                    'send-message',
                    '--to',
                    'hermes',
                    '--idempotency-key',
                    'cli-peer-1',
                    '--text-stdin',
                    *common,
                ],
                stdin_text=secret_body,
                env_extra=proxy_env,
            )
            self.assertEqual(send_replay.returncode, EXIT_OK, send_replay.stderr)
            self.assertTrue(json.loads(send_replay.stdout)['replayed_local'])

            # get-task on peer task
            got = self._cli(['get-task', remote_tid, *common], env_extra=proxy_env)
            self.assertEqual(got.returncode, EXIT_OK, got.stderr)
            self.assertEqual(json.loads(got.stdout)['task']['id'], remote_tid)

            # Local inbox alias
            send_local = self._cli(
                [
                    'send-message',
                    '--to',
                    'local',
                    '--idempotency-key',
                    'cli-local-1',
                    '--text-stdin',
                    *common,
                ],
                stdin_text='Synthetic local note',
                env_extra=proxy_env,
            )
            self.assertEqual(send_local.returncode, EXIT_OK, send_local.stderr)
            local_tid = str(json.loads(send_local.stdout)['receipt']['task']['id'])
            got_local = self._cli(['get-task', local_tid, *common], env_extra=proxy_env)
            self.assertEqual(got_local.returncode, EXIT_OK, got_local.stderr)
            self.assertEqual(json.loads(got_local.stdout)['task']['id'], local_tid)

            # Trap proxy MUST NEVER have been hit in token_file mode!
            self.assertEqual(trap_hits, 0)
            # Token value never stored in client-state.db
            self.assertNotIn(bridge.mcp_token.encode('utf-8'), db_bytes)

    def test_expired_claim_and_concurrency_and_lost_response_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            bridge = _LoopbackBridge(base, lease_seconds=3, enable_local=False)
            bridge.start()
            self.addCleanup(bridge.stop)
            state_dir = base / 'client-state'
            state = ClientStateStore(state_dir)
            session = McpSession(bridge.endpoint, TokenFileAuthorizer(bridge.mcp_token_path))
            client = MuseMcpClient(session, state)

            # 1. Expired claim -> inbox_reply fails cleanly and scrubs stored lease
            tid_exp = bridge.enqueue_a2a('exp-1', 'Expire me')
            client.inbox_claim(tid_exp)
            time.sleep(3.2)
            with self.assertRaises(ClientError) as exp_ctx:
                client.inbox_reply(tid_exp, 'Too late')
            self.assertEqual(exp_ctx.exception.exit_code, EXIT_TOOL_ERROR)
            with state.read_tx() as conn:
                row = conn.execute(
                    'SELECT status, lease FROM claims WHERE task_id=?', (tid_exp,)
                ).fetchone()
            self.assertEqual(str(row['status']), 'expired')
            self.assertIsNone(row['lease'])

            # 2. Lost response after server commit -> refused without reconcile -> succeeds with it
            calls_seen = 0
            lock = threading.Lock()
            real_call = session.call_tool

            def drop_once(
                name: str,
                arguments: dict[str, object],
                *,
                extra_redact: tuple[str, ...] = (),
            ) -> dict[str, object]:
                nonlocal calls_seen
                if name == 'send_message':
                    with lock:
                        calls_seen += 1
                        first = calls_seen == 1
                    res = real_call(name, arguments, extra_redact=extra_redact)
                    if first:
                        raise ClientError(EXIT_TRANSPORT, 'timeout', 'Simulated lost response')
                    return res
                return real_call(name, arguments, extra_redact=extra_redact)

            with mock.patch.object(session, 'call_tool', side_effect=drop_once):
                with self.assertRaises(ClientError) as amb_ctx:
                    client.send_message('hermes', 'Reconcile me', 'recon-1')
                self.assertEqual(amb_ctx.exception.exit_code, EXIT_AMBIGUOUS)
                # Without reconcile -> blocked with ZERO extra network calls
                with self.assertRaises(ClientError) as blk_ctx:
                    client.send_message('hermes', 'Reconcile me', 'recon-1')
                self.assertEqual(blk_ctx.exception.exit_code, EXIT_AMBIGUOUS)
                self.assertEqual(calls_seen, 1)
                # With reconcile -> replays identical args and retrieves original receipt
                recovered = client.send_message('hermes', 'Reconcile me', 'recon-1', reconcile=True)
                self.assertTrue(recovered['ok'])
                self.assertTrue(recovered['reconciled'])
                self.assertEqual(calls_seen, 2)

            # 3. Concurrent send_message with same key -> exactly 1 network call
            conc_calls = 0
            conc_lock = threading.Lock()

            def slow_send(
                name: str,
                arguments: dict[str, object],
                *,
                extra_redact: tuple[str, ...] = (),
            ) -> dict[str, object]:
                nonlocal conc_calls
                if name == 'send_message':
                    with conc_lock:
                        conc_calls += 1
                    time.sleep(0.15)
                return real_call(name, arguments, extra_redact=extra_redact)

            def worker(_i: int) -> int:
                s = McpSession(bridge.endpoint, TokenFileAuthorizer(bridge.mcp_token_path))
                c = MuseMcpClient(s, ClientStateStore(state_dir))
                with mock.patch.object(s, 'call_tool', side_effect=slow_send):
                    try:
                        c.send_message('hermes', 'Concurrent msg', 'conc-key-1')
                        return EXIT_OK
                    except ClientError as exc:
                        return exc.exit_code

            with ThreadPoolExecutor(3) as pool:
                codes = list(pool.map(worker, range(3)))
            self.assertEqual(codes.count(EXIT_OK), 1)
            self.assertEqual(codes.count(EXIT_AMBIGUOUS), 2)
            self.assertEqual(conc_calls, 1)

            # 4. Concurrent inbox_reply -> exactly 1 reply succeeds, others see in_flight/completed
            tid_rep = bridge.enqueue_a2a('conc-rep-1', 'Reply once')
            client.inbox_claim(tid_rep)

            def reply_worker(_i: int) -> int:
                s = McpSession(bridge.endpoint, TokenFileAuthorizer(bridge.mcp_token_path))
                c = MuseMcpClient(s, ClientStateStore(state_dir))
                with mock.patch.object(s, 'call_tool', side_effect=slow_send):
                    try:
                        c.inbox_reply(tid_rep, 'Single reply')
                        return EXIT_OK
                    except ClientError as exc:
                        return exc.exit_code

            with ThreadPoolExecutor(3) as pool:
                rcodes = list(pool.map(reply_worker, range(3)))
            self.assertGreaterEqual(rcodes.count(EXIT_OK), 1, rcodes)
            self.assertTrue(all(code in (EXIT_OK, EXIT_AMBIGUOUS) for code in rcodes))


class McpClientProtocolAndSurrogateTests(unittest.TestCase):
    def test_sse_session_id_auth_malformed_oversized_timeout_and_redirects(self) -> None:
        class EdgeHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get('Content-Length', '0'))
                payload = json.loads(self.rfile.read(length))
                method = payload.get('method', '')
                rid = payload.get('id')
                path = self.path
                if path == '/redirect':
                    self.send_response(302)
                    self.send_header('Location', '/ok')
                    self.end_headers()
                    return
                if path == '/auth401':
                    self.send_response(401)
                    self.end_headers()
                    return
                if path == '/badjson':
                    body = b'{not-json'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == '/badsse':
                    body = b': comment\n\ndata: {broken\n\n'
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == '/oversized':
                    body = b'{"jsonrpc":"2.0","id":1,"result":{"pad":"' + (b'x' * 4096) + b'"}}'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == '/slow':
                    time.sleep(0.4)
                    self.send_response(200)
                    self.end_headers()
                    return
                if method == 'notifications/initialized':
                    self.send_response(202)
                    self.end_headers()
                    return
                if method == 'initialize':
                    res = {
                        'jsonrpc': '2.0',
                        'id': rid,
                        'result': {
                            'protocolVersion': '2025-11-25',
                            'capabilities': {'tools': {}},
                            'serverInfo': {'name': 'sse-test', 'version': '0.2.0rc3'},
                        },
                    }
                    sse = f': ping\n\nevent: message\ndata: {json.dumps(res)}\n\n'.encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Mcp-Session-Id', 'sess-synthetic-123')
                    self.send_header('Content-Length', str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                    return
                if method == 'tools/list':
                    if self.headers.get('Mcp-Session-Id') != 'sess-synthetic-123':
                        self.send_response(400)
                        self.end_headers()
                        return
                    res = {
                        'jsonrpc': '2.0',
                        'id': rid,
                        'result': {'tools': [{'name': 'inbox_list'}]},
                    }
                    sse = f'data: {json.dumps(res)}\n\n'.encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Content-Length', str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        srv = ThreadingHTTPServer(('127.0.0.1', 0), EdgeHandler)
        port = int(srv.server_address[1])
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(t.join, 5)
        self.addCleanup(srv.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp).resolve() / 'tok'
            _write_private(tok, 'synthetic-secret-token-xyz\n')
            auth = TokenFileAuthorizer(tok)

            # SSE + Mcp-Session-Id propagation
            sse_session = McpSession(f'http://127.0.0.1:{port}/sse', auth)
            init = sse_session.initialize()
            self.assertTrue(init['sessionIdPresent'])
            self.assertEqual([t['name'] for t in sse_session.list_tools()], ['inbox_list'])

            # Redirect refused
            with self.assertRaises(ClientError) as ctx:
                McpSession(f'http://127.0.0.1:{port}/redirect', auth).initialize()
            self.assertEqual(ctx.exception.exit_code, EXIT_TRANSPORT)

            # Auth 401
            with self.assertRaises(ClientError) as ctx:
                McpSession(f'http://127.0.0.1:{port}/auth401', auth).initialize()
            self.assertEqual(ctx.exception.exit_code, EXIT_AUTH)
            self.assertNotIn('synthetic-secret-token-xyz', str(ctx.exception))

            # Malformed JSON and SSE
            for path in ('/badjson', '/badsse'):
                with self.assertRaises(ClientError) as ctx:
                    McpSession(f'http://127.0.0.1:{port}{path}', auth).initialize()
                self.assertEqual(ctx.exception.exit_code, EXIT_PROTOCOL)

            # Oversized response
            with self.assertRaises(ClientError) as ctx:
                McpSession(
                    f'http://127.0.0.1:{port}/oversized', auth, max_response_bytes=1024
                ).initialize()
            self.assertEqual(ctx.exception.exit_code, EXIT_TRANSPORT)

            # Timeout
            with self.assertRaises(ClientError) as ctx:
                McpSession(f'http://127.0.0.1:{port}/slow', auth, timeout=0.15).initialize()
            self.assertEqual(ctx.exception.exit_code, EXIT_TRANSPORT)

            # Connection refused
            dead_port = _free_port()
            with self.assertRaises(ClientError) as ctx:
                McpSession(f'http://127.0.0.1:{dead_port}/mcp', auth, timeout=1.0).initialize()
            self.assertEqual(ctx.exception.exit_code, EXIT_TRANSPORT)

            # Disallowed tool blocked before network
            with self.assertRaises(ClientError) as ctx:
                sse_session.call_tool('evil_tool', {})
            self.assertEqual(ctx.exception.exit_code, EXIT_CONFIG)

    def test_synthetic_surrogate_connect_egress_proxy_swap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            bridge = _LoopbackBridge(base, lease_seconds=60, enable_local=False)
            bridge.start()
            self.addCleanup(bridge.stop)

            hostname = 'mcp.example.test'
            surrogate = 'opaque-surrogate-token-999'
            cert_path, key_path = _make_self_signed_cert(base, hostname)
            server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ssl.load_cert_chain(str(cert_path), str(key_path))
            client_ssl = ssl.create_default_context(cafile=str(cert_path))

            seen_auths: list[str] = []
            connect_targets: list[str] = []
            real_token = bridge.mcp_token
            real_port = bridge.port

            proxy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            proxy_sock.bind(('127.0.0.1', 0))
            proxy_sock.listen(8)
            proxy_port = int(proxy_sock.getsockname()[1])
            stop_evt = threading.Event()

            def handle_proxy_conn(conn: socket.socket) -> None:
                try:
                    raw = b''
                    while b'\r\n\r\n' not in raw:
                        chunk = conn.recv(4096)
                        if not chunk:
                            return
                        raw += chunk
                    first_line = raw.split(b'\r\n', 1)[0].decode('ascii')
                    parts = first_line.split()
                    if parts[0] != 'CONNECT':
                        conn.sendall(b'HTTP/1.1 405 Method Not Allowed\r\n\r\n')
                        return
                    connect_targets.append(parts[1])
                    conn.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                    with server_ssl.wrap_socket(conn, server_side=True) as tls_conn:
                        req_buf = b''
                        while b'\r\n\r\n' not in req_buf:
                            chunk = tls_conn.recv(4096)
                            if not chunk:
                                return
                            req_buf += chunk
                        head, rest = req_buf.split(b'\r\n\r\n', 1)
                        header_lines = head.decode('latin-1').split('\r\n')
                        req_parts = header_lines[0].split()
                        headers: dict[str, str] = {}
                        for hl in header_lines[1:]:
                            k, v = hl.split(':', 1)
                            headers[k.strip().lower()] = v.strip()
                        cl = int(headers.get('content-length', '0'))
                        while len(rest) < cl:
                            chunk = tls_conn.recv(4096)
                            if not chunk:
                                break
                            rest += chunk
                        body = rest[:cl]
                        seen_auths.append(headers.get('authorization', ''))
                        if headers.get('authorization') != f'Bearer {surrogate}':
                            tls_conn.sendall(
                                b'HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n'
                            )
                            return
                        fwd = http.client.HTTPConnection('127.0.0.1', real_port, timeout=5)
                        try:
                            fwd.request(
                                req_parts[0],
                                req_parts[1],
                                body=body,
                                headers={
                                    'Authorization': f'Bearer {real_token}',
                                    'Content-Type': headers.get('content-type', 'application/json'),
                                    'Accept': headers.get('accept', 'application/json'),
                                    'MCP-Protocol-Version': headers.get(
                                        'mcp-protocol-version', '2025-11-25'
                                    ),
                                },
                            )
                            resp = fwd.getresponse()
                            resp_body = resp.read()
                            ct = resp.getheader('Content-Type', 'application/json')
                            tls_conn.sendall(
                                (
                                    f'HTTP/1.1 {resp.status} {resp.reason}\r\n'
                                    f'Content-Type: {ct}\r\n'
                                    f'Content-Length: {len(resp_body)}\r\n'
                                    'Connection: close\r\n\r\n'
                                ).encode('ascii')
                                + resp_body
                            )
                        finally:
                            fwd.close()
                except OSError:
                    pass
                finally:
                    conn.close()

            def serve_proxy() -> None:
                proxy_sock.settimeout(0.2)
                while not stop_evt.is_set():
                    try:
                        conn, _addr = proxy_sock.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    threading.Thread(target=handle_proxy_conn, args=(conn,), daemon=True).start()

            proxy_thread = threading.Thread(target=serve_proxy, daemon=True)
            proxy_thread.start()
            self.addCleanup(proxy_sock.close)
            self.addCleanup(proxy_thread.join, 5)
            self.addCleanup(stop_evt.set)

            state_dir = base / 'surrogate-state'
            env_patch = {
                'SYNTH_MUSE_SURROGATE': surrogate,
                'HTTPS_PROXY': f'http://127.0.0.1:{proxy_port}',
                'https_proxy': f'http://127.0.0.1:{proxy_port}',
                'NO_PROXY': '',
                'no_proxy': '',
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                auth = SurrogateConnectorAuthorizer(env_var='SYNTH_MUSE_SURROGATE')
                self.assertTrue(auth.use_environment_proxy)
                session = McpSession(
                    f'https://{hostname}/mcp',
                    auth,
                    ssl_context=client_ssl,
                )
                client = MuseMcpClient(session, ClientStateStore(state_dir))
                doc = client.doctor(check_server=True)
                self.assertTrue(doc['ok'])
                srv_info = doc['server']
                assert isinstance(srv_info, dict)
                self.assertEqual(srv_info['tool_count'], 6)
                listed = client.inbox_list()
                self.assertEqual(listed['task_ids'], [])

            self.assertIn(f'{hostname}:443', connect_targets)
            self.assertTrue(all(a == f'Bearer {surrogate}' for a in seen_auths))
            # Neither surrogate nor real token ever persisted in client-state.db
            raw_db = (state_dir / 'client-state.db').read_bytes()
            self.assertNotIn(surrogate.encode('utf-8'), raw_db)
            self.assertNotIn(real_token.encode('utf-8'), raw_db)
            self.assertNotIn(surrogate, json.dumps(doc))
            self.assertNotIn(real_token, json.dumps(doc))
            # Ensure module version matches
            self.assertEqual(mcp_client.CLIENT_VERSION, '0.2.0rc3')

            # Thin fixed surrogate provider adapter reusing official mcp_client.main()
            cli_state = base / 'provider-cli-state'
            common_cli = [
                '--endpoint',
                f'https://{hostname}/mcp',
                '--state-dir',
                str(cli_state),
                '--json',
            ]
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch('ssl.create_default_context', return_value=client_ssl),
            ):
                out_buf: list[str] = []
                with mock.patch('builtins.print', side_effect=lambda s, **_k: out_buf.append(s)):
                    rc_doc = mcp_client.main(
                        ['doctor', '--check-server', *common_cli],
                        surrogate_provider=lambda: surrogate,
                    )
                self.assertEqual(rc_doc, EXIT_OK)
                doc_cli = json.loads(out_buf[-1])
                self.assertEqual(doc_cli['auth']['source'], 'provider')
                self.assertEqual(doc_cli['server']['tool_count'], 6)
                self.assertNotIn(surrogate, out_buf[-1])
                self.assertNotIn(real_token, out_buf[-1])

                with mock.patch('builtins.print', side_effect=lambda s, **_k: out_buf.append(s)):
                    rc_list = mcp_client.main(
                        ['inbox-list', *common_cli],
                        surrogate_provider=lambda: surrogate,
                    )
                self.assertEqual(rc_list, EXIT_OK)
                self.assertEqual(json.loads(out_buf[-1])['task_ids'], [])

                # Failing provider fails closed without leaking exception text
                def boom() -> str:
                    raise RuntimeError('private-platform-secret-detail')

                err_buf: list[str] = []
                with mock.patch('builtins.print', side_effect=lambda s, **_k: err_buf.append(s)):
                    rc_boom = mcp_client.main(['doctor', *common_cli], surrogate_provider=boom)
                self.assertEqual(rc_boom, EXIT_CONFIG)
                self.assertEqual(json.loads(err_buf[-1])['error']['code'], 'surrogate_unavailable')
                self.assertNotIn('private-platform-secret-detail', err_buf[-1])

                # Conflicting auth options rejected
                for bad_args in (
                    ['--auth-mode', 'token-file', 'doctor', *common_cli],
                    ['--token-file', str(bridge.mcp_token_path), 'doctor', *common_cli],
                    ['--surrogate-env', 'SYNTH_MUSE_SURROGATE', 'doctor', *common_cli],
                ):
                    err_buf.clear()
                    with mock.patch(
                        'builtins.print', side_effect=lambda s, **_k: err_buf.append(s)
                    ):
                        rc_bad = mcp_client.main(bad_args, surrogate_provider=lambda: surrogate)
                    self.assertEqual(rc_bad, EXIT_CONFIG, bad_args)
                    self.assertEqual(
                        json.loads(err_buf[-1])['error']['code'],
                        'conflicting_auth_options',
                    )

            # Without HTTPS_PROXY, provider-backed CLI still fails closed (proxy_required)
            no_proxy_env = {
                k: v
                for k, v in os.environ.items()
                if k.lower() not in ('https_proxy', 'no_proxy', 'http_proxy', 'all_proxy')
            }
            err_buf2: list[str] = []
            with (
                mock.patch.dict(os.environ, no_proxy_env, clear=True),
                mock.patch('builtins.print', side_effect=lambda s, **_k: err_buf2.append(s)),
            ):
                rc_np = mcp_client.main(
                    ['doctor', *common_cli],
                    surrogate_provider=lambda: surrogate,
                )
            self.assertEqual(rc_np, EXIT_CONFIG)
            self.assertEqual(json.loads(err_buf2[-1])['error']['code'], 'proxy_required')

            # Provider-backed CLI rejects transparent-egress unconditionally (even repeated)
            # before invoking the native provider, including with empty proxy env
            provider_calls = 0

            def sentinel_provider() -> str:
                nonlocal provider_calls
                provider_calls += 1
                return surrogate

            empty_proxy_env = dict(no_proxy_env, HTTPS_PROXY='', https_proxy='')
            for te_args in (
                ['--surrogate-transport', 'transparent-egress', 'doctor', *common_cli],
                ['doctor', '--surrogate-transport', 'transparent-egress', *common_cli],
                [
                    '--surrogate-transport',
                    'transparent-egress',
                    'doctor',
                    '--surrogate-transport',
                    'env-proxy',
                    *common_cli,
                ],
                [
                    '--surrogate-transport',
                    'env-proxy',
                    'doctor',
                    '--surrogate-transport',
                    'transparent-egress',
                    *common_cli,
                ],
                [
                    '--surrogate-transport',
                    'transparent-egress',
                    '--surrogate-transport',
                    'env-proxy',
                    'doctor',
                    *common_cli,
                ],
                [
                    '--surrogate-transport',
                    'env-proxy',
                    '--surrogate-transport',
                    'transparent-egress',
                    'doctor',
                    *common_cli,
                ],
            ):
                err_buf2.clear()
                with (
                    mock.patch.dict(os.environ, empty_proxy_env, clear=True),
                    mock.patch('builtins.print', side_effect=lambda s, **_k: err_buf2.append(s)),
                ):
                    rc_te = mcp_client.main(te_args, surrogate_provider=sentinel_provider)
                self.assertEqual(rc_te, EXIT_CONFIG, te_args)
                self.assertEqual(
                    json.loads(err_buf2[-1])['error']['code'],
                    'conflicting_auth_options',
                    te_args,
                )
            self.assertEqual(provider_calls, 0)

            # Unrelated --auth-mode surrogate --surrogate-env transparent-egress still works
            env_te = dict(empty_proxy_env, SYNTH_MUSE_SURROGATE=surrogate)
            out_te: list[str] = []
            with (
                mock.patch.dict(os.environ, env_te, clear=True),
                mock.patch('builtins.print', side_effect=lambda s, **_k: out_te.append(s)),
            ):
                rc_env_te = mcp_client.main(
                    [
                        '--auth-mode',
                        'surrogate',
                        '--surrogate-env',
                        'SYNTH_MUSE_SURROGATE',
                        '--surrogate-transport',
                        'transparent-egress',
                        'doctor',
                        *common_cli,
                    ]
                )
            self.assertEqual(rc_env_te, EXIT_OK)
            self.assertEqual(
                json.loads(out_te[-1])['auth']['proxy_status'],
                'transparent_egress_explicit',
            )

    def test_mixed_case_no_proxy_and_slow_error_body_bounds(self) -> None:
        dial_calls: list[object] = []

        def trap_connect(addr: object, *_a: object, **_k: object) -> socket.socket:
            dial_calls.append(addr)
            raise OSError('blocked')

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            state_dir = base / 'st'
            for no_proxy_var in ('No_Proxy', 'nO_pRoXy'):
                dial_calls.clear()
                clean = {
                    k: v
                    for k, v in os.environ.items()
                    if k.lower() not in ('https_proxy', 'no_proxy', 'http_proxy', 'all_proxy')
                }
                clean.update(
                    {
                        'SYNTH_SUR': 'opaque-val',
                        'HTTPS_PROXY': 'http://user:pw@127.0.0.1:9',
                        no_proxy_var: 'mailbox.example.test',
                    }
                )
                with (
                    mock.patch.dict(os.environ, clean, clear=True),
                    mock.patch('socket.create_connection', side_effect=trap_connect),
                ):
                    auth = SurrogateConnectorAuthorizer(env_var='SYNTH_SUR')
                    session = McpSession('https://mailbox.example.test/mcp', auth)
                    with self.assertRaises(ClientError) as ctx:
                        session.initialize()
                    self.assertEqual(ctx.exception.exit_code, EXIT_CONFIG)
                    self.assertEqual(ctx.exception.error_code, 'proxy_required')
                    self.assertEqual(dial_calls, [])
                    with self.assertRaises(ClientError) as dctx:
                        MuseMcpClient(session, ClientStateStore(state_dir)).doctor()
                    self.assertEqual(dctx.exception.exit_code, EXIT_CONFIG)

            class SlowErrHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:
                    del format, args

                def do_POST(self) -> None:
                    self.rfile.read(int(self.headers.get('Content-Length', '0')))
                    try:
                        self.wfile.write(
                            b'HTTP/1.1 500 Err\r\nContent-Length: 1000\r\n\r\n'
                        )
                        for _ in range(16):
                            self.wfile.write(b'x')
                            self.wfile.flush()
                            time.sleep(0.5)
                    except OSError:
                        pass

            srv = ThreadingHTTPServer(('127.0.0.1', 0), SlowErrHandler)
            srv.daemon_threads = True
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.addCleanup(srv.server_close)
            self.addCleanup(t.join, 5)
            self.addCleanup(srv.shutdown)
            tok = base / 'tok'
            _write_private(tok, 'synthetic-tok\n')
            t0 = time.monotonic()
            with self.assertRaises(ClientError) as err_ctx:
                McpSession(
                    f'http://127.0.0.1:{srv.server_address[1]}/mcp',
                    TokenFileAuthorizer(tok),
                    timeout=1.0,
                ).initialize()
            elapsed = time.monotonic() - t0
            self.assertEqual(err_ctx.exception.exit_code, EXIT_TRANSPORT)
            self.assertLess(elapsed, 2.5)
