"""Deterministic release-hygiene, packaging, CI, docs, and privacy checks."""

from __future__ import annotations

import http.client
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from demo import RESERVED_PORTS
from hook import tick
from scripts.build_release_zip import FORBIDDEN_PATTERN, RELEASE_MANIFEST, build_release_zip
from scripts.extract_release_zip import ExtractError, extract_release_zip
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
            'dist/muse-a2a-0.2.0rc3.zip',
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
        for required in (
            'uv.lock',
            'LICENSE',
            'local_inbox.py',
            'director_inbox.py',
            'mcp_client.py',
            'peek_runner.py',
            'demo.py',
        ):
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
            'ROADMAP.md',
            'docs/assets/hero-flow.svg',
            'docs/assets/how-it-works-concept.svg',
            'docs/assets/how-it-works-lifecycle.svg',
            'docs/assets/how-it-works-trust.svg',
            'docs/assets/pilot-topology.svg',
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
        self.assertEqual(version, '0.2.0rc3')
        self.assertEqual(INFO['version'], version)
        self.assertEqual(data['project']['license'], 'PolyForm-Noncommercial-1.0.0')
        license_text = (ROOT / 'LICENSE').read_text(encoding='utf-8')
        self.assertIn('Copyright 2026 Iker Goni', license_text)
        self.assertIn('PolyForm Noncommercial License 1.0.0', license_text)
        for doc in (
            'README.md',
            'SECURITY.md',
            'CHANGELOG.md',
            'muse-a2a.service',
            '.github/ISSUE_TEMPLATE/bug_report.md',
        ):
            self.assertIn(version, (ROOT / doc).read_text(encoding='utf-8'), doc)

    def test_readme_public_preview_diagrams_quickstart_and_manual_guide(self) -> None:
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        for nav_anchor in (
            '(#quickstart)',
            '(#why-muse-a2a)',
            '(#how-it-works)',
            '(#connect-an-mcp-client)',
            '(#pilot-validation)',
            '(#security-and-trust)',
            '(#known-limits)',
            '(#roadmap)',
            '(#documentation)',
            '(#license)',
        ):
            self.assertIn(nav_anchor, readme)

        for svg_rel in ('docs/assets/hero-flow.svg', 'docs/assets/pilot-topology.svg'):
            self.assertIn(svg_rel, readme)
            svg_path = ROOT / svg_rel
            self.assertTrue(svg_path.is_file(), svg_rel)
            svg_root = ET.fromstring(svg_path.read_text(encoding='utf-8'))
            self.assertTrue(svg_root.tag.endswith('svg'), svg_rel)

        roadmap = (ROOT / 'ROADMAP.md').read_text(encoding='utf-8')
        self.assertIn('0.2.0rc3', roadmap)
        self.assertIn('0.2.0rc2', roadmap)
        self.assertIn('ROADMAP.md', readme)

        mermaid_blocks = re.findall(r'```mermaid\n(.*?)```', readme, re.DOTALL)
        self.assertEqual(len(mermaid_blocks), 0)

        sanitized_svgs = (
            'docs/assets/hero-flow.svg',
            'docs/assets/pilot-topology.svg',
            'docs/assets/how-it-works-concept.svg',
            'docs/assets/how-it-works-trust.svg',
            'docs/assets/how-it-works-lifecycle.svg',
        )
        forbidden_svg_tags = {
            'script',
            'foreignobject',
            'animate',
            'animatetransform',
            'animatemotion',
            'set',
        }
        for svg_rel in sanitized_svgs:
            embed_match = re.search(
                r'!\[([^\]]+)\]\(' + re.escape(svg_rel) + r'\)',
                readme,
            )
            self.assertIsNotNone(embed_match, f'Missing Markdown embed for {svg_rel}')
            assert embed_match is not None
            self.assertGreaterEqual(len(embed_match.group(1).strip()), 20, svg_rel)

            svg_path = ROOT / svg_rel
            self.assertTrue(svg_path.is_file(), svg_rel)
            svg_raw = svg_path.read_text(encoding='utf-8')
            svg_root = ET.fromstring(svg_raw)
            self.assertTrue(svg_root.tag.endswith('svg'), svg_rel)

            titles = [
                (elem.text or '').strip()
                for elem in svg_root.iter()
                if elem.tag.split('}')[-1].lower() == 'title'
            ]
            descs = [
                (elem.text or '').strip()
                for elem in svg_root.iter()
                if elem.tag.split('}')[-1].lower() == 'desc'
            ]
            self.assertTrue(any(titles), f'Missing <title> in {svg_rel}')
            self.assertTrue(any(descs), f'Missing <desc> in {svg_rel}')

            for elem in svg_root.iter():
                local_tag = elem.tag.split('}')[-1].lower()
                self.assertNotIn(local_tag, forbidden_svg_tags, (svg_rel, local_tag))
                for attr_name, attr_val in elem.attrib.items():
                    local_attr = attr_name.split('}')[-1].lower()
                    self.assertFalse(local_attr.startswith('on'), (svg_rel, attr_name))
                    self.assertNotEqual(local_attr, 'href', (svg_rel, attr_name))
                    self.assertNotIn('javascript:', attr_val.lower(), (svg_rel, attr_val))

            without_xmlns = svg_raw.replace('http://www.w3.org/2000/svg', '')
            self.assertIsNone(
                re.search(
                    r'(?:https?://|@import|url\s*\(\s*[\'"]?https?:|xlink:href)',
                    without_xmlns,
                    re.IGNORECASE,
                ),
                f'External reference found in {svg_rel}',
            )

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
            ROOT / 'AGENTS.md',
            ROOT / 'README.md',
            ROOT / 'ROADMAP.md',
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
            ROOT / 'AGENTS.md',
            ROOT / 'README.md',
            ROOT / 'ROADMAP.md',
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

    def test_agent_first_onboarding_docs_and_readme_prompts(self) -> None:
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertEqual(
            readme.splitlines()[0],
            '**Built with AI agents, designed to be set up by yours.** Agents: start with '
            '[AGENTS.md](AGENTS.md). Inspect, propose, and wait for human approval before '
            'changing anything.',
        )
        self.assertIn('(#let-your-ai-agent-set-it-up)', readme)
        self.assertIn('## Let your AI agent set it up', readme)
        self.assertIn('### 2. Muse setting up from the repository or release ZIP', readme)
        self.assertIn('docs/agent-onboarding.md', readme)
        text_blocks = re.findall(r'```text\n(.*?)```', readme, re.DOTALL)
        self.assertEqual(len(text_blocks), 4)
        self.assertIn('topology c', text_blocks[0].lower())
        self.assertIn('https://github.com/IkerGoni/muse-a2a', text_blocks[1])
        self.assertIn('one source', text_blocks[1].lower())
        self.assertIn(
            'use option b if i filled in <zip_path>; otherwise use option a',
            text_blocks[1].lower(),
        )
        self.assertIn(
            'if you cannot open docs/installation.md before extraction, ask me for it.',
            text_blocks[1].lower(),
        )
        self.assertIn(
            'propose your plan and wait for my approval before cloning, extracting, '
            'or changing anything.',
            text_blocks[1].lower(),
        )
        self.assertIn('reading the repository is not installing it', text_blocks[1].lower())
        self.assertIn('ask me for the release zip', text_blocks[1].lower())
        self.assertIn('zip', text_blocks[1].lower())
        self.assertIn('no git', text_blocks[1].lower())
        self.assertIn('sha-256', text_blocks[1].lower())
        self.assertIn('mcp_client.py', text_blocks[1])
        self.assertIn('effects="none"', text_blocks[2])
        self.assertIn('pause for human approval of exact synthetic task_ids', text_blocks[2])
        self.assertIn('never release an uncertain reply', text_blocks[2])
        self.assertIn('inbox_release', text_blocks[2])
        self.assertIn('untrusted', text_blocks[2].lower())
        self.assertIn('inbox_list', text_blocks[2])
        self.assertIn('inbox_claim', text_blocks[2])
        self.assertIn('security.md', text_blocks[3].lower())
        self.assertIn('never restore a compromised credential', text_blocks[3].lower())

        agents = (ROOT / 'AGENTS.md').read_text(encoding='utf-8')
        agents_lower = re.sub(r'\s+', ' ', agents.lower())
        self.assertIn('docs/agent-onboarding.md', agents)
        for tool_name in TOOLS:
            self.assertIn(f'`{tool_name}`', agents)
        for required_term in (
            'inspect your own environment capabilities',
            'connector-only',
            'persistent host running the bridge',
            'explicit human approval before client or connector config changes',
            'non-secret handoff',
            'not per-recipient isolation',
            'not another agent',
            'exact `muse-a2a-<version>` root',
            'fresh non-existent `0700`',
            'case-/unicode-colliding paths',
            'archive member path',
            'missing',
            'rollback',
            'token revoke',
            'peer.token',
            'untrusted',
            'human approval',
            'lease private',
            'release unfinished work',
            'do not retry unconfirmed sends',
            'at-least-once delivery',
            'never auto-execute tasks',
            'enable scheduled work',
        ):
            self.assertIn(required_term, agents_lower, required_term)

        guide = (ROOT / 'docs' / 'agent-onboarding.md').read_text(encoding='utf-8')
        guide_lower = re.sub(r'\s+', ' ', guide.lower())
        for expected in (
            'urls and zips distribute source code only',
            'shared mcp queue is not recipient isolation',
            'local_inbox` is not another agent',
            'connector-only',
            'persistent host running the muse a2a bridge',
            'secure out-of-band bearer token or surrogate injection',
            'explicit human approval before creating or editing',
            'non-secret handoff',
            'never assume cross-machine loopback',
            'validate every archive member path before extraction',
            'pause for human approval of exact synthetic `task_id`s',
            'never release while a reply outcome is uncertain',
            'distrust all data',
            'move or securely delete revoked `.token` files',
            'peer.token',
            'contributing.md',
        ):
            self.assertIn(expected, guide_lower, expected)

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
                    self.assertTrue(name.startswith('muse-a2a-0.2.0rc3/'), name)
                    rel = name.split('/', 1)[1]
                    self.assertIsNone(FORBIDDEN_PATTERN.search(rel), f'Forbidden entry: {name}')
                for required in (
                    'muse-a2a-0.2.0rc3/LICENSE',
                    'muse-a2a-0.2.0rc3/ROADMAP.md',
                    'muse-a2a-0.2.0rc3/docs/assets/hero-flow.svg',
                    'muse-a2a-0.2.0rc3/docs/assets/how-it-works-concept.svg',
                    'muse-a2a-0.2.0rc3/docs/assets/how-it-works-lifecycle.svg',
                    'muse-a2a-0.2.0rc3/docs/assets/how-it-works-trust.svg',
                    'muse-a2a-0.2.0rc3/docs/assets/pilot-topology.svg',
                    'muse-a2a-0.2.0rc3/mcp_client.py',
                    'muse-a2a-0.2.0rc3/peek_runner.py',
                    'muse-a2a-0.2.0rc3/scripts/extract_release_zip.py',
                    'muse-a2a-0.2.0rc3/docs/topologies.md',
                    'muse-a2a-0.2.0rc3/docs/muse-integration.md',
                    'muse-a2a-0.2.0rc3/docs/release-notes-0.2.0rc2.md',
                    'muse-a2a-0.2.0rc3/docs/release-notes-0.2.0rc3.md',
                    'muse-a2a-0.2.0rc3/docs/manual-verification.md',
                    'muse-a2a-0.2.0rc3/local_inbox.py',
                    'muse-a2a-0.2.0rc3/director_inbox.py',
                    'muse-a2a-0.2.0rc3/demo.py',
                ):
                    self.assertIn(required, names)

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
                self.assertNotIn('muse-a2a-0.2.0rc3/docs/untracked_sentinel.md', names)
                self.assertNotIn('muse-a2a-0.2.0rc3/tests/untracked_sentinel.py', names)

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
                    self.assertNotIn('muse-a2a-0.2.0rc3/docs/untracked_sentinel.md', names)
                    archived_readme = zf.read('muse-a2a-0.2.0rc3/README.md').decode('utf-8')
                    self.assertNotIn('DIRTY-UNCOMMITTED-LINE', archived_readme)
                    self.assertEqual(archived_readme, original_readme)


