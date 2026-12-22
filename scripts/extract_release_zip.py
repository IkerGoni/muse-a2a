#!/usr/bin/env python3
"""Canonical fail-closed verifier and private atomic extractor for Muse A2A release ZIPs."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unicodedata
import zipfile
from pathlib import Path

EXPECTED_ROOT_RE = re.compile(r'^muse-a2a-[0-9]+\.[0-9]+\.[0-9]+(?:rc[0-9]+)?$')
SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
CHECKSUM_LINE_RE = re.compile(r'^([0-9a-f]{64}) [ *](.+)$')
FORBIDDEN_RE = re.compile(
    r'(^|/)(\.git|\.venv|__pycache__|state|local-inbox|director-inbox|dist)(/|$)'
    r'|(^|/)(\.env.*|.*\.token|.*\.db($|-.*)|.*\.sqlite.*|'
    r'.*\.(pem|key|p12|pfx|secret|log|pyc|pyo)|'
    r'cloudflared.*|tunnel.*\.(yml|yaml|json)|.*credentials.*\.json|config\.json)$',
    re.IGNORECASE,
)
MAX_TOTAL_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_CHUNK_SIZE = 65536


class ExtractError(ValueError):
    """Fail-closed archive verification or extraction error."""


def _fold_segment(seg: str) -> str:
    return unicodedata.normalize('NFD', seg).casefold()


def _sha256_file(path: Path) -> str:
    try:
        st = os.lstat(path)
    except OSError:
        raise ExtractError('Release archive is missing or unreadable') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ExtractError('Release archive must be a regular non-symlink file')
    h = hashlib.sha256()
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _parse_checksum_file(checksum_file: Path, expected_filename: str) -> str:
    if (
        not expected_filename
        or '/' in expected_filename
        or '\\' in expected_filename
        or expected_filename in ('.', '..')
    ):
        raise ExtractError('Invalid archive filename')
    try:
        st = os.lstat(checksum_file)
    except OSError:
        raise ExtractError('Checksum file is missing or unreadable') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ExtractError('Checksum file must be a regular non-symlink file')
    if st.st_size > 65536:
        raise ExtractError('Checksum file exceeds maximum allowed size')
    try:
        lines = checksum_file.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeDecodeError):
        raise ExtractError('Checksum file must be valid UTF-8 text') from None
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        raise ExtractError('Checksum file is empty')
    matched_digest: str | None = None
    for line in non_empty:
        m = CHECKSUM_LINE_RE.fullmatch(line)
        if m is None:
            raise ExtractError('Malformed line in checksum file')
        digest_hex, listed_name = m.group(1), m.group(2)
        if '/' in listed_name or '\\' in listed_name or listed_name in ('.', '..'):
            raise ExtractError('Unsafe filename in checksum file')
        if listed_name == expected_filename:
            if matched_digest is not None:
                raise ExtractError('Duplicate checksum entry for archive')
            matched_digest = digest_hex
    if matched_digest is None:
        raise ExtractError('Checksum file does not contain an entry for the exact archive filename')
    return matched_digest


def verify_archive_digest(
    zip_path: Path,
    *,
    expected_sha256: str | None = None,
    checksum_file: Path | None = None,
) -> str:
    if expected_sha256 is None or not expected_sha256.strip():
        raise ExtractError(
            'Provide an independently supplied --sha256 digest before extraction '
            '(never accept --checksum-file alone)'
        )
    candidate = expected_sha256.strip().lower()
    if not SHA256_RE.fullmatch(candidate):
        raise ExtractError('Invalid --sha256 digest: expected 64 hex characters')
    normalized_expected = candidate
    if checksum_file is not None:
        file_digest = _parse_checksum_file(checksum_file, zip_path.name)
        if not hmac.compare_digest(normalized_expected, file_digest):
            raise ExtractError('Provided --sha256 does not match checksum file entry')
    actual = _sha256_file(zip_path)
    if not hmac.compare_digest(actual, normalized_expected):
        raise ExtractError('Archive SHA-256 verification failed')
    return actual


def _validate_archive_entries(
    zf: zipfile.ZipFile,
    expected_root: str,
) -> list[tuple[zipfile.ZipInfo, list[str], int]]:
    infos = zf.infolist()
    if not infos:
        raise ExtractError('Empty archive')
    seen_files: set[tuple[str, ...]] = set()
    seen_dirs: set[tuple[str, ...]] = set()
    dir_exact: dict[tuple[str, ...], tuple[str, ...]] = {}
    total_size = 0
    validated: list[tuple[zipfile.ZipInfo, list[str], int]] = []
    for info in infos:
        name = info.filename
        if (
            not name
            or name.startswith('/')
            or name.endswith('/')
            or '\\' in name
            or ':' in name
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
        ):
            raise ExtractError(f'Unsafe archive path: {name!r}')
        parts = name.split('/')
        if len(parts) < 2 or parts[0] != expected_root or any(p in ('', '.', '..') for p in parts):
            raise ExtractError(f'Unexpected root or path segment: {name!r}')
        if info.flag_bits & 0x1:
            raise ExtractError(f'Encrypted archive entry refused: {name!r}')
        mode = (info.external_attr >> 16) & 0xFFFF
        if info.is_dir() or stat.S_ISLNK(mode) or stat.S_IFMT(mode) not in (0, stat.S_IFREG):
            raise ExtractError(f'Non-regular archive entry refused: {name!r}')
        if FORBIDDEN_RE.search(unicodedata.normalize('NFC', name)):
            raise ExtractError(f'Forbidden archive entry refused: {name!r}')
        total_size += max(0, int(info.file_size))
        if total_size > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise ExtractError('Archive uncompressed size exceeds allowed limit')
        folded = [_fold_segment(p) for p in parts]
        for idx in range(1, len(parts)):
            d_fold = tuple(folded[:idx])
            d_exact = tuple(parts[:idx])
            if d_fold in seen_files:
                raise ExtractError(f'File/directory collision: {name!r}')
            prev = dir_exact.get(d_fold)
            if prev is not None and prev != d_exact:
                raise ExtractError(f'Case/Unicode directory collision: {name!r}')
            dir_exact[d_fold] = d_exact
            seen_dirs.add(d_fold)
        f_fold = tuple(folded)
        if f_fold in seen_files or f_fold in seen_dirs:
            raise ExtractError(f'Duplicate or colliding archive path: {name!r}')
        seen_files.add(f_fold)
        rel_parts = parts[1:]
        is_exec_script = rel_parts[0] == 'scripts' and bool(mode & 0o111)
        target_mode = 0o700 if is_exec_script else 0o600
        validated.append((info, rel_parts, target_mode))
    return validated


def _ensure_private_dir_exact(path: Path) -> None:
    if not os.path.lexists(path):
        path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    st = os.lstat(path)
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISDIR(st.st_mode)
        or (st.st_mode & 0o7777) != 0o700
        or st.st_uid != os.geteuid()
    ):
        raise ExtractError('Failed to enforce exact 0700 private directory permissions')


def extract_release_zip(
    zip_path: str | Path,
    expected_root: str,
    dest: str | Path,
    *,
    expected_sha256: str | None = None,
    checksum_file: str | Path | None = None,
) -> dict[str, object]:
    if not EXPECTED_ROOT_RE.fullmatch(expected_root):
        raise ExtractError(f'Invalid expected root: {expected_root}')
    archive_path = Path(zip_path)
    checksum_path = Path(checksum_file) if checksum_file is not None else None
    dest_path = Path(dest)
    if dest_path.name in ('', '.', '..'):
        raise ExtractError('Invalid destination path')
    if os.path.lexists(dest_path):
        raise ExtractError('Destination already exists')
    parent = dest_path.parent
    try:
        parent_st = os.lstat(parent)
    except OSError:
        raise ExtractError('Destination parent directory does not exist') from None
    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
        raise ExtractError('Destination parent must be a real non-symlink directory')

    actual_sha256 = verify_archive_digest(
        archive_path,
        expected_sha256=expected_sha256,
        checksum_file=checksum_path,
    )

    old_umask = os.umask(0o077)
    stage_dir: Path | None = None
    try:
        with zipfile.ZipFile(archive_path, mode='r') as zf:
            entries = _validate_archive_entries(zf, expected_root)
            stage_dir = Path(
                tempfile.mkdtemp(prefix=f'.{expected_root}.extract.', dir=parent)
            )
            _ensure_private_dir_exact(stage_dir)
            extract_root = stage_dir / expected_root
            _ensure_private_dir_exact(extract_root)
            for info, rel_parts, target_mode in entries:
                cur = extract_root
                for seg in rel_parts[:-1]:
                    cur = cur / seg
                    _ensure_private_dir_exact(cur)
                target = cur / rel_parts[-1]
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                fd = os.open(target, flags, target_mode)
                try:
                    os.fchmod(fd, target_mode)
                    with zf.open(info, mode='r') as src, os.fdopen(fd, 'wb') as out:
                        fd = -1
                        while True:
                            chunk = src.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            out.write(chunk)
                finally:
                    if fd >= 0:
                        os.close(fd)
            if os.path.lexists(dest_path):
                raise ExtractError('Destination appeared during extraction')
            os.rename(extract_root, dest_path)
            stage_dir.rmdir()
            stage_dir = None
    except zipfile.BadZipFile:
        raise ExtractError('Archive is not a valid ZIP file') from None
    finally:
        os.umask(old_umask)
        if stage_dir is not None and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)

    return {
        'ok': True,
        'zip': str(archive_path),
        'sha256': actual_sha256,
        'expected_root': expected_root,
        'dest': str(dest_path),
        'files': len(entries),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Verify and extract a Muse A2A release ZIP fail-closed into a 0700 directory.'
    )
    parser.add_argument('--zip', required=True, help='Path to the release ZIP archive')
    parser.add_argument(
        '--expected-root',
        required=True,
        help='Exact expected top-level archive folder (e.g. muse-a2a-0.2.0rc3)',
    )
    parser.add_argument(
        '--dest',
        required=True,
        help='Fresh non-existent destination directory path',
    )
    parser.add_argument(
        '--sha256',
        required=True,
        help='Required 64-hex SHA-256 digest supplied or confirmed independently',
    )
    parser.add_argument(
        '--checksum-file',
        default=None,
        help=(
            'Optional companion .sha256 checksum file for secondary cross-check only '
            '(must match the exact archive filename and --sha256)'
        ),
    )
    parser.add_argument('--json', action='store_true', help='Compact JSON output')
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        result = extract_release_zip(
            args.zip,
            args.expected_root,
            args.dest,
            expected_sha256=args.sha256,
            checksum_file=args.checksum_file,
        )
    except ExtractError as exc:
        print(
            json.dumps(
                {'ok': False, 'error': str(exc)},
                indent=None if args.json else 2,
            ),
            file=sys.stderr,
        )
        return 1

    print(json.dumps(result, indent=None if args.json else 2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
