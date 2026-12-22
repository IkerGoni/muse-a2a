"""Acceptance tests for parameterized bridge init, safe diagnostics, and credential recovery."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import bridge
from core import Fault, Store

ROOT = Path(__file__).resolve().parent.parent
RESERVED_PORTS = frozenset({8788, 18787, 28789})


def _free_ports(count: int = 2) -> list[int]:
    picked: list[int] = []
    socks: list[socket.socket] = []
    try:
        while len(picked) < count:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(('127.0.0.1', 0))
            port = int(s.getsockname()[1])
            if port in RESERVED_PORTS or port in picked:
                s.close()
                continue
            picked.append(port)
            socks.append(s)
        return picked
    finally:
        for s in socks:
            s.close()


def _cli(home: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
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


def _post_mcp_status(port: int, bearer: str) -> int:
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping', 'params': {}})
    try:
        conn.request(
            'POST',
            '/mcp',
            body,
            {
                'Authorization': f'Bearer {bearer}',
                'Content-Type': 'application/json',
                'MCP-Protocol-Version': '2025-11-25',
                'Accept': 'application/json, text/event-stream',
            },
        )
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


class BridgeInitAndDiagnosticsTests(unittest.TestCase):
    def test_defaults_and_parameterized_identities_and_doctor_safety(self) -> None:
        p1, p2, p3, p4, p5, p6 = _free_ports(6)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)

            # 1. Default init remains muse/hermes
            h_def = base / 'default'
            res_def = _cli(
                h_def,
                ['init', '--non-interactive', '--port', str(p1), '--peek-port', str(p2), '--json'],
            )
            self.assertEqual(res_def.returncode, 0, res_def.stderr)
            cfg_def = json.loads((h_def / 'config.json').read_text(encoding='utf-8'))
            self.assertEqual(cfg_def['mailbox'], 'muse')
            self.assertEqual(cfg_def['peer'], 'hermes')
            self.assertTrue((h_def / 'muse.mcp.token').exists())
            self.assertTrue((h_def / 'hermes.a2a.token').exists())

            # 2. Two independent custom instances on one host (hermes/muse and muse/hermes)
            h_hermes = base / 'hermes'
            h_muse = base / 'muse'
            res_h = _cli(
                h_hermes,
                [
                    'init',
                    '--non-interactive',
                    '--mailbox',
                    'hermes',
                    '--peer',
                    'muse',
                    '--port',
                    str(p3),
                    '--peek-port',
                    str(p4),
                    '--json',
                ],
            )
            res_m = _cli(
                h_muse,
                [
                    'init',
                    '--non-interactive',
                    '--mailbox',
                    'muse',
                    '--peer',
                    'hermes',
                    '--port',
                    str(p5),
                    '--peek-port',
                    str(p6),
                    '--json',
                ],
            )
            self.assertEqual(res_h.returncode, 0, res_h.stderr)
            self.assertEqual(res_m.returncode, 0, res_m.stderr)

            cfg_h = json.loads((h_hermes / 'config.json').read_text(encoding='utf-8'))
            tok_h_mcp = (h_hermes / 'hermes.mcp.token').read_text(encoding='utf-8').strip()
            tok_h_a2a = (h_hermes / 'muse.a2a.token').read_text(encoding='utf-8').strip()
            secret_h = str(cfg_h['secret'])

            doc_h = _cli(h_hermes, ['doctor', '--json'])
            self.assertEqual(doc_h.returncode, 0, doc_h.stderr)
            doc_data = json.loads(doc_h.stdout)
            self.assertEqual(doc_data['mailbox'], 'hermes')
            self.assertEqual(doc_data['peer'], 'muse')
            self.assertTrue(doc_data['private_files'])
            self.assertEqual(doc_data['scopes'], {'a2a': 1, 'mcp': 1})

            # Diagnostics/init MUST never expose secret, tokens, or prefixes/suffixes
            for output in (res_h.stdout, res_h.stderr, doc_h.stdout, doc_h.stderr):
                for needle in (
                    secret_h,
                    secret_h[:8],
                    secret_h[-8:],
                    tok_h_mcp,
                    tok_h_mcp[:8],
                    tok_h_mcp[-8:],
                    tok_h_a2a,
                    tok_h_a2a[:8],
                    tok_h_a2a[-8:],
                ):
                    self.assertNotIn(needle, output)

            # probe.py defaults to config peer ('muse') for custom bridge
            proc = subprocess.Popen(
                [sys.executable, '-B', str(ROOT / 'bridge.py'), 'serve'],
                cwd=ROOT,
                env=dict(os.environ, MUSE_HOME=str(h_hermes)),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                for _ in range(150):
                    try:
                        conn = http.client.HTTPConnection('127.0.0.1', p4, timeout=1)
                        try:
                            conn.request('GET', '/peek/hermes')
                            resp = conn.getresponse()
                            resp.read()
                            if resp.status == 200:
                                break
                        finally:
                            conn.close()
                    except OSError:
                        time.sleep(0.03)
                probe_res = subprocess.run(
                    [sys.executable, '-B', str(ROOT / 'probe.py')],
                    cwd=ROOT,
                    env=dict(os.environ, MUSE_HOME=str(h_hermes)),
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(probe_res.returncode, 0, probe_res.stderr)
                self.assertEqual(json.loads(probe_res.stdout)['status'], 'TASK_STATE_SUBMITTED')
            finally:
                proc.terminate()
                proc.communicate(timeout=10)

    def test_invalid_conflicting_existing_state_and_partial_init_rollback(self) -> None:
        p1, p2 = _free_ports(2)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)

            # Invalid identities
            for bad_name in ('UPPER', 'has space', '../evil', 'a' * 49, 'bad\nname'):
                res = _cli(
                    base / 'bad',
                    [
                        'init',
                        '--non-interactive',
                        '--mailbox',
                        bad_name,
                        '--peer',
                        'muse',
                        '--port',
                        str(p1),
                        '--peek-port',
                        str(p2),
                        '--json',
                    ],
                )
                self.assertEqual(res.returncode, 1, bad_name)
                self.assertFalse((base / 'bad').exists())

            # Conflicting mailbox == peer
            same = _cli(
                base / 'same',
                [
                    'init',
                    '--non-interactive',
                    '--mailbox',
                    'muse',
                    '--peer',
                    'muse',
                    '--port',
                    str(p1),
                    '--peek-port',
                    str(p2),
                    '--json',
                ],
            )
            self.assertEqual(same.returncode, 1)
            self.assertIn('must differ', same.stderr)

            # Conflict with local_inbox default alias 'local'
            loc_conflict = _cli(
                base / 'loc',
                [
                    'init',
                    '--non-interactive',
                    '--mailbox',
                    'local',
                    '--peer',
                    'hermes',
                    '--enable-local-inbox',
                    '--port',
                    str(p1),
                    '--peek-port',
                    str(p2),
                    '--json',
                ],
            )
            self.assertEqual(loc_conflict.returncode, 1)
            self.assertIn('conflicts', loc_conflict.stderr)

            # Existing runtime files without config.json are preserved untouched
            existing = base / 'existing'
            existing.mkdir(mode=0o700)
            os.chmod(existing, 0o700)
            sentinel = existing / 'mail.db'
            sentinel.write_bytes(b'preserve-me')
            os.chmod(sentinel, 0o600)
            refuse = _cli(
                existing,
                ['init', '--non-interactive', '--port', str(p1), '--peek-port', str(p2), '--json'],
            )
            self.assertEqual(refuse.returncode, 1)
            self.assertIn('existing runtime files', refuse.stderr)
            self.assertEqual(sentinel.read_bytes(), b'preserve-me')
            self.assertFalse((existing / 'config.json').exists())

            # Already initialized config.json refused and preserved
            inited = base / 'inited'
            ok = _cli(
                inited,
                ['init', '--non-interactive', '--port', str(p1), '--peek-port', str(p2), '--json'],
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            orig_cfg = (inited / 'config.json').read_bytes()
            again = _cli(
                inited,
                ['init', '--non-interactive', '--port', str(p1), '--peek-port', str(p2), '--json'],
            )
            self.assertEqual(again.returncode, 1)
            self.assertIn('Already initialized', again.stderr)
            self.assertEqual((inited / 'config.json').read_bytes(), orig_cfg)

            # Partial initialization failure cleans up newly created files; retry succeeds
            partial = base / 'partial'
            real_token = bridge.token
            calls = {'n': 0}

            def fail_second_token(
                db: Store,
                actor: str,
                scope: str,
                revoke: bool = False,
                *,
                home: Path | None = None,
            ) -> dict[str, object]:
                calls['n'] += 1
                if calls['n'] == 2:
                    raise Fault('simulated second token failure')
                return real_token(db, actor, scope, revoke, home=home)

            with (
                mock.patch.object(bridge, 'HOME', partial),
                mock.patch.object(bridge, 'token', side_effect=fail_second_token),
                self.assertRaises(Fault),
            ):
                bridge.main(
                    [
                        'init',
                        '--non-interactive',
                        '--mailbox',
                        'hermes',
                        '--peer',
                        'muse',
                        '--port',
                        str(p1),
                        '--peek-port',
                        str(p2),
                    ]
                )
            self.assertFalse(partial.exists())
            retry = _cli(
                partial,
                [
                    'init',
                    '--non-interactive',
                    '--mailbox',
                    'hermes',
                    '--peer',
                    'muse',
                    '--port',
                    str(p1),
                    '--peek-port',
                    str(p2),
                    '--json',
                ],
            )
            self.assertEqual(retry.returncode, 0, retry.stderr)

    def test_safe_eight_step_disposable_credential_recovery(self) -> None:
        port, peek_port = _free_ports(2)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            home = base / 'state'
            quarantine = base / 'quarantine'
            quarantine.mkdir(mode=0o700)
            os.chmod(quarantine, 0o700)

            res = _cli(
                home,
                [
                    'init',
                    '--non-interactive',
                    '--mailbox',
                    'muse',
                    '--peer',
                    'hermes',
                    '--port',
                    str(port),
                    '--peek-port',
                    str(peek_port),
                    '--json',
                ],
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            old_mcp = (home / 'muse.mcp.token').read_text(encoding='utf-8').strip()
            orig_a2a = (home / 'hermes.a2a.token').read_text(encoding='utf-8').strip()

            proc = subprocess.Popen(
                [sys.executable, '-B', str(ROOT / 'bridge.py'), 'serve'],
                cwd=ROOT,
                env=dict(os.environ, MUSE_HOME=str(home)),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            def stop_proc() -> None:
                proc.terminate()
                proc.communicate(timeout=10)

            self.addCleanup(stop_proc)
            ready = threading.Event()
            for _ in range(150):
                try:
                    if _post_mcp_status(port, old_mcp) == 200:
                        ready.set()
                        break
                except OSError:
                    time.sleep(0.03)
            self.assertTrue(ready.is_set())

            # Step 2: revoke affected credential
            rev = _cli(home, ['token', 'revoke', 'muse', 'mcp', '--json'])
            self.assertEqual(rev.returncode, 0, rev.stderr)
            self.assertNotIn(old_mcp, rev.stdout)

            # Step 3: quarantine stale .token file
            shutil.move(str(home / 'muse.mcp.token'), str(quarantine / 'muse.mcp.token.revoked'))

            # Step 4: issue replacement securely without printing secret
            add = _cli(home, ['token', 'add', 'muse', 'mcp', '--json'])
            self.assertEqual(add.returncode, 0, add.stderr)
            new_mcp = (home / 'muse.mcp.token').read_text(encoding='utf-8').strip()
            self.assertNotEqual(new_mcp, old_mcp)
            self.assertNotIn(new_mcp, add.stdout)

            # Steps 6-7: revoked returns HTTP 401 (with valid protocol headers), replacement 200
            self.assertEqual(_post_mcp_status(port, old_mcp), 401)
            self.assertEqual(_post_mcp_status(port, new_mcp), 200)

            # Step 8: unrelated a2a credential and doctor state preserved
            self.assertEqual(
                (home / 'hermes.a2a.token').read_text(encoding='utf-8').strip(),
                orig_a2a,
            )
            doc = _cli(home, ['doctor', '--json'])
            self.assertEqual(doc.returncode, 0, doc.stderr)
            doc_data = json.loads(doc.stdout)
            self.assertTrue(doc_data['private_files'])
            self.assertEqual(doc_data['scopes'], {'a2a': 1, 'mcp': 1})
