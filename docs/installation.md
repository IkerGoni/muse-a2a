# Installation

All supported installation paths work without private infrastructure, external accounts, or public domains. Repository URLs and release ZIPs distribute source code only; for agent-first setup (capability checks, connector-only handoff, existing installations, and reciprocal pairing), see [docs/agent-onboarding.md](agent-onboarding.md).

## Choose the Right Installation Profile

| Profile | Needs | Command |
|---|---|---|
| **Stdlib client / peek only** (`mcp_client.py`, `peek_runner.py`) | Python 3.11+ only (no `uv`, no `.venv`, no third-party packages) | Run directly with `python3 -B mcp_client.py ...` or `python3 -B peek_runner.py ...` |
| **Bridge runtime only** (`bridge.py`, `local_inbox.py`) | Python 3.11+ and `uv` (or hash-verified `pip` from `uv.lock`) | `uv sync --locked --no-dev --python 3.12` |
| **Developer / full test suite** (adds `ruff`, `mypy`, `coverage`) | Python 3.11+ and `uv` | `uv sync --locked --python 3.12` |

### macOS Python and `zsh` Notes

- Apple's built-in `/usr/bin/python3` on macOS is often Python `3.9` (below `>=3.11`). For bridge installs, `uv sync --locked --python 3.12` manages Python 3.12 automatically. For **stdlib client-only** use (`mcp_client.py`, `peek_runner.py`), ensure `python3 --version` reports `>= 3.11` (for example via Homebrew Python or `uv`-managed Python).
- macOS defaults to `zsh`, which raises `zsh: no matches found` on unquoted glob characters or brackets. Always quote IPv6 loopback URLs (`'http://[::1]:8788/mcp'`) and wildcards (`'*.token'`).

### Minimal `uv` Bootstrap (When `uv` Is Absent)

Do not install packages globally or run remote installers without explicit human approval. When approved, install `uv` into a user-local directory using the official vendor instructions for your OS (or your OS package manager) without hardcoding transient patch versions, then verify `uv --version`.

By default, `uv sync --locked --python 3.12` may **download a managed CPython interpreter** if Python 3.12 is not already installed locally. If you want `uv` to strictly use an existing system Python 3.11+ interpreter with zero interpreter downloads (for example in offline or restricted environments), pass:

```bash
uv sync --locked --no-dev --python-preference only-system --no-python-downloads
```

## 1. Clean Git Clone with `uv` (Development)

```bash
git clone <repository-url> muse-a2a
cd muse-a2a
git checkout <PINNED_TAG_OR_COMMIT>
uv sync --locked --python 3.12
uv run --locked python -B bridge.py demo
uv run --locked python -B -m unittest discover -v
```

Use a dedicated virtual environment inside the checkout (`.venv` created by `uv sync`). Do not share or mutate another service's virtual environment.

## 2. Source ZIP Archive (No Git Required)

This is the **single canonical verification and extraction procedure** for Muse A2A release archives. It works on Linux and macOS using pure Python 3.11+ (no external `unzip` required), stops before extraction on any error, **requires an explicit SHA-256 digest (`EXPECTED_SHA256`) before extraction (never accepting a sidecar `.sha256` file alone)**, optionally cross-checks a companion `CHECKSUM_FILE` (matching the exact archive filename and `EXPECTED_SHA256`), rejects unsafe/colliding/symlink/encrypted/forbidden entries, clears inherited SGID/group bits to enforce exact `0700` directories and `0600` files (`0700` only for executable `scripts/*` entries), and extracts directly into a fresh `$PWD/$EXPECTED_ROOT` directory with no nested wrapper folder.

> **Verification boundary:** A `.sha256` file or SHA-256 digest hosted alongside the ZIP on the same release page detects accidental corruption and enforces fail-closed local extraction, **not** independent origin authentication. When threat-modeling distribution tampering, cross-check `EXPECTED_SHA256` via a separate channel (for example, repository tag/commit history, a signed or verified release announcement, or an out-of-band operator channel) before extracting.

Set `EXPECTED_SHA256` to the confirmed 64-hex SHA-256 digest (required). Optionally set `CHECKSUM_FILE="${ZIP_FILE}.sha256"` as a secondary cross-check when a companion `.sha256` file is also present:

