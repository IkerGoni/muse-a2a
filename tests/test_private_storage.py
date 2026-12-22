"""Tests enforcing runtime private storage guarantees across core, bridge, inbox, and probe."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import (
    Fault,
    Store,
    read_private_regular_file,
    read_private_text_file,
    validate_private_dir,
    validate_private_regular_file,
)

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


def _run_script(
    script: str,
    home: Path,
    args: list[str],
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, MUSE_HOME=str(home))
    env.pop('MUSE_LISTEN_HOST', None)
    env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
    return subprocess.run(
        [sys.executable, '-B', str(ROOT / script), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def _init_home(
    home: Path,
    *,
    enable_local_inbox: bool = False,
) -> tuple[int, int]:
    port, peek_port = _free_ports(2)
    args = [
        'init',
        '--non-interactive',
        '--port',
        str(port),
        '--peek-port',
        str(peek_port),
        '--json',
    ]
    if enable_local_inbox:
        args.append('--enable-local-inbox')
    proc = _run_script('bridge.py', home, args)
    if proc.returncode != 0:
        raise AssertionError(f'bridge.py init failed: {proc.stderr}')
    return port, peek_port


class PrivateFileHelperTests(unittest.TestCase):
    def test_accepts_private_0600_and_0400_files_in_0700_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp) / 'priv'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            f600 = priv / 'rw.txt'
            f600.write_text('hello-600', encoding='utf-8')
            os.chmod(f600, 0o600)
            f400 = priv / 'ro.txt'
            f400.write_text('hello-400', encoding='utf-8')
            os.chmod(f400, 0o400)
            try:
                self.assertEqual(read_private_text_file(f600, 'rw.txt'), 'hello-600')
                self.assertEqual(read_private_text_file(f400, 'ro.txt'), 'hello-400')
            finally:
                os.chmod(f400, 0o600)

    def test_rejects_bad_dir_perms_symlink_hardlink_exec_uid_and_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            priv = base / 'priv'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            target = priv / 'secret.txt'
            target.write_text('secret-data', encoding='utf-8')
            os.chmod(target, 0o600)

            # Loose directory permissions
            os.chmod(priv, 0o755)
            with self.assertRaises(Fault):
                read_private_text_file(target, 'secret.txt')
            os.chmod(priv, 0o700)

            # Symlinked directory
            dir_link = base / 'dir_link'
            os.symlink(priv, dir_link)
            with self.assertRaises(Fault):
                validate_private_dir(dir_link, 'state directory')

            # Loose file permissions (0644 and executable 0700)
            for bad_mode in (0o644, 0o640, 0o700):
                os.chmod(target, bad_mode)
                with self.assertRaises(Fault):
                    read_private_text_file(target, 'secret.txt')
            os.chmod(target, 0o600)

            # Symlinked file and broken symlink
            sym = priv / 'sym.txt'
            os.symlink(target, sym)
            with self.assertRaises(Fault):
                read_private_text_file(sym, 'sym.txt')
            broken = priv / 'broken.txt'
            os.symlink(priv / 'missing.txt', broken)
            with self.assertRaises(Fault):
                read_private_text_file(broken, 'broken.txt')
            sym.unlink()
            broken.unlink()

            # Hardlinked file (st_nlink > 1)
            hard = base / 'hard.txt'
            os.link(target, hard)
            try:
                with self.assertRaises(Fault):
                    read_private_text_file(target, 'secret.txt')
            finally:
                hard.unlink()

            # Oversized file
            with self.assertRaises(Fault):
                read_private_regular_file(target, 'secret.txt', max_bytes=4)

            # Wrong UID
            with mock.patch('os.geteuid', return_value=os.geteuid() + 1):
                with self.assertRaises(Fault):
                    validate_private_dir(priv, 'state directory')
                with self.assertRaises(Fault):
                    validate_private_regular_file(target, 'secret.txt')


class StorePrivateStorageTests(unittest.TestCase):
    def test_store_creates_0600_db_under_permissive_umask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp) / 'home'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            db_path = priv / 'mail.db'
            old_umask = os.umask(0o022)
            try:
                store = Store(db_path, initialize=True)
                self.assertEqual(os.lstat(db_path).st_mode & 0o177, 0)
                store.receive(
                    'peer',
                    {'messageId': 'm1', 'role': 'ROLE_USER', 'parts': [{'text': 'hi'}]},
                )
                for suffix in ('', '-wal', '-shm'):
                    candidate = priv / ('mail.db' + suffix)
                    if os.path.lexists(candidate):
                        self.assertEqual(os.lstat(candidate).st_mode & 0o177, 0)
            finally:
                os.umask(old_umask)

    def test_store_initialize_fails_closed_on_insecure_dir_db_and_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            priv = base / 'home'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            db_path = priv / 'mail.db'
            Store(db_path, initialize=True)

            # 0755 parent directory
            os.chmod(priv, 0o755)
            try:
                with self.assertRaises(Fault):
                    Store(db_path, initialize=True)
            finally:
                os.chmod(priv, 0o700)

            # Symlinked parent directory
            dir_link = base / 'home_link'
            os.symlink(priv, dir_link)
            with self.assertRaises(Fault):
                Store(dir_link / 'mail.db', initialize=True)

            # 0644 existing mail.db
            os.chmod(db_path, 0o644)
            try:
                with self.assertRaises(Fault):
                    Store(db_path, initialize=True)
            finally:
                os.chmod(db_path, 0o600)

            # Hardlinked existing mail.db
            db_hard = base / 'mail_hard.db'
            os.link(db_path, db_hard)
            try:
                with self.assertRaises(Fault):
                    Store(db_path, initialize=True)
            finally:
                db_hard.unlink()

            # Symlinked mail.db
            sym_dir = base / 'sym_home'
            sym_dir.mkdir(mode=0o700)
            os.chmod(sym_dir, 0o700)
            sym_db = sym_dir / 'mail.db'
            os.symlink(db_path, sym_db)
            with self.assertRaises(Fault):
                Store(sym_db, initialize=True)

            # Existing -wal and -shm sidecars with 0644, symlink, or hardlink
            for suffix in ('-wal', '-shm'):
                sidecar = priv / ('mail.db' + suffix)
                sidecar.write_bytes(b'')
                os.chmod(sidecar, 0o644)
                try:
                    with self.assertRaises(Fault):
                        Store(db_path, initialize=True)
                finally:
                    sidecar.unlink(missing_ok=True)

                real_target = base / f'target{suffix}'
                real_target.write_bytes(b'')
                os.chmod(real_target, 0o600)
                os.symlink(real_target, sidecar)
                try:
                    with self.assertRaises(Fault):
                        Store(db_path, initialize=True)
                finally:
                    sidecar.unlink(missing_ok=True)

                sidecar.write_bytes(b'')
                os.chmod(sidecar, 0o600)
                sidecar_hard = base / f'hard{suffix}'
                os.link(sidecar, sidecar_hard)
                try:
                    with self.assertRaises(Fault):
                        Store(db_path, initialize=True)
                finally:
                    sidecar_hard.unlink(missing_ok=True)
                    sidecar.unlink(missing_ok=True)

            # Wrong UID on parent dir or db
            with mock.patch('os.geteuid', return_value=os.geteuid() + 1):
                with self.assertRaises(Fault):
                    Store(db_path, initialize=True)


class BridgePrivateStorageTests(unittest.TestCase):
    def _assert_serve_and_token_fail_closed(
        self,
        home: Path,
        port: int,
        peek_port: int,
    ) -> None:
        for cmd in (
            ['serve'],
            ['token', 'add', 'extra', 'mcp', '--json'],
            ['token', 'revoke', 'muse', 'mcp', '--json'],
        ):
            proc = _run_script('bridge.py', home, cmd)
            self.assertNotEqual(proc.returncode, 0, f'Expected failure for {cmd}')
            self.assertNotIn('Traceback', proc.stderr)
            self.assertIn('error', proc.stderr)
        for candidate in (port, peek_port):
            with socket.socket() as sock:
                self.assertNotEqual(sock.connect_ex(('127.0.0.1', candidate)), 0)

    def test_serve_and_token_fail_closed_on_perms_symlinks_and_hardlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / 'state'
            port, peek_port = _init_home(home)

            # 1. 0755 MUSE_HOME
            os.chmod(home, 0o755)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                os.chmod(home, 0o700)

            # 2. Symlinked MUSE_HOME
            home_link = base / 'state_link'
            os.symlink(home, home_link)
            self._assert_serve_and_token_fail_closed(home_link, port, peek_port)

            # 3. 0644 config.json
            cfg_path = home / 'config.json'
            os.chmod(cfg_path, 0o644)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                os.chmod(cfg_path, 0o600)

            # 4. 0644 mail.db (also verify doctor still reports cleanly without mutating)
            db_path = home / 'mail.db'
            for suffix in ('-wal', '-shm'):
                (home / ('mail.db' + suffix)).unlink(missing_ok=True)
            os.chmod(db_path, 0o644)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
                doc = _run_script('bridge.py', home, ['doctor', '--json'])
                self.assertEqual(doc.returncode, 1)
                doc_data = json.loads(doc.stdout)
                self.assertEqual(doc_data['integrity'], 'insecure_permissions')
                self.assertFalse(doc_data['private_files'])
            finally:
                os.chmod(db_path, 0o600)

            # 5. Symlinked and hardlinked config.json
            cfg_backup = base / 'config.real.json'
            cfg_backup.write_bytes(cfg_path.read_bytes())
            os.chmod(cfg_backup, 0o600)
            cfg_path.unlink()
            os.symlink(cfg_backup, cfg_path)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                cfg_path.unlink()
                cfg_path.write_bytes(cfg_backup.read_bytes())
                os.chmod(cfg_path, 0o600)

            cfg_hard = base / 'config.hard.json'
            os.link(cfg_path, cfg_hard)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                cfg_hard.unlink()

            # 6. Symlinked (valid & broken), 0644, and hardlinked peer.token
            peer_tok = home / 'peer.token'
            peer_real = base / 'peer.real.token'
            peer_real.write_text('synthetic-peer-token\n', encoding='utf-8')
            os.chmod(peer_real, 0o600)

            os.symlink(peer_real, peer_tok)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                peer_tok.unlink()

            os.symlink(base / 'nonexistent.token', peer_tok)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                peer_tok.unlink()

            peer_tok.write_text('synthetic-peer-token\n', encoding='utf-8')
            os.chmod(peer_tok, 0o644)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                os.chmod(peer_tok, 0o600)

            peer_hard = base / 'peer.hard.token'
            os.link(peer_tok, peer_hard)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                peer_hard.unlink()
                peer_tok.unlink()

            # 7. Symlinked and hardlinked mail.db
            db_backup = base / 'mail.real.db'
            db_backup.write_bytes(db_path.read_bytes())
            os.chmod(db_backup, 0o600)
            db_path.unlink()
            os.symlink(db_backup, db_path)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                db_path.unlink()
                db_path.write_bytes(db_backup.read_bytes())
                os.chmod(db_path, 0o600)

            db_hard = base / 'mail.hard.db'
            os.link(db_path, db_hard)
            try:
                self._assert_serve_and_token_fail_closed(home, port, peek_port)
            finally:
                db_hard.unlink()

            # 8. Healthy state still passes doctor cleanly
            ok_doc = _run_script('bridge.py', home, ['doctor', '--json'])
            self.assertEqual(ok_doc.returncode, 0, ok_doc.stderr)
            self.assertTrue(json.loads(ok_doc.stdout)['private_files'])


class LocalInboxAndProbePrivateStorageTests(unittest.TestCase):
    def test_local_inbox_cli_fails_closed_on_insecure_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / 'state'
            _init_home(home, enable_local_inbox=True)

            # Baseline status succeeds
            ok = _run_script('local_inbox.py', home, ['status', '--json'])
            self.assertEqual(ok.returncode, 0, ok.stderr)

            cfg_path = home / 'config.json'

            # 0755 MUSE_HOME
            os.chmod(home, 0o755)
            try:
                bad = _run_script('local_inbox.py', home, ['status', '--json'])
                self.assertNotEqual(bad.returncode, 0)
                self.assertNotIn('Traceback', bad.stderr)
            finally:
                os.chmod(home, 0o700)

            # Symlinked MUSE_HOME
            home_link = base / 'state_link'
            os.symlink(home, home_link)
            bad_link = _run_script('local_inbox.py', home_link, ['status', '--json'])
            self.assertNotEqual(bad_link.returncode, 0)
            self.assertNotIn('Traceback', bad_link.stderr)

            # 0644 config.json
            os.chmod(cfg_path, 0o644)
            try:
                bad_mode = _run_script('local_inbox.py', home, ['status', '--json'])
                self.assertNotEqual(bad_mode.returncode, 0)
                self.assertNotIn('Traceback', bad_mode.stderr)
            finally:
                os.chmod(cfg_path, 0o600)

            # Symlinked config.json
            cfg_real = base / 'cfg.real.json'
            cfg_real.write_bytes(cfg_path.read_bytes())
            os.chmod(cfg_real, 0o600)
            cfg_path.unlink()
            os.symlink(cfg_real, cfg_path)
            try:
                bad_sym = _run_script('local_inbox.py', home, ['status', '--json'])
                self.assertNotEqual(bad_sym.returncode, 0)
                self.assertNotIn('Traceback', bad_sym.stderr)
            finally:
                cfg_path.unlink()
                cfg_path.write_bytes(cfg_real.read_bytes())
                os.chmod(cfg_path, 0o600)

            # Hardlinked config.json
            cfg_hard = base / 'cfg.hard.json'
            os.link(cfg_path, cfg_hard)
            try:
                bad_hard = _run_script('local_inbox.py', home, ['status', '--json'])
                self.assertNotEqual(bad_hard.returncode, 0)
                self.assertNotIn('Traceback', bad_hard.stderr)
            finally:
                cfg_hard.unlink()

    def test_probe_fails_closed_on_insecure_config_and_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / 'state'
            _init_home(home)
            cfg_path = home / 'config.json'
            tok_path = home / 'hermes.a2a.token'

            def assert_probe_fails(target_home: Path, expected_fragment: str) -> None:
                proc = _run_script('probe.py', target_home, [])
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn('Traceback', proc.stderr)
                self.assertIn(expected_fragment, proc.stderr)

            # 0755 MUSE_HOME
            os.chmod(home, 0o755)
            try:
                assert_probe_fails(home, '0700')
            finally:
                os.chmod(home, 0o700)

            # Symlinked MUSE_HOME
            home_link = base / 'state_link'
            os.symlink(home, home_link)
            assert_probe_fails(home_link, 'non-symlink directory')

            # 0644 config.json
            os.chmod(cfg_path, 0o644)
            try:
                assert_probe_fails(home, '0600 or 0400')
            finally:
                os.chmod(cfg_path, 0o600)

            # Symlinked config.json
            cfg_real = base / 'cfg.real.json'
            cfg_real.write_bytes(cfg_path.read_bytes())
            os.chmod(cfg_real, 0o600)
            cfg_path.unlink()
            os.symlink(cfg_real, cfg_path)
            try:
                assert_probe_fails(home, 'regular non-symlink')
            finally:
                cfg_path.unlink()
                cfg_path.write_bytes(cfg_real.read_bytes())
                os.chmod(cfg_path, 0o600)

            # Hardlinked config.json
            cfg_hard = base / 'cfg.hard.json'
            os.link(cfg_path, cfg_hard)
            try:
                assert_probe_fails(home, 'hardlinked')
            finally:
                cfg_hard.unlink()

            # 0644 hermes.a2a.token
            os.chmod(tok_path, 0o644)
            try:
                assert_probe_fails(home, '0600 or 0400')
            finally:
                os.chmod(tok_path, 0o600)

            # Symlinked hermes.a2a.token (valid and broken)
            tok_real = base / 'tok.real'
            tok_real.write_bytes(tok_path.read_bytes())
            os.chmod(tok_real, 0o600)
            tok_path.unlink()
            os.symlink(tok_real, tok_path)
            try:
                assert_probe_fails(home, 'regular non-symlink')
            finally:
                tok_path.unlink()

            os.symlink(base / 'missing.tok', tok_path)
            try:
                assert_probe_fails(home, 'regular non-symlink')
            finally:
                tok_path.unlink()
                tok_path.write_bytes(tok_real.read_bytes())
                os.chmod(tok_path, 0o600)

            # Hardlinked hermes.a2a.token
            tok_hard = base / 'tok.hard'
            os.link(tok_path, tok_hard)
            try:
                assert_probe_fails(home, 'hardlinked')
            finally:
                tok_hard.unlink()


if __name__ == '__main__':
    unittest.main()
