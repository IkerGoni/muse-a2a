"""Tests enforcing runtime private storage guarantees across core, bridge, inbox, and probe."""

from __future__ import annotations

import fcntl
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bridge
import local_inbox
import probe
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
            priv = Path(tmp).resolve() / 'priv'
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
            base = Path(tmp).resolve()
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
            priv = Path(tmp).resolve() / 'home'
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
            base = Path(tmp).resolve()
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
            base = Path(tmp).resolve()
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
            base = Path(tmp).resolve()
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
            base = Path(tmp).resolve()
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


class AuditHardeningRegressionTests(unittest.TestCase):
    def test_exact_permission_modes_reject_special_and_missing_owner_bits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            priv = base / 'priv'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            target = priv / 'secret.txt'
            target.write_text('secret', encoding='utf-8')
            os.chmod(target, 0o600)

            # Directories: reject missing owner bits (0500) and special bits (02700)
            for bad_dir_mode in (0o500, 0o2700):
                os.chmod(priv, bad_dir_mode)
                try:
                    if stat.S_IMODE(os.lstat(priv).st_mode) == bad_dir_mode:
                        with self.assertRaises(Fault):
                            validate_private_dir(priv, 'state directory')
                        with self.assertRaises(Fault):
                            read_private_text_file(target, 'secret.txt')
                        self.assertFalse(bridge._home_files_private(priv))
                        self.assertFalse(local_inbox.is_private_path(priv, expect_dir=True))
                finally:
                    os.chmod(priv, 0o700)

            # Files: reject missing owner bits (0200) and special bits (04600, 02600, 01400)
            for bad_file_mode in (0o200, 0o4600, 0o2600, 0o1400):
                os.chmod(target, bad_file_mode)
                try:
                    if stat.S_IMODE(os.lstat(target).st_mode) == bad_file_mode:
                        with self.assertRaises(Fault):
                            validate_private_regular_file(target, 'secret.txt')
                        with self.assertRaises(Fault):
                            read_private_text_file(target, 'secret.txt')
                        self.assertFalse(bridge._home_files_private(priv))
                        self.assertFalse(local_inbox.is_private_path(target, expect_dir=False))
                finally:
                    os.chmod(target, 0o600)

            # Writable DB files require exact 0600 (0400 rejected for writable storage)
            db_path = priv / 'mail.db'
            Store(db_path, initialize=True)
            os.chmod(db_path, 0o400)
            try:
                with self.assertRaises(Fault):
                    Store(db_path, initialize=True)
                self.assertFalse(bridge._home_files_private(priv))
            finally:
                os.chmod(db_path, 0o600)

    def test_symlinked_ancestor_directory_rejected_across_helpers_store_and_clis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            real_parent = base / 'real_parent'
            real_parent.mkdir(mode=0o700)
            os.chmod(real_parent, 0o700)
            home = real_parent / 'state'
            _init_home(home, enable_local_inbox=True)

            ancestor_link = base / 'ancestor_link'
            os.symlink(real_parent, ancestor_link)
            traversed_home = ancestor_link / 'state'

            with self.assertRaises(Fault):
                validate_private_dir(traversed_home, 'state directory')
            with self.assertRaises(Fault):
                read_private_text_file(traversed_home / 'config.json', 'config.json')
            with self.assertRaises(Fault):
                Store(traversed_home / 'mail.db', initialize=True)
            with self.assertRaises(Fault):
                Store(traversed_home / 'mail.db', initialize=False).read_tx().__enter__()
            self.assertFalse(bridge._home_files_private(traversed_home))
            self.assertFalse(local_inbox.is_private_path(traversed_home, expect_dir=True))

            for script, args in (
                ('bridge.py', ['serve']),
                ('bridge.py', ['token', 'add', 'extra', 'mcp', '--json']),
                ('bridge.py', ['doctor', '--json']),
                ('local_inbox.py', ['status', '--json']),
                ('probe.py', []),
            ):
                proc = _run_script(script, traversed_home, args)
                self.assertNotEqual(proc.returncode, 0, f'{script} {args} should fail')
                self.assertNotIn('Traceback', proc.stderr)

    def test_preexisting_insecure_sidecars_fail_closed_and_readonly_respects_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            priv = base / 'home'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            db_path = priv / 'mail.db'
            Store(db_path, initialize=True)
            for suffix in ('-wal', '-shm'):
                (priv / ('mail.db' + suffix)).unlink(missing_ok=True)

            for suffix in ('-wal', '-shm'):
                sidecar = priv / ('mail.db' + suffix)
                sidecar.write_bytes(b'')
                for bad_mode in (0o644, 0o400, 0o4600):
                    os.chmod(sidecar, bad_mode)
                    try:
                        if stat.S_IMODE(os.lstat(sidecar).st_mode) == bad_mode:
                            with self.assertRaises(Fault):
                                Store(db_path, initialize=True)
                            ro = Store(db_path, initialize=False)
                            info = ro.inspect(require_private=True)
                            self.assertEqual(info['integrity'], 'insecure_permissions')
                            with self.assertRaises(Fault), ro.read_tx():
                                pass
                    finally:
                        os.chmod(sidecar, 0o600)
                sidecar.unlink(missing_ok=True)

    def test_doctor_does_not_open_sqlite_when_home_has_invalid_file_or_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / 'state'
            _init_home(home)
            for suffix in ('-wal', '-shm'):
                (home / ('mail.db' + suffix)).unlink(missing_ok=True)

            # Place an insecure 0644 extra file in MUSE_HOME while mail.db itself is 0600
            extra = home / 'notes.txt'
            extra.write_text('x', encoding='utf-8')
            os.chmod(extra, 0o644)
            try:
                doc = _run_script('bridge.py', home, ['doctor', '--json'])
                self.assertEqual(doc.returncode, 1)
                data = json.loads(doc.stdout)
                self.assertFalse(data['private_files'])
                self.assertEqual(data['integrity'], 'insecure_permissions')
                self.assertFalse((home / 'mail.db-shm').exists())
            finally:
                extra.unlink()

            # Place a symlink inside MUSE_HOME; doctor must still avoid opening SQLite
            outside = base / 'outside.txt'
            outside.write_text('x', encoding='utf-8')
            os.chmod(outside, 0o600)
            sym = home / 'extra.link'
            os.symlink(outside, sym)
            try:
                doc = _run_script('bridge.py', home, ['doctor', '--json'])
                self.assertEqual(doc.returncode, 1)
                data = json.loads(doc.stdout)
                self.assertFalse(data['private_files'])
                self.assertEqual(data['integrity'], 'insecure_permissions')
                self.assertFalse((home / 'mail.db-shm').exists())
            finally:
                sym.unlink()

    def test_read_time_oserror_converts_cleanly_to_fault_and_probe_system_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp).resolve() / 'priv'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            target = priv / 'secret.txt'
            target.write_text('hello', encoding='utf-8')
            os.chmod(target, 0o600)

            with (
                mock.patch('core.os.fstat', side_effect=OSError('simulated fstat failure')),
                self.assertRaises(Fault) as ctx,
            ):
                read_private_regular_file(target, 'secret.txt')
            self.assertNotIn('simulated fstat failure', str(ctx.exception))

            with (
                mock.patch('core.os.fdopen', side_effect=OSError('simulated fdopen failure')),
                self.assertRaises(Fault) as ctx2,
            ):
                read_private_regular_file(target, 'secret.txt')
            self.assertNotIn('simulated fdopen failure', str(ctx2.exception))

            class _FailingReader:
                def __enter__(self) -> _FailingReader:
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

                def read(self, _size: int = -1) -> bytes:
                    raise OSError('simulated read failure')

            real_fdopen = os.fdopen

            def _fake_fdopen(fd: int, *args: object, **kwargs: object) -> _FailingReader:
                os.close(fd)
                return _FailingReader()

            with (
                mock.patch('core.os.fdopen', side_effect=_fake_fdopen),
                self.assertRaises(Fault) as ctx3,
            ):
                read_private_text_file(target, 'secret.txt')
            self.assertNotIn('simulated read failure', str(ctx3.exception))
            self.assertIsNotNone(real_fdopen)

            with (
                mock.patch('core.os.fdopen', side_effect=_fake_fdopen),
                self.assertRaises(SystemExit) as sys_exc,
            ):
                probe._read_regular_file(target, 'secret.txt')
            self.assertIn('Cannot read secret.txt', str(sys_exc.exception))

    def test_posix_fcntl_lock_preserved_across_same_process_readonly_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp).resolve() / 'home'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            db_path = priv / 'mail.db'
            store = Store(db_path, initialize=True)
            ro = Store(db_path, initialize=False)

            sqlite_child = (
                'import sqlite3, sys; '
                'conn = sqlite3.connect(sys.argv[1], timeout=0.0); '
                'conn.execute("BEGIN IMMEDIATE")'
            )
            with store.tx() as _write_conn:
                with ro.read_tx() as read_conn:
                    read_conn.execute('SELECT COUNT(*) FROM jobs').fetchone()
                proc = subprocess.run(
                    [sys.executable, '-B', '-c', sqlite_child, str(db_path)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0, 'Child should not acquire write lock')
                self.assertIn('database is locked', proc.stderr)

            # Direct fcntl.lockf check + negative control (proves zero false positives)
            fcntl_child = (
                'import fcntl, os, sys; '
                'fd = os.open(sys.argv[1], os.O_RDWR); '
                'fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); '
                'os.close(fd)'
            )
            lock_fd = os.open(db_path, os.O_RDWR)
            try:
                fcntl.lockf(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Keep read_conn open while checking the child: Store._connect(readonly=True)
                # must NOT open+close a validation fd on mail.db (which would immediately drop
                # lock_fd's POSIX fcntl lock before read_conn is even closed).
                with ro.read_tx() as read_conn:
                    read_conn.execute('SELECT COUNT(*) FROM jobs').fetchone()
                    blocked = subprocess.run(
                        [sys.executable, '-B', '-c', fcntl_child, str(db_path)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertNotEqual(blocked.returncode, 0, 'POSIX fcntl lock was dropped!')
                    self.assertIn('BlockingIOError', blocked.stderr)

                    # Negative control: opening+closing a duplicate fd on the same inode DOES drop
                    # the POSIX fcntl lock, allowing the child to acquire LOCK_EX | LOCK_NB.
                    dup_fd = os.open(db_path, os.O_RDONLY)
                    os.close(dup_fd)
                    acquired = subprocess.run(
                        [sys.executable, '-B', '-c', fcntl_child, str(db_path)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(
                        acquired.returncode,
                        0,
                        f'Negative control failed to observe POSIX lock drop: {acquired.stderr}',
                    )
            finally:
                os.close(lock_fd)

    def test_doctor_skips_both_mail_and_local_inbox_when_home_privacy_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / 'state'
            _init_home(home, enable_local_inbox=True)
            inbox_dir = home / 'local-inbox'
            for path in (
                home / 'mail.db-wal',
                home / 'mail.db-shm',
                inbox_dir / 'inbox.db-wal',
                inbox_dir / 'inbox.db-shm',
            ):
                path.unlink(missing_ok=True)

            extra = home / 'loose.txt'
            extra.write_text('x', encoding='utf-8')
            os.chmod(extra, 0o644)
            try:
                doc = _run_script('bridge.py', home, ['doctor', '--json'])
                self.assertEqual(doc.returncode, 1)
                data = json.loads(doc.stdout)
                self.assertFalse(data['private_files'])
                self.assertEqual(data['integrity'], 'insecure_permissions')
                self.assertNotIn('local_inbox', data)
                self.assertFalse((home / 'mail.db-shm').exists())
                self.assertFalse((inbox_dir / 'inbox.db-shm').exists())
            finally:
                extra.unlink()

    def test_store_inspect_defaults_to_require_private_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp).resolve() / 'home'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            db_path = priv / 'mail.db'
            Store(db_path, initialize=True)
            for suffix in ('-wal', '-shm'):
                (priv / ('mail.db' + suffix)).unlink(missing_ok=True)

            os.chmod(db_path, 0o644)
            try:
                info = Store(db_path, initialize=False).inspect()
                self.assertEqual(info['integrity'], 'insecure_permissions')
                self.assertFalse((priv / 'mail.db-shm').exists())
            finally:
                os.chmod(db_path, 0o600)

            for suffix in ('-wal', '-shm'):
                sidecar = priv / ('mail.db' + suffix)
                sidecar.write_bytes(b'')
                os.chmod(sidecar, 0o644)
                try:
                    info = Store(db_path, initialize=False).inspect()
                    self.assertEqual(info['integrity'], 'insecure_permissions')
                finally:
                    sidecar.unlink(missing_ok=True)

    def test_local_inbox_fails_closed_without_chmod_on_insecure_db_and_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / 'state'
            _init_home(home, enable_local_inbox=True)
            inbox_dir = home / 'local-inbox'
            inbox_db = inbox_dir / 'inbox.db'
            for suffix in ('-wal', '-shm'):
                (inbox_dir / ('inbox.db' + suffix)).unlink(missing_ok=True)

            # Pre-existing 0644 inbox.db: init and prune fail closed and leave mode unchanged
            os.chmod(inbox_db, 0o644)
            try:
                for action in ('init', 'prune'):
                    proc = _run_script('local_inbox.py', home, [action, '--json'])
                    self.assertNotEqual(proc.returncode, 0, action)
                    self.assertNotIn('Traceback', proc.stderr)
                    self.assertEqual(stat.S_IMODE(os.lstat(inbox_db).st_mode), 0o644)
            finally:
                os.chmod(inbox_db, 0o600)

            # Pre-existing 0644 -wal/-shm sidecars: init and prune fail closed without chmod
            for suffix in ('-wal', '-shm'):
                sidecar = inbox_dir / ('inbox.db' + suffix)
                sidecar.write_bytes(b'')
                os.chmod(sidecar, 0o644)
                try:
                    for action in ('init', 'prune'):
                        proc = _run_script('local_inbox.py', home, [action, '--json'])
                        self.assertNotEqual(proc.returncode, 0, f'{action} {suffix}')
                        self.assertNotIn('Traceback', proc.stderr)
                        self.assertEqual(stat.S_IMODE(os.lstat(sidecar).st_mode), 0o644)
                finally:
                    sidecar.unlink(missing_ok=True)

    def test_getcwd_oserror_on_relative_path_raises_fault(self) -> None:
        with (
            mock.patch('core.os.getcwd', side_effect=OSError('simulated getcwd failure')),
            self.assertRaises(Fault) as ctx1,
        ):
            validate_private_dir(Path('relative_state'), 'state directory')
        self.assertNotIn('simulated getcwd failure', str(ctx1.exception))

        with (
            mock.patch('core.os.getcwd', side_effect=OSError('simulated getcwd failure')),
            self.assertRaises(Fault) as ctx2,
        ):
            read_private_regular_file(Path('relative_state/config.json'), 'config.json')
        self.assertNotIn('simulated getcwd failure', str(ctx2.exception))

    def test_preexisting_insecure_journal_sidecar_fails_closed_without_modification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp).resolve() / 'home'
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            db_path = priv / 'mail.db'
            Store(db_path, initialize=True)
            journal = priv / 'mail.db-journal'
            sentinel = b'synthetic-journal-sentinel'
            journal.write_bytes(sentinel)
            os.chmod(journal, 0o644)
            try:
                with self.assertRaises(Fault):
                    Store(db_path, initialize=True)
                self.assertTrue(journal.exists())
                self.assertEqual(journal.read_bytes(), sentinel)
                self.assertEqual(stat.S_IMODE(os.lstat(journal).st_mode), 0o644)
                info = Store(db_path, initialize=False).inspect()
                self.assertEqual(info['integrity'], 'insecure_permissions')
            finally:
                journal.unlink(missing_ok=True)

    def test_doctor_emits_structured_json_on_insecure_home_dir_and_symlink_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / 'state'
            _init_home(home, enable_local_inbox=True)
            inbox_dir = home / 'local-inbox'
            cfg_path = home / 'config.json'
            for path in (
                home / 'mail.db-wal',
                home / 'mail.db-shm',
                inbox_dir / 'inbox.db-wal',
                inbox_dir / 'inbox.db-shm',
            ):
                path.unlink(missing_ok=True)

            # 0755 MUSE_HOME
            os.chmod(home, 0o755)
            try:
                doc = _run_script('bridge.py', home, ['doctor', '--json'])
                self.assertEqual(doc.returncode, 1)
                self.assertNotIn('Traceback', doc.stderr)
                data = json.loads(doc.stdout)
                self.assertFalse(data['private_files'])
                self.assertEqual(data['integrity'], 'insecure_permissions')
                self.assertFalse(data['wal'])
                self.assertFalse(data['peer_ready'])
                self.assertFalse((home / 'mail.db-shm').exists())
                self.assertFalse((inbox_dir / 'inbox.db-shm').exists())
            finally:
                os.chmod(home, 0o700)

            # 0644 config.json
            os.chmod(cfg_path, 0o644)
            try:
                doc_cfg = _run_script('bridge.py', home, ['doctor', '--json'])
                self.assertEqual(doc_cfg.returncode, 1)
                self.assertNotIn('Traceback', doc_cfg.stderr)
                data_cfg = json.loads(doc_cfg.stdout)
                self.assertFalse(data_cfg['private_files'])
                self.assertEqual(data_cfg['integrity'], 'insecure_permissions')
                self.assertFalse((home / 'mail.db-shm').exists())
                self.assertFalse((inbox_dir / 'inbox.db-shm').exists())
            finally:
                os.chmod(cfg_path, 0o600)

            # Symlinked config.json
            cfg_real = base / 'cfg.real.json'
            cfg_real.write_bytes(cfg_path.read_bytes())
            os.chmod(cfg_real, 0o600)
            cfg_path.unlink()
            os.symlink(cfg_real, cfg_path)
            try:
                doc_sym = _run_script('bridge.py', home, ['doctor', '--json'])
                self.assertEqual(doc_sym.returncode, 1)
                self.assertNotIn('Traceback', doc_sym.stderr)
                data_sym = json.loads(doc_sym.stdout)
                self.assertFalse(data_sym['private_files'])
                self.assertEqual(data_sym['integrity'], 'insecure_permissions')
                self.assertFalse((home / 'mail.db-shm').exists())
                self.assertFalse((inbox_dir / 'inbox.db-shm').exists())
            finally:
                cfg_path.unlink()
                cfg_path.write_bytes(cfg_real.read_bytes())
                os.chmod(cfg_path, 0o600)

    def test_local_inbox_creates_nested_0700_dirs_under_umask_022_and_rejects_symlink_ancestor(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve() / 'home'
            base.mkdir(mode=0o700)
            os.chmod(base, 0o700)
            nested_db = base / 'nested' / 'deep' / 'inbox.db'
            dcfg = local_inbox.load_local_inbox_config(
                {'local_inbox': {'enabled': True, 'db_path': 'nested/deep/inbox.db'}},
                base,
            )
            assert dcfg is not None
            old_umask = os.umask(0o022)
            try:
                local_inbox.LocalInbox(dcfg, strict=True)
                self.assertEqual(stat.S_IMODE(os.lstat(base / 'nested').st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.lstat(base / 'nested' / 'deep').st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.lstat(nested_db).st_mode), 0o600)
            finally:
                os.umask(old_umask)

            # Symlinked ancestor directory must fail closed without creating dirs or DB
            real_target = Path(tmp).resolve() / 'real_target'
            real_target.mkdir(mode=0o700)
            os.chmod(real_target, 0o700)
            sym_ancestor = base / 'sym_ancestor'
            os.symlink(real_target, sym_ancestor)
            sym_cfg: local_inbox.InboxConfig = {
                'config_key': 'local_inbox',
                'enabled': True,
                'alias': 'local',
                'db_path': sym_ancestor / 'sub' / 'inbox.db',
                'retention_days': 30,
                'max_messages': 1000,
                'max_text_bytes': 65536,
                'max_subject_bytes': 4096,
                'max_db_bytes': 10485760,
            }
            with self.assertRaises(Fault):
                local_inbox.LocalInbox(sym_cfg, strict=True)
            self.assertFalse((real_target / 'sub').exists())

    def test_bridge_demo_succeeds_under_symlinked_tmpdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            real_tmp = base / 'real_tmp'
            real_tmp.mkdir(mode=0o700)
            os.chmod(real_tmp, 0o700)
            link_tmp = base / 'tmp_link'
            os.symlink(real_tmp, link_tmp)

            env = dict(os.environ, TMPDIR=str(link_tmp))
            env.pop('MUSE_HOME', None)
            env.pop('MUSE_LISTEN_HOST', None)
            env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
            proc = subprocess.run(
                [sys.executable, '-B', str(ROOT / 'bridge.py'), 'demo', '--json'],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data['ok'])
            self.assertTrue(data['temp_home_cleaned'])


if __name__ == '__main__':
    unittest.main()