def _pick_four_free_ports() -> tuple[int, int, int, int]:
    picked: list[int] = []
    socks: list[socket.socket] = []
    try:
        while len(picked) < 4:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(('127.0.0.1', 0))
            port = int(sock.getsockname()[1])
            if port in RESERVED_PORTS or port in picked:
                sock.close()
                continue
            picked.append(port)
            socks.append(sock)
        return picked[0], picked[1], picked[2], picked[3]
    finally:
        for sock in socks:
            sock.close()


def _write_private_file(path: Path, text: str) -> None:
    tmp = path.with_name(f'.{path.name}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _update_config_private(home: Path, updates: dict[str, object]) -> None:
    cfg_path = home / 'config.json'
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    assert isinstance(cfg, dict)
    cfg.update(updates)
    _write_private_file(cfg_path, json.dumps(cfg, indent=2) + '\n')


def _extract_first_artifact_text(task: dict[str, object]) -> str:
    artifacts = task.get('artifacts')
    assert isinstance(artifacts, list) and artifacts
    first = artifacts[0]
    assert isinstance(first, dict)
    parts = first.get('parts')
    assert isinstance(parts, list) and parts
    part = parts[0]
    assert isinstance(part, dict)
    return str(part.get('text', ''))


class TestTwoBridgeReciprocalOnboarding(unittest.TestCase):
    def _cli(self, home: Path, args: list[str], *, expect_ok: bool = True) -> dict[str, object]:
        env = dict(os.environ, MUSE_HOME=str(home))
        env.pop('MUSE_LISTEN_HOST', None)
        env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
        proc = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'bridge.py'), *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if expect_ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        return parsed if isinstance(parsed, dict) else {'items': parsed}

    def _http_get(self, port: int, path: str) -> tuple[int, str]:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            conn.request('GET', path)
            resp = conn.getresponse()
            return resp.status, resp.read().decode('utf-8')
        finally:
            conn.close()

    def _start_bridge(self, home: Path, peek_port: int, mailbox: str) -> subprocess.Popen[bytes]:
        env = dict(os.environ, MUSE_HOME=str(home))
        env.pop('MUSE_LISTEN_HOST', None)
        env.pop('MUSE_ALLOW_CONTAINER_LISTEN', None)
        proc = subprocess.Popen(
            [sys.executable, '-B', str(ROOT / 'bridge.py'), 'serve'],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(150):
            if proc.poll() is not None:
                _out, err = proc.communicate()
                raise RuntimeError(err.decode(errors='replace'))
            try:
                status, _body = self._http_get(peek_port, f'/peek/{mailbox}')
                if status == 200:
                    return proc
            except OSError:
                time.sleep(0.03)
        proc.terminate()
        proc.communicate(timeout=10)
        raise RuntimeError(f'bridge {mailbox} startup timeout')

    def _stop_bridge(self, proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=10)

    def _mcp_tool(
        self,
        port: int,
        token: str,
        name: str,
        arguments: dict[str, object],
    ) -> dict[str, object]:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=6)
        payload = json.dumps(
            {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'tools/call',
                'params': {'name': name, 'arguments': arguments},
            }
        )
        headers = {
            'Authorization': 'Bearer ' + token,
            'Content-Type': 'application/json',
            'MCP-Protocol-Version': '2025-11-25',
            'Accept': 'application/json, text/event-stream',
        }
        try:
            conn.request('POST', '/mcp', payload, headers)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read())
        finally:
            conn.close()
        result = body['result']
        self.assertFalse(result.get('isError'), result)
        content = result['structuredContent']
        assert isinstance(content, dict)
        return content

    def test_reciprocal_two_bridge_loopback_and_rollback(self) -> None:
        h_port, h_peek, m_port, m_peek = _pick_four_free_ports()
        with tempfile.TemporaryDirectory(prefix='muse-a2a-pair-') as tmp:
            base = Path(tmp).resolve()
            os.chmod(base, 0o700)
            home_h = base / 'hermes-state'
            home_m = base / 'muse-state'
            backups = base / 'backups'
            quarantine = base / 'quarantine'
            for directory in (home_h, home_m, backups, quarantine):
                directory.mkdir(mode=0o700)
                os.chmod(directory, 0o700)

            self._cli(
                home_h,
                [
                    'init',
                    '--non-interactive',
                    '--port',
                    str(h_port),
                    '--peek-port',
                    str(h_peek),
                    '--json',
                ],
            )
            self._cli(
                home_m,
                [
                    'init',
                    '--non-interactive',
                    '--port',
                    str(m_port),
                    '--peek-port',
                    str(m_peek),
                    '--json',
                ],
            )

            # Customize Hermes bridge to mailbox='hermes', peer='muse' using unmodified CLI.
            self._cli(home_h, ['token', 'add', 'hermes', 'mcp', '--json'])
            self._cli(home_h, ['token', 'add', 'muse', 'a2a', '--json'])
            self._cli(home_h, ['token', 'revoke', 'muse', 'mcp', '--json'])
            self._cli(home_h, ['token', 'revoke', 'hermes', 'a2a', '--json'])
            shutil.move(
                str(home_h / 'muse.mcp.token'),
                str(quarantine / 'hermes-old-muse.mcp.token'),
            )
            shutil.move(
                str(home_h / 'hermes.a2a.token'),
                str(quarantine / 'hermes-old-hermes.a2a.token'),
            )
            _update_config_private(
                home_h,
                {
                    'mailbox': 'hermes',
                    'peer': 'muse',
                    'public_url': f'http://127.0.0.1:{h_port}',
                },
            )

            # Back up 0600 configs before pairing so rollback can restore them cleanly.
            for label, home in (('hermes', home_h), ('muse', home_m)):
                cfg_bak = backups / f'{label}.config.json'
                _write_private_file(cfg_bak, (home / 'config.json').read_text(encoding='utf-8'))

            # Human-verified reciprocal peer_url and out-of-band 0600 peer.token provisioning.
            _write_private_file(
                home_h / 'peer.token',
                (home_m / 'hermes.a2a.token').read_text(encoding='utf-8'),
            )
            _write_private_file(
                home_m / 'peer.token',
                (home_h / 'muse.a2a.token').read_text(encoding='utf-8'),
            )
            _update_config_private(home_h, {'peer_url': f'http://127.0.0.1:{m_port}/agents/muse'})
            _update_config_private(home_m, {'peer_url': f'http://127.0.0.1:{h_port}/agents/hermes'})

            for home in (home_h, home_m):
                doc = self._cli(home, ['doctor', '--json'])
                self.assertTrue(doc['wal'])
                self.assertEqual(doc['integrity'], 'ok')
                self.assertTrue(doc['peer_ready'])
                self.assertTrue(doc['private_files'])
                self.assertEqual(doc['scopes'], {'a2a': 1, 'mcp': 1})

            h_mcp_token = (home_h / 'hermes.mcp.token').read_text(encoding='utf-8').strip()
            m_mcp_token = (home_m / 'muse.mcp.token').read_text(encoding='utf-8').strip()

            proc_h: subprocess.Popen[bytes] | None = None
            proc_m: subprocess.Popen[bytes] | None = None
            try:
                proc_h = self._start_bridge(home_h, h_peek, 'hermes')
                proc_m = self._start_bridge(home_m, m_peek, 'muse')
                self.assertTrue(self._cli(home_h, ['healthcheck', '--json'])['ok'])
                self.assertTrue(self._cli(home_m, ['healthcheck', '--json'])['ok'])
                self.assertEqual(self._http_get(h_peek, '/peek/hermes'), (200, 'empty'))
                self.assertEqual(self._http_get(m_peek, '/peek/muse'), (200, 'empty'))

                # Independent Task 1: Hermes -> Muse
                h2m_args: dict[str, object] = {
                    'to': 'muse',
                    'text': 'Synthetic pilot task H->M (no external effects).',
                    'idempotencykey': 'pilot-h2m-01',
                    'subject': {'flow': 'h2m'},
                    'effects': 'none',
                }
                h2m_receipt = self._mcp_tool(h_port, h_mcp_token, 'send_message', h2m_args)
                h2m_replay = self._mcp_tool(h_port, h_mcp_token, 'send_message', h2m_args)
                self.assertEqual(h2m_replay, h2m_receipt)
                h2m_task = h2m_receipt['task']
                assert isinstance(h2m_task, dict)
                h2m_id = str(h2m_task['id'])

                peek_status, peek_body = self._http_get(m_peek, '/peek/muse')
                self.assertEqual(peek_status, 200)
                self.assertRegex(peek_body, r'^[0-9a-f]{64}$')
                hook_state_m: dict[str, object] = {}
                self.assertEqual(tick(hook_state_m, 1000, peek_status, peek_body)[0], 'wake')

                listed_m1 = self._mcp_tool(m_port, m_mcp_token, 'inbox_list', {})['task_ids']
                assert isinstance(listed_m1, list)
                self.assertIn(h2m_id, listed_m1)
                first_claim = self._mcp_tool(
                    m_port, m_mcp_token, 'inbox_claim', {'task_id': h2m_id}
                )
                first_lease = str(first_claim['lease'])
                self.assertTrue(
                    self._mcp_tool(
                        m_port,
                        m_mcp_token,
                        'inbox_release',
                        {'task_id': h2m_id, 'lease': first_lease},
                    )['released']
                )
                listed_m2 = self._mcp_tool(m_port, m_mcp_token, 'inbox_list', {})['task_ids']
                assert isinstance(listed_m2, list)
                self.assertIn(h2m_id, listed_m2)
                second_claim = self._mcp_tool(
                    m_port, m_mcp_token, 'inbox_claim', {'task_id': h2m_id}
                )
                second_lease = str(second_claim['lease'])
                reply_m_args: dict[str, object] = {
                    'task_id': h2m_id,
                    'lease': second_lease,
                    'text': 'Synthetic reply M->H complete.',
                    'idempotencykey': 'pilot-reply-m-01',
                }
                reply_m = self._mcp_tool(m_port, m_mcp_token, 'inbox_reply', reply_m_args)
                reply_m_dup = self._mcp_tool(m_port, m_mcp_token, 'inbox_reply', reply_m_args)
                self.assertEqual(reply_m_dup, reply_m)
                self.assertEqual(self._http_get(m_peek, '/peek/muse'), (200, 'empty'))
                polled_h2m = self._mcp_tool(h_port, h_mcp_token, 'get_task', {'task_id': h2m_id})
                h2m_status = polled_h2m['status']
                assert isinstance(h2m_status, dict)
                self.assertEqual(h2m_status['state'], 'TASK_STATE_COMPLETED')
                self.assertEqual(
                    _extract_first_artifact_text(polled_h2m),
                    'Synthetic reply M->H complete.',
                )

                # Independent Task 2: Muse -> Hermes
                m2h_args: dict[str, object] = {
                    'to': 'hermes',
                    'text': 'Synthetic pilot task M->H (no external effects).',
                    'idempotencykey': 'pilot-m2h-01',
                    'subject': {'flow': 'm2h'},
                    'effects': 'none',
                }
                m2h_receipt = self._mcp_tool(m_port, m_mcp_token, 'send_message', m2h_args)
                m2h_task = m2h_receipt['task']
                assert isinstance(m2h_task, dict)
                m2h_id = str(m2h_task['id'])

                peek_h_status, peek_h_body = self._http_get(h_peek, '/peek/hermes')
                self.assertEqual(peek_h_status, 200)
                self.assertRegex(peek_h_body, r'^[0-9a-f]{64}$')
                hook_state_h: dict[str, object] = {}
                self.assertEqual(tick(hook_state_h, 1000, peek_h_status, peek_h_body)[0], 'wake')

                listed_h = self._mcp_tool(h_port, h_mcp_token, 'inbox_list', {})['task_ids']
                assert isinstance(listed_h, list)
                self.assertIn(m2h_id, listed_h)
                h_claim = self._mcp_tool(h_port, h_mcp_token, 'inbox_claim', {'task_id': m2h_id})
                h_lease = str(h_claim['lease'])
                self._mcp_tool(
                    h_port,
                    h_mcp_token,
                    'inbox_reply',
                    {
                        'task_id': m2h_id,
                        'lease': h_lease,
                        'text': 'Synthetic reply H->M complete.',
                        'idempotencykey': 'pilot-reply-h-01',
                    },
                )
                self.assertEqual(self._http_get(h_peek, '/peek/hermes'), (200, 'empty'))
                polled_m2h = self._mcp_tool(m_port, m_mcp_token, 'get_task', {'task_id': m2h_id})
                m2h_status = polled_m2h['status']
                assert isinstance(m2h_status, dict)
                self.assertEqual(m2h_status['state'], 'TASK_STATE_COMPLETED')
                self.assertEqual(
                    _extract_first_artifact_text(polled_m2h),
                    'Synthetic reply H->M complete.',
                )
            finally:
                self._stop_bridge(proc_h)
                self._stop_bridge(proc_m)

            # Rollback: restore 0600 config.json backups and quarantine peer.token files.
            for label, home in (('hermes', home_h), ('muse', home_m)):
                cfg_bak = backups / f'{label}.config.json'
                _write_private_file(home / 'config.json', cfg_bak.read_text(encoding='utf-8'))
                shutil.move(str(home / 'peer.token'), str(quarantine / f'{label}-peer.token'))
                doc = self._cli(home, ['doctor', '--json'])
                self.assertFalse(doc['peer_ready'])
                self.assertTrue(doc['private_files'])
                self.assertEqual(doc['scopes'], {'a2a': 1, 'mcp': 1})


