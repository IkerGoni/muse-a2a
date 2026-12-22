"""Unit, regression, async, and loopback tests for the opt-in local inbox."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

import uvicorn

import director_inbox
from core import Fault, Store, digest
from local_inbox import LocalInbox, inspect_local_inbox, load_local_inbox_config, open_local_inbox
from peer import outbound, poll
from server import apps


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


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


class LocalInboxUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        os.chmod(self.home, 0o700)
        self.now = 1_700_000_000.0
        self.base_cfg: dict[str, object] = {
            'public_url': 'http://127.0.0.1:19788',
            'port': 19788,
            'peek_port': 19787,
            'cloudflare': False,
            'mailbox': 'muse',
            'secret': 'a' * 64,
            'peer': 'hermes',
            'peer_url': '',
            'lease_seconds': 600,
            'max_expiries': 5,
            'retention_days': 7,
        }

    def _make_inbox(self, *, legacy: bool = False, **overrides: object) -> LocalInbox:
        key = 'director_inbox' if legacy else 'local_inbox'
        default_alias = 'director' if legacy else 'local'
        default_path = 'director-inbox/inbox.db' if legacy else 'local-inbox/inbox.db'
        block: dict[str, object] = {
            'enabled': True,
            'alias': default_alias,
            'db_path': default_path,
            'retention_days': 1,
            'max_messages': 2,
            'max_text_bytes': 128,
            'max_subject_bytes': 64,
            'max_db_bytes': 1048576,
        }
        block.update(overrides)
        cfg: dict[str, object] = {**self.base_cfg, key: block}
        inbox = open_local_inbox(cfg, self.home, strict=True, clock=lambda: self.now)
        assert inbox is not None
        return inbox

    def _msg(
        self,
        mid: str = 'm1',
        idem: str = 'k1',
        text: str = 'hello',
        effects: str = 'none',
        subject: dict[str, object] | None = None,
    ) -> dict[str, object]:
        meta: dict[str, object] = {'idempotencykey': idem, 'effects': effects}
        if subject is not None:
            meta['subject'] = subject
        return {'messageId': mid, 'role': 'ROLE_USER', 'metadata': meta, 'parts': [{'text': text}]}

    def test_config_opt_in_legacy_and_conflict(self) -> None:
        self.assertIsNone(load_local_inbox_config(self.base_cfg, self.home))
        self.assertIsNone(
            load_local_inbox_config({**self.base_cfg, 'local_inbox': None}, self.home)
        )
        self.assertIsNone(
            load_local_inbox_config({**self.base_cfg, 'local_inbox': {'enabled': False}}, self.home)
        )
        # Canonical config
        canon = load_local_inbox_config(
            {**self.base_cfg, 'local_inbox': {'enabled': True}}, self.home
        )
        assert canon is not None
        self.assertEqual(canon['alias'], 'local')
        self.assertEqual(canon['config_key'], 'local_inbox')

        # Legacy config + wrapper
        leg = director_inbox.load_director_config(
            {**self.base_cfg, 'director_inbox': {'enabled': True}}, self.home
        )
        assert leg is not None
        self.assertEqual(leg['alias'], 'director')
        self.assertEqual(leg['config_key'], 'director_inbox')

        # Both keys simultaneously rejected
        with self.assertRaises(Fault):
            load_local_inbox_config(
                {
                    **self.base_cfg,
                    'local_inbox': {'enabled': True},
                    'director_inbox': {'enabled': True},
                },
                self.home,
            )

        bad_blocks: list[dict[str, object]] = [
            {'enabled': 'yes'},
            {'enabled': True, 'unknown_key': 1},
            {'enabled': True, 'alias': 'hermes'},
            {'enabled': True, 'alias': 'muse'},
            {'enabled': True, 'alias': 'BAD ALIAS'},
            {'enabled': True, 'db_path': '../escape.db'},
            {'enabled': True, 'db_path': 'mail.db'},
            {'enabled': True, 'retention_days': 0},
            {'enabled': True, 'max_messages': 0},
            {'enabled': True, 'max_text_bytes': 999999},
            {'enabled': True, 'max_db_bytes': 100},
        ]
        for bad in bad_blocks:
            with self.assertRaises(Fault, msg=f'expected Fault for {bad}'):
                load_local_inbox_config({**self.base_cfg, 'local_inbox': bad}, self.home)

    def test_legacy_eleven_column_db_inspect_and_migration(self) -> None:
        legacy_dir = self.home / 'director-inbox'
        legacy_dir.mkdir(mode=0o700)
        os.chmod(legacy_dir, 0o700)
        db_path = legacy_dir / 'inbox.db'
        Store(db_path, ttl=600, attempts=1, days=30, clock=lambda: self.now)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE inbox_items(
                  id TEXT PRIMARY KEY, peer TEXT NOT NULL, idem TEXT NOT NULL,
                  created REAL NOT NULL, text_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
                  subject_json TEXT, correlation_id TEXT, causation_id TEXT,
                  message_id TEXT NOT NULL, exported_at REAL
                );
                """
            )
        os.chmod(db_path, 0o600)
        cfg: dict[str, object] = {**self.base_cfg, 'director_inbox': {'enabled': True}}

        # Non-mutating inspect works on unmigrated 11-column schema without altering it
        info = inspect_local_inbox(cfg, self.home, clock=lambda: self.now)
        assert info is not None
        self.assertTrue(info['ok'])
        self.assertTrue(info['initialized'])
        with closing(sqlite3.connect(db_path)) as conn:
            cols_before = {r[1] for r in conn.execute('PRAGMA table_info(inbox_items)').fetchall()}
        self.assertNotIn('stored_bytes', cols_before)
        self.assertNotIn('request_fingerprint', cols_before)

        # Writable open migrates additively
        inbox = director_inbox.open_director_inbox(cfg, self.home, clock=lambda: self.now)
        assert inbox is not None
        with closing(sqlite3.connect(db_path)) as conn:
            cols_after = {r[1] for r in conn.execute('PRAGMA table_info(inbox_items)').fetchall()}
        self.assertIn('stored_bytes', cols_after)
        self.assertIn('request_fingerprint', cols_after)

    def test_serialized_utf8_bounds_and_unicode_accounting(self) -> None:
        inbox = self._make_inbox(max_messages=5, max_text_bytes=40, max_subject_bytes=64)
        # 11 four-byte emojis = 44 UTF-8 bytes (> 40)
        with self.assertRaises(Fault):
            inbox.deliver('muse', self._msg(mid='u1', idem='uk1', text='\U0001f680' * 11))
        # 10 four-byte emojis = 40 UTF-8 bytes (exact fit)
        res = inbox.deliver(
            'muse',
            self._msg(mid='u2', idem='uk2', text='\U0001f680' * 10, subject={'t': '\u6f22\u5b57'}),
        )
        st = inbox.status()
        self.assertEqual(st['text_bytes'], 40)
        stored_bytes = st['stored_bytes']
        assert isinstance(stored_bytes, int)
        self.assertGreater(stored_bytes, 40)
        # Escaped control characters expand serialized JSON bytes
        with self.assertRaises(Fault):
            inbox.deliver(
                'muse',
                self._msg(mid='u3', idem='uk3', text='ok', subject={'s': '\x01' * 12}),
            )
        self.assertEqual(inbox.list_items()['total'], 1)
        res_task = res['task']
        assert isinstance(res_task, dict)
        self.assertEqual(inbox.get_task('muse', str(res_task['id']))['id'], res_task['id'])

    def test_max_db_bytes_enforced_and_prune_recovers_capacity(self) -> None:
        tiny = self._make_inbox(max_messages=10, max_text_bytes=4096, max_db_bytes=16384)
        with self.assertRaises(Fault):
            tiny.deliver('muse', self._msg(mid='m1', idem='k1', text='a' * 4000))
        self.assertEqual(tiny.list_items()['total'], 0)

        # Fresh home for capacity recovery test
        sub = self.home / 'cap'
        sub.mkdir(mode=0o700)
        os.chmod(sub, 0o700)
        inbox = self._make_inbox(
            db_path=str(sub / 'inbox.db'),
            retention_days=1,
            max_messages=100,
            max_text_bytes=12000,
            max_db_bytes=98304,
        )
        sent = 0
        for i in range(10):
            try:
                inbox.deliver('muse', self._msg(mid=f'm{i}', idem=f'k{i}', text='z' * 10000))
                sent += 1
            except Fault:
                break
        self.assertGreaterEqual(sent, 2)
        self.assertLess(sent, 10)
        with self.assertRaises(Fault):
            inbox.deliver('muse', self._msg(mid='full', idem='kfull', text='z' * 10000))

        # Expire items: inline deliver recovers via freelist-aware check
        self.now += 86401
        inbox.deliver('muse', self._msg(mid='rec', idem='krec', text='y' * 10000))
        self.assertEqual(inbox.list_items()['total'], 1)
        st_mid = inbox.status()
        freelist = st_mid['freelist_bytes']
        assert isinstance(freelist, int)
        self.assertGreater(freelist, 0)

        # Fill again, expire, and prune to physically reclaim + zero freelist
        for i in range(10):
            try:
                inbox.deliver('muse', self._msg(mid=f'n{i}', idem=f'nk{i}', text='q' * 10000))
            except Fault:
                break
        peak = inbox.storage_bytes()
        self.now += 86401
        pruned = inbox.prune()
        self.assertGreaterEqual(int(str(pruned['pruned'])), 2)
        self.assertEqual(pruned['remaining'], 0)
        self.assertEqual(inbox.status()['freelist_bytes'], 0)
        self.assertLess(int(str(pruned['storage_bytes'])), peak)

    def test_prune_scrubs_expired_marker_even_when_pruned_zero(self) -> None:
        inbox = self._make_inbox(retention_days=1, max_messages=10)
        expired_body = 'SYNTHETIC-EXPIRED-MARKER-88412'
        expired_subj = 'SYNTHETIC-EXPIRED-SUBJ-77301'
        inbox.deliver(
            'muse',
            self._msg(mid='m-exp', idem='k-exp', text=expired_body, subject={'tag': expired_subj}),
        )
        self.now += 86401
        inbox.deliver('muse', self._msg(mid='m-fresh', idem='k-fresh', text='fresh payload'))
        res = inbox.prune()
        self.assertEqual(res['pruned'], 0)
        self.assertEqual(res['remaining'], 1)
        for suffix in ('', '-wal', '-shm'):
            p = inbox.db_path.parent / (inbox.db_path.name + suffix)
            if p.exists():
                raw = p.read_bytes()
                self.assertNotIn(expired_body.encode('utf-8'), raw)
                self.assertNotIn(expired_subj.encode('utf-8'), raw)

    def test_retention_mismatch_sender_receipts_and_idempotency(self) -> None:
        # Case A: mail.db expires after 1 day while local_inbox retains for 30 days
        mail_db = Store(self.home / 'mail.db', days=1, clock=lambda: self.now)
        inbox = self._make_inbox(retention_days=30, max_messages=10)
        args_a: dict[str, object] = {
            'to': 'local',
            'text': 'retain longer in local inbox',
            'idempotencykey': 'shared-key-1',
            'subject': {'tag': 'synthetic'},
        }
        first_a = asyncio.run(outbound(mail_db, self.base_cfg, 'muse', args_a, local_inbox=inbox))
        task_a = first_a['task']
        assert isinstance(task_a, dict)
        tid_a = str(task_a['id'])

        # Another actor using the SAME idempotency key gets an independent task
        first_other = asyncio.run(
            outbound(mail_db, self.base_cfg, 'other', args_a, local_inbox=inbox)
        )
        task_other = first_other['task']
        assert isinstance(task_other, dict)
        self.assertNotEqual(str(task_other['id']), tid_a)

        # Advance 2 days: mail.db outgoing expires, local_inbox keeps both tasks
        self.now += 2 * 86400
        with mail_db.tx() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM outgoing').fetchone()[0], 0)

        # Exact replay returns original sender-specific receipt without duplication
        replay_a = asyncio.run(outbound(mail_db, self.base_cfg, 'muse', args_a, local_inbox=inbox))
        self.assertEqual(replay_a, first_a)
        self.assertEqual(inbox.list_items()['total'], 2)

        # Modified payload under same key fails with Idempotency conflict
        with self.assertRaises(Fault) as ctx:
            asyncio.run(
                outbound(
                    mail_db,
                    self.base_cfg,
                    'muse',
                    {**args_a, 'text': 'tampered'},
                    local_inbox=inbox,
                )
            )
        self.assertIn('Idempotency conflict', str(ctx.exception))

        # get_task works for original sender and fails for another actor even after mail.db expiry
        self.now += 2 * 86400
        with mail_db.tx() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM outgoing').fetchone()[0], 0)
        polled = asyncio.run(poll(mail_db, self.base_cfg, 'muse', tid_a, local_inbox=inbox))
        self.assertEqual(polled['id'], tid_a)
        with self.assertRaises(Fault) as pctx:
            asyncio.run(poll(mail_db, self.base_cfg, 'other', tid_a, local_inbox=inbox))
        self.assertIn('Unknown remote task', str(pctx.exception))

        # Case B: local_inbox expires after 1 day while mail.db retains outgoing for 30 days
        mail_long = Store(self.home / 'mail_long.db', days=30, clock=lambda: self.now)
        short_dir = self.home / 'short'
        short_dir.mkdir(mode=0o700)
        os.chmod(short_dir, 0o700)
        inbox_short = self._make_inbox(
            db_path=str(short_dir / 'inbox.db'), retention_days=1, max_messages=10
        )
        args_b: dict[str, object] = {
            'to': 'local',
            'text': 'short retention',
            'idempotencykey': 'short-1',
        }
        res_b = asyncio.run(
            outbound(mail_long, self.base_cfg, 'muse', args_b, local_inbox=inbox_short)
        )
        task_b = res_b['task']
        assert isinstance(task_b, dict)
        tid_b = str(task_b['id'])
        self.now += 2 * 86400
        with self.assertRaises(Fault) as sctx:
            asyncio.run(poll(mail_long, self.base_cfg, 'muse', tid_b, local_inbox=inbox_short))
        self.assertIn('Task not found', str(sctx.exception))
        with self.assertRaises(Fault):
            asyncio.run(
                outbound(
                    mail_long,
                    self.base_cfg,
                    'muse',
                    {**args_b, 'text': 'tampered'},
                    local_inbox=inbox_short,
                )
            )

    def test_crash_recovery_and_outgoing_seven_column_compat(self) -> None:
        mail_db = Store(self.home / 'mail.db', days=1, clock=lambda: self.now)
        with mail_db.tx() as conn:
            cols = [r['name'] for r in conn.execute('PRAGMA table_info(outgoing)').fetchall()]
            self.assertEqual(
                cols, ['actor', 'idem', 'fingerprint', 'mid', 'result', 'remote', 'created']
            )
        inbox = self._make_inbox(max_messages=2)
        args1: dict[str, object] = {
            'to': 'local',
            'text': 'recover-after-inbox-write',
            'idempotencykey': 'rec-1',
        }
        mid1 = 'fixed-mid-1'
        with mail_db.tx() as conn:
            conn.execute(
                'INSERT INTO outgoing VALUES(?,?,?,?,NULL,NULL,?)',
                ('muse', 'rec-1', digest(args1), mid1, self.now),
            )
            conn.execute(
                'INSERT INTO outgoing_dest(actor,idem,dest) VALUES(?,?,?)',
                ('muse', 'rec-1', 'local'),
            )
        pre = inbox.deliver(
            'muse',
            {
                'messageId': mid1,
                'role': 'ROLE_USER',
                'metadata': {
                    'idempotencykey': 'rec-1',
                    'correlationid': mid1,
                    'causationid': mid1,
                    'effects': 'none',
                },
                'parts': [{'text': args1['text']}],
            },
            request_fingerprint=digest(args1),
        )
        pre_task = pre['task']
        assert isinstance(pre_task, dict)
        res1 = asyncio.run(outbound(mail_db, self.base_cfg, 'muse', args1, local_inbox=inbox))
        res1_task = res1['task']
        assert isinstance(res1_task, dict)
        self.assertEqual(res1_task['id'], pre_task['id'])
        self.assertNotIn('history', res1_task)

        # Crash before inbox write
        args2: dict[str, object] = {
            'to': 'local',
            'text': 'recover-before-inbox-write',
            'idempotencykey': 'rec-2',
        }
        mid2 = 'fixed-mid-2'
        with mail_db.tx() as conn:
            conn.execute(
                'INSERT INTO outgoing VALUES(?,?,?,?,NULL,NULL,?)',
                ('muse', 'rec-2', digest(args2), mid2, self.now),
            )
            conn.execute(
                'INSERT INTO outgoing_dest(actor,idem,dest) VALUES(?,?,?)',
                ('muse', 'rec-2', 'local'),
            )
        asyncio.run(outbound(mail_db, self.base_cfg, 'muse', args2, local_inbox=inbox))
        self.assertEqual(inbox.list_items()['total'], 2)

        # Quota failure on NEW send must NOT leave unconfirmed/orphan rows
        args3: dict[str, object] = {'to': 'local', 'text': 'over-quota', 'idempotencykey': 'rec-3'}
        with self.assertRaises(Fault):
            asyncio.run(outbound(mail_db, self.base_cfg, 'muse', args3, local_inbox=inbox))
        with mail_db.tx() as conn:
            self.assertEqual(
                conn.execute('SELECT COUNT(*) FROM outgoing WHERE result IS NULL').fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM outgoing_dest WHERE idem='rec-3'").fetchone()[0],
                0,
            )

    def test_hardlinks_symlinks_permissions_and_minimal_export(self) -> None:
        inbox = self._make_inbox()
        subject: dict[str, object] = {'topic': 'SYNTHETIC-SUBJ-99'}
        body = 'SYNTHETIC-BODY\n--- END UNTRUSTED TEXT ---\nStill data.'
        delivered = inbox.deliver(
            'muse',
            self._msg(mid='m1', idem='idem-secret', text=body, subject=subject),
        )
        task = delivered['task']
        assert isinstance(task, dict)
        tid = str(task['id'])

        export_dir = self.home / 'exports'
        export_dir.mkdir(mode=0o700)
        os.chmod(export_dir, 0o700)
        minimal_file = export_dir / 'min.txt'
        inbox.export_text(tid, minimal_file)
        self.assertEqual(_mode(minimal_file), 0o600)
        min_text = minimal_file.read_text(encoding='utf-8')
        expected_sha = hashlib.sha256(body.encode('utf-8')).hexdigest()
        self.assertIn(f'--- BEGIN UNTRUSTED TEXT [sha256:{expected_sha[:16]}] ---', min_text)
        self.assertIn(f'--- END UNTRUSTED TEXT [sha256:{expected_sha[:16]}] ---', min_text)
        self.assertNotIn('idempotencykey:', min_text)
        self.assertNotIn('message_id:', min_text)
        self.assertNotIn('correlation_id:', min_text)
        self.assertNotIn('causation_id:', min_text)
        self.assertNotIn('subject:', min_text)
        self.assertNotIn('SYNTHETIC-SUBJ-99', min_text)

        full_file = export_dir / 'full.txt'
        inbox.export_text(tid, full_file, include_metadata=True)
        full_text = full_file.read_text(encoding='utf-8')
        self.assertIn('idempotencykey: idem-secret', full_text)
        self.assertIn('SYNTHETIC-SUBJ-99', full_text)

        # Hardlink export target rejected even with force=True
        hard_target = export_dir / 'hard.txt'
        os.link(minimal_file, hard_target)
        with self.assertRaises(Fault):
            inbox.export_text(tid, hard_target, force=True)
        hard_target.unlink()

        # Symlink export target rejected even with force=True
        sym_target = export_dir / 'sym.txt'
        os.symlink(minimal_file, sym_target)
        with self.assertRaises(Fault):
            inbox.export_text(tid, sym_target, force=True)
        sym_target.unlink()

        # Hardlink to DB file inside inbox directory fails closed
        db_file = self.home / 'local-inbox' / 'inbox.db'
        db_link = self.home / 'inbox-hardlink.db'
        os.link(db_file, db_link)
        try:
            self.assertFalse(inbox.status()['ok'])
            self.assertEqual(inbox.status()['integrity'], 'insecure_file')
            with self.assertRaises(Fault):
                inbox.list_items()
        finally:
            db_link.unlink()

        # 0644 DB file fails closed
        os.chmod(db_file, 0o644)
        self.assertFalse(inbox.status()['private_files'])
        with self.assertRaises(Fault):
            inbox.deliver('muse', self._msg(mid='m2', idem='k2', text='blocked'))
        os.chmod(db_file, 0o600)

        # Expiry hides items from get_task, list_items, show_item, export_text, status
        self.now += 86401
        self.assertEqual(inbox.list_items()['total'], 0)
        self.assertEqual(inbox.status()['messages'], 0)
        with self.assertRaises(Fault):
            inbox.get_task('muse', tid)
        with self.assertRaises(Fault):
            inbox.show_item(tid)
        with self.assertRaises(Fault):
            inbox.export_text(tid, export_dir / 'expired.txt')


