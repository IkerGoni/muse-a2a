# Manual First Message and Verification

For a zero-setup automated check, run `uv run --locked python -B bridge.py demo` from the repository root (see [README.md](../README.md#quickstart)). Use the two-terminal walkthrough below when you want to inspect each step manually against an isolated private state directory and dynamically selected free loopback ports (never touching `8788`, `18787`, or `28789`).

Before starting, read [AGENTS.md](../AGENTS.md) and ensure the locked environment is synced (`uv sync --locked --python 3.12`).

## 1. Initialize and Start Listeners (Terminal 1)

Create a `0700` temporary `MUSE_HOME`, pick two free `127.0.0.1` ports, initialize configuration and scoped tokens, run the read-only `doctor` check, and start `bridge.py serve`:

```bash
tmp_home="$(mktemp -d)" || exit 1
MUSE_HOME="$(cd -- "$tmp_home" && pwd -P)" || exit 1
export MUSE_HOME
chmod 700 "$MUSE_HOME"
read -r MUSE_PORT MUSE_PEEK_PORT < <(python3 -c '
import socket
reserved = {8788, 18787, 28789}
picked, socks = [], []
try:
    while len(picked) < 2:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        if p in reserved or p in picked:
            s.close(); continue
        picked.append(p); socks.append(s)
    print(picked[0], picked[1])
finally:
    for s in socks: s.close()
')
export MUSE_PORT MUSE_PEEK_PORT
printf 'MUSE_HOME=%s\nMUSE_PORT=%s\nMUSE_PEEK_PORT=%s\n' "$MUSE_HOME" "$MUSE_PORT" "$MUSE_PEEK_PORT"

uv run --locked python -B bridge.py init --non-interactive --port "$MUSE_PORT" --peek-port "$MUSE_PEEK_PORT"
uv run --locked python -B bridge.py doctor --json
uv run --locked python -B bridge.py serve
```

Pass `--enable-local-inbox` to `bridge.py init` if you also want to test the opt-in local SQLite inbox (see [docs/local-inbox.md](local-inbox.md)).

> **Troubleshooting (`state directory must not traverse a symlinked directory`):** Muse A2A enforces canonical, symlink-free `MUSE_HOME` paths at runtime (for example, macOS `mktemp -d` under `/var` traverses `/var -> /private/var`). Resolve the verified directory path with `cd -- "$dir" && pwd -P` (or `realpath`) and ensure private permissions (`chmod 700 "$MUSE_HOME"` on directories and `chmod 600` on config, database, and token files).

## 2. Submit, Peek, Claim, Reply, and Verify (Terminal 2)

In a second terminal, export the `MUSE_HOME`, `MUSE_PORT`, and `MUSE_PEEK_PORT` values printed by Terminal 1. Then verify health, enqueue one synthetic A2A task with `probe.py`, confirm `/peek/muse` emits a 64-character lowercase hex HMAC marker, claim and reply `PONG` over `POST /mcp` (reading `muse.mcp.token` from disk without printing it), and confirm completion:

```bash
uv run --locked python -B bridge.py healthcheck --json
TASK_ID="$(uv run --locked python -B probe.py | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')"
curl -fsS "http://127.0.0.1:${MUSE_PEEK_PORT}/peek/muse" && echo

uv run --locked python -B - "$TASK_ID" <<'PY'
import http.client, json, os, sys
from pathlib import Path

home = Path(os.environ['MUSE_HOME'])
port = json.loads((home / 'config.json').read_text(encoding='utf-8'))['port']
token = (home / 'muse.mcp.token').read_text(encoding='utf-8').strip()
tid = sys.argv[1]

def call_tool(name, arguments):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.request('POST', '/mcp', json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments},
        }), {
            'Authorization': 'Bearer ' + token,
            'Content-Type': 'application/json',
            'MCP-Protocol-Version': '2025-11-25',
            'Accept': 'application/json, text/event-stream',
        })
        resp = json.loads(conn.getresponse().read())['result']
        if resp.get('isError'):
            raise SystemExit(resp['content'][0]['text'])
        return resp['structuredContent']
    finally:
        conn.close()

assert tid in call_tool('inbox_list', {})['task_ids']
lease = call_tool('inbox_claim', {'task_id': tid})['lease']
call_tool('inbox_reply', {
    'task_id': tid,
    'lease': lease,
    'text': 'PONG',
    'idempotencykey': 'manual-pong-1',
})
print('replied PONG (no token printed)')
PY

uv run --locked python -B probe.py --get "$TASK_ID"
curl -fsS "http://127.0.0.1:${MUSE_PEEK_PORT}/peek/muse" && echo
```

Expected results:

- `bridge.py healthcheck --json` exits `0` with `"ok": true`, `"api_status": 200`, and `"peek_status": 200`.
- The first `/peek/muse` call prints a 64-character lowercase hex HMAC marker (no task IDs or message bodies).
- `probe.py --get "$TASK_ID"` prints `"status": "TASK_STATE_COMPLETED"` and `"pong": true`.
- The final `/peek/muse` call prints `empty`.

## 3. Cleanup and Next Steps

1. Stop `bridge.py serve` in Terminal 1 with `Ctrl-C`.
2. Remove the temporary state directory when finished (`rm -rf "$MUSE_HOME"`).
3. For persistent local installs, `systemd`, or isolated Docker Compose, see [docs/installation.md](installation.md).
4. For outbound A2A peer configuration (`peer_url` and `peer.token`), follow [docs/configuration.md](configuration.md#stepwise-outbound-peer-setup).
5. If a command fails, consult [docs/troubleshooting.md](troubleshooting.md).