def _extract_doc_zip_block(doc_rel: str, marker: str) -> str:
    text = (ROOT / doc_rel).read_text(encoding='utf-8')
    blocks = re.findall(r'```bash\n(.*?)```', text, re.DOTALL)
    matches = [b for b in blocks if marker in b]
    if len(matches) != 1:
        raise AssertionError(f'Expected 1 bash block matching {marker!r} in {doc_rel}')
    return str(matches[0])


def _make_zip_with_entries(
    zip_path: Path,
    entries: list[tuple[str, bytes, int]],
    *,
    write_checksum: bool = True,
    checksum_override: str | None = None,
) -> None:
    import hashlib

    with zipfile.ZipFile(zip_path, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(filename=name, date_time=(2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = mode << 16
            zf.writestr(info, data)
    if write_checksum:
        digest_hex = (
            checksum_override
            if checksum_override is not None
            else hashlib.sha256(zip_path.read_bytes()).hexdigest()
        )
        zip_path.with_name(zip_path.name + '.sha256').write_text(
            f'{digest_hex}  {zip_path.name}\n',
            encoding='utf-8',
        )


def _prepare_block_for_exec(block: str, marker_file: Path) -> str:
    lines = block.splitlines()
    out: list[str] = []
    found_cd = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('cd "$DEST_DIR'):
            out.append(line)
            out.append(f'  pwd > "{marker_file}"')
            out.append(')')
            found_cd = True
            break
        out.append(line)
    if not found_cd:
        raise AssertionError('Did not find cd "$DEST_DIR..." line in doc block')
    return '\n'.join(out) + '\n'


class TestDocArchiveExtractionSafety(unittest.TestCase):
    DOC_SPECS = (
        ('docs/installation.md', 'DEST_DIR="$PWD/$EXPECTED_ROOT"', 'muse-a2a-0.2.0rc3'),
    )

    def _run_block(
        self,
        work: Path,
        doc_rel: str,
        marker: str,
        *,
        expected_sha256: str = '',
        checksum_override_arg: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        full_block = _extract_doc_zip_block(doc_rel, marker)
        self.assertTrue(full_block.lstrip().startswith('(\n'))
        self.assertIn('set -euo pipefail', full_block)
        self.assertIn('uv sync --locked --python 3.12', full_block)
        self.assertIn('unittest discover -v', full_block)
        if expected_sha256:
            full_block = full_block.replace(
                'EXPECTED_SHA256=""',
                f'EXPECTED_SHA256="{expected_sha256}"',
                1,
            )
        if checksum_override_arg is not None:
            full_block = full_block.replace(
                'CHECKSUM_FILE=""',
                f'CHECKSUM_FILE="{checksum_override_arg}"',
                1,
            )
        bash = shutil.which('bash')
        if not bash or not shutil.which('python3'):
            self.skipTest('shell archive tools unavailable on PATH')
        assert bash is not None
        reached = work / 'reached_cd.txt'
        script = _prepare_block_for_exec(full_block, reached)
        # Paste into plain bash WITHOUT -e so the snippet itself must fail closed.
        proc = subprocess.run(
            [bash],
            input=script,
            cwd=work,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        return proc, reached

    def test_valid_archive_extracts_into_exact_fresh_root(self) -> None:
        import hashlib

        for doc_rel, marker, rel_pkg in self.DOC_SPECS:
            with self.subTest(doc=doc_rel), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                os.chmod(work, 0o2700)
                zip_path = work / 'muse-a2a-0.2.0rc3.zip'
                _make_zip_with_entries(
                    zip_path,
                    [
                        ('muse-a2a-0.2.0rc3/README.md', b'hello\n', 0o100644),
                        ('muse-a2a-0.2.0rc3/docs/guide.md', b'guide\n', 0o100644),
                        (
                            'muse-a2a-0.2.0rc3/scripts/tool.py',
                            b'#!/usr/bin/env python3\n',
                            0o100755,
                        ),
                    ],
                )
                digest_hex = hashlib.sha256(zip_path.read_bytes()).hexdigest()
                # Absent independent EXPECTED_SHA256 MUST be rejected even with a valid sidecar
                proc_no_ind, reached_no_ind = self._run_block(
                    work,
                    doc_rel,
                    marker,
                    checksum_override_arg=f'{zip_path.name}.sha256',
                )
                self.assertNotEqual(proc_no_ind.returncode, 0)
                self.assertFalse(reached_no_ind.exists())
                self.assertFalse((work / rel_pkg).exists())

                proc, reached = self._run_block(
                    work,
                    doc_rel,
                    marker,
                    expected_sha256=digest_hex,
                    checksum_override_arg=f'{zip_path.name}.sha256',
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertTrue(reached.exists())
                pkg_dir = Path(reached.read_text(encoding='utf-8').strip())
                self.assertEqual(pkg_dir.resolve(), (work / rel_pkg).resolve())
                self.assertEqual((os.lstat(pkg_dir).st_mode & 0o7777), 0o700)
                self.assertEqual((os.lstat(pkg_dir / 'docs').st_mode & 0o7777), 0o700)
                self.assertEqual((os.lstat(pkg_dir / 'README.md').st_mode & 0o7777), 0o600)
                self.assertEqual(
                    (os.lstat(pkg_dir / 'scripts' / 'tool.py').st_mode & 0o7777),
                    0o700,
                )

                # Also verify independent SHA-256 with NO companion .sha256 file
                dest2 = work / 'extract-direct'
                dest2.mkdir(mode=0o2700)
                os.chmod(dest2, 0o2700)
                res = extract_release_zip(
                    zip_path,
                    'muse-a2a-0.2.0rc3',
                    dest2 / 'muse-a2a-0.2.0rc3',
                    expected_sha256=digest_hex,
                )
                self.assertTrue(res['ok'])
                target_root = dest2 / 'muse-a2a-0.2.0rc3'
                self.assertEqual((os.lstat(target_root).st_mode & 0o7777), 0o700)
                self.assertEqual((os.lstat(target_root / 'README.md').st_mode & 0o7777), 0o600)
                self.assertEqual(
                    (os.lstat(target_root / 'scripts' / 'tool.py').st_mode & 0o7777),
                    0o700,
                )

    def test_extractor_independent_sha_and_untrusted_checksum_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            zip_path = work / 'muse-a2a-0.2.0rc3.zip'
            _make_zip_with_entries(
                zip_path,
                [('muse-a2a-0.2.0rc3/README.md', b'ok\n', 0o100644)],
                write_checksum=False,
            )
            # No digest and no checksum file -> refused
            with self.assertRaises(ExtractError):
                extract_release_zip(zip_path, 'muse-a2a-0.2.0rc3', work / 'd1')
            # Wrong independent digest -> refused before creating dest
            with self.assertRaises(ExtractError):
                extract_release_zip(
                    zip_path,
                    'muse-a2a-0.2.0rc3',
                    work / 'd2',
                    expected_sha256='0' * 64,
                )
            self.assertFalse((work / 'd2').exists())
            # Untrusted/mismatched filename in checksum file -> refused
            import hashlib

            good_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
            valid_cs = work / f'{zip_path.name}.sha256'
            valid_cs.write_text(f'{good_sha}  {zip_path.name}\n', encoding='utf-8')
            # Valid sidecar alone (no independent expected_sha256) -> refused in API & CLI
            with self.assertRaises(ExtractError):
                extract_release_zip(
                    zip_path,
                    'muse-a2a-0.2.0rc3',
                    work / 'd_sidecar_api',
                    checksum_file=valid_cs,
                )
            self.assertFalse((work / 'd_sidecar_api').exists())
            cli_sidecar = subprocess.run(
                [
                    sys.executable,
                    '-B',
                    str(ROOT / 'scripts' / 'extract_release_zip.py'),
                    '--zip',
                    str(zip_path),
                    '--expected-root',
                    'muse-a2a-0.2.0rc3',
                    '--dest',
                    str(work / 'd_sidecar_cli'),
                    '--checksum-file',
                    str(valid_cs),
                    '--json',
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(cli_sidecar.returncode, 0)
            self.assertFalse((work / 'd_sidecar_cli').exists())

            bad_cs = work / 'bad.sha256'
            bad_cs.write_text(f'{good_sha}  ../evil.zip\n', encoding='utf-8')
            with self.assertRaises(ExtractError):
                extract_release_zip(
                    zip_path,
                    'muse-a2a-0.2.0rc3',
                    work / 'd3',
                    expected_sha256=good_sha,
                    checksum_file=bad_cs,
                )
            self.assertFalse((work / 'd3').exists())
            other_cs = work / 'other.sha256'
            other_cs.write_text(f'{good_sha}  wrong-name.zip\n', encoding='utf-8')
            with self.assertRaises(ExtractError):
                extract_release_zip(
                    zip_path,
                    'muse-a2a-0.2.0rc3',
                    work / 'd4',
                    expected_sha256=good_sha,
                    checksum_file=other_cs,
                )
            self.assertFalse((work / 'd4').exists())
            # Independent expected_sha256 + matching sidecar succeeds
            ok_res = extract_release_zip(
                zip_path,
                'muse-a2a-0.2.0rc3',
                work / 'd_ok',
                expected_sha256=good_sha,
                checksum_file=valid_cs,
            )
            self.assertTrue(ok_res['ok'])

    def test_negative_cases_fail_closed_before_extraction(self) -> None:
        bad_cases: list[tuple[str, list[tuple[str, bytes, int]], bool, str | None, bool]] = [
            (
                'bad_checksum',
                [('muse-a2a-0.2.0rc3/README.md', b'ok\n', 0o100644)],
                True,
                '0' * 64,
                False,
            ),
            (
                'missing_checksum',
                [('muse-a2a-0.2.0rc3/README.md', b'ok\n', 0o100644)],
                False,
                None,
                False,
            ),
            (
                'existing_destination',
                [('muse-a2a-0.2.0rc3/README.md', b'ok\n', 0o100644)],
                True,
                None,
                True,
            ),
            (
                'wrong_version_root',
                [('muse-a2a-0.1.0/README.md', b'old\n', 0o100644)],
                True,
                None,
                False,
            ),
            (
                'evil_prefix_root',
                [('muse-a2a-evil/README.md', b'bad\n', 0o100644)],
                True,
                None,
                False,
            ),
            (
                'bare_top_level_file',
                [('muse-a2a-0.2.0rc3', b'flat\n', 0o100644)],
                True,
                None,
                False,
            ),
            (
                'exact_duplicate_path',
                [
                    ('muse-a2a-0.2.0rc3/README.md', b'a\n', 0o100644),
                    ('muse-a2a-0.2.0rc3/README.md', b'b\n', 0o100644),
                ],
                True,
                None,
                False,
            ),
            (
                'case_colliding_file',
                [
                    ('muse-a2a-0.2.0rc3/README.md', b'a\n', 0o100644),
                    ('muse-a2a-0.2.0rc3/readme.md', b'b\n', 0o100644),
                ],
                True,
                None,
                False,
            ),
            (
                'case_colliding_dir',
                [
                    ('muse-a2a-0.2.0rc3/docs/a.md', b'a\n', 0o100644),
                    ('muse-a2a-0.2.0rc3/Docs/b.md', b'b\n', 0o100644),
                ],
                True,
                None,
                False,
            ),
            (
                'macos_nfd_case_collision',
                [
                    ('muse-a2a-0.2.0rc3/docs/caf\u00e9.md', b'a\n', 0o100644),
                    ('muse-a2a-0.2.0rc3/docs/CAFE\u0301.md', b'b\n', 0o100644),
                ],
                True,
                None,
                False,
            ),
            (
                'file_dir_case_collision',
                [
                    ('muse-a2a-0.2.0rc3/DOCS', b'file\n', 0o100644),
                    ('muse-a2a-0.2.0rc3/docs/a.md', b'dir\n', 0o100644),
                ],
                True,
                None,
                False,
            ),
            (
                'traversal_segment',
                [('muse-a2a-0.2.0rc3/../escape.txt', b'x\n', 0o100644)],
                True,
                None,
                False,
            ),
            (
                'leading_slash',
                [('/muse-a2a-0.2.0rc3/README.md', b'x\n', 0o100644)],
                True,
                None,
                False,
            ),
            (
                'backslash_entry',
                [('muse-a2a-0.2.0rc3\\README.md', b'x\n', 0o100644)],
                True,
                None,
                False,
            ),
            (
                'directory_entry',
                [('muse-a2a-0.2.0rc3/docs/', b'', 0o040755)],
                True,
                None,
                False,
            ),
            (
                'symlink_entry',
                [('muse-a2a-0.2.0rc3/link', b'README.md', 0o120777)],
                True,
                None,
                False,
            ),
            (
                'forbidden_config_case',
                [('muse-a2a-0.2.0rc3/CONFIG.JSON', b'{}', 0o100644)],
                True,
                None,
                False,
            ),
            (
                'forbidden_token_case',
                [('muse-a2a-0.2.0rc3/Peer.Token', b'tok', 0o100644)],
                True,
                None,
                False,
            ),
            (
                'forbidden_state_dir_case',
                [('muse-a2a-0.2.0rc3/State/mail.db', b'db', 0o100644)],
                True,
                None,
                False,
            ),
        ]
        for doc_rel, marker, rel_pkg in self.DOC_SPECS:
            dest_top = rel_pkg.split('/', 1)[0]
            for case_name, entries, has_sha, sha_override, precreate_dest in bad_cases:
                with (
                    self.subTest(doc=doc_rel, case=case_name),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    work = Path(tmp)
                    zip_path = work / 'muse-a2a-0.2.0rc3.zip'
                    _make_zip_with_entries(
                        zip_path,
                        entries,
                        write_checksum=has_sha,
                        checksum_override=sha_override,
                    )
                    if precreate_dest:
                        dest = work / dest_top
                        dest.mkdir(mode=0o700)
                        (dest / 'sentinel.txt').write_text('keep', encoding='utf-8')
                    import hashlib

                    actual_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
                    if case_name == 'missing_checksum':
                        exp_sha = ''
                    elif case_name == 'bad_checksum':
                        exp_sha = '0' * 64
                    else:
                        exp_sha = actual_sha
                    proc, reached = self._run_block(
                        work,
                        doc_rel,
                        marker,
                        expected_sha256=exp_sha,
                        checksum_override_arg=f'{zip_path.name}.sha256' if has_sha else '',
                    )
                    self.assertNotEqual(proc.returncode, 0, f'{case_name} unexpectedly passed')
                    self.assertFalse(reached.exists(), f'{case_name} reached cd')
                    if precreate_dest:
                        self.assertEqual(
                            [p.name for p in (work / dest_top).iterdir()],
                            ['sentinel.txt'],
                        )
                    else:
                        self.assertFalse(
                            (work / dest_top).exists(),
                            f'{case_name} created destination before failing',
                        )
                    temp_stages = list(work.glob('.*.extract.*'))
                    self.assertEqual(temp_stages, [])
