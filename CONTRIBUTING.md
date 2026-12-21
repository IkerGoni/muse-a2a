# Contributing

Thank you for helping improve Muse A2A. Please note that this project is **source-available** under the [PolyForm Noncommercial License 1.0.0](LICENSE) (`Copyright 2026 Iker Goni`), not an OSI open-source license.

## Security First

Do not report security vulnerabilities in public issues, pull requests, or discussions. Use **GitHub Private Vulnerability Reporting** via the repository's **Security** tab as described in [SECURITY.md](SECURITY.md).

## Development Setup

Use Linux or macOS with Python 3.11+ (3.12 recommended) and `uv`:

```bash
uv sync --locked --python 3.12
```

Runtime dependencies are strictly minimal (`uvicorn`, `starlette`, `httpx`) and pinned in `pyproject.toml` and `uv.lock`. Development tools (`ruff`, `mypy`, `coverage`) live in the isolated `[dependency-groups] dev` group. Do not add runtime dependencies without a clear, reviewed need.

## Quality Checks

Run all checks before submitting changes:

```bash
uv lock --check
uv sync --locked --python 3.12
uv run --locked python -B -m unittest discover -v
uv run --locked ruff check .
uv run --locked mypy --strict .
uv run --locked coverage run -m unittest
uv run --locked coverage report
uv run --locked python -B bridge.py demo
git diff --check
```

Guidelines:

- Keep strict typing clean (`mypy --strict .`) without `# type: ignore` or `# noqa` suppressions.
- Never commit `state/`, `local-inbox/`, `director-inbox/`, tokens, databases, `config.json`, `.env*`, tunnel configs, personal metadata, or local host paths.
- Use synthetic data and ephemeral loopback ports in tests; never depend on external services or reserved ports (`8788`, `18787`, `28789`).
- Keep `Dockerfile` `COPY` sources, `.dockerignore` allowlist entries, and `RELEASE_MANIFEST` in `scripts/build_release_zip.py` strictly synchronized with tracked files.
- Keep documentation, code comments, and commit messages in English using Conventional Commits.
- Preserve existing `LICENSE` notices and do not relicense contributions without owner agreement.
