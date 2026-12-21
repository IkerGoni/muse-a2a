# Installation

All supported installation paths work without private infrastructure, external accounts, or public domains.

## 1. Clean Git Clone with `uv` (Recommended for Development)

```bash
git clone <repository-url> muse-a2a
cd muse-a2a
uv sync --locked --python 3.12
uv run --locked python -B bridge.py demo
uv run --locked python -B -m unittest discover -v
```

Use a dedicated virtual environment inside the checkout (`.venv` created by `uv sync`). Do not share or mutate another service's virtual environment.

## 2. Source ZIP Archive (No Git Required)

Build or obtain the reproducible release archive (`muse-a2a-0.2.0rc1.zip`) and verify its SHA-256 checksum if provided:

```bash
sha256sum -c muse-a2a-0.2.0rc1.zip.sha256
unzip muse-a2a-0.2.0rc1.zip
cd muse-a2a-0.2.0rc1
uv sync --locked --python 3.12
uv run --locked python -B -m unittest discover -v
uv run --locked python -B bridge.py demo
```

When `.git` or the `git` binary is absent, `tests/test_release.py` cleanly skips only Git-specific checks (`.gitignore` evaluation uses an isolated temporary repo when `git` is installed; `git ls-files` requires `.git`).

To build the archive locally yourself:

```bash
uv run --locked python -B scripts/build_release_zip.py --checksum
```

## 3. Manual Local State Initialization

Pick free loopback ports dynamically (avoiding `8788`, `18787`, `28789`):

```bash
export MUSE_HOME="$PWD/state"
mkdir -m 0700 -p "$MUSE_HOME"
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
uv run --locked python -B bridge.py init --non-interactive --port "$MUSE_PORT" --peek-port "$MUSE_PEEK_PORT"
uv run --locked python -B bridge.py doctor --json
```

Omit `--non-interactive` to be prompted for a public HTTPS origin. Pass `--enable-local-inbox` to enable and initialize the opt-in local inbox in `config.json`. For a complete two-terminal walkthrough (`serve`, `probe.py`, `/peek`, and MCP `inbox_claim` / `inbox_reply`), see [docs/manual-verification.md](manual-verification.md).

## 4. Linux `systemd` User Unit

After `uv sync --locked` and `bridge.py init` in `~/muse-a2a`:

```bash
mkdir -p ~/.config/systemd/user
cp muse-a2a.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now muse-a2a
systemctl --user status muse-a2a
```

Check `loginctl show-user "$USER" -p Linger` if the service must survive logout/reboot. Supervise any optional HTTPS tunnel separately. Do not run competing instances against the same `MUSE_HOME`.

To stop and remove the user unit:

```bash
systemctl --user disable --now muse-a2a
rm -f ~/.config/systemd/user/muse-a2a.service
systemctl --user daemon-reload
```

## 5. Isolated Docker Compose

The included `Dockerfile` and `compose.yaml` run a single hardened, non-root `bridge` service using a consistent UID/GID `10001:10001` (`muse`):

- Base image `python:3.12-slim` pinned by verified multi-arch OCI digest (`sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`).
- Locked transitive runtime dependencies extracted from `uv.lock` and installed with `pip install --no-deps --require-hashes` (no dev tools in image).
- No `network_mode: host` and no bundled tunnel container.
- Container-internal listen override (`MUSE_LISTEN_HOST=0.0.0.0`, `MUSE_ALLOW_CONTAINER_LISTEN=1`) mapped strictly to host loopback (`127.0.0.1:${MUSE_HOST_PORT:-}:8788` and `127.0.0.1:${MUSE_HOST_PEEK_PORT:-}:18787`).
- Private named volume `muse_state:/var/lib/muse-a2a` owned `10001:10001` with mode `0700` (no host UID override, preventing permission mismatch inside the named volume).
- Read-only root filesystem, `cap_drop: [ALL]`, `no-new-privileges:true`, `tmpfs` `/tmp:rw,noexec,nosuid,size=16m`.
- Stdlib `bridge.py healthcheck` and build-time `test_core` / `test_http` verification as `10001:10001`.

Initialize once and start:

```bash
docker compose build
docker compose run --rm bridge init --non-interactive --public-url https://mcp.example.com
docker compose up -d bridge
docker compose ps
docker compose port bridge 8788
docker compose port bridge 18787
```

Set `MUSE_HOST_PORT` and `MUSE_HOST_PEEK_PORT` explicitly if fixed host loopback ports are required; otherwise Docker assigns ephemeral host ports on `127.0.0.1`.

## Safe Stop and Uninstall

1. Stop the process (`Ctrl-C`, `systemctl --user disable --now muse-a2a`, or `docker compose down`).
2. Back up `<MUSE_HOME>` (or the `muse_state` volume) if you need to retain task history.
3. Securely delete tokens, `config.json`, `mail.db*`, and any `local-inbox/` or export directories when no longer needed.
4. Remove the checkout directory (and for Compose, `docker compose down --volumes` only after backing up any data you want to keep).
