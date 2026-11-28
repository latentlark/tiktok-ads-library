"""Shared LatentLark failure-path guard. The same file is copied into every Actor repo.

Rule (Apify Store QA + our checklist): a run must never end FAILED with an empty dataset.
Usage, without re-indenting main():

    async with Actor, failsafe.guard(row_fn):
        ...

On any Exception inside the block the guard logs it (secrets redacted), keeps the rows already saved,
pushes ONE explanatory row only when the default dataset is still empty (no charge event), sets a terminal
status message and swallows the error, so the run ends SUCCEEDED. Platform aborts (CancelledError) and
out-of-memory kills cannot be caught here; Actors pair this with a memory check (mem_fraction) instead.
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from apify import Actor

_SECRETS = [
    (re.compile(r'apify_(api|proxy)_[A-Za-z0-9]+'), r'apify_\1_[REDACTED]'),
    (re.compile(r'(https?://[^:\s/@]+):([^@\s/]+)@'), r'\1:[REDACTED]@'),
    (re.compile(r'(?i)\b(token|key|password|secret|signature|auth)=([^&\s]+)'), r'\1=[REDACTED]'),
    (re.compile(r'(?i)(bearer\s+)\S+'), r'\1[REDACTED]'),
]


def redact(text: Any) -> str:
    s = str(text)
    for pat, repl in _SECRETS:
        s = pat.sub(repl, s)
    return s


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def default_row(error: str) -> dict[str, Any]:
    return {'rowType': 'status', 'status': 'stopped_early', 'charged': False, 'error': error,
            'note': 'The run hit an unexpected problem and stopped early. Nothing was charged for this row. '
                    'Retry, or check the input. If it keeps happening, open an issue on the Actor page.',
            'scrapedAt': now_iso()}


async def dataset_count() -> int | None:
    """Items in the default dataset, or None if it cannot be read."""
    try:
        ds = await Actor.open_dataset()
        meta = await (ds.get_metadata() if hasattr(ds, 'get_metadata') else ds.get_info())  # type: ignore[attr-defined]
        n = getattr(meta, 'item_count', None)
        if n is None and isinstance(meta, dict):
            n = meta.get('itemCount', meta.get('item_count'))
        return int(n) if n is not None else None
    except Exception:  # noqa: BLE001
        return None


def mem_fraction() -> float | None:
    """Resident memory of this process as a fraction of the run's memory limit (None when unknown)."""
    try:
        limit_mb = float(os.environ.get('ACTOR_MEMORY_MBYTES') or os.environ.get('APIFY_MEMORY_MBYTES') or 0)
        if not limit_mb:
            return None
        with open('/proc/self/status') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) / 1024 / limit_mb
    except Exception:  # noqa: BLE001
        return None
    return None


class guard:  # noqa: N801 - used as a context manager next to Actor
    def __init__(self, row_fn: Callable[[str], dict[str, Any]] | None = None, *, label: str = 'run') -> None:
        self.row_fn = row_fn or default_row
        self.label = label

    async def __aenter__(self) -> 'guard':
        return self

    async def __aexit__(self, et, ex, tb) -> bool:
        if et is None or not issubclass(et, Exception):
            return False  # normal exit, or abort/cancel/SystemExit: let the platform handle it
        msg = redact(f'{et.__name__}: {ex}')[:300]
        try:
            Actor.log.exception(f'Unexpected error, finishing SUCCEEDED with what was saved: {msg}')
        except Exception:  # noqa: BLE001
            pass
        try:
            n = await dataset_count()
            if not n:
                await Actor.push_data(self.row_fn(msg))
            kept = f'{n} rows kept' if n else 'no results'
            await Actor.set_status_message(f'Stopped early ({kept}): {msg}. Retry or check the input.'[:900], is_terminal=True)
        except Exception as ex2:  # noqa: BLE001
            try:
                Actor.log.error(f'failsafe could not write the status row: {redact(ex2)[:200]}')
            except Exception:  # noqa: BLE001
                pass
        return True
