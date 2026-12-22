"""Build a deterministic release ZIP strictly from the reviewed manifest (and HEAD in Git)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tomllib
import zipfile
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TIMESTAMP = (2026, 1, 1, 0, 0, 0)

RELEASE_MANIFEST: tuple[str, ...] = (
    '.dockerignore',
    '.editorconfig',
    '.github/ISSUE_TEMPLATE/bug_report.md',
    '.github/ISSUE_TEMPLATE/config.yml',
    '.github/pull_request_template.md',
    '.github/workflows/ci.yml',
    '.gitignore',
    'AGENTS.md',
    'CHANGELOG.md',
    'CONTRIBUTING.md',
    'Dockerfile',
    'LICENSE',
    'README.md',
    'ROADMAP.md',
    'SECURITY.md',
    'bridge.py',
    'compose.yaml',
    'core.py',
    'demo.py',
    'director_inbox.py',
    'docs/agent-onboarding.md',
    'docs/architecture.md',
    'docs/assets/hero-flow.svg',
    'docs/assets/how-it-works-concept.svg',
    'docs/assets/how-it-works-lifecycle.svg',
    'docs/assets/how-it-works-trust.svg',
    'docs/assets/pilot-topology.svg',
    'docs/configuration.md',
    'docs/deployment.md',
    'docs/examples/config.example.json',
    'docs/installation.md',
    'docs/local-inbox.md',
    'docs/manual-verification.md',
    'docs/muse-integration.md',
    'docs/protocol.md',
    'docs/release-notes-0.2.0rc1.md',
    'docs/release-notes-0.2.0rc2.md',
    'docs/release-notes-0.2.0rc3.md',
    'docs/security.md',
    'docs/topologies.md',
    'docs/troubleshooting.md',
    'hook.py',
    'local_inbox.py',
    'mcp_client.py',
    'muse-a2a.service',
    'peek_runner.py',
    'peer.py',
    'probe.py',
    'pyproject.toml',
    'scripts/__init__.py',
    'scripts/build_release_zip.py',
    'scripts/extract_release_zip.py',
    'server.py',
    'test_core.py',
    'test_http.py',
    'tests/__init__.py',
    'tests/test_audit_remediation.py',
    'tests/test_bridge_init.py',
    'tests/test_demo.py',
    'tests/test_e2e_reference.py',
    'tests/test_local_inbox.py',
    'tests/test_mcp_client.py',
    'tests/test_peek_runner.py',
    'tests/test_private_storage.py',
    'tests/test_release.py',
    'uv.lock',
)

FORBIDDEN_PATTERN = re.compile(
    r'(^|/)('
    r'\.git(/|$)|'
    r'\.venv(/|$)|'
    r'__pycache__(/|$)|'
    r'state(/|$)|'
    r'local-inbox(/|$)|'
    r'director-inbox(/|$)|'
    r'dist(/|$)|'
    r'\.env.*|'
    r'.*\.token$|'
    r'.*\.db($|-.*)|'
    r'.*\.sqlite.*|'
    r'.*\.(pem|key|p12|pfx|secret|log|pyc|pyo)$|'
    r'cloudflared.*|'
    r'tunnel.*\.(yml|yaml|json)$|'
    r'.*credentials.*\.json$|'
    r'config\.json$'
    r')$'
)


def _read_version_bytes(raw: bytes) -> str:
    data = tomllib.loads(raw.decode('utf-8'))
    project = data.get('project')
    if not isinstance(project, dict):
        raise ValueError('Missing [project] table in pyproject.toml')
    version = project.get('version')
    if not isinstance(version, str) or not version.strip():
        raise ValueError('Missing project.version in pyproject.toml')
    return version.strip()


def _resolve_timestamp() -> tuple[int, int, int, int, int, int]:
    raw = os.getenv('SOURCE_DATE_EPOCH')
    if raw is None or not raw.strip():
        return DEFAULT_TIMESTAMP
    epoch = int(raw.strip())
    dt = datetime.fromtimestamp(epoch, tz=UTC)
    if dt.year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)


def _assert_valid_manifest_path(rel: str) -> None:
    if not rel or rel.startswith('/') or '\\' in rel or '..' in rel.split('/'):
        raise ValueError(f'Invalid manifest path: {rel}')
    if FORBIDDEN_PATTERN.search(rel):
        raise ValueError(f'Forbidden release path: {rel}')


def _assert_no_symlink_components(root: Path, rel: str) -> Path:
    _assert_valid_manifest_path(rel)
    root_resolved = root.resolve()
    cur = root
    for part in rel.split('/'):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            raise FileNotFoundError(f'Required release file missing: {rel}') from None
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f'Refusing symlink in release path: {rel}')
    final_st = os.lstat(cur)
    if not stat.S_ISREG(final_st.st_mode):
        raise ValueError(f'Release entry must be a regular file: {rel}')
    if not cur.resolve().is_relative_to(root_resolved):
        raise ValueError(f'Release path escapes root: {rel}')
    return cur


def _is_git_repo_root(root: Path) -> str | None:
    git = shutil.which('git')
    if not git or not (root / '.git').exists():
        return None
    top = subprocess.run(
        [git, 'rev-parse', '--show-toplevel'],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root.resolve():
        return None
    return git


def _git_head_entries(git: str, root: Path) -> dict[str, str]:
    proc = subprocess.run(
        [git, 'ls-tree', '-r', '-z', '--full-tree', 'HEAD'],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError('Failed to read Git HEAD tree')
    entries: dict[str, str] = {}
    for raw_item in proc.stdout.split(b'\0'):
        if not raw_item:
            continue
        meta, path_bytes = raw_item.split(b'\t', 1)
        mode, obj_type, _sha = meta.decode('ascii').split(' ', 2)
        if obj_type != 'blob':
            continue
        entries[path_bytes.decode('utf-8')] = mode
    return entries


def _git_read_blob(git: str, root: Path, rel: str) -> bytes:
    proc = subprocess.run(
        [git, 'cat-file', '-p', f'HEAD:{rel}'],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(f'Failed to read Git blob for {rel}')
    return proc.stdout


def collect_release_files(root: Path) -> list[str]:
    ordered = sorted(RELEASE_MANIFEST)
    if len(set(ordered)) != len(ordered):
        raise ValueError('Duplicate entries in RELEASE_MANIFEST')
    git = _is_git_repo_root(root)
    head_entries = _git_head_entries(git, root) if git is not None else None
    for rel in ordered:
        _assert_valid_manifest_path(rel)
        if head_entries is not None:
            mode = head_entries.get(rel)
            if mode is None:
                raise FileNotFoundError(f'Manifest file not committed in HEAD: {rel}')
            if mode not in ('100644', '100755'):
                raise ValueError(f'Refusing non-regular Git entry ({mode}): {rel}')
        if head_entries is None or os.path.lexists(root / rel):
            _assert_no_symlink_components(root, rel)
        else:
            cur = root
            for part in rel.split('/'):
                cur = cur / part
                if os.path.lexists(cur) and stat.S_ISLNK(os.lstat(cur).st_mode):
                    raise ValueError(f'Refusing symlink in release path: {rel}')
    return ordered


def _load_source_entries(root: Path, files: list[str]) -> tuple[str, list[tuple[str, bytes, int]]]:
    git = _is_git_repo_root(root)
    entries: list[tuple[str, bytes, int]] = []
    if git is not None:
        head_entries = _git_head_entries(git, root)
        for rel in files:
            data = _git_read_blob(git, root, rel)
            git_mode = head_entries[rel]
            zip_mode = (
                0o100755 if (rel.startswith('scripts/') and git_mode == '100755') else 0o100644
            )
            entries.append((rel, data, zip_mode))
    else:
        for rel in files:
            full = _assert_no_symlink_components(root, rel)
            data = full.read_bytes()
            is_exec = bool(rel.startswith('scripts/') and (os.lstat(full).st_mode & 0o111))
            entries.append((rel, data, 0o100755 if is_exec else 0o100644))
    pyproject_data = next(data for rel, data, _mode in entries if rel == 'pyproject.toml')
    return _read_version_bytes(pyproject_data), entries


def build_release_zip(
    root: Path,
    out_path: Path,
    *,
    write_checksum: bool = False,
) -> dict[str, object]:
    files = collect_release_files(root)
    version, entries = _load_source_entries(root, files)
    prefix = f'muse-a2a-{version}/'
    stamp = _resolve_timestamp()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.parent / f'.{out_path.name}.{secrets.token_hex(8)}.tmp'
    try:
        with zipfile.ZipFile(
            tmp_path,
            mode='w',
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            for rel, data, zip_mode in entries:
                info = zipfile.ZipInfo(filename=prefix + rel, date_time=stamp)
                info.create_system = 3
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = zip_mode << 16
                info.extra = b''
                info.comment = b''
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    digest_hex = hashlib.sha256(out_path.read_bytes()).hexdigest()
    result: dict[str, object] = {
        'version': version,
        'path': str(out_path),
        'sha256': digest_hex,
        'files': len(entries),
        'bytes': out_path.stat().st_size,
    }
    if write_checksum:
        checksum_path = out_path.with_name(out_path.name + '.sha256')
        checksum_path.write_text(f'{digest_hex}  {out_path.name}\n', encoding='utf-8')
        result['checksum_path'] = str(checksum_path)
    return result


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description='Build a deterministic manifest-locked Muse A2A release ZIP archive.'
    )
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT, help='Repository root path')
    parser.add_argument('--out', type=Path, default=None, help='Output ZIP file path')
    parser.add_argument(
        '--checksum',
        action='store_true',
        help='Write a companion .sha256 checksum file alongside the ZIP',
    )
    parser.add_argument('--json', action='store_true', help='Compact JSON output')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    files = collect_release_files(root)
    version, _entries = _load_source_entries(root, files)
    out_path = args.out if args.out is not None else root / 'dist' / f'muse-a2a-{version}.zip'
    summary = build_release_zip(root, out_path, write_checksum=args.checksum)
    print(json.dumps(summary, indent=None if args.json else 2))


if __name__ == '__main__':
    main()
