## Summary

<!-- Briefly describe what changed and why. -->

## Checks

- [ ] `uv lock --check`
- [ ] `uv run --locked python -B -m unittest -v`
- [ ] `uv run --locked ruff check .`
- [ ] `uv run --locked mypy --strict .`
- [ ] `uv run --locked python -B demo.py --json`
- [ ] Verified no private paths, secrets, tokens, or runtime state are included
- [ ] Confirmed `Dockerfile` `COPY` list and `.dockerignore` stay synchronized (if modified)

## Notes

<!-- Document any compatibility, rollback, or follow-up considerations. -->
