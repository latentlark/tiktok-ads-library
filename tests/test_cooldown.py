"""421 handling on searches: one cooldown + fresh session before Busy; non-JSON bodies never crash _call."""
import asyncio

import httpx
import pytest

from src import eu_library as EU


class Lib(EU.EULibrary):
    async def mint(self, stale=None):
        self.mints += 1
        self.token = f't{self.mints}'


def _resp(code=200, body=b'{"code":0,"data":{}}', ctype='application/json', extra=None):
    h = {'content-type': ctype}
    if extra:
        h.update(extra)
    return httpx.Response(code, content=body, headers=h, request=httpx.Request('GET', 'https://x'))


def _lib(seq):
    lib = Lib(None, log=lambda *_: None)
    it = iter(seq)

    async def fn():
        return next(it)
    return lib, fn


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(EU, 'COOLDOWN_S', 0.0)
    monkeypatch.setattr(EU, 'backoff', lambda *a, **k: 0.0)


def test_search_recovers_after_cooldown():
    lib, fn = _lib([_resp(421)] * 4 + [_resp()])
    j = asyncio.run(lib._call(fn, cooldown=True))
    assert j['code'] == 0 and lib.stats.get('cooldown_421') == 1


def test_search_gives_up_with_clear_busy():
    lib, fn = _lib([_resp(421)] * 6)
    with pytest.raises(EU.Busy, match='after a cooldown'):
        asyncio.run(lib._call(fn, cooldown=True))


def test_details_no_cooldown():
    lib, fn = _lib([_resp(421)] * 2)
    with pytest.raises(EU.Busy):
        asyncio.run(lib._call(fn, retries=2))
    assert 'cooldown_421' not in lib.stats


def test_html_with_json_header_does_not_crash():
    lib, fn = _lib([_resp(200, b'<html>busy</html>'), _resp()])
    assert asyncio.run(lib._call(fn))['code'] == 0
    assert lib.stats.get('invalid_json') == 1


def test_body_code_421_counts_as_busy():
    lib, fn = _lib([_resp(200, b'{"code":421}'), _resp()])
    assert asyncio.run(lib._call(fn))['code'] == 0


def test_repeated_html_fails_fast():
    lib, fn = _lib([_resp(200, b'<html>busy</html>')] * 4)
    with pytest.raises(EU.BadResponse):
        asyncio.run(lib._call(fn))
    assert lib.stats.get('invalid_json') == 2


def test_captcha_header_fails_fast():
    lib, fn = _lib([_resp(200, b'', extra={'bdturing-verify': '{"code":"10000","type":"verify"}'})] * 4)
    with pytest.raises(EU.Captcha, match='CAPTCHA'):
        asyncio.run(lib._call(fn))
    assert lib.stats.get('captcha') == 2


def test_captcha_recovers_after_one_fresh_ip():
    lib, fn = _lib([
        _resp(200, b'', extra={'bdturing-verify': '{"code":"10000"}'}),
        _resp(),
    ])
    assert asyncio.run(lib._call(fn))['code'] == 0
    assert lib.stats.get('captcha') == 1
