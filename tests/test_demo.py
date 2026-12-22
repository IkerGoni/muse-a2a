"""Tests for dynamic loopback demo, healthcheck, and container listen-host guard."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from bridge import resolve_listen_host
from core import Fault
from demo import RESERVED_PORTS, _pick_ports, run_demo


def _free_ports() -> tuple[int, int]:
    picked: list[int] = []
    socks: list[socket.socket] = []
    try:
        while len(picked) < 2:
            s = socket.socket()
            s.bind(('127.0.0.1', 0))
            p = int(s.getsockname()[1])
            if p in RESERVED_PORTS or p in picked:
                s.close()
                continue
            picked.append(p)
            socks.append(s)
        return picked[0], picked[1]
    finally:
        for s in socks:
            s.close()


class ListenHostGuardTests(unittest.TestCase):
    def test_defaults_and_loopback_allowed(self) -> None:
        self.assertEqual(resolve_listen_host({}, in_container=False), '127.0.0.1')
        self.assertEqual(
            resolve_listen_host({'MUSE_LISTEN_HOST': '127.0.0.1'}, in_container=False),
            '127.0.0.1',
        )
        self.assertEqual(
            resolve_listen_host({'MUSE_LISTEN_HOST': '::1'}, in_container=False),
            '::1',
        )

    def test_wildcard_restricted_to_explicit_container_mode(self) -> None:
        with self.assertRaises(Fault):
            resolve_listen_host({'MUSE_LISTEN_HOST': '0.0.0.0'}, in_container=False)
        with self.assertRaises(Fault):
            resolve_listen_host(
                {'MUSE_LISTEN_HOST': '0.0.0.0', 'MUSE_ALLOW_CONTAINER_LISTEN': '1'},
                in_container=False,
            )
        with self.assertRaises(Fault):
            resolve_listen_host({'MUSE_LISTEN_HOST': '0.0.0.0'}, in_container=True)
        self.assertEqual(
            resolve_listen_host(
                {'MUSE_LISTEN_HOST': '0.0.0.0', 'MUSE_ALLOW_CONTAINER_LISTEN': '1'},
                in_container=True,
            ),
            '0.0.0.0',
        )
        with self.assertRaises(Fault):
            resolve_listen_host({'MUSE_LISTEN_HOST': '192.0.2.10'}, in_container=True)


class DemoAndHealthcheckTests(unittest.TestCase):
    def test_run_demo_dynamic_ports(self) -> None:
        port, peek_port = _pick_ports()
        self.assertNotIn(port, RESERVED_PORTS)
        self.assertNotIn(peek_port, RESERVED_PORTS)
        self.assertNotEqual(port, peek_port)
        before_dirs = set(Path(tempfile.gettempdir()).glob('muse-a2a-demo-*'))
        summary = run_demo()
        after_dirs = set(Path(tempfile.gettempdir()).glob('muse-a2a-demo-*'))
        self.assertTrue(summary['ok'])
        self.assertNotIn(summary['port'], RESERVED_PORTS)
        self.assertNotIn(summary['peek_port'], RESERVED_PORTS)
        self.assertEqual(summary['a2a_state'], 'TASK_STATE_COMPLETED')
        self.assertTrue(summary['health_before'])
        self.assertTrue(summary['health_after_restart'])
        self.assertTrue(summary['local_inbox_replay_identical'])
        self.assertEqual(summary['local_inbox_export_mode'], '0o600')
        self.assertTrue(summary['temp_home_cleaned'])
        self.assertEqual(after_dirs - before_dirs, set())

    def test_bridge_demo_cli(self) -> None:
        proc = subprocess.run(
            [sys.executable, '-B', 'bridge.py', 'demo', '--json'],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data['ok'])
        self.assertNotIn(data['port'], RESERVED_PORTS)
        self.assertNotIn(data['peek_port'], RESERVED_PORTS)

    def test_healthcheck_fails_when_not_listening(self) -> None:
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
            hc = subprocess.run(
                [sys.executable, '-B', 'bridge.py', 'healthcheck', '--json'],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(hc.returncode, 1)
            payload = json.loads(hc.stdout)
            self.assertFalse(payload['ok'])