```bash
(
  set -euo pipefail
  ZIP_FILE="muse-a2a-0.2.0rc3.zip"
  EXPECTED_ROOT="muse-a2a-0.2.0rc3"
  DEST_DIR="$PWD/$EXPECTED_ROOT"
  EXPECTED_SHA256=""
  CHECKSUM_FILE=""
  python3 - "$ZIP_FILE" "$EXPECTED_ROOT" "$DEST_DIR" "$EXPECTED_SHA256" "$CHECKSUM_FILE" <<'PY'
import hashlib, hmac, os, re, shutil, stat, sys, tempfile, unicodedata, zipfile
from pathlib import Path

zip_path, expected_root, dest_dir, expected_sha, checksum_path = sys.argv[1:6]
if not re.fullmatch(r'muse-a2a-[0-9]+\.[0-9]+\.[0-9]+(?:rc[0-9]+)?', expected_root):
    raise SystemExit(f'Invalid expected root: {expected_root}')
zip_p = Path(zip_path)
dest_p = Path(dest_dir)
if dest_p.name in ('', '.', '..') or os.path.lexists(dest_p):
    raise SystemExit(f'Destination must be a fresh non-existent path: {dest_dir}')
parent_st = os.lstat(dest_p.parent)
if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
    raise SystemExit('Destination parent must be a real directory')
if not expected_sha:
    raise SystemExit(
        'Provide an independently supplied EXPECTED_SHA256 before extraction '
        '(never accept a sidecar .sha256 file alone)'
    )

exp_norm = expected_sha.strip().lower()
if not re.fullmatch(r'[0-9a-f]{64}', exp_norm):
    raise SystemExit('EXPECTED_SHA256 must be 64 lowercase hex characters')

file_digest = None
if checksum_path:
    cs_p = Path(checksum_path)
    cs_st = os.lstat(cs_p)
    if stat.S_ISLNK(cs_st.st_mode) or not stat.S_ISREG(cs_st.st_mode) or cs_st.st_size > 65536:
        raise SystemExit('Checksum file must be a regular non-symlink text file')
    lines = [ln for ln in cs_p.read_text(encoding='utf-8').splitlines() if ln.strip()]
    if not lines:
        raise SystemExit('Checksum file is empty')
    for ln in lines:
        if len(ln) < 67 or ln[64] != ' ' or ln[65] not in (' ', '*') or not re.fullmatch(r'[0-9a-f]{64}', ln[:64]):
            raise SystemExit('Malformed line in checksum file')
        d_hex, listed = ln[:64], ln[66:]
        if '/' in listed or '\\' in listed or listed in ('.', '..'):
            raise SystemExit('Unsafe filename in checksum file')
        if listed == zip_p.name:
            if file_digest is not None:
                raise SystemExit('Duplicate checksum entry for archive')
            file_digest = d_hex
    if file_digest is None:
        raise SystemExit('Checksum file does not match exact archive filename')
    if not hmac.compare_digest(exp_norm, file_digest):
        raise SystemExit('EXPECTED_SHA256 does not match checksum file entry')
target_sha = exp_norm

zip_st = os.lstat(zip_p)
if stat.S_ISLNK(zip_st.st_mode) or not stat.S_ISREG(zip_st.st_mode):
    raise SystemExit('Archive must be a regular non-symlink file')
h = hashlib.sha256()
with zip_p.open('rb') as fh:
    for chunk in iter(lambda: fh.read(65536), b''):
        h.update(chunk)
if not hmac.compare_digest(h.hexdigest(), target_sha):
    raise SystemExit('Archive SHA-256 verification failed')

forbidden = re.compile(
    r'(^|/)(\.git|\.venv|__pycache__|state|local-inbox|director-inbox|dist)(/|$)'
    r'|(^|/)(\.env.*|.*\.token|.*\.db($|-.*)|.*\.sqlite.*|.*\.(pem|key|p12|pfx|secret|log|pyc|pyo)|cloudflared.*|tunnel.*\.(yml|yaml|json)|.*credentials.*\.json|config\.json)$',
    re.IGNORECASE,
)

def fold(seg: str) -> str:
    return unicodedata.normalize('NFD', seg).casefold()

def mkdir_0700(p: Path) -> None:
    if not os.path.lexists(p):
        p.mkdir(mode=0o700)
    os.chmod(p, 0o700)
    st = os.lstat(p)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or (st.st_mode & 0o7777) != 0o700:
        raise SystemExit(f'Failed to enforce exact 0700 directory mode on {p}')

old_umask = os.umask(0o077)
stage_dir = None
try:
    with zipfile.ZipFile(zip_p, 'r') as zf:
        infos = zf.infolist()
        if not infos:
            raise SystemExit('Empty archive')
        seen_files, seen_dirs, dir_exact, total = set(), set(), {}, 0
        validated = []
        for info in infos:
            name = info.filename
            if (
                not name or name.startswith('/') or name.endswith('/') or '\\' in name
                or ':' in name or any(ord(c) < 32 or ord(c) == 127 for c in name)
            ):
                raise SystemExit(f'Unsafe path: {name!r}')
            parts = name.split('/')
            if len(parts) < 2 or parts[0] != expected_root or any(p in ('', '.', '..') for p in parts):
                raise SystemExit(f'Unexpected root or segment: {name!r}')
            if info.flag_bits & 0x1:
                raise SystemExit(f'Encrypted entry refused: {name!r}')
            mode = (info.external_attr >> 16) & 0xFFFF
            if info.is_dir() or stat.S_ISLNK(mode) or stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                raise SystemExit(f'Non-regular entry refused: {name!r}')
            if forbidden.search(unicodedata.normalize('NFC', name)):
                raise SystemExit(f'Forbidden entry refused: {name!r}')
            total += max(0, int(info.file_size))
            if total > 50 * 1024 * 1024:
                raise SystemExit('Archive uncompressed size limit exceeded')
            folded = [fold(p) for p in parts]
            for i in range(1, len(parts)):
                df, de = tuple(folded[:i]), tuple(parts[:i])
                if df in seen_files:
                    raise SystemExit(f'File/directory collision: {name!r}')
                if df in dir_exact and dir_exact[df] != de:
                    raise SystemExit(f'Case/Unicode directory collision: {name!r}')
                dir_exact[df] = de
                seen_dirs.add(df)
            ff = tuple(folded)
            if ff in seen_files or ff in seen_dirs:
                raise SystemExit(f'Duplicate or colliding path: {name!r}')
            seen_files.add(ff)
            rel_parts = parts[1:]
            file_mode = 0o700 if (rel_parts[0] == 'scripts' and (mode & 0o111)) else 0o600
            validated.append((info, rel_parts, file_mode))
        stage_dir = Path(tempfile.mkdtemp(prefix=f'.{expected_root}.extract.', dir=dest_p.parent))
        mkdir_0700(stage_dir)
        extract_root = stage_dir / expected_root
        mkdir_0700(extract_root)
        for info, rel_parts, file_mode in validated:
            cur = extract_root
            for seg in rel_parts[:-1]:
                cur = cur / seg
                mkdir_0700(cur)
            target = cur / rel_parts[-1]
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, file_mode)
            try:
                os.fchmod(fd, file_mode)
                with zf.open(info, 'r') as src, os.fdopen(fd, 'wb') as out:
                    fd = -1
                    shutil.copyfileobj(src, out, length=65536)
            finally:
                if fd >= 0:
                    os.close(fd)
        os.rename(extract_root, dest_p)
        stage_dir.rmdir()
        stage_dir = None
finally:
    os.umask(old_umask)
    if stage_dir is not None and stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)
print(f'Verified and extracted {len(validated)} files into {dest_p}')
PY
  cd "$DEST_DIR"
  uv sync --locked --python 3.12
  uv run --locked python -B -m unittest discover -v
  uv run --locked python -B bridge.py demo
)
```

