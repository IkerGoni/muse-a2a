"""Inject a single harmless A2A test message or check its status on loopback."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import stat
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from core import Fault, loopback_url, resolve_loopback_host


def _read_regular_file(path: Path, label: str) -> str:
    try:
        st = os.lstat(path)
    except OSError:
        raise SystemExit(f'Missing {label}; check MUSE_HOME') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise SystemExit(f'Invalid {label}: expected a regular non-symlink file')
    try:
        return path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        raise SystemExit(f'Cannot read {label}; check local file permissions') from None


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description='Send a synthetic loopback connectivity probe or query its task status.'
    )
    parser.add_argument('--get', metavar='TASK_ID')
    parser.add_argument('--actor', default=None, help='Sender actor name (defaults to config peer)')
    args = parser.parse_args(argv)

    home = Path(os.getenv('MUSE_HOME', 'state'))
    try:
        target = resolve_loopback_host()
    except Fault as exc:
        raise SystemExit(str(exc)) from None
    config_text = _read_regular_file(home / 'config.json', 'config.json')
    try:
        cfg = json.loads(config_text)
        if not isinstance(cfg, dict):
            raise ValueError('Invalid config')
        port = cfg['port']
        mailbox = cfg['mailbox']
        if type(port) is not int or not (1024 <= port <= 65535):
            raise ValueError('Invalid port')
        if not isinstance(mailbox, str) or not re.fullmatch(r'[a-z0-9_-]+', mailbox):
            raise ValueError('Invalid mailbox')
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        raise SystemExit('Invalid config.json; run bridge.py doctor --json') from None

    raw_actor = args.actor if args.actor is not None else cfg.get('peer', 'hermes')
    if not isinstance(raw_actor, str) or not re.fullmatch(r'[a-z0-9_-]{1,48}', raw_actor):
        raise SystemExit('Invalid actor; expected [a-z0-9_-]{1,48}')
    token_name = f'{raw_actor}.a2a.token'
    key = _read_regular_file(home / token_name, token_name).strip()
    if not key:
        raise SystemExit(
            f'Missing or empty {token_name}; check MUSE_HOME or issue an a2a token'
        )

    url = loopback_url(target, port, '/agents/' + mailbox)
    parsed = urlsplit(url)
    if (
        parsed.scheme != 'http'
        or parsed.hostname not in ('127.0.0.1', '::1')
        or parsed.port != port
    ):
        raise SystemExit('Loopback host required')

    mid = str(uuid.uuid4())
    params: dict[str, object]
    if args.get:
        params = {'id': args.get}
    else:
        params = {
            'configuration': {'returnImmediately': True},
            'message': {
                'messageId': mid,
                'role': 'ROLE_USER',
                'metadata': {'effects': 'none'},
                'parts': [{'text': 'Connectivity test. Please reply PONG. No external actions.'}],
            },
        }
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.request(
            'POST',
            parsed.path,
            json.dumps(
                {
                    'jsonrpc': '2.0',
                    'id': mid,
                    'method': 'GetTask' if args.get else 'SendMessage',
                    'params': params,
                }
            ),
            {
                'Authorization': 'Bearer ' + key,
                'Content-Type': 'application/json',
                'A2A-Version': '1.0',
            },
        )
        response = conn.getresponse()
        if response.status != 200:
            raise SystemExit('HTTP ' + str(response.status))
        data = json.loads(response.read())
    except OSError:
        raise SystemExit('Cannot reach Muse A2A listener on loopback') from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise SystemExit('Invalid JSON response from Muse A2A listener') from None
    finally:
        conn.close()
    if 'error' in data:
        raise SystemExit('RPC error ' + str(data['error']['code']))
    task = data['result'] if args.get else data['result']['task']
    pong = any(
        str(p.get('text', '')).strip() == 'PONG'
        for a in task.get('artifacts', [])
        for p in a['parts']
    )
    print(json.dumps({'id': task['id'], 'status': task['status']['state'], 'pong': pong}))


if __name__ == '__main__':
    main()
