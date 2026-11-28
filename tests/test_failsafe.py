"""Regression guard: an unexpected exception must end the run cleanly with a non-empty dataset.

Run: python -m pytest tests/test_failsafe.py  (uses local Apify storage in a temp dir; no network, no token)."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = r'''
import asyncio
from apify import Actor
from src import failsafe

async def main():
    async with Actor, failsafe.guard():
        await Actor.push_data([]) if False else None
        raise RuntimeError("boom token=SECRET123 https://user:pw@proxy.example:8000")

asyncio.run(main())
'''

SCRIPT_PARTIAL = r'''
import asyncio
from apify import Actor
from src import failsafe

async def main():
    async with Actor, failsafe.guard():
        await Actor.push_data({"rowType": "provider", "name": "kept"})
        raise ValueError("late failure")

asyncio.run(main())
'''


def _run(script: str) -> tuple[int, list[dict]]:
    with tempfile.TemporaryDirectory() as d:
        env = {k: v for k, v in os.environ.items() if not k.startswith('APIFY_TOKEN')}
        env.update({'CRAWLEE_STORAGE_DIR': d, 'APIFY_LOCAL_STORAGE_DIR': d})
        p = subprocess.run([sys.executable, '-c', script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        rows = []
        dsdir = Path(d) / 'datasets' / 'default'
        for f in sorted(dsdir.glob('0*.json')) if dsdir.exists() else []:
            rows.append(json.loads(f.read_text()))
        return p.returncode, rows


def test_exception_ends_clean_with_status_row():
    code, rows = _run(SCRIPT)
    assert code == 0, 'run must not exit with an error code'
    assert len(rows) == 1
    blob = json.dumps(rows)
    assert 'boom' in blob and 'SECRET123' not in blob and ':pw@' not in blob


def test_exception_after_rows_keeps_rows_and_adds_nothing():
    code, rows = _run(SCRIPT_PARTIAL)
    assert code == 0
    assert [r.get('name') for r in rows] == ['kept']
