"""Unit tests for core SQLite mailbox storage, PRAGMAs, and non-mutating inspection."""

from __future__ import annotations

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core import Fault, Store, digest, loopback_url, normalize_message, resolve_loopback_host


class Delivery(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name).resolve() / 'test.db')
        self.now = 1.0
        self.db = Store(self.path, 10, 2, clock=lambda: self.now)
        self.msg: dict[str, object] = {
            'messageId': 'x',
            'role': 'ROLE_USER',
            'parts': [{'text': 'Hello'}],
        }
        self.task_id = str(self.db.receive('peer', self.msg)['id'])

    def claim(self) -> str:
        return str(self.db.claim('muse', self.task_id)['lease'])

    def test_restart(self) -> None:
        self.assertEqual(self.db.list(), self.db.list())
        self.db = Store(self.path)
        self.db.finish('muse', self.task_id, self.claim(), 'OK', 'reply')
        task = self.db.get('peer', self.task_id)
        artifacts = task['artifacts']
        assert isinstance(artifacts, list)
        first = artifacts[0]
        assert isinstance(first, dict)
        parts = first['parts']
        assert isinstance(parts, list)
        part0 = parts[0]
        assert isinstance(part0, dict)
        self.assertEqual(part0['text'], 'OK')

    def test_release(self) -> None:
        token = self.claim()
        self.db.release('muse', self.task_id, token)
        self.assertNotEqual(token, self.claim())
        with self.assertRaises(Fault):
            self.db.finish('muse', self.task_id, token, 'late', 'k')

    def test_dead(self) -> None:
        for _ in range(2):
            self.claim()
            self.now += 11
        self.assertFalse(self.db.list())
        status = self.db.get('peer', self.task_id)['status']
        assert isinstance(status, dict)
        self.assertEqual(status['state'], 'TASK_STATE_FAILED')

    def test_once(self) -> None:
        self.assertEqual(self.db.receive('peer', self.msg)['id'], self.task_id)
        lease = self.claim()
        self.assertEqual(
            self.db.finish('muse', self.task_id, lease, 'yes', 'k'),
            self.db.finish('muse', self.task_id, lease, 'yes', 'k'),
        )
        with self.assertRaises(Fault):
            self.db.finish('muse', self.task_id, lease, 'no', 'k')
        with self.assertRaises(Fault):
            self.db.get('other', self.task_id)

    def test_race(self) -> None:
        def attempt(_: int) -> str | None:
            try:
                return self.claim()
            except Fault:
                return None

        with ThreadPoolExecutor(5) as pool:
            self.assertEqual(sum(bool(x) for x in pool.map(attempt, range(5))), 1)

    def test_per_connection_pragmas(self) -> None:
        with self.db.tx() as conn:
            self.assertEqual(int(conn.execute('PRAGMA busy_timeout').fetchone()[0]), 5000)
            self.assertEqual(int(conn.execute('PRAGMA foreign_keys').fetchone()[0]), 1)
            self.assertEqual(int(conn.execute('PRAGMA synchronous').fetchone()[0]), 2)
            self.assertEqual(int(conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0]), 64)
            self.assertEqual(int(conn.execute('PRAGMA secure_delete').fetchone()[0]), 1)
            self.assertEqual(int(conn.execute('PRAGMA temp_store').fetchone()[0]), 2)
        with self.db.read_tx() as conn:
            self.assertEqual(int(conn.execute('PRAGMA busy_timeout').fetchone()[0]), 5000)
            self.assertEqual(int(conn.execute('PRAGMA query_only').fetchone()[0]), 1)
            self.assertEqual(int(conn.execute('PRAGMA temp_store').fetchone()[0]), 2)

    def test_inspect_is_non_mutating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_path = Path(tmp).resolve() / 'never_created.db'
            ro = Store(missing_path, initialize=False)
            info = ro.inspect()
            self.assertFalse(info['exists'])
            self.assertEqual(info['integrity'], 'missing')
            self.assertFalse(missing_path.exists())

        # Claim a job and advance past lease expiry; inspect() must NOT expire it
        self.claim()
        self.now += 15
        info_live = Store(self.path, 10, 2, clock=lambda: self.now, initialize=False).inspect()
        self.assertTrue(info_live['wal'])
        self.assertEqual(info_live['integrity'], 'ok')
        self.assertEqual(info_live['queue'], {'claimed': 1})

        # Symlink DB path reports invalid_file without opening target
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp).resolve() / 'link.db'
            os.symlink(self.path, link)
            link_info = Store(link, initialize=False).inspect()
            self.assertEqual(link_info['integrity'], 'invalid_file')

    def test_max_pending_bounds_queue_preserves_replays_and_bounds_peek(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp).resolve() / 'bounded.db'
            store = Store(db_path, ttl=10, attempts=2, clock=lambda: self.now, max_pending=2)
            m1: dict[str, object] = {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'parts': [{'text': 'one'}],
            }
            m2: dict[str, object] = {
                'messageId': 'm2',
                'role': 'ROLE_USER',
                'parts': [{'text': 'two'}],
            }
            m3: dict[str, object] = {
                'messageId': 'm3',
                'role': 'ROLE_USER',
                'parts': [{'text': 'three'}],
            }
            t1 = store.receive('peer', m1)
            t2 = store.receive('peer', m2)
            # Full queue rejects new submissions
            with self.assertRaises(Fault) as ctx:
                store.receive('peer', m3)
            self.assertIn('Mailbox pending limit reached', str(ctx.exception))
            # Idempotent replay still succeeds when full; tampered replay fails
            self.assertEqual(store.receive('peer', m1)['id'], t1['id'])
            with self.assertRaises(Fault):
                store.receive(
                    'peer',
                    {'messageId': 'm1', 'role': 'ROLE_USER', 'parts': [{'text': 'tampered'}]},
                )
            # Claiming t1 keeps it active (still full), and expired claim shows in peek_ids()
            lease1 = str(store.claim('muse', str(t1['id']))['lease'])
            self.assertEqual(store.peek_ids(), [str(t2['id'])])
            self.now += 11
            self.assertEqual(store.peek_ids(), [str(t1['id']), str(t2['id'])])
            # inspect() confirms read-only peek_ids() did not mutate claimed row state
            self.assertEqual(
                Store(db_path, ttl=10, attempts=2, clock=lambda: self.now, initialize=False)
                .inspect()['queue'],
                {'claimed': 1, 'pending': 1},
            )
            # Complete t1 -> frees capacity for m3
            reclaimed = store.claim('muse', str(t1['id']))['task']
            assert isinstance(reclaimed, dict)
            self.assertEqual(reclaimed['id'], t1['id'])
            del lease1
            lease1_new = str(
                store.claim('muse', str(t2['id']))['lease']
            )
            store.finish('muse', str(t2['id']), lease1_new, 'done', 'rep-2')
            t3 = store.receive('peer', m3)
            self.assertEqual(t3['status'], {'state': 'TASK_STATE_SUBMITTED'})

    def test_inspect_wal_sidecar_and_insecure_permission_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ro_dir = Path(tmp).resolve() / 'private'
            ro_dir.mkdir(mode=0o700)
            os.chmod(ro_dir, 0o700)
            db_path = ro_dir / 'mail.db'
            old_umask = os.umask(0o077)
            try:
                Store(db_path, initialize=True)
                os.chmod(db_path, 0o600)
                # Remove sidecars if any remain to test cleanly closed WAL DB
                for suffix in ('-wal', '-shm'):
                    (ro_dir / ('mail.db' + suffix)).unlink(missing_ok=True)
                # Insecure 0644 DB refused before opening SQLite (no -shm created!)
                os.chmod(db_path, 0o644)
                bad = Store(db_path, initialize=False).inspect(require_private=True)
                self.assertEqual(bad['integrity'], 'insecure_permissions')
                self.assertFalse((ro_dir / 'mail.db-shm').exists())
                # Restored 0600 DB opens read-only; any SQLite sidecar stays 0600 under umask 0077
                os.chmod(db_path, 0o600)
                ok = Store(db_path, initialize=False).inspect(require_private=True)
                self.assertEqual(ok['integrity'], 'ok')
                for suffix in ('-wal', '-shm'):
                    sidecar = ro_dir / ('mail.db' + suffix)
                    if sidecar.exists():
                        self.assertEqual(os.lstat(sidecar).st_mode & 0o077, 0)
            finally:
                os.umask(old_umask)
                os.chmod(ro_dir, 0o700)

    def test_lookup_token_and_normalize_validation(self) -> None:
        tok_hash = digest('synthetic-token-value')
        with self.db.tx() as conn:
            conn.execute('INSERT INTO tokens VALUES(?,?,?)', (tok_hash, 'muse', 'mcp'))
        self.assertEqual(self.db.lookup_token(tok_hash), ('muse', 'mcp'))
        self.assertIsNone(self.db.lookup_token(digest('missing')))

        for bad in (
            {'messageId': 'm\n1', 'role': 'ROLE_USER', 'parts': [{'text': 'ok'}]},
            {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'contextId': 'c\x001',
                'parts': [{'text': 'ok'}],
            },
            {'messageId': 'm1', 'role': 'ROLE_USER', 'parts': [{'text': 'bad\x00text'}]},
        ):
            with self.assertRaises(Fault):
                normalize_message(bad)

    def test_outgoing_retention_preserves_unconfirmed_and_expires_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp).resolve() / 'retention.db'
            now = 1000.0
            store = Store(db_path, days=7, clock=lambda: now)
            with store.tx() as conn:
                conn.execute(
                    'INSERT INTO outgoing VALUES(?,?,?,?,NULL,NULL,?)',
                    ('muse', 'idem-unconfirmed', digest('u'), 'mid-unconfirmed', now),
                )
                conn.execute(
                    'INSERT INTO outgoing_dest(actor,idem,dest) VALUES(?,?,?)',
                    ('muse', 'idem-unconfirmed', 'hermes'),
                )
                conn.execute(
                    'INSERT INTO outgoing VALUES(?,?,?,?,?,?,?)',
                    (
                        'muse',
                        'idem-done',
                        digest('d'),
                        'mid-done',
                        '{"task":{"id":"t1"}}',
                        't1',
                        now,
                    ),
                )
                conn.execute(
                    'INSERT INTO outgoing_dest(actor,idem,dest) VALUES(?,?,?)',
                    ('muse', 'idem-done', 'hermes'),
                )

            now += 8 * 86400
            with store.tx():
                pass

            restarted = Store(db_path, days=7, clock=lambda: now)
            with restarted.read_tx() as conn:
                rows = conn.execute(
                    'SELECT actor, idem, mid, result FROM outgoing ORDER BY idem'
                ).fetchall()
                dests = conn.execute(
                    'SELECT actor, idem, dest FROM outgoing_dest ORDER BY idem'
                ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['idem'], 'idem-unconfirmed')
            self.assertEqual(rows[0]['mid'], 'mid-unconfirmed')
            self.assertIsNone(rows[0]['result'])
            self.assertEqual(len(dests), 1)
            self.assertEqual(dests[0]['idem'], 'idem-unconfirmed')
            info = Store(db_path, days=7, clock=lambda: now, initialize=False).inspect()
            self.assertEqual(info['unconfirmed'], 1)

    def test_loopback_host_and_bracketed_url_resolution(self) -> None:
        self.assertEqual(resolve_loopback_host({}), '127.0.0.1')
        self.assertEqual(resolve_loopback_host({'MUSE_LISTEN_HOST': '127.0.0.1'}), '127.0.0.1')
        self.assertEqual(resolve_loopback_host({'MUSE_LISTEN_HOST': '0.0.0.0'}), '127.0.0.1')
        self.assertEqual(resolve_loopback_host({'MUSE_LISTEN_HOST': '::1'}), '::1')
        self.assertEqual(resolve_loopback_host({'MUSE_LISTEN_HOST': '::'}), '::1')
        self.assertEqual(
            loopback_url('127.0.0.1', 9999, '/peek/muse'),
            'http://127.0.0.1:9999/peek/muse',
        )
        self.assertEqual(
            loopback_url('::1', 9999, '/agents/muse'),
            'http://[::1]:9999/agents/muse',
        )
        self.assertEqual(loopback_url('::1', 9999, ''), 'http://[::1]:9999')
        for bad in (
            'example.com',
            '192.0.2.10',
            '10.0.0.1',
            'localhost',
            '[::1]',
            '127.0.0.1@evil.example',
        ):
            with self.assertRaises(Fault, msg=bad):
                resolve_loopback_host({'MUSE_LISTEN_HOST': bad})
            with self.assertRaises(Fault, msg=bad):
                loopback_url(bad, 9999, '/peek/muse')
