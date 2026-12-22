"""Regression tests covering Opus 5.6 independent audit findings F1-F7."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import mcp_client
import peek_runner
import peer
from core import Fault, Store, digest
from mcp_client import (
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
)

ROOT = Path(__file__).resolve().parent.parent
RESERVED_PORTS = frozenset({8788, 18787, 28789})


def _task_id(data: dict[str, object]) -> str:
    receipt = data['receipt']
    assert isinstance(receipt, dict)
    task = receipt['task']
    assert isinstance(task, dict)
    return str(task['id'])


def _free_port() -> int:
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('127.0.0.1', 0))
            port = int(s.getsockname()[1])
            if port not in RESERVED_PORTS:
                return port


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


class _Bridge:
    def __init__(self, base: Path, mailbox: str, peer_alias: str, *, lease: int = 8) -> None:
        self.home = base / mailbox
        self.mailbox = mailbox
        self.peer_alias = peer_alias
        self.port = _free_port()
        self.peek_port = _free_port()
        while self.peek_port == self.port:
            self.peek_port = _free_port()
        self.env = dict(os.environ, MUSE_HOME=str(self.home))
        self.env.pop('MUSE_LISTEN_HOST', None)
        self.env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
        res = subprocess.run(
            [
                sys.executable,
                '-B',
                str(ROOT / 'bridge.py'),
                'init',
                '--non-interactive',
                '--mailbox',
                mailbox,
                '--peer',
                peer_alias,
                '--port',
                str(self.port),
                '--peek-port',
                str(self.peek_port),
                '--json',
            ],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        assert res.returncode == 0
        self.set_cfg(lease_seconds=lease)
        self.state_dir = base / f'{mailbox}-cli'
        self.proc: subprocess.Popen[bytes] | None = None

    def set_cfg(self, **updates: object) -> None:
        cfg_path = self.home / 'config.json'
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        assert isinstance(cfg, dict)
        cfg.update(updates)
        _write_private(cfg_path, json.dumps(cfg, indent=2) + '\n')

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
                    conn.request('GET', f'/peek/{self.mailbox}')
                    resp = conn.getresponse()
                    resp.read()
                    if resp.status == 200:
                        return
                finally:
                    conn.close()
            except OSError:
                time.sleep(0.03)
        self.stop()
        raise RuntimeError(f'{self.mailbox} failed to start')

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

    def count_jobs(self) -> int:
        conn = sqlite3.connect(f'file:{self.home / "mail.db"}?mode=ro', uri=True)
        try:
            row = conn.execute('SELECT COUNT(*) FROM jobs').fetchone()
            return int(row[0])
        finally:
            conn.close()

    def unconfirmed(self) -> int:
        res = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'bridge.py'), 'doctor', '--json'],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        return int(json.loads(res.stdout)['unconfirmed'])

    def cli_args(self, *args: str, url: str | None = None) -> list[str]:
        return [
            sys.executable,
            '-B',
            str(ROOT / 'mcp_client.py'),
            '--endpoint',
            url or f'http://127.0.0.1:{self.port}/mcp',
            '--token-file',
            str(self.home / f'{self.mailbox}.mcp.token'),
            '--state-dir',
            str(self.state_dir),
            '--json',
            *args,
        ]

    def cli(
        self,
        *args: str,
        inp: str | None = None,
        url: str | None = None,
    ) -> tuple[int, dict[str, object]]:
        res = subprocess.run(
            self.cli_args(*args, url=url),
            input=inp,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        raw = res.stdout or res.stderr
        parsed = json.loads(raw)
        assert isinstance(parsed, dict)
        return res.returncode, parsed


def _pair(a: _Bridge, b: _Bridge, *, url_ab: str | None = None) -> None:
    shutil.copy2(b.home / f'{a.mailbox}.a2a.token', a.home / 'peer.token')
    os.chmod(a.home / 'peer.token', 0o600)
    shutil.copy2(a.home / f'{b.mailbox}.a2a.token', b.home / 'peer.token')
    os.chmod(b.home / 'peer.token', 0o600)
    a.set_cfg(peer_url=url_ab or f'http://127.0.0.1:{b.port}/agents/{b.mailbox}')
    b.set_cfg(peer_url=f'http://127.0.0.1:{a.port}/agents/{a.mailbox}')


class _TcpFaultProxy:
    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self.mode: str = 'pass'
        self.drop_on_marker: bytes | None = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(32)
        self.port = int(self.sock.getsockname()[1])
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=5)

    def _loop(self) -> None:
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                client, _addr = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        mode = self.mode
        marker = self.drop_on_marker
        try:
            upstream = socket.create_connection(('127.0.0.1', self.target_port), timeout=5)
        except OSError:
            client.close()
            return

        def pump_up() -> None:
            try:
                while True:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    upstream.sendall(chunk)
            except OSError:
                pass

        threading.Thread(target=pump_up, daemon=True).start()
        try:
            while True:
                data = upstream.recv(65536)
                if not data:
                    break
                if mode == 'drop_resp':
                    break
                if mode == 'hang':
                    time.sleep(15)
                    break
                if marker is not None and marker in data:
                    time.sleep(15)
                    break
                client.sendall(data)
        except OSError:
            pass
        finally:
            client.close()
            upstream.close()


class AuditRemediationIntegrationTests(unittest.TestCase):
    def test_f1_offline_lost_response_three_way_and_concurrent_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            muse = _Bridge(base, 'muse', 'hermes')
            hermes = _Bridge(base, 'hermes', 'muse')
            proxy = _TcpFaultProxy(hermes.port)
            self.addCleanup(proxy.close)
            _pair(muse, hermes, url_ab=f'http://127.0.0.1:{proxy.port}/agents/hermes')
            muse.start()
            self.addCleanup(muse.stop)
            self.addCleanup(hermes.stop)

            # Distinction 2: recipient mailbox offline -> exit 9 WITH message_id immediately
            send_args = ('send-message', '--to', 'hermes', '--idempotency-key', 'k-off')
            rc1, err1 = muse.cli(*send_args, '--text-stdin', inp='offline report')
            self.assertEqual(rc1, EXIT_AMBIGUOUS)
            err1_obj = err1['error']
            assert isinstance(err1_obj, dict)
            err1_det = err1_obj['details']
            assert isinstance(err1_det, dict)
            mid_off = str(err1_det['message_id'])
            self.assertIn(mid_off, str(err1_obj['message']))

            # Conflicting retry rejected cleanly (exit 8) with 0 jobs created
            hermes.start()
            self.assertEqual(hermes.count_jobs(), 0)
            rc_conf, _ = muse.cli(*send_args, '--text-stdin', '--reconcile', inp='different text')
            self.assertEqual(rc_conf, EXIT_CONFLICT)
            self.assertEqual(hermes.count_jobs(), 0)

            # Plain retry stays blocked until explicit --reconcile
            rc_blk, _ = muse.cli(*send_args, '--text-stdin', inp='offline report')
            self.assertEqual(rc_blk, EXIT_AMBIGUOUS)
            self.assertEqual(hermes.count_jobs(), 0)

            # Sender bridge restart preserves guard, then concurrent --reconcile yields 1 job
            muse.stop()
            muse.start()
            self.assertEqual(muse.unconfirmed(), 1)

            def reconcile_once(_i: int) -> int:
                rc, _data = muse.cli(
                    *send_args,
                    '--text-stdin',
                    '--reconcile',
                    inp='offline report',
                )
                return rc

            with ThreadPoolExecutor(4) as pool:
                codes = list(pool.map(reconcile_once, range(4)))
            self.assertIn(EXIT_OK, codes)
            self.assertTrue(all(c in (EXIT_OK, EXIT_AMBIGUOUS) for c in codes))
            self.assertEqual(hermes.count_jobs(), 1)
            self.assertEqual(muse.unconfirmed(), 0)

            # Distinction 1: recipient agent offline while mailbox online -> durable exit 0
            proxy.mode = 'pass'
            rc_ag, ag_data = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'k-agent-off',
                '--text-stdin',
                inp='agent offline task',
            )
            self.assertEqual(rc_ag, EXIT_OK)
            ag_receipt = ag_data['receipt']
            assert isinstance(ag_receipt, dict)
            ag_task = ag_receipt['task']
            assert isinstance(ag_task, dict)
            self.assertEqual(ag_task['status'], {'state': 'TASK_STATE_SUBMITTED'})

            # Distinction 3: accepted, response lost (sender missed receipt), receiver replies,
            # then sender --reconcile recovers original task ID and completed reply!
            proxy.mode = 'drop_resp'
            lost_args = ('send-message', '--to', 'hermes', '--idempotency-key', 'k-lost')
            rc_lost, err_lost = muse.cli(*lost_args, '--text-stdin', inp='lost ack report')
            proxy.mode = 'pass'
            self.assertEqual(rc_lost, EXIT_AMBIGUOUS)
            lost_obj = err_lost['error']
            assert isinstance(lost_obj, dict)
            lost_det = lost_obj['details']
            assert isinstance(lost_det, dict)
            self.assertTrue(str(lost_det['message_id']))

            # Receiver processes task and completes reply before sender reconciles
            _, h_list = hermes.cli('inbox-list')
            h_ids = h_list['task_ids']
            assert isinstance(h_ids, list)
            self.assertEqual(len(h_ids), 3)
            lost_tid = str(h_ids[-1])
            self.assertEqual(hermes.cli('inbox-claim', lost_tid)[0], EXIT_OK)
            self.assertEqual(
                hermes.cli('inbox-reply', lost_tid, '--text-stdin', inp='recovered answer')[0],
                EXIT_OK,
            )
            # Sender /peek stays empty (F6: outbound completed reply does not wake sender)
            conn = http.client.HTTPConnection('127.0.0.1', muse.peek_port, timeout=3)
            try:
                conn.request('GET', '/peek/muse')
                resp = conn.getresponse()
                self.assertEqual(resp.read(), b'empty')
            finally:
                conn.close()

            rc_rec, rec_data = muse.cli(
                *lost_args,
                '--text-stdin',
                '--reconcile',
                inp='lost ack report',
            )
            self.assertEqual(rc_rec, EXIT_OK, rec_data)
            rec_receipt = rec_data['receipt']
            assert isinstance(rec_receipt, dict)
            rec_task = rec_receipt['task']
            assert isinstance(rec_task, dict)
            self.assertEqual(str(rec_task['id']), lost_tid)
            self.assertEqual(hermes.count_jobs(), 3)
            rc_get, got = muse.cli('get-task', lost_tid)
            self.assertEqual(rc_get, EXIT_OK)
            got_task = got['task']
            assert isinstance(got_task, dict)
            self.assertEqual(got_task['status'], {'state': 'TASK_STATE_COMPLETED'})

    def test_f2_sigkill_reply_recovery_and_expired_uncommitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            muse = _Bridge(base, 'muse', 'hermes', lease=4)
            hermes = _Bridge(base, 'hermes', 'muse', lease=4)
            proxy = _TcpFaultProxy(hermes.port)
            self.addCleanup(proxy.close)
            _pair(muse, hermes)
            muse.start()
            hermes.start()
            self.addCleanup(muse.stop)
            self.addCleanup(hermes.stop)
            proxy_url = f'http://127.0.0.1:{proxy.port}/mcp'

            # Case A: request committed, client SIGKILLed -> identical retry succeeds even past TTL
            _, sent1 = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'r-commit',
                '--text-stdin',
                inp='q1',
            )
            tid1 = _task_id(sent1)
            self.assertEqual(hermes.cli('inbox-claim', tid1, url=proxy_url)[0], EXIT_OK)
            proxy.drop_on_marker = b'TASK_STATE_COMPLETED'
            killed = subprocess.Popen(
                hermes.cli_args('inbox-reply', tid1, '--text-stdin', url=proxy_url),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=ROOT,
            )
            assert killed.stdin is not None
            killed.stdin.write(b'ans1')
            killed.stdin.close()
            time.sleep(1.5)
            killed.kill()
            killed.wait(timeout=5)
            proxy.drop_on_marker = None

            # Wait past lease expiry (4s), then retry identically -> exit 0!
            time.sleep(3.5)
            rc_conf, _ = hermes.cli('inbox-reply', tid1, '--text-stdin', inp='wrong', url=proxy_url)
            self.assertEqual(rc_conf, EXIT_CONFLICT)
            rc_ok, _ = hermes.cli('inbox-reply', tid1, '--text-stdin', inp='ans1', url=proxy_url)
            self.assertEqual(rc_ok, EXIT_OK)

            # Case B: stalled before commit, client SIGKILLed -> within lease retry succeeds
            _, sent2 = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'r-stall',
                '--text-stdin',
                inp='q2',
            )
            tid2 = _task_id(sent2)
            self.assertEqual(hermes.cli('inbox-claim', tid2, url=proxy_url)[0], EXIT_OK)
            proxy.mode = 'hang'
            killed2 = subprocess.Popen(
                hermes.cli_args('inbox-reply', tid2, '--text-stdin', url=proxy_url),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=ROOT,
            )
            assert killed2.stdin is not None
            killed2.stdin.write(b'ans2')
            killed2.stdin.close()
            time.sleep(1.0)
            killed2.kill()
            killed2.wait(timeout=5)
            proxy.mode = 'pass'

            rc_ok2, _ = hermes.cli('inbox-reply', tid2, '--text-stdin', inp='ans2', url=proxy_url)
            self.assertEqual(rc_ok2, EXIT_OK)

            # Case C: expired uncommitted claim -> exit 7 claim_expired + re-claim works
            _, sent3 = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'r-exp',
                '--text-stdin',
                inp='q3',
            )
            tid3 = _task_id(sent3)
            self.assertEqual(hermes.cli('inbox-claim', tid3, url=proxy_url)[0], EXIT_OK)
            time.sleep(4.5)
            rc_exp, exp_err = hermes.cli(
                'inbox-reply',
                tid3,
                '--text-stdin',
                inp='late',
                url=proxy_url,
            )
            self.assertEqual(rc_exp, EXIT_TOOL_ERROR)
            exp_obj = exp_err['error']
            assert isinstance(exp_obj, dict)
            self.assertEqual(exp_obj['code'], 'claim_expired')
            self.assertEqual(hermes.cli('inbox-claim', tid3, url=proxy_url)[0], EXIT_OK)
            self.assertEqual(
                hermes.cli('inbox-reply', tid3, '--text-stdin', inp='done', url=proxy_url)[0],
                EXIT_OK,
            )

    def test_f3_f7_unicode_sizing_413_own_bridge_down_and_large_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            muse = _Bridge(base, 'muse', 'hermes')
            hermes = _Bridge(base, 'hermes', 'muse')
            _pair(muse, hermes)
            muse.start()
            hermes.start()
            self.addCleanup(muse.stop)
            self.addCleanup(hermes.stop)

            # 60 KB accented UTF-8 succeeds cleanly with ensure_ascii=False
            big_ok = 'é' * 30000
            rc_big, _ = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'k-60k',
                '--text-stdin',
                inp=big_ok,
            )
            self.assertEqual(rc_big, EXIT_OK)

            # Over-encoded (>131072 bytes) rejected locally (EXIT_USAGE), zero dirty state,
            # so corrected shortened text under the SAME key succeeds!
            too_big = 'é' * 65536  # 131072 UTF-8 bytes + JSON envelope > 131072
            rc_too, _ = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'k-fixable',
                '--text-stdin',
                inp=too_big,
            )
            self.assertEqual(rc_too, EXIT_USAGE)
            rc_fixed, _ = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'k-fixable',
                '--text-stdin',
                inp='short corrected',
            )
            self.assertEqual(rc_fixed, EXIT_OK)

            # Oversized reply rejected locally (EXIT_USAGE), keeping active claim usable
            _, h_inbox = hermes.cli('inbox-list')
            h_task_ids = h_inbox['task_ids']
            assert isinstance(h_task_ids, list)
            fix_tid = str(h_task_ids[-1])
            self.assertEqual(hermes.cli('inbox-claim', fix_tid)[0], EXIT_OK)
            rc_rep_big, _ = hermes.cli('inbox-reply', fix_tid, '--text-stdin', inp=too_big)
            self.assertEqual(rc_rep_big, EXIT_USAGE)
            rc_rep_ok, _ = hermes.cli('inbox-reply', fix_tid, '--text-stdin', inp='ok reply')
            self.assertEqual(rc_rep_ok, EXIT_OK)

            # Large 120 KB raw UTF-8 task can be claimed and released without hitting response cap
            raw_msg = {
                'messageId': 'big-peer-utf8',
                'role': 'ROLE_USER',
                'parts': [{'text': 'é' * 60000}],
            }
            body = json.dumps(
                {
                    'jsonrpc': '2.0',
                    'id': '1',
                    'method': 'SendMessage',
                    'params': {'message': raw_msg},
                },
                ensure_ascii=False,
            ).encode('utf-8')
            self.assertLessEqual(len(body), 131072)
            req = urllib.request.Request(
                f'http://127.0.0.1:{hermes.port}/agents/hermes',
                data=body,
                headers={
                    'Authorization': 'Bearer ' + (muse.home / 'peer.token').read_text().strip(),
                    'Content-Type': 'application/json',
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                big_tid = str(json.loads(resp.read())['result']['task']['id'])
            self.assertEqual(hermes.cli('inbox-claim', big_tid)[0], EXIT_OK)
            self.assertEqual(hermes.cli('inbox-release', big_tid)[0], EXIT_OK)

            # Own bridge down -> EXIT_TRANSPORT (connection_refused), zero dirty state,
            # plain retry succeeds once bridge restarts
            muse.stop()
            rc_down, down_err = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'k-own-down',
                '--text-stdin',
                inp='hello',
            )
            self.assertEqual(rc_down, EXIT_TRANSPORT)
            down_obj = down_err['error']
            assert isinstance(down_obj, dict)
            self.assertEqual(down_obj['code'], 'connection_refused')
            muse.start()
            rc_plain, _ = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'k-own-down',
                '--text-stdin',
                inp='hello',
            )
            self.assertEqual(rc_plain, EXIT_OK)

            # HTTP 413 from peer releases fresh reservation in peer.outbound
            class H413(BaseHTTPRequestHandler):
                def do_POST(self) -> None:
                    self.rfile.read(int(self.headers.get('Content-Length', '0')))
                    self.send_response(413)
                    self.end_headers()

                def log_message(self, format: str, *args: object) -> None:
                    del format, args

            srv413 = ThreadingHTTPServer(('127.0.0.1', 0), H413)
            t413 = threading.Thread(target=srv413.serve_forever, daemon=True)
            t413.start()
            self.addCleanup(srv413.server_close)
            self.addCleanup(t413.join, 5)
            self.addCleanup(srv413.shutdown)
            db = Store(base / 'peer413.db')
            cfg: dict[str, object] = {
                'peer': 'hermes',
                'peer_url': f'http://127.0.0.1:{srv413.server_address[1]}/agents/hermes',
                'peer_token': 'synthetic-tok',
            }
            with self.assertRaises(Fault):
                asyncio.run(
                    peer.outbound(
                        db,
                        cfg,
                        'muse',
                        {'to': 'hermes', 'text': 'x', 'idempotencykey': 'k413'},
                    )
                )
            unconfirmed_after = Store(base / 'peer413.db', initialize=False).inspect()[
                'unconfirmed'
            ]
            self.assertEqual(unconfirmed_after, 0)


class AuditRemediationClientTests(unittest.TestCase):
    def test_f4_f5_f7_surrogate_fail_closed_ua_deep_json_drip_and_empty_sse(self) -> None:
        seen_uas: list[str] = []
        mode: dict[str, str] = {'m': '403'}

        class Stub(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen_uas.append(str(self.headers.get('User-Agent', '')))
                body = b'empty'
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                seen_uas.append(str(self.headers.get('User-Agent', '')))
                cur = mode['m']
                if cur == '403':
                    self.send_response(403)
                    self.end_headers()
                    return
                if cur == 'deep':
                    out = b'[' * 200000
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                if cur == 'drip':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    try:
                        for _ in range(40):
                            self.wfile.write(b' ')
                            self.wfile.flush()
                            time.sleep(0.25)
                    except OSError:
                        pass
                    return
                if cur == 'sse_empty':
                    req = json.loads(raw)
                    res = {
                        'jsonrpc': '2.0',
                        'id': req['id'],
                        'result': {
                            'protocolVersion': '2025-11-25',
                            'capabilities': {'tools': {}},
                            'serverInfo': {'name': 'stub', 'version': '0.2.0rc3'},
                        },
                    }
                    sse = f'data:\n\ndata: \n\ndata: {json.dumps(res)}\n\n'.encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Content-Length', str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                    return
                self.send_response(202)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        srv = ThreadingHTTPServer(('127.0.0.1', 0), Stub)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(t.join, 5)
        self.addCleanup(srv.shutdown)
        port = int(srv.server_address[1])

        # F4: surrogate env_proxy MUST NOT dial when proxy absent or bypassed by NO_PROXY
        dial_calls: list[object] = []

        def trap_connect(addr: object, *_a: object, **_k: object) -> socket.socket:
            dial_calls.append(addr)
            raise OSError('blocked')

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            tok = base / 'tok'
            _write_private(tok, 'synthetic-tok\n')
            state_dir = base / 'st'
            for env_patch in (
                {'SYNTH_SUR': 'opaque-val'},
                {
                    'SYNTH_SUR': 'opaque-val',
                    'HTTPS_PROXY': 'http://user:secret@127.0.0.1:9',
                    'NO_PROXY': 'example.test',
                },
            ):
                dial_calls.clear()
                clean = {
                    k: v
                    for k, v in os.environ.items()
                    if k not in ('HTTPS_PROXY', 'https_proxy', 'NO_PROXY', 'no_proxy')
                }
                clean.update(env_patch)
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
                    self.assertNotIn('opaque-val', str(ctx.exception))
                    self.assertNotIn('secret', str(ctx.exception))
                    # doctor fails closed too
                    with self.assertRaises(ClientError) as dctx:
                        MuseMcpClient(session, ClientStateStore(state_dir)).doctor()
                    self.assertEqual(dctx.exception.exit_code, EXIT_CONFIG)
                    self.assertNotIn('opaque-val', str(dctx.exception))

            # Explicit transparent_egress opt-in reports non-secret transport details
            with mock.patch.dict(os.environ, {'SYNTH_SUR': 'opaque-val'}, clear=False):
                t_auth = SurrogateConnectorAuthorizer(
                    env_var='SYNTH_SUR',
                    transport_mode='transparent_egress',
                )
                t_doc = MuseMcpClient(
                    McpSession('https://mailbox.example.test/mcp', t_auth),
                    ClientStateStore(state_dir),
                ).doctor()
                auth_out = t_doc['auth']
                assert isinstance(auth_out, dict)
                self.assertEqual(auth_out['proxy_status'], 'transparent_egress_explicit')

            # F5: HTTP 403 mentions server or edge proxy + explicit User-Agent
            tf_auth = TokenFileAuthorizer(tok)
            with self.assertRaises(ClientError) as c403:
                McpSession(f'http://127.0.0.1:{port}/mcp', tf_auth).initialize()
            self.assertEqual(c403.exception.exit_code, EXIT_AUTH)
            self.assertIn('edge proxy', c403.exception.message)
            self.assertIn(f'muse-a2a-client/{mcp_client.CLIENT_VERSION}', seen_uas)

            # peek_runner User-Agent
            peek_runner.run_peek(
                f'http://127.0.0.1:{port}/peek/muse',
                base / 'peek.json',
                clock=lambda: 100.0,
            )
            self.assertIn('muse-a2a-peek/0.2.0rc3', seen_uas)

            # F7: Deeply nested JSON -> EXIT_PROTOCOL (no RecursionError crash)
            mode['m'] = 'deep'
            with self.assertRaises(ClientError) as cdeep:
                McpSession(f'http://127.0.0.1:{port}/mcp', tf_auth).initialize()
            self.assertEqual(cdeep.exception.exit_code, EXIT_PROTOCOL)

            # F7: Slow-drip total wall-clock timeout enforced
            mode['m'] = 'drip'
            t0 = time.monotonic()
            with self.assertRaises(ClientError) as cdrip:
                McpSession(f'http://127.0.0.1:{port}/mcp', tf_auth, timeout=1.0).initialize()
            elapsed = time.monotonic() - t0
            self.assertEqual(cdrip.exception.exit_code, EXIT_TRANSPORT)
            self.assertEqual(cdrip.exception.error_code, 'timeout')
            self.assertLess(elapsed, 3.0)

            # F7: Empty SSE data: heartbeat skipped cleanly
            mode['m'] = 'sse_empty'
            s_sse = McpSession(f'http://127.0.0.1:{port}/mcp', tf_auth)
            orig_send = s_sse._send

            def send_with_202(
                payload: dict[str, object],
                *,
                expect_response: bool = True,
                extra_redact: tuple[str, ...] = (),
            ) -> tuple[int, str, bytes]:
                if not expect_response:
                    mode['m'] = 'notify'
                return orig_send(
                    payload,
                    expect_response=expect_response,
                    extra_redact=extra_redact,
                )

            with mock.patch.object(s_sse, '_send', side_effect=send_with_202):
                init_sse = s_sse.initialize()
            self.assertEqual(init_sse['protocolVersion'], '2025-11-25')


class AuditRemediationR2Tests(unittest.TestCase):
    def _make_scripted_proxy(
        self,
        dst_port: int,
        plan: list[object],
        wire_log: list[tuple[str | None, str]],
    ) -> ThreadingHTTPServer:
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def do_POST(self) -> None:
                length = int(self.headers.get('Content-Length', '0'))
                body = self.rfile.read(length)
                parsed = json.loads(body)
                params = parsed.get('params') or {}
                msg = params.get('message') or {}
                mid = msg.get('messageId') if isinstance(msg, dict) else None
                with lock:
                    act = plan.pop(0) if plan else 'pass'
                label = act if isinstance(act, str) else getattr(act, '__name__', 'fn')
                wire_log.append((str(mid) if mid else None, label))

                def fwd() -> tuple[int, bytes]:
                    conn = http.client.HTTPConnection('127.0.0.1', dst_port, timeout=10)
                    try:
                        hdrs = {
                            k: v for k, v in self.headers.items() if k.lower() != 'host'
                        }
                        conn.request('POST', self.path, body, hdrs)
                        resp = conn.getresponse()
                        return resp.status, resp.read()
                    finally:
                        conn.close()

                def send_out(status: int, payload: bytes) -> None:
                    try:
                        self.send_response(status)
                        self.send_header('Content-Type', 'application/json')
                        self.send_header('Content-Length', str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                    except OSError:
                        pass

                if callable(act):
                    act(self, fwd, send_out)
                    return
                if act == 'pass':
                    try:
                        st, out = fwd()
                        send_out(st, out)
                    except OSError:
                        self.close_connection = True
                    return
                if act == 'drop_before':
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                if act == 'drop_after':
                    fwd()
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                if isinstance(act, str) and act.startswith('rpc'):
                    err = {
                        'jsonrpc': '2.0',
                        'id': parsed.get('id'),
                        'error': {'code': int(act[3:]), 'message': 'synthetic'},
                    }
                    send_out(200, json.dumps(err).encode('utf-8'))
                    return
                send_out(int(str(act)), b'{}')

        srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        srv.daemon_threads = True
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(srv.shutdown)
        return srv

    def test_m1_overlapping_reconcile_and_lock_hygiene(self) -> None:
        for real_receiver in (False, True):
            with self.subTest(real_receiver=real_receiver):
                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp).resolve()
                    os.chmod(base, 0o700)
                    muse = _Bridge(base, 'muse', 'hermes')
                    hermes = _Bridge(base, 'hermes', 'muse')
                    if real_receiver:
                        hermes.set_cfg(max_pending=1)
                    plan: list[object] = []
                    wire_log: list[tuple[str | None, str]] = []
                    proxy = self._make_scripted_proxy(hermes.port, plan, wire_log)
                    pport = int(proxy.server_address[1])
                    _pair(muse, hermes, url_ab=f'http://127.0.0.1:{pport}/agents/hermes')
                    muse.start()
                    hermes.start()
                    self.addCleanup(muse.stop)
                    self.addCleanup(hermes.stop)

                    filler_tid = ''
                    if real_receiver:
                        rc_f, data_f = muse.cli(
                            'send-message',
                            '--to',
                            'hermes',
                            '--idempotency-key',
                            'filler',
                            '--text-stdin',
                            inp='fill',
                        )
                        self.assertEqual(rc_f, EXIT_OK)
                        filler_tid = _task_id(data_f)

                    b_done = threading.Event()

                    def slow_a(
                        _h: object,
                        fwd: object,
                        send_out: object,
                        *,
                        _real: bool = real_receiver,
                        _evt: threading.Event = b_done,
                    ) -> None:
                        assert callable(fwd) and callable(send_out)
                        res = fwd() if _real else None
                        _evt.wait(3.5)
                        time.sleep(0.15)
                        if _real and isinstance(res, tuple):
                            send_out(res[0], res[1])
                        else:
                            send_out(401, b'{}')

                    def lost_b(
                        handler: BaseHTTPRequestHandler,
                        fwd: object,
                        _send_out: object,
                        *,
                        _evt: threading.Event = b_done,
                    ) -> None:
                        assert callable(fwd)
                        fwd()
                        handler.close_connection = True
                        try:
                            handler.connection.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        _evt.set()

                    plan.extend([slow_a, lost_b])
                    args = ('send-message', '--to', 'hermes', '--idempotency-key', 'k-ov')
                    rc_a, err_a = muse.cli('--timeout', '1', *args, '--text-stdin', inp='payload')
                    self.assertEqual(rc_a, EXIT_AMBIGUOUS, err_a)
                    if real_receiver:
                        self.assertEqual(hermes.cli('inbox-claim', filler_tid)[0], EXIT_OK)
                        rc_fr, _ = hermes.cli(
                            'inbox-reply',
                            filler_tid,
                            '--text-stdin',
                            inp='free',
                        )
                        self.assertEqual(rc_fr, EXIT_OK)
                    rc_b, err_b = muse.cli(*args, '--text-stdin', '--reconcile', inp='payload')
                    self.assertEqual(rc_b, EXIT_AMBIGUOUS, err_b)
                    time.sleep(0.4)

                    _, h_list = hermes.cli('inbox-list')
                    h_ids = h_list['task_ids']
                    assert isinstance(h_ids, list)
                    self.assertEqual(len(h_ids), 1)
                    tid = str(h_ids[0])
                    self.assertEqual(hermes.cli('inbox-claim', tid)[0], EXIT_OK)
                    self.assertEqual(
                        hermes.cli('inbox-reply', tid, '--text-stdin', inp='answer')[0],
                        EXIT_OK,
                    )
                    rc_rec, data_rec = muse.cli(*args, '--text-stdin', '--reconcile', inp='payload')
                    self.assertEqual(rc_rec, EXIT_OK, data_rec)
                    self.assertEqual(_task_id(data_rec), tid)
                    rc_got, got = muse.cli('get-task', tid)
                    self.assertEqual(rc_got, EXIT_OK, got)
                    got_task = got['task']
                    assert isinstance(got_task, dict)
                    self.assertEqual(got_task['status'], {'state': 'TASK_STATE_COMPLETED'})
                    self.assertEqual(muse.unconfirmed(), 0)
                    self.assertEqual(peer._ASYNC_LOCKS, {})
                    self.assertEqual(peer._INPROC_HELD, set())
                    self.assertEqual(peer._LOCK_FDS, {})

    def test_m1_multiprocess_serialization_sigkill_and_conflict_wording(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            muse = _Bridge(base, 'muse', 'hermes')
            hermes = _Bridge(base, 'hermes', 'muse')
            events: list[str] = []
            ev_lock = threading.Lock()
            plan: list[object] = []
            wire_log: list[tuple[str | None, str]] = []
            proxy = self._make_scripted_proxy(hermes.port, plan, wire_log)
            pport = int(proxy.server_address[1])
            _pair(muse, hermes, url_ab=f'http://127.0.0.1:{pport}/agents/hermes')
            hermes.start()
            self.addCleanup(hermes.stop)

            def p1_delay(
                _h: object,
                _fwd: object,
                send_out: object,
            ) -> None:
                assert callable(send_out)
                with ev_lock:
                    events.append('p1_start')
                time.sleep(0.5)
                with ev_lock:
                    events.append('p1_end')
                send_out(401, b'{}')

            def p2_drop(
                handler: BaseHTTPRequestHandler,
                fwd: object,
                _send_out: object,
            ) -> None:
                assert callable(fwd)
                with ev_lock:
                    events.append('p2_start')
                fwd()
                handler.close_connection = True
                try:
                    handler.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            plan.extend([p1_delay, p2_drop])
            worker_code = (
                'import asyncio, json, sys; '
                'from pathlib import Path; '
                'import peer; from core import Fault, Store; '
                'db = Store(Path(sys.argv[1])); '
                'cfg = {"peer": "hermes", "peer_url": sys.argv[2], "peer_token": sys.argv[3]}; '
                'args = {"to": "hermes", "text": "mp", "idempotencykey": "mp-k", '
                '"reconcile": sys.argv[4] == "1"};\n'
                'try:\n'
                '    r = asyncio.run(peer.outbound(db, cfg, "muse", args))\n'
                '    print("OK", r["task"]["id"])\n'
                'except Fault as e:\n'
                '    print("ERR", str(e))'
            )
            db_path = muse.home / 'mail.db'
            peer_url = f'http://127.0.0.1:{pport}/agents/hermes'
            peer_tok = (muse.home / 'peer.token').read_text(encoding='utf-8').strip()

            p1 = subprocess.Popen(
                [sys.executable, '-B', '-c', worker_code, str(db_path), peer_url, peer_tok, '0'],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.12)
            p2 = subprocess.Popen(
                [sys.executable, '-B', '-c', worker_code, str(db_path), peer_url, peer_tok, '1'],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            out1, _ = p1.communicate(timeout=15)
            out2, _ = p2.communicate(timeout=15)
            self.assertIn('ERR', out1)
            self.assertIn('ERR', out2)
            self.assertEqual(events, ['p1_start', 'p1_end', 'p2_start'])
            self.assertEqual(hermes.count_jobs(), 1)
            self.assertEqual(muse.unconfirmed(), 1)

            # SIGKILL recovery: kill process holding byte-range lock, next process proceeds
            lock_path = db_path.parent / f'.{db_path.name}.outbound.lock'
            offset = (int(digest(['outbound', 'muse', 'mp-k'])[:8], 16) % (2**30)) + 1
            holder_code = (
                'import fcntl, os, sys, time; '
                'fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); '
                'fcntl.lockf(fd, fcntl.LOCK_EX, 1, int(sys.argv[2])); '
                'print("LOCKED", flush=True); time.sleep(30)'
            )
            holder = subprocess.Popen(
                [sys.executable, '-B', '-c', holder_code, str(lock_path), str(offset)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert holder.stdout is not None
            self.assertEqual(holder.stdout.readline().strip(), 'LOCKED')
            holder.kill()
            holder.wait(timeout=5)

            db = Store(db_path, initialize=False)
            cfg: dict[str, object] = {
                'peer': 'hermes',
                'peer_url': peer_url,
                'peer_token': peer_tok,
            }
            rec = asyncio.run(
                peer.outbound(
                    db,
                    cfg,
                    'muse',
                    {'to': 'hermes', 'text': 'mp', 'idempotencykey': 'mp-k', 'reconcile': True},
                )
            )
            rec_task = rec['task']
            assert isinstance(rec_task, dict)
            self.assertTrue(str(rec_task['id']))
            self.assertEqual(hermes.count_jobs(), 1)
            self.assertEqual(muse.unconfirmed(), 0)

            # Restored older sender DB -> receiver idempotency conflict wording
            with db.tx() as conn:
                conn.execute("DELETE FROM outgoing WHERE idem='mp-k'")
            with self.assertRaises(Fault) as c_ctx:
                asyncio.run(
                    peer.outbound(
                        db,
                        cfg,
                        'muse',
                        {'to': 'hermes', 'text': 'mp', 'idempotencykey': 'mp-k', 'reconcile': True},
                    )
                )
            c_msg = str(c_ctx.exception)
            self.assertNotIn('before acceptance', c_msg.lower())
            self.assertIn('idempotency conflict', c_msg.lower())
            self.assertIn('already accepted', c_msg.lower())
            self.assertEqual(peer._ASYNC_LOCKS, {})
            self.assertEqual(peer._INPROC_HELD, set())
            self.assertEqual(peer._LOCK_FDS, {})

    def test_m2_m3_l1_l2_l5_l6_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            muse = _Bridge(base, 'muse', 'hermes', lease=8)
            hermes = _Bridge(base, 'hermes', 'muse', lease=8)
            plan: list[object] = []
            wire_log: list[tuple[str | None, str]] = []
            proxy = self._make_scripted_proxy(hermes.port, plan, wire_log)
            pport = int(proxy.server_address[1])
            _pair(muse, hermes, url_ab=f'http://127.0.0.1:{pport}/agents/hermes')
            muse.start()
            hermes.start()
            self.addCleanup(muse.stop)
            self.addCleanup(hermes.stop)

            # M2: uncertain send followed by 401/403/413/-32602 reconcile -> exit 9 + original mid
            plan.extend(['drop_after', '401', '403', '413', 'rpc-32602'])
            z_args = ('send-message', '--to', 'hermes', '--idempotency-key', 'k-m2')
            rc0, err0 = muse.cli(*z_args, '--text-stdin', inp='m2-body')
            self.assertEqual(rc0, EXIT_AMBIGUOUS)
            err0_obj = err0['error']
            assert isinstance(err0_obj, dict)
            err0_det = err0_obj['details']
            assert isinstance(err0_det, dict)
            orig_mid = str(err0_det['message_id'])
            for label in ('401', '403', '413', 'rpc-32602'):
                rc_r, err_r = muse.cli(*z_args, '--text-stdin', '--reconcile', inp='m2-body')
                self.assertEqual(rc_r, EXIT_AMBIGUOUS, (label, err_r))
                er_obj = err_r['error']
                assert isinstance(er_obj, dict)
                er_det = er_obj['details']
                assert isinstance(er_det, dict)
                self.assertEqual(str(er_det['message_id']), orig_mid, label)
                self.assertIn('unconfirmed', str(er_obj['message']).lower(), label)
            # Own-bridge 401 during reconcile also preserves exit 9 + original message_id
            bad_tok = base / 'bad.token'
            _write_private(bad_tok, 'wrong-token\n')
            bad_res = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    str(ROOT / 'mcp_client.py'),
                    '--endpoint',
                    f'http://127.0.0.1:{muse.port}/mcp',
                    '--token-file',
                    str(bad_tok),
                    '--state-dir',
                    str(muse.state_dir),
                    '--json',
                    *z_args,
                    '--text-stdin',
                    '--reconcile',
                ],
                input='m2-body',
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(bad_res.returncode, EXIT_AMBIGUOUS)
            bad_err = json.loads(bad_res.stderr or bad_res.stdout)['error']
            self.assertEqual(bad_err['details']['message_id'], orig_mid)
            self.assertIn('unconfirmed', bad_err['message'].lower())
            self.assertEqual(muse.unconfirmed(), 1)
            rc_ok, ok_data = muse.cli(*z_args, '--text-stdin', '--reconcile', inp='m2-body')
            self.assertEqual(rc_ok, EXIT_OK, ok_data)
            self.assertEqual(hermes.count_jobs(), 1)

            # Fresh 401/403/413/-32602 still return exit 7 and allow same-key corrected retry
            for act in ('401', '403', '413', 'rpc-32602'):
                plan.append(act)
                f_args = ('send-message', '--to', 'hermes', '--idempotency-key', f'fresh-{act}')
                rc_f1, _ = muse.cli(*f_args, '--text-stdin', inp='bad')
                self.assertEqual(rc_f1, EXIT_TOOL_ERROR, act)
                rc_f2, _ = muse.cli(*f_args, '--text-stdin', inp='good')
                self.assertEqual(rc_f2, EXIT_OK, act)

            # M3: inbox-release refuses (exit 9) while reply outcome is uncertain
            h_plan: list[object] = []
            h_log: list[tuple[str | None, str]] = []
            h_proxy = self._make_scripted_proxy(hermes.port, h_plan, h_log)
            h_url = f'http://127.0.0.1:{h_proxy.server_address[1]}/mcp'

            def drop_tools_call(
                handler: BaseHTTPRequestHandler,
                fwd: object,
                send_out: object,
            ) -> None:
                assert callable(fwd) and callable(send_out)
                if h_log and len(h_log) <= 2:
                    st, out = fwd()
                    send_out(st, out)
                    return
                fwd()
                handler.close_connection = True
                try:
                    handler.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            _, m3_sent = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'k-m3',
                '--text-stdin',
                inp='q-m3',
            )
            m3_tid = _task_id(m3_sent)
            self.assertEqual(hermes.cli('inbox-claim', m3_tid, url=h_url)[0], EXIT_OK)
            h_log.clear()
            h_plan.extend(['pass', 'pass', drop_tools_call])
            rc_rep, _ = hermes.cli('inbox-reply', m3_tid, '--text-stdin', inp='a-m3', url=h_url)
            self.assertEqual(rc_rep, EXIT_AMBIGUOUS)
            rc_rel, rel_err = hermes.cli('inbox-release', m3_tid, url=h_url)
            self.assertEqual(rc_rel, EXIT_AMBIGUOUS)
            rel_obj = rel_err['error']
            assert isinstance(rel_obj, dict)
            self.assertEqual(rel_obj['code'], 'reply_unconfirmed')
            rc_rep2, _ = hermes.cli('inbox-reply', m3_tid, '--text-stdin', inp='a-m3', url=h_url)
            self.assertEqual(rc_rep2, EXIT_OK)

            # L1: late reconcile past retention refreshes outgoing.created so get-task works
            plan.append('drop_before')
            l1_args = ('send-message', '--to', 'hermes', '--idempotency-key', 'k-l1')
            self.assertEqual(muse.cli(*l1_args, '--text-stdin', inp='old')[0], EXIT_AMBIGUOUS)
            conn_w = sqlite3.connect(muse.home / 'mail.db', timeout=5)
            try:
                conn_w.execute(
                    "UPDATE outgoing SET created=created-? WHERE idem='k-l1'",
                    (8 * 86400,),
                )
                conn_w.commit()
            finally:
                conn_w.close()
            rc_l1, d_l1 = muse.cli(*l1_args, '--text-stdin', '--reconcile', inp='old')
            self.assertEqual(rc_l1, EXIT_OK)
            self.assertEqual(muse.cli('get-task', _task_id(d_l1))[0], EXIT_OK)

            # L2: fresh client state wrong text against bridge key -> exit 8 without locking key
            fresh_state = base / 'fresh-cli'
            self.assertEqual(
                muse.cli(
                    'send-message',
                    '--to',
                    'hermes',
                    '--idempotency-key',
                    'k-l2',
                    '--text-stdin',
                    inp='right',
                )[0],
                EXIT_OK,
            )
            fresh_wrong = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    str(ROOT / 'mcp_client.py'),
                    '--endpoint',
                    f'http://127.0.0.1:{muse.port}/mcp',
                    '--token-file',
                    str(muse.home / 'muse.mcp.token'),
                    '--state-dir',
                    str(fresh_state),
                    '--json',
                    'send-message',
                    '--to',
                    'hermes',
                    '--idempotency-key',
                    'k-l2',
                    '--text-stdin',
                ],
                input='wrong',
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(fresh_wrong.returncode, EXIT_CONFLICT)
            fresh_right = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    str(ROOT / 'mcp_client.py'),
                    '--endpoint',
                    f'http://127.0.0.1:{muse.port}/mcp',
                    '--token-file',
                    str(muse.home / 'muse.mcp.token'),
                    '--state-dir',
                    str(fresh_state),
                    '--json',
                    'send-message',
                    '--to',
                    'hermes',
                    '--idempotency-key',
                    'k-l2',
                    '--text-stdin',
                ],
                input='right',
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(fresh_right.returncode, EXIT_OK)

            # L5: response_too_large mentions --max-response-bytes
            rc_l5, d_l5 = muse.cli(
                'send-message',
                '--to',
                'hermes',
                '--idempotency-key',
                'k-l5',
                '--text-stdin',
                inp='x' * 2000,
            )
            self.assertEqual(rc_l5, EXIT_OK)
            s_cap = McpSession(
                f'http://127.0.0.1:{muse.port}/mcp',
                TokenFileAuthorizer(muse.home / 'muse.mcp.token'),
                max_response_bytes=1024,
            )
            with self.assertRaises(ClientError) as cap_ctx:
                s_cap.call_tool('get_task', {'task_id': _task_id(d_l5)})
            self.assertIn('--max-response-bytes', cap_ctx.exception.message)

            # L6: native lone surrogate rejected before reservation
            db_l6 = Store(base / 'l6.db')
            cfg_l6: dict[str, object] = {
                'peer': 'hermes',
                'peer_url': f'http://127.0.0.1:{pport}/agents/hermes',
                'peer_token': (muse.home / 'peer.token').read_text(encoding='utf-8').strip(),
            }
            with self.assertRaises(Fault) as sur_ctx:
                asyncio.run(
                    peer.outbound(
                        db_l6,
                        cfg_l6,
                        'muse',
                        {'to': 'hermes', 'text': 'bad \ud800', 'idempotencykey': 'k-l6'},
                    )
                )
            self.assertEqual(str(sur_ctx.exception), 'Invalid parameters')
            self.assertEqual(Store(base / 'l6.db', initialize=False).inspect()['unconfirmed'], 0)
            ok_l6 = asyncio.run(
                peer.outbound(
                    db_l6,
                    cfg_l6,
                    'muse',
                    {'to': 'hermes', 'text': 'clean', 'idempotencykey': 'k-l6'},
                )
            )
            self.assertIn('task', ok_l6)
