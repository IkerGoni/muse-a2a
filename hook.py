"""Portable hook logic. Persist state between runs. Time in Unix seconds."""

from __future__ import annotations

import re


def tick(
    state: dict[str, object],
    now: int,
    status: int,
    body: str,
) -> tuple[str, str | None]:
    state['last_http'] = status
    value = body.strip()
    if status != 200 or not re.fullmatch(r'empty|[0-9a-f]{64}', value):
        raw_failures = state.get('failures')
        failures: list[list[int]] = []
        if isinstance(raw_failures, list):
            for entry in raw_failures:
                if isinstance(entry, list) and len(entry) == 2:
                    failures.append([int(entry[0]), int(entry[1])])
        failures.append([now, status])
        del failures[:-288]
        state['failures'] = failures
        raw_start = state.get('down')
        if isinstance(raw_start, int):
            start = raw_start
        else:
            start = now
            state['down'] = start
        raw_alert = state.get('alert')
        last_alert = raw_alert if isinstance(raw_alert, int) else -86400
        if now - start >= 3600 and now - last_alert >= 86400:
            state['alert'] = now
            return 'wake', 'mailbox unreachable'
        return 'silent', None
    state.pop('down', None)
    changed = value != state.get('value')
    state['value'] = value
    raw_wake = state.get('wake')
    last_wake = raw_wake if isinstance(raw_wake, int) else 0
    if value != 'empty' and (changed or now - last_wake >= 21600):
        state['wake'] = now
        return 'wake', value
    return 'silent', None