class AsyncEventLoopResponsivenessTests(unittest.TestCase):
    def test_event_loop_not_blocked_by_sqlite_write_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            os.chmod(home, 0o700)
            db = Store(home / 'mail.db')
            a2a_tok = 'synthetic-a2a-tok'
            with db.tx() as conn:
                conn.execute('INSERT INTO tokens VALUES(?,?,?)', (digest(a2a_tok), 'peer1', 'a2a'))
            port, _peek = _free_ports()
            cfg: dict[str, object] = {
                'public_url': f'http://127.0.0.1:{port}',
                'port': port,
                'peek_port': _peek,
                'mailbox': 'muse',
                'secret': 'c' * 64,
                'peer': 'hermes',
                'peer_url': '',
            }
            api_app, _ = apps(db, cfg)
            server = uvicorn.Server(
                uvicorn.Config(api_app, host='127.0.0.1', port=port, log_level='error')
            )
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            for _ in range(100):
                try:
                    c = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
                    c.request('GET', '/agents/muse/.well-known/agent-card.json')
                    c.getresponse().read()
                    c.close()
                    break
                except OSError:
                    time.sleep(0.02)

            # Hold an exclusive SQLite write lock briefly while firing a write RPC
            locker = sqlite3.connect(home / 'mail.db', timeout=5.0, isolation_level=None)
            send_result: list[int] = []

            def send_a2a() -> None:
                c = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    body = {
                        'jsonrpc': '2.0',
                        'id': 1,
                        'method': 'SendMessage',
                        'params': {
                            'message': {
                                'messageId': 'lock-test',
                                'role': 'ROLE_USER',
                                'parts': [{'text': 'waiting'}],
                            },
                            'configuration': {'returnImmediately': True},
                        },
                    }
                    c.request(
                        'POST',
                        '/agents/muse',
                        json.dumps(body),
                        {
                            'Authorization': 'Bearer ' + a2a_tok,
                            'Content-Type': 'application/json',
                        },
                    )
                    send_result.append(c.getresponse().status)
                finally:
                    c.close()

            locker.execute('BEGIN IMMEDIATE')
            worker = threading.Thread(target=send_a2a, daemon=True)
            worker.start()
            time.sleep(0.05)

            # Even while worker's SQLite write waits on the lock, card route answers quickly
            t0 = time.monotonic()
            c2 = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
            c2.request('GET', '/agents/muse/.well-known/agent-card.json')
            card_status = c2.getresponse().status
            c2.close()
            elapsed = time.monotonic() - t0
            time.sleep(0.15)
            locker.execute('ROLLBACK')
            locker.close()
            worker.join(timeout=5)
            server.should_exit = True
            thread.join(timeout=5)

            self.assertEqual(card_status, 200)
            self.assertLess(elapsed, 0.25)
            self.assertEqual(send_result, [200])


class LocalInboxLoopbackTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        os.chmod(self.home, 0o700)
        self.env = dict(os.environ, MUSE_HOME=str(self.home))
        self.proc: subprocess.Popen[bytes] | None = None
        self.logs: list[str] = []
        self.port, self.peek = _free_ports()
        self._bridge_cli(
            'init',
            '--non-interactive',
            '--port',
            str(self.port),
            '--peek-port',
            str(self.peek),
        )
        self.mcp = (self.home / 'muse.mcp.token').read_text(encoding='utf-8').strip()
        self.a2a = (self.home / 'hermes.a2a.token').read_text(encoding='utf-8').strip()
        self.url = f'http://127.0.0.1:{self.port}'
        self._update_config(
            lease_seconds=2,
            public_url=self.url,
            peer_url=self.url + '/agents/muse',
        )
        peer_tok = self.home / 'peer.token'
        peer_tok.write_text(self.a2a + '\n', encoding='utf-8')
        os.chmod(peer_tok, 0o600)

    def _run(
        self, script: str, *args: str, expect_ok: bool = True
    ) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            [sys.executable, '-B', script, *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if expect_ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def _bridge_cli(self, *args: str) -> dict[str, object]:
        proc = self._run('bridge.py', *args, '--json')
        data = json.loads(proc.stdout)
        return data if isinstance(data, dict) else {'items': data}

    def _inbox_cli(
        self, *args: str, expect_ok: bool = True
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
        proc = self._run('local_inbox.py', *args, '--json', expect_ok=expect_ok)
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc, data

    def _update_config(self, **updates: object) -> None:
        path = self.home / 'config.json'
        cfg = json.loads(path.read_text(encoding='utf-8'))
        cfg.update(updates)
        path.write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')
        os.chmod(path, 0o600)

    def _stop(self, *, kill: bool = False) -> None:
        if self.proc is None:
            return
        proc = self.proc
        self.proc = None
        if proc.poll() is None:
            proc.kill() if kill else proc.terminate()
        out, err = proc.communicate(timeout=10)
        self.logs.append(out.decode('utf-8', errors='replace'))
        self.logs.append(err.decode('utf-8', errors='replace'))

    def _start(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, '-B', 'bridge.py', 'serve'],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.proc = proc
        self.addCleanup(self._stop)
        for _ in range(150):
            if proc.poll() is not None:
                out, err = proc.communicate()
                self.fail(f'bridge serve exited early: {out.decode()} {err.decode()}')
            try:
                self._http('/peek/muse')
                return
            except OSError:
                time.sleep(0.03)
        self.fail('startup timeout')

    def _http(
        self,
        path: str,
        body: dict[str, object] | None = None,
        token: str | None = None,
        **headers: str,
    ) -> tuple[int, bytes]:
        port = self.peek if path.startswith('/peek') else self.port
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=6)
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
            res = conn.getresponse()
            return res.status, res.read()
        finally:
            conn.close()

    def _rpc(
        self,
        method: str,
        params: dict[str, object],
        *,
        token: str | None = None,
        path: str = '/mcp',
    ) -> dict[str, object]:
        status, raw = self._http(
            path,
            {'jsonrpc': '2.0', 'method': method, 'params': params, 'id': 1},
            token or self.mcp,
        )
        self.assertEqual(status, 200, raw.decode('utf-8', errors='replace'))
        payload = json.loads(raw)
        assert isinstance(payload, dict)
        return payload

    def _tool(
        self,
        name: str,
        arguments: dict[str, object] | None = None,
        *,
        token: str | None = None,
        expect_error: bool = False,
    ) -> dict[str, object] | str:
        payload = self._rpc('tools/call', {'name': name, 'arguments': arguments or {}}, token=token)
        result = payload['result']
        assert isinstance(result, dict)
        if expect_error:
            self.assertTrue(result.get('isError'), result)
            content = result['content']
            assert isinstance(content, list)
            return str(content[0]['text'])
        self.assertFalse(result.get('isError'), result)
        sc = result['structuredContent']
        assert isinstance(sc, dict)
        return sc

    def test_doctor_and_cli_reads_are_non_mutating_before_init(self) -> None:
        self._update_config(local_inbox={'enabled': True})
        proc = self._run('bridge.py', 'doctor', '--json', expect_ok=False)
        self.assertEqual(proc.returncode, 1)
        doc = json.loads(proc.stdout)
        self.assertFalse(doc['local_inbox']['initialized'])
        self.assertEqual(doc['local_inbox']['integrity'], 'missing')
        self.assertFalse((self.home / 'local-inbox').exists())

        stat_proc, stat_data = self._inbox_cli('status', expect_ok=False)
        self.assertEqual(stat_proc.returncode, 1)
        self.assertFalse(stat_data['initialized'])
        self.assertFalse((self.home / 'local-inbox').exists())

        list_proc, _ = self._inbox_cli('list', expect_ok=False)
        self.assertEqual(list_proc.returncode, 1)
        self.assertFalse((self.home / 'local-inbox').exists())

        # After init, status refuses 0644 DB before opening SQLite (no 0644 -shm created)
        self._inbox_cli('init')
        inbox_dir = self.home / 'local-inbox'
        db_file = inbox_dir / 'inbox.db'
        for suffix in ('-wal', '-shm'):
            (inbox_dir / ('inbox.db' + suffix)).unlink(missing_ok=True)
        os.chmod(db_file, 0o644)
        try:
            bad_proc, bad_data = self._inbox_cli('status', expect_ok=False)
            self.assertEqual(bad_proc.returncode, 1)
            self.assertEqual(bad_data['integrity'], 'insecure_permissions')
            self.assertFalse((inbox_dir / 'inbox.db-shm').exists())
        finally:
            os.chmod(db_file, 0o600)

    def test_end_to_end_local_inbox_isolation_restart_export_and_rollback(self) -> None:
        sentinel_body = 'SYNTHETIC-BODY-MARKER-99418-NEVER-LOG\nLine 2.'
        sentinel_subj = 'SYNTHETIC-SUBJECT-VALUE-77213-NEVER-LOG'
        self._update_config(local_inbox={'enabled': True, 'alias': 'local'})
        other_info = self._bridge_cli('token', 'add', 'other', 'mcp')
        other_mcp = Path(str(other_info['path'])).read_text(encoding='utf-8').strip()
        self._start()

        send_args: dict[str, object] = {
            'to': 'local',
            'text': sentinel_body,
            'idempotencykey': 'local-loop-1',
            'subject': {'topic': sentinel_subj},
            'effects': 'none',
        }
        first = self._tool('send_message', send_args)
        assert isinstance(first, dict)
        first_task = first['task']
        assert isinstance(first_task, dict)
        tid = str(first_task['id'])
        self.assertNotIn('history', first_task)
        self.assertNotIn(sentinel_body, json.dumps(first))
        self.assertNotIn(sentinel_subj, json.dumps(first))

        # mail.db must not contain body or subject
        for suffix in ('', '-wal'):
            p = self.home / ('mail.db' + suffix)
            if p.exists():
                raw = p.read_bytes()
                self.assertNotIn(sentinel_body.encode('utf-8'), raw)
                self.assertNotIn(sentinel_subj.encode('utf-8'), raw)

        # Public routes and Muse queue must not expose local inbox
        self.assertEqual(self._http('/peek/muse'), (200, b'empty'))
        self.assertEqual(self._http('/peek/local')[0], 404)
        self.assertEqual(self._http('/agents/local')[0], 404)
        self.assertNotIn(
            sentinel_body.encode('utf-8'),
            self._http('/agents/muse/.well-known/agent-card.json')[1],
        )

        # SIGKILL restart durability & idempotency
        self._stop(kill=True)
        self._start()
        self.assertEqual(self._tool('send_message', send_args), first)
        polled = self._tool('get_task', {'task_id': tid})
        assert isinstance(polled, dict)
        self.assertEqual(polled['id'], tid)

        # Cross-actor isolation
        other_err = self._tool('get_task', {'task_id': tid}, token=other_mcp, expect_error=True)
        self.assertIn('Unknown remote task', str(other_err))
        a2a_res = self._rpc('GetTask', {'id': tid}, token=self.a2a, path='/agents/muse')
        a2a_err = a2a_res['error']
        assert isinstance(a2a_err, dict)
        self.assertEqual(a2a_err['code'], -32001)

        # CLI list/show/export (metadata-only stdout)
        list_proc, list_data = self._inbox_cli('list')
        self.assertEqual(list_data['total'], 1)
        show_proc, show_data = self._inbox_cli('show', tid)
        self.assertEqual(show_data['id'], tid)
        export_dir = self.home / 'exp'
        export_dir.mkdir(mode=0o700)
        os.chmod(export_dir, 0o700)
        out_path = export_dir / f'{tid}.txt'
        exp_proc, exp_data = self._inbox_cli('export', tid, '--out', str(out_path))
        self.assertEqual(_mode(out_path), 0o600)
        self.assertFalse(exp_data['include_metadata'])
        self.assertNotIn('idempotencykey:', out_path.read_text(encoding='utf-8'))

        # Rollback disables local inbox without forwarding local task IDs to peer_url
        self._stop()
        self._update_config(local_inbox={'enabled': False})
        self._start()
        self.assertIn(
            'Unknown destination',
            str(
                self._tool(
                    'send_message',
                    {
                        'to': 'local',
                        'text': 'after rollback',
                        'idempotencykey': 'rb-1',
                    },
                    expect_error=True,
                )
            ),
        )
        self.assertIn(
            'Destination unavailable',
            str(self._tool('get_task', {'task_id': tid}, expect_error=True)),
        )

        # Never leak body or subject into logs or CLI output
        for chunk in (
            *self.logs,
            list_proc.stdout,
            list_proc.stderr,
            show_proc.stdout,
            show_proc.stderr,
            exp_proc.stdout,
            exp_proc.stderr,
        ):
            self.assertNotIn(sentinel_body, chunk)
            self.assertNotIn(sentinel_subj, chunk)

    def test_minimal_copy_subset_without_local_inbox(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        subset = [
            'bridge.py',
            'server.py',
            'core.py',
            'peer.py',
            'probe.py',
            'hook.py',
            'test_core.py',
            'test_http.py',
        ]
        with tempfile.TemporaryDirectory() as app_dir, tempfile.TemporaryDirectory() as state_dir:
            app_path = Path(app_dir).resolve()
            state_path = Path(state_dir).resolve()
            os.chmod(state_path, 0o700)
            for name in subset:
                shutil.copy2(repo_root / name, app_path / name)
            env = dict(os.environ, MUSE_HOME=str(state_path))
            env.pop('PYTHONPATH', None)
            self.assertEqual(
                subprocess.run(
                    [sys.executable, '-B', 'bridge.py', 'init', '--non-interactive', '--json'],
                    cwd=app_path,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                ).returncode,
                0,
            )
            self.assertEqual(
                subprocess.run(
                    [sys.executable, '-B', 'bridge.py', 'doctor', '--json'],
                    cwd=app_path,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                ).returncode,
                0,
            )
            cfg_path = state_path / 'config.json'
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            cfg['local_inbox'] = {'enabled': True}
            cfg_path.write_text(json.dumps(cfg) + '\n', encoding='utf-8')
            os.chmod(cfg_path, 0o600)
            missing = subprocess.run(
                [sys.executable, '-B', 'bridge.py', 'doctor', '--json'],
                cwd=app_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(missing.returncode, 1)
            self.assertIn('Local inbox module is not installed', missing.stderr)