Alternatively, once you already have the project scripts available, run the identical verifier directly:

```bash
python3 -B scripts/extract_release_zip.py \
  --zip muse-a2a-0.2.0rc3.zip \
  --expected-root muse-a2a-0.2.0rc3 \
  --dest "$PWD/muse-a2a-0.2.0rc3" \
  --sha256 "<HUMAN_CONFIRMED_64_HEX_SHA256>"
```

Pass `--no-dev` to `uv sync --locked --no-dev --python 3.12` for a runtime-only bridge installation (then run `uv run --locked --no-dev python -B bridge.py demo`). For client-only or peek-only usage, skip `uv sync` entirely and invoke `python3 -B mcp_client.py` / `python3 -B peek_runner.py`.

When `.git` or the `git` binary is absent, `tests/test_release.py` cleanly skips only Git-specific checks (`.gitignore` evaluation uses an isolated temporary repo when `git` is installed; `git ls-files` requires `.git`).

To build the archive locally yourself from an approved committed Git `HEAD` (in Git repositories `scripts/build_release_zip.py` reads strictly from committed `HEAD` blobs, ignoring uncommitted edits and untracked files):

```bash
uv run --locked python -B scripts/build_release_zip.py --checksum
```

## 3. Manual Local State Initialization

Pick free loopback ports dynamically (avoiding `8788`, `18787`, and `28789`), and pass custom `--mailbox` / `--peer` identities directly (defaults are `muse` and `hermes`):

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
uv run --locked python -B bridge.py init \
  --non-interactive --mailbox muse --peer hermes \
  --port "$MUSE_PORT" --peek-port "$MUSE_PEEK_PORT"
uv run --locked python -B bridge.py doctor --json
```

Omit `--non-interactive` to be prompted for a public HTTPS origin. Pass `--enable-local-inbox` to enable and initialize the opt-in local inbox in `config.json` (conflicts with `local` if chosen as `--mailbox` or `--peer`). For a complete two-terminal walkthrough (`serve`, `probe.py`, `/peek`, and MCP `inbox_claim` / `inbox_reply`), see [docs/manual-verification.md](manual-verification.md).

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

For macOS `launchd`, temporary supervised execution, and dual-bridge service units, see [docs/deployment.md](deployment.md#service-lifecycle).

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
