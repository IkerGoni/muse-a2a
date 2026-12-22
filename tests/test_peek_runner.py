"""Acceptance tests for the credential-free one-shot peek runner (peek_runner.py)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from peek_runner import EXIT_CONFIG, EXIT_OK, EXIT_PEEK_ERROR, PeekConfigError, run_peek

ROOT = Path(__file__).resolve().parent.parent
RESERVED_PORTS = frozenset({8788, 18787, 28789})


def _free_port() -> int:
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('127.0.0.1', 0))
            port = int(s.getsockname()[1])
            if port not in RESERVED_PORTS:
                return port


class PeekRunnerTests(unittest.TestCase):
    def _start_peek_server(
        self,
    ) -> tuple[int, dict[str, object], list[str]]:
        state: dict[str, object] = {'status': 200, 'body': 'empty', 'redirect': False}
        auth_headers: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                auth = self.headers.get('Authorization')
                if auth is not None:
                    auth_headers.append(auth)
                if state['redirect']:
                    self.send_response(302)
                    self.send_header('Location', '/other')
                    self.end_headers()
                    return
                body_bytes = str(state['body']).encode('utf-8')
                self.send_response(int(str(state['status'])))
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Content-Length', str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        port = int(srv.server_address[1])
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(srv.shutdown)
        return port, state, auth_headers

    def test_empty_activity_unchanged_reminder_invalid_error_throttle_and_dry_run(self) -> None:
        port, srv_state, auth_headers = self._start_peek_server()
        url = f'http://127.0.0.1:{port}/peek/muse'
        now = 1000.0

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / 'peek-dir' / 'state.json'

            # Dry-run on non-existent state creates NOTHING
            srv_state['body'] = 'a' * 64
            dry = run_peek(url, state_file, dry_run=True, clock=lambda: now)
            self.assertTrue(dry['ok'])
            self.assertEqual(dry['decision'], 'wake')
            self.assertTrue(dry['dry_run'])
            self.assertFalse(dry['state_updated'])
            self.assertFalse(state_file.parent.exists())

            # Empty mailbox -> silent
            srv_state['body'] = 'empty'
            r1 = run_peek(url, state_file, clock=lambda: now)
            self.assertTrue(r1['ok'])
            self.assertEqual(r1['decision'], 'silent')
            self.assertEqual(r1['reason'], 'empty')
            self.assertEqual(os.lstat(state_file).st_mode & 0o077, 0)
            self.assertEqual(os.lstat(state_file.parent).st_mode & 0o077, 0)

            # New activity -> wake
            now += 300
            srv_state['body'] = 'b' * 64
            r2 = run_peek(url, state_file, clock=lambda: now)
            self.assertEqual((r2['ok'], r2['decision'], r2['wake']), (True, 'wake', True))

            # Unchanged marker -> silent
            now += 300
            r3 = run_peek(url, state_file, clock=lambda: now)
            self.assertEqual(
                (r3['ok'], r3['decision'], r3['reason']),
                (True, 'silent', 'unchanged'),
            )

            # 6-hour reminder -> wake
            now += 21600
            r4 = run_peek(url, state_file, clock=lambda: now)
            self.assertEqual((r4['ok'], r4['decision'], r4['wake']), (True, 'wake', True))

            # Invalid marker format -> error
            now += 300
            srv_state['body'] = 'not-a-valid-marker!'
            r5 = run_peek(url, state_file, clock=lambda: now)
            self.assertFalse(r5['ok'])
            self.assertEqual(r5['decision'], 'error')
            self.assertIsNone(r5['marker'])

            # Continuous failure -> unreachable alert at >=3600s, throttled for 86400s
            srv_state['status'] = 503
            srv_state['body'] = ''
            now += 3600
            r6 = run_peek(url, state_file, clock=lambda: now)
            self.assertFalse(r6['ok'])
            self.assertEqual(r6['decision'], 'error')
            self.assertTrue(r6['alert'])
            self.assertTrue(r6['wake'])
            self.assertEqual(r6['detail'], 'mailbox unreachable')

            now += 600
            r7 = run_peek(url, state_file, clock=lambda: now)
            self.assertFalse(r7['ok'])
            self.assertFalse(r7['alert'])
            self.assertFalse(r7['wake'])

            # Redirect refused as error
            srv_state['redirect'] = True
            srv_state['status'] = 200
            now += 60
            r8 = run_peek(url, state_file, clock=lambda: now)
            self.assertFalse(r8['ok'])
            self.assertEqual(r8['http_status'], 302)

            # Network failure -> exit 1 via CLI
            dead_port = _free_port()
            cli_err = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    str(ROOT / 'peek_runner.py'),
                    '--url',
                    f'http://127.0.0.1:{dead_port}/peek/muse',
                    '--state-file',
                    str(state_file),
                    '--timeout',
                    '0.5',
                    '--json',
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(cli_err.returncode, EXIT_PEEK_ERROR)
            self.assertEqual(json.loads(cli_err.stdout)['decision'], 'error')

            # Zero Authorization headers ever sent
            self.assertEqual(auth_headers, [])

    def test_interrupted_write_concurrency_and_invalid_config(self) -> None:
        port, srv_state, _auth_headers = self._start_peek_server()
        url = f'http://127.0.0.1:{port}/peek/muse'
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / 'priv'
            state_dir.mkdir(mode=0o700)
            os.chmod(state_dir, 0o700)
            state_file = state_dir / 'peek.json'

            srv_state['body'] = 'c' * 64
            first = run_peek(url, state_file, clock=lambda: 100.0)
            self.assertTrue(first['ok'])
            saved_bytes = state_file.read_bytes()

            # Interrupted atomic replace preserves original state intact and leaves no .tmp
            srv_state['body'] = 'd' * 64
            with (
                mock.patch('os.replace', side_effect=OSError('interrupted')),
                self.assertRaises(OSError),
            ):
                run_peek(url, state_file, clock=lambda: 200.0)
            self.assertEqual(state_file.read_bytes(), saved_bytes)
            self.assertEqual(list(state_dir.glob('*.tmp')), [])

            # Concurrent subprocess invocations leave valid JSON state
            srv_state['body'] = 'e' * 64

            def run_one(_i: int) -> int:
                proc = subprocess.run(
                    [
                        sys.executable,
                        '-B',
                        str(ROOT / 'peek_runner.py'),
                        '--url',
                        url,
                        '--state-file',
                        str(state_file),
                        '--json',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                return proc.returncode

            with ThreadPoolExecutor(5) as pool:
                codes = list(pool.map(run_one, range(5)))
            self.assertEqual(codes, [EXIT_OK] * 5)
            parsed = json.loads(state_file.read_text(encoding='utf-8'))
            self.assertEqual(parsed['value'], 'e' * 64)

            # Insecure URL & loose/symlink state file rejected
            with self.assertRaises(PeekConfigError):
                run_peek('http://example.com/peek/muse', state_file)
            os.chmod(state_file, 0o644)
            bad = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    str(ROOT / 'peek_runner.py'),
                    '--url',
                    url,
                    '--state-file',
                    str(state_file),
                    '--json',
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(bad.returncode, EXIT_CONFIG)
            os.chmod(state_file, 0o600)
            sym = state_dir / 'sym.json'
            os.symlink(state_file, sym)
            with self.assertRaises(PeekConfigError):
                run_peek(url, sym)
