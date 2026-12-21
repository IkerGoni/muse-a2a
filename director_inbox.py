"""Backwards-compatibility wrapper for the legacy director_inbox module name."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from core import Fault
from local_inbox import (
    LEGACY_DEFAULTS as DEFAULTS,
)
from local_inbox import (
    InboxConfig,
    LocalInbox,
    inspect_local_inbox,
    load_local_inbox_config,
    open_local_inbox,
)
from local_inbox import (
    main as _local_main,
)

DirectorInbox = LocalInbox


def load_director_config(cfg: Mapping[str, object], home: str | Path) -> InboxConfig | None:
    return load_local_inbox_config(cfg, home)


def open_director_inbox(
    cfg: Mapping[str, object],
    home: str | Path,
    *,
    strict: bool = True,
    clock: Callable[[], float] = time.time,
) -> DirectorInbox | None:
    return open_local_inbox(cfg, home, strict=strict, clock=clock)


def inspect_director_inbox(
    cfg: Mapping[str, object],
    home: str | Path,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, object] | None:
    return inspect_local_inbox(cfg, home, clock=clock)


def main(argv: list[str] | None = None) -> None:
    _local_main(argv)


__all__ = [
    'DEFAULTS',
    'DirectorInbox',
    'InboxConfig',
    'inspect_director_inbox',
    'load_director_config',
    'main',
    'open_director_inbox',
]

if __name__ == '__main__':
    try:
        main()
    except Fault as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        print('{"error":"Check configuration and local file permissions"}', file=sys.stderr)
        sys.exit(1)
