"""Deterministic release-hygiene, packaging, CI, docs, and privacy checks."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

from demo import RESERVED_PORTS
from scripts.build_release_zip import FORBIDDEN_PATTERN, RELEASE_MANIFEST, build_release_zip
from server import INFO, TOOLS

ROOT = Path(__file__).resolve().parent.parent

EXPECTED_DEMO_KEYS = frozenset(
    {
        'ok',
        'port',
        'peek_port',
        'protocol_version',
        'tool_count',
        'health_before',
        'health_after_restart',
        'a2a_state',
        'local_inbox_total',
        'local_inbox_state',
        'local_inbox_replay_identical',
        'local_inbox_export_mode',
        'local_inbox_prune_remaining',
        'temp_home_cleaned',
    }
)


def _heading_slugs(markdown: str) -> set[str]:
    slugs: set[str] = set()
    in_fence = False
    for raw_line in markdown.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith('```'):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = re.match(r'^#{1,6}\s+(.+?)\s*$', stripped)
        if not match:
            continue
        text = re.sub(r'`([^`]*)`', r'\1', match.group(1))
        text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
        slug = re.sub(r'[^\w\- ]', '', text.strip().lower()).replace(' ', '-')
        if slug:
            slugs.add(slug)
    return slugs


def _pattern_to_regex(pattern: str) -> re.Pattern[str]:
    pattern = pattern.strip().lstrip('/')
    while pattern.startswith('./'):
        pattern = pattern[2:]
    out = ['^']
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i : i + 2] == '**':
            if i + 2 < n and pattern[i + 2] == '/':
                out.append('(?:.*/)?')
                i += 3
            else:
                out.append('.*')
                i += 2
        elif pattern[i] == '*':
            out.append('[^/]*')
            i += 1
        elif pattern[i] == '?':
            out.append('[^/]')
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    out.append('$')
    return re.compile(''.join(out))


def parse_dockerignore(path: Path) -> list[tuple[bool, str, re.Pattern[str]]]:
    rules: list[tuple[bool, str, re.Pattern[str]]] = []
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        negated = line.startswith('!')
        pattern = line[1:].strip() if negated else line
        if pattern:
            rules.append((negated, pattern, _pattern_to_regex(pattern)))
    return rules


def docker_excluded(rules: list[tuple[bool, str, re.Pattern[str]]], rel_path: str) -> bool:
    rel = rel_path.lstrip('/')
    parts = rel.split('/')
    prefixes = ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]
    excluded = False
    for negated, pattern, regex in rules:
        if negated:
            if regex.match(rel):
                excluded = False
        else:
            if pattern == '*' or any(regex.match(prefix) for prefix in prefixes):
                excluded = True
    return excluded


def parse_dockerfile_copy_sources(path: Path) -> list[str]:
    sources: list[str] = []
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if not re.match(r'^COPY\s+', line, re.IGNORECASE):
            continue
        rest = re.sub(r'^COPY\s+', '', line, flags=re.IGNORECASE).strip()
        if rest.startswith('['):
            tokens = [str(x) for x in json.loads(rest)]
        else:
            tokens = [tok for tok in shlex.split(rest) if not tok.startswith('--')]
        sources.extend(tokens[:-1])
    return sources


class TestGitIgnore(unittest.TestCase):
    def _require_git(self) -> str:
        git = shutil.which('git')
        if not git:
            self.skipTest('git binary not installed')
        assert git is not None
        return git

    def check_ignore(self, paths: list[str]) -> dict[str, str]:
        git = self._require_git()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        subprocess.run(
            [git, '-c', 'init.defaultBranch=main', 'init', '-q'],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        shutil.copyfile(ROOT / '.gitignore', repo / '.gitignore')
        proc = subprocess.run(
            [
                git,
                '-c',
                'core.excludesfile=/dev/null',
                'check-ignore',
                '--no-index',
                '-v',
                '--stdin',
            ],
            input='\n'.join(paths) + '\n',
            text=True,
            capture_output=True,
            cwd=repo,
            check=False,
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        matched: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            source, path = line.split('\t', 1)
            matched[path] = source
        return matched

    def test_synthetic_sensitive_paths_ignored(self) -> None:
        synthetic_sensitive = [
            'state/mail.db',
            'state/mail.db-wal',
            'state/mail.db-shm',
            'state/config.json',
            'state/muse.mcp.token',
            'state/hermes.a2a.token',
            'state/peer.token',
            'local-inbox/inbox.db',
            'director-inbox/inbox.db',
            'backup/state/mail.db',
            '.env',
            '.env.local',
            'peer.token',
            'backup.db',
            'backup.sqlite3',
            'config.json',
            'credentials.json',
            'tunnel-credentials.json',
            'cloudflared.yml',
            'tunnel-prod.yaml',
            'private.pem',
            'tls.key',
            'client.p12',
            'service.secret',
            'dist/muse-a2a-0.2.0rc1.zip',
            '.venv/bin/python',
            '__pycache__/bridge.cpython-312.pyc',
            'bridge.log',
        ]
        matched = self.check_ignore(synthetic_sensitive)
        for path in synthetic_sensitive:
            self.assertIn(path, matched, f'Expected .gitignore to ignore {path}')
            self.assertTrue(matched[path].startswith('.gitignore:'))

    def test_public_project_files_not_ignored(self) -> None:
        public_files = [
            '.dockerignore',
            '.editorconfig',
            '.gitignore',
            '.github/ISSUE_TEMPLATE/bug_report.md',
            '.github/ISSUE_TEMPLATE/config.yml',
            '.github/workflows/ci.yml',
            'AGENTS.md',
            'CHANGELOG.md',
            'CONTRIBUTING.md',
            'Dockerfile',
            'LICENSE',
            'README.md',
            'SECURITY.md',
            'bridge.py',
            'compose.yaml',
            'core.py',
            'demo.py',
            'director_inbox.py',
            'docs/architecture.md',
            'docs/manual-verification.md',
            'hook.py',
            'local_inbox.py',
            'muse-a2a.service',
            'peer.py',
            'probe.py',
            'pyproject.toml',
            'scripts/build_release_zip.py',
            'server.py',
            'test_core.py',
            'test_http.py',
            'tests/test_local_inbox.py',
            'tests/test_demo.py',
            'tests/test_release.py',
            'uv.lock',
        ]
        self.assertEqual(self.check_ignore(public_files), {})

    def test_tracked_filenames_exclude_private_artifacts(self) -> None:
        git = self._require_git()
        if not (ROOT / '.git').exists():
            self.skipTest('source archive has no .git metadata; skipping git ls-files check')
        top = subprocess.run(
            [git, 'rev-parse', '--show-toplevel'],
            text=True,
            capture_output=True,
            cwd=ROOT,
            check=False,
        )
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != ROOT.resolve():
            self.skipTest('directory is not a Git repository root; skipping git ls-files check')
        proc = subprocess.run(
            [git, 'ls-files'],
            text=True,
            capture_output=True,
            cwd=ROOT,
            check=True,
        )
        tracked = [line for line in proc.stdout.splitlines() if line]
        offending = [path for path in tracked if FORBIDDEN_PATTERN.search(path)]
        self.assertEqual(offending, [], f'Tracked private-like filenames: {offending}')


class TestDockerAndCompose(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = parse_dockerignore(ROOT / '.dockerignore')
        self.copy_sources = parse_dockerfile_copy_sources(ROOT / 'Dockerfile')

    def test_dockerignore_matches_copy_allowlist_and_includes_license_and_inbox(self) -> None:
        self.assertEqual((self.rules[0][0], self.rules[0][1]), (False, '*'))
        allowed = [pattern for negated, pattern, _ in self.rules if negated]
        for pattern in allowed:
            self.assertFalse(any(ch in pattern for ch in '*?['))
            self.assertNotIn('/', pattern)
            self.assertTrue((ROOT / pattern).is_file(), pattern)
        self.assertEqual(set(allowed), set(self.copy_sources))
        for required in ('uv.lock', 'LICENSE', 'local_inbox.py', 'director_inbox.py', 'demo.py'):
            self.assertIn(required, allowed)
            self.assertFalse(docker_excluded(self.rules, required))

    def test_dockerignore_excludes_private_and_non_runtime_paths(self) -> None:
        for path in (
            '.git/HEAD',
            'state/mail.db',
            'local-inbox/inbox.db',
            'director-inbox/inbox.db',
            '.env',
            'peer.token',
            'cloudflared.yml',
            'credentials.json',
            'private.pem',
            'tests/test_release.py',
            'docs/security.md',
            'docs/manual-verification.md',
            'scripts/build_release_zip.py',
            '.venv/bin/python',
        ):
            self.assertTrue(docker_excluded(self.rules, path), path)

    def test_dockerfile_nonroot_digest_locked_deps_and_healthcheck(self) -> None:
        text = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
        self.assertRegex(
            text.splitlines()[0],
            r'^FROM python:3\.12-slim@sha256:[0-9a-f]{64}$',
        )
        self.assertIn('--no-deps --require-hashes', text)
        self.assertIn('uv.lock', text)
        self.assertIn('USER 10001:10001', text)
        self.assertIn('HEALTHCHECK', text)
        self.assertIn('"bridge.py", "healthcheck"', text)

        # Verify uv.lock runtime closure has exact 10 runtime packages with hashes and no dev tools
        lock = tomllib.loads((ROOT / 'uv.lock').read_text(encoding='utf-8'))
        pkgs = {str(p['name']): p for p in lock['package']}
        seen: set[str] = set()
        stack = [str(d['name']) for d in pkgs['muse-a2a']['dependencies']]
        while stack:
            name = stack.pop()
            if name in seen:
                continue
            seen.add(name)
            for dep in pkgs[name].get('dependencies', []):
                stack.append(str(dep['name']))
        self.assertEqual(len(seen), 10)
        for dev_pkg in ('ruff', 'mypy', 'coverage'):
            self.assertNotIn(dev_pkg, seen)
        for pkg_name in seen:
            pkg = pkgs[pkg_name]
            self.assertTrue(pkg.get('wheels'))
            for wheel in pkg['wheels']:
                self.assertRegex(str(wheel['hash']), r'^sha256:[0-9a-f]{64}$')

    def test_compose_hardened_and_isolated(self) -> None:
        text = (ROOT / 'compose.yaml').read_text(encoding='utf-8')
        self.assertIn('user: "10001:10001"', text)
        self.assertNotIn('APP_UID', text)
        self.assertNotIn('APP_GID', text)
        self.assertNotIn('network_mode:', text)
        self.assertNotIn('cloudflared', text)
        self.assertNotIn('profiles:', text)
        self.assertIn('read_only: true', text)
        self.assertIn('no-new-privileges:true', text)
        self.assertIn('cap_drop:', text)
        self.assertIn('- ALL', text)
        self.assertIn('MUSE_ALLOW_CONTAINER_LISTEN: "1"', text)
        self.assertIn('MUSE_LISTEN_HOST: 0.0.0.0', text)
        self.assertIn('127.0.0.1:${MUSE_HOST_PORT:-}:8788', text)
        self.assertIn('127.0.0.1:${MUSE_HOST_PEEK_PORT:-}:18787', text)
        self.assertIn('muse_state:/var/lib/muse-a2a', text)
        self.assertIn('/tmp:rw,noexec,nosuid', text)
        self.assertIn('"bridge.py", "healthcheck"', text)
        for doc_rel in ('docs/installation.md', 'docs/security.md'):
            doc_text = (ROOT / doc_rel).read_text(encoding='utf-8')
            self.assertNotIn('APP_UID', doc_text, doc_rel)
            self.assertNotIn('APP_GID', doc_text, doc_rel)


class TestCIAndVersionAndDocs(unittest.TestCase):
    def test_ci_workflow_dispatch_only_and_pinned_shas(self) -> None:
        wf = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')
        self.assertIn('workflow_dispatch:', wf)
        for forbidden_trigger in ('push:', 'pull_request:', 'schedule:', 'workflow_call:'):
            self.assertNotIn(forbidden_trigger, wf)
        self.assertIn('contents: read', wf)
        self.assertNotIn('contents: write', wf)
        self.assertNotIn('secrets.', wf)
        self.assertNotIn('persist-credentials: true', wf)
        self.assertIn('persist-credentials: false', wf)
        uses_lines = re.findall(r'^\s*uses:\s*([^\s#]+)', wf, re.MULTILINE)
        self.assertTrue(uses_lines)
        for ref in uses_lines:
            self.assertRegex(ref, r'^[^@]+@[0-9a-f]{40}$', f'Action not pinned to full SHA: {ref}')

    def test_version_and_license_consistency(self) -> None:
        data = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
        version = str(data['project']['version'])
        self.assertEqual(version, '0.2.0rc1')
        self.assertEqual(INFO['version'], version)
        self.assertEqual(data['project']['license'], 'PolyForm-Noncommercial-1.0.0')
        license_text = (ROOT / 'LICENSE').read_text(encoding='utf-8')
        self.assertIn('Copyright 2026 Iker Goni', license_text)
        self.assertIn('PolyForm Noncommercial License 1.0.0', license_text)
        for doc in ('README.md', 'SECURITY.md', 'CHANGELOG.md', 'muse-a2a.service'):
            self.assertIn(version, (ROOT / doc).read_text(encoding='utf-8'), doc)

    def test_readme_public_preview_diagrams_quickstart_and_manual_guide(self) -> None:
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        for nav_anchor in (
            '(#quickstart)',
            '(#why-muse-a2a)',
            '(#how-it-works)',
            '(#connect-an-mcp-client)',
            '(#security-and-trust)',
            '(#known-limits)',
            '(#documentation)',
            '(#license)',
        ):
            self.assertIn(nav_anchor, readme)

        mermaid_blocks = re.findall(r'```mermaid\n(.*?)```', readme, re.DOTALL)
        self.assertEqual(len(mermaid_blocks), 3)
        for block in mermaid_blocks:
            self.assertTrue(block.strip().startswith('flowchart TD'))
            self.assertIsNone(re.search(r'<[A-Za-z/][^>]*>', block))

        bash_blocks = re.findall(r'```bash\n(.*?)```', readme, re.DOTALL)
        self.assertTrue(bash_blocks)
        quickstart_lines = [
            line.strip() for line in bash_blocks[0].strip().splitlines() if line.strip()
        ]
        self.assertEqual(
            quickstart_lines,
            [
                'uv sync --locked --python 3.12',
                'uv run --locked python -B bridge.py demo',
            ],
        )

        json_blocks = [
            json.loads(raw) for raw in re.findall(r'```json\n(.*?)```', readme, re.DOTALL)
        ]
        self.assertEqual(len(json_blocks), 2)
        demo_sample, mcp_sample = json_blocks
        self.assertEqual(set(demo_sample.keys()), EXPECTED_DEMO_KEYS)
        self.assertTrue(demo_sample['ok'])
        self.assertNotIn(demo_sample['port'], RESERVED_PORTS)
        self.assertNotIn(demo_sample['peek_port'], RESERVED_PORTS)
        self.assertEqual(demo_sample['protocol_version'], '2025-11-25')
        self.assertEqual(demo_sample['tool_count'], len(TOOLS))

        servers = mcp_sample['mcpServers']
        self.assertIn('muse-a2a', servers)
        entry = servers['muse-a2a']
        self.assertEqual(entry['url'], 'http://127.0.0.1:<MCP_PORT>/mcp')
        self.assertEqual(
            entry['headers']['Authorization'],
            'Bearer <YOUR_MCP_BEARER_TOKEN>',
        )

        for tool_name in TOOLS:
            self.assertIn(f'`{tool_name}`', readme)
        self.assertIn('source-available', readme.lower())
        self.assertIn('not** an osi-approved open-source license', readme.lower())

        # Manual 2-terminal probe walkthrough moved out of README into docs/manual-verification.md
        self.assertNotIn('probe.py --get', readme)
        manual_doc = (ROOT / 'docs' / 'manual-verification.md').read_text(encoding='utf-8')
        for expected in ('probe.py --get', 'inbox_claim', 'inbox_reply', '/peek/muse'):
            self.assertIn(expected, manual_doc)

    def test_security_policy_and_doc_links_and_privacy(self) -> None:
        sec_raw = (ROOT / 'SECURITY.md').read_text(encoding='utf-8')
        sec = sec_raw.lower()
        self.assertIn('do not open a public issue', sec)
        self.assertIn('github private vulnerability reporting', sec)
        self.assertIn('security', sec)
        self.assertIn('advisories', sec)
        self.assertIn('pending launch verification', sec)
        self.assertIn('no email address or alternate external security contact', sec)
        self.assertIn('token revoke', sec)
        self.assertIn('never include real tokens', sec)
        self.assertNotIn('mailto:', sec)
        self.assertNotIn('@', sec_raw)

        issue_cfg = (ROOT / '.github' / 'ISSUE_TEMPLATE' / 'config.yml').read_text(encoding='utf-8')
        self.assertIn('blank_issues_enabled: false', issue_cfg)
        self.assertIn('GitHub Private Vulnerability Reporting', issue_cfg)
        self.assertIn('/security/policy', issue_cfg)
        self.assertNotIn('mailto:', issue_cfg.lower())

        bug_tpl = (ROOT / '.github' / 'ISSUE_TEMPLATE' / 'bug_report.md').read_text(
            encoding='utf-8'
        )
        self.assertIn('GitHub Private Vulnerability Reporting', bug_tpl)
        self.assertIn('SECURITY.md', bug_tpl)

        stale_or_private_phrases = (
            'pre-agreed private repository owner contact',
            'while this repository remains **private**',
            'private release candidate',
            'unverified runner budget',
        )
        commit_sha_patterns = (
            re.compile(
                r'\b(?=[0-9a-f]{7,40}\b)(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b'
            ),
            re.compile(r'\b(?:commit|rev(?:ision)?)\s+`?[0-9a-f]{7,40}`?\b'),
        )
        polished_docs = [
            ROOT / 'README.md',
            ROOT / 'SECURITY.md',
            ROOT / 'CONTRIBUTING.md',
            ROOT / '.github' / 'ISSUE_TEMPLATE' / 'bug_report.md',
            ROOT / '.github' / 'ISSUE_TEMPLATE' / 'config.yml',
            *sorted((ROOT / 'docs').rglob('*.md')),
        ]
        for doc in polished_docs:
            lowered = doc.read_text(encoding='utf-8').lower()
            for phrase in stale_or_private_phrases:
                self.assertNotIn(phrase, lowered, (doc, phrase))
            for pattern in commit_sha_patterns:
                match = pattern.search(lowered)
                self.assertIsNone(match, (doc, match.group(0) if match else ''))

        md_files = [
            ROOT / 'README.md',
            ROOT / 'SECURITY.md',
            ROOT / 'CHANGELOG.md',
            ROOT / 'CONTRIBUTING.md',
            *sorted((ROOT / 'docs').rglob('*.md')),
        ]
        slug_cache = {
            doc.resolve(): _heading_slugs(doc.read_text(encoding='utf-8')) for doc in md_files
        }
        link_re = re.compile(r'\[[^\]]+\]\(([^)]+)\)')
        for doc in md_files:
            content = doc.read_text(encoding='utf-8')
            for target in link_re.findall(content):
                if target.startswith(('http://', 'https://', 'mailto:')):
                    continue
                if target.startswith('#'):
                    anchor = target[1:]
                    self.assertIn(anchor, slug_cache[doc.resolve()], (doc, target))
                    continue
                parts = target.split('#', 1)
                path_part = parts[0]
                anchor_part = parts[1] if len(parts) == 2 else ''
                target_path = (doc.parent / path_part).resolve() if path_part else doc.resolve()
                self.assertTrue(target_path.exists(), (doc, target))
                if anchor_part and target_path.suffix == '.md':
                    target_slugs = slug_cache.get(target_path)
                    if target_slugs is None:
                        target_slugs = _heading_slugs(target_path.read_text(encoding='utf-8'))
                    self.assertIn(anchor_part, target_slugs, (doc, target))

        # Check public release files do not contain local home paths or private keys
        hygiene_patterns = (
            re.compile(r'(?<![A-Za-z0-9_])/(?:home|Users)/[A-Za-z0-9_.-]+/'),
            re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
        )
        for path in [
            *ROOT.glob('*.py'),
            *ROOT.glob('*.md'),
            ROOT / 'compose.yaml',
            ROOT / 'Dockerfile',
            ROOT / 'muse-a2a.service',
            ROOT / '.github' / 'workflows' / 'ci.yml',
            *sorted((ROOT / '.github' / 'ISSUE_TEMPLATE').rglob('*')),
            *sorted((ROOT / 'docs').rglob('*')),
            *sorted((ROOT / 'scripts').rglob('*.py')),
            *sorted((ROOT / 'tests').rglob('*.py')),
        ]:
            if path.is_file():
                content = path.read_text(encoding='utf-8')
                for pattern in hygiene_patterns:
                    match = pattern.search(content)
                    self.assertIsNone(match, f'Hygiene match in {path}: {pattern.pattern}')

    def test_reproducible_release_zip(self) -> None:
        git = shutil.which('git')
        if git and (ROOT / '.git').exists():
            proc = subprocess.run(
                [git, 'ls-files'],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            tracked = {line for line in proc.stdout.splitlines() if line}
            self.assertEqual(set(RELEASE_MANIFEST), tracked)

        with tempfile.TemporaryDirectory() as tmp:
            out_a = Path(tmp) / 'a.zip'
            out_b = Path(tmp) / 'b.zip'
            res_a = build_release_zip(ROOT, out_a, write_checksum=True)
            res_b = build_release_zip(ROOT, out_b, write_checksum=False)
            self.assertEqual(res_a['sha256'], res_b['sha256'])
            self.assertEqual(out_a.read_bytes(), out_b.read_bytes())
            checksum_text = Path(str(res_a['checksum_path'])).read_text(encoding='utf-8')
            self.assertTrue(checksum_text.startswith(str(res_a['sha256']) + '  a.zip'))
            with zipfile.ZipFile(out_a) as zf:
                names = zf.namelist()
                self.assertEqual(len(names), len(RELEASE_MANIFEST))
                for name in names:
                    self.assertTrue(name.startswith('muse-a2a-0.2.0rc1/'), name)
                    rel = name.split('/', 1)[1]
                    self.assertIsNone(FORBIDDEN_PATTERN.search(rel), f'Forbidden entry: {name}')
                self.assertIn('muse-a2a-0.2.0rc1/LICENSE', names)
                self.assertIn('muse-a2a-0.2.0rc1/docs/manual-verification.md', names)
                self.assertIn('muse-a2a-0.2.0rc1/local_inbox.py', names)
                self.assertIn('muse-a2a-0.2.0rc1/director_inbox.py', names)
                self.assertIn('muse-a2a-0.2.0rc1/demo.py', names)

    def test_zip_excludes_untracked_dirty_and_rejects_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1. No-Git copy: untracked sentinel files are ignored, symlinks rejected
            copy_root = base / 'no_git'
            copy_root.mkdir()
            for rel in RELEASE_MANIFEST:
                dest = copy_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, dest)
            (copy_root / 'docs' / 'untracked_sentinel.md').write_text(
                'SENTINEL-DO-NOT-SHIP', encoding='utf-8'
            )
            (copy_root / 'tests' / 'untracked_sentinel.py').write_text(
                '# SENTINEL\n', encoding='utf-8'
            )
            zip_no_git = base / 'nogit.zip'
            build_release_zip(copy_root, zip_no_git)
            with zipfile.ZipFile(zip_no_git) as zf:
                names = set(zf.namelist())
                self.assertNotIn('muse-a2a-0.2.0rc1/docs/untracked_sentinel.md', names)
                self.assertNotIn('muse-a2a-0.2.0rc1/tests/untracked_sentinel.py', names)

            # Replace manifest file with symlink -> rejected
            readme = copy_root / 'README.md'
            readme.unlink()
            os.symlink(ROOT / 'README.md', readme)
            with self.assertRaises(ValueError):
                build_release_zip(copy_root, base / 'sym.zip')
            readme.unlink()
            shutil.copy2(ROOT / 'README.md', readme)

            # Replace parent directory with symlink -> rejected
            docs_dir = copy_root / 'docs'
            shutil.rmtree(docs_dir)
            os.symlink(ROOT / 'docs', docs_dir)
            with self.assertRaises(ValueError):
                build_release_zip(copy_root, base / 'symdir.zip')

            # 2. Git repo: untracked sentinel AND uncommitted edit to tracked file excluded
            git = shutil.which('git')
            if git:
                git_root = base / 'git_repo'
                git_root.mkdir()
                subprocess.run(
                    [git, '-c', 'init.defaultBranch=main', 'init', '-q'],
                    cwd=git_root,
                    check=True,
                )
                for rel in RELEASE_MANIFEST:
                    dest = git_root / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ROOT / rel, dest)
                subprocess.run([git, 'add', '.'], cwd=git_root, check=True)
                subprocess.run(
                    [
                        git,
                        '-c',
                        'user.name=Test',
                        '-c',
                        'user.email=test@example.invalid',
                        'commit',
                        '-q',
                        '-m',
                        'init',
                    ],
                    cwd=git_root,
                    check=True,
                )
                (git_root / 'docs' / 'untracked_sentinel.md').write_text(
                    'SENTINEL-UNTRACKED', encoding='utf-8'
                )
                readme_git = git_root / 'README.md'
                original_readme = readme_git.read_text(encoding='utf-8')
                readme_git.write_text(
                    original_readme + '\nDIRTY-UNCOMMITTED-LINE\n', encoding='utf-8'
                )
                zip_git = base / 'git.zip'
                build_release_zip(git_root, zip_git)
                with zipfile.ZipFile(zip_git) as zf:
                    names = set(zf.namelist())
                    self.assertNotIn('muse-a2a-0.2.0rc1/docs/untracked_sentinel.md', names)
                    archived_readme = zf.read('muse-a2a-0.2.0rc1/README.md').decode('utf-8')
                    self.assertNotIn('DIRTY-UNCOMMITTED-LINE', archived_readme)
                    self.assertEqual(archived_readme, original_readme)
