"""TikTok EU Ad Library client (library.tiktok.com). Plain HTTP, verified from datacenter IPs (day 0 + day 1).

Session = GET /api/v1/support-regions (-> config_str, sent as X-CCL-STR) + GET /api/v1/location (REQUIRED,
otherwise POST /search returns 421 "system busy"). A new location call can invalidate older tokens on the
same IP, so: one session per proxy IP; on 421 re-mint both and retry.

Day-1 findings baked in here:
- The "~50 ads per query cap" from day 0 is NOT a hard cap. The search backend is flaky: it often returns a
  short page (0-7 ads) with has_more=false, or HTTP 500, mid-pagination. Retrying the SAME page (same offset +
  search_id) with a short backoff continues pagination (300 ads / 25 pages for "nike" DE in one query).
- Deep pages drift (relevance cursor), so ~30-40% duplicates -> dedupe on ad id and stop a slice when pages stop
  yielding new ids. When one slice is exhausted we auto-slice: order flips, then date-window halving, then
  per-country (when region = all).
- Advertiser filter: adv_biz_ids only filters with query_type="2" AND query=<exact advertiser name> (what the
  UI sends after picking a suggestion). Names/ids come from POST /api/v1/suggestion {suggest_type:"2"}.
- Exact phrase ("...") is sent as search_clause {search_terms:[...], search_type:1} with query omitted (UI).
"""
from __future__ import annotations

import asyncio
import random
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable
from urllib.parse import parse_qs, urlparse

import httpx

BASE = 'https://library.tiktok.com'
UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
PAGE = 12            # server caps limit at 12
ORDERS = ('last_shown_date,desc', 'impression,desc', 'impression,asc')
EU_REGIONS = ['AT', 'BE', 'BG', 'CH', 'CY', 'CZ', 'DE', 'DK', 'EE', 'ES', 'FI', 'FR', 'GB', 'GR', 'HR', 'HU', 'IE',
              'IS', 'IT', 'LI', 'LT', 'LU', 'LV', 'MT', 'NL', 'NO', 'PL', 'PT', 'RO', 'SE', 'SI', 'SK', 'TR']
SHORT_PAGE_RETRIES = 3   # retries of the same page when the backend returns a short / empty page
STALE_PAGES = 3          # stop a slice after this many consecutive pages without a new ad id
MIN_WINDOW = 2 * 86400   # do not halve date windows below 2 days
MAX_SLICES = 80          # hard ceiling on slice runs per input (cost guard)
REMINT_AFTER_421 = 1     # a token that got 421 stays refused (measured: same-token retries fail), so re-mint at once
ROTATE_AFTER_421 = 2     # consecutive 421s on one session before it moves to a new proxy IP
DETAIL_FIRST_TRIES = 2   # first pass: fail fast and defer the ad instead of burning time on a busy session
DETAIL_RETRY_TRIES = 4   # deferred pass at the end of the run
COOLDOWN_S = 12.0        # searches only: one wait-out of a 421 streak before giving up
COOLDOWN_TRIES = 2


def backoff(i: int, base: float = 1.0, cap: float = 8.0) -> float:
    """Exponential backoff with full jitter: random in [0.5, 1.5) x min(cap, base * 2**i)."""
    return min(cap, base * (2 ** i)) * (0.5 + random.random())


class Busy(Exception):
    """421 system busy: session token not accepted even after re-minting."""


class BadResponse(ValueError):
    """The EU Library answered 200 with a body that is not JSON."""


class Captcha(BadResponse):
    """TikTok challenged the request with a CAPTCHA (bdturing-verify)."""


class EULibrary:
    """One session (token) bound to one HTTP client / proxy IP."""

    def __init__(self, client: httpx.AsyncClient, log: Callable[[str], Any] = print, page_delay: float = 0.4,
                 factory: Callable[[], Any] | None = None):
        self.c, self.log, self.page_delay = client, log, page_delay
        self.factory = factory          # async () -> new httpx client on a new proxy IP (rotation); None = no rotation
        self.rotations = 0
        self._busy_streak = 0
        self.token: str | None = None
        self.regions: list[str] = []
        self.mints = 0
        self.stats: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def _stat(self, k: str) -> None:
        self.stats[k] = self.stats.get(k, 0) + 1

    def _h(self, json_body: bool = False) -> dict[str, str]:
        h = {'User-Agent': UA, 'Accept': 'application/json, text/plain, */*', 'Origin': BASE, 'Referer': f'{BASE}/ads'}
        if self.token:
            h['X-CCL-STR'] = self.token
        if json_body:
            h['Content-Type'] = 'application/json'
        return h

    async def mint(self, stale: str | None = None) -> None:
        async with self._lock:
            if self.token and self.token != stale:
                return  # another coroutine already re-minted while we waited
            r = await self.c.get(f'{BASE}/api/v1/support-regions', params={'lang': 'en-US'}, headers=self._h())
            self._stat(f'mint_{r.status_code}')
            j = r.json()
            self.token = j.get('config_str')
            self.regions = [x.get('code') if isinstance(x, dict) else x for x in j.get('regions') or []]
            await self.c.get(f'{BASE}/api/v1/location', headers=self._h())  # required before /search
            self.mints += 1
            if not self.token:
                raise RuntimeError(f'support-regions returned no config_str (code={j.get("code")})')
            await asyncio.sleep(0.8)  # first /search right after location often 500s

    async def rotate(self, stale_client) -> None:
        """Move this session to a new proxy IP (new client + new token). Once per stale client."""
        async with self._lock:
            if self.c is not stale_client or self.factory is None:
                return
            try:
                new = await self.factory()
            except Exception as ex:  # noqa: BLE001
                self._stat('rotate_failed')
                self.log(f'EU session rotation failed: {type(ex).__name__}')
                return
            old, self.c, self.token = self.c, new, None
            self.rotations += 1
            self._busy_streak = 0
            self._stat('rotated')
        try:
            await old.aclose()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _json_code(r) -> Any:
        """The body's 'code', or None if the body is not valid JSON (TikTok sometimes sends HTML with a JSON header)."""
        try:
            j = r.json()
        except ValueError:
            return None
        return j.get('code') if isinstance(j, dict) else None

    async def _cooldown(self) -> None:
        """One wait-out of a 421 streak: TikTok throttles an IP for several seconds, so pause, then use a fresh IP/token."""
        self._stat('cooldown_421')
        self.log(f'EU Library busy (421) on every try: cooling down about {COOLDOWN_S:.0f}s, then retrying from a fresh IP')
        await asyncio.sleep(COOLDOWN_S * (0.75 + random.random() / 2))
        if self.factory is not None:
            await self.rotate(self.c)
        else:
            await self.mint(stale=self.token)

    async def _call(self, fn, retries: int = 4, cooldown: bool = False):
        """retries normal attempts. With cooldown (searches, suggestions), a run of 421s that uses up all retries gets one
        cooldown + fresh IP and COOLDOWN_TRIES more attempts before Busy is raised."""
        last = ''
        budget, cooled, n = retries, False, 0
        while n < budget:
            if n == retries and last == '421' and not cooled:
                cooled = True
                await self._cooldown()
            k = min(n, 3)
            n += 1
            if not self.token:
                await self.mint()
            used, client = self.token, self.c
            try:
                r = await fn()
            except httpx.TransportError as ex:
                self._stat('transport_error')
                last = f'{type(ex).__name__}'
                await asyncio.sleep(backoff(k, 1.5))
                continue
            self._stat(f'http_{r.status_code}')
            is_json = r.headers.get('content-type', '').startswith('application/json')
            if r.status_code == 421 or (is_json and self._json_code(r) == 421):
                last = '421'
                self._busy_streak += 1
                if cooldown and n == retries and not cooled:
                    budget = retries + COOLDOWN_TRIES  # the cooldown itself is the wait; skip the backoff sleep
                    continue
                await asyncio.sleep(backoff(k))
                if self._busy_streak >= ROTATE_AFTER_421 and self.factory is not None:
                    await self.rotate(client)  # this IP looks throttled: new IP, new token
                elif self._busy_streak >= REMINT_AFTER_421:
                    await self.mint(stale=used)  # re-mint once per stale token (not once per in-flight request)
                else:
                    self._stat('retry_same_token')
                continue
            if r.status_code >= 500 or r.status_code == 429:
                last = str(r.status_code)
                await asyncio.sleep(backoff(k))
                continue
            r.raise_for_status()
            captcha = bool(r.headers.get('bdturing-verify') or r.headers.get('x-vc-bdturing-parameters'))
            try:
                j = r.json()
            except ValueError:
                # a 200 with a non-JSON body is a block, interstitial or CAPTCHA: one retry from a fresh IP, then fail fast
                # (raised as ValueError, not RuntimeError, so the page loop does not multiply the retries)
                if captcha:
                    self._stat('captcha')
                    if last == 'captcha':
                        raise Captcha('TikTok is currently blocking EU Ad Library search with a CAPTCHA')
                    last = 'captcha'
                else:
                    self._stat('invalid_json')
                    if last == 'invalid_json':
                        raise BadResponse('EU Library returned a non-JSON page twice (blocked IP or interstitial)')
                    last = 'invalid_json'
                if self.factory is not None:
                    await self.rotate(client)
                else:
                    await self.mint(stale=used)
                continue
            if captcha and not (isinstance(j, dict) and (j.get('data') or j.get('code') in (0, '0'))):
                self._stat('captcha')
                if last == 'captcha':
                    raise Captcha('TikTok is currently blocking EU Ad Library search with a CAPTCHA')
                last = 'captcha'
                if self.factory is not None:
                    await self.rotate(client)
                else:
                    await self.mint(stale=used)
                continue
            self._busy_streak = 0
            return j
        if last == 'captcha':
            raise Captcha('TikTok is currently blocking EU Ad Library search with a CAPTCHA')
        if last == '421':
            raise Busy(f'EU Library answered 421 (system busy) {n} times' + (' including after a cooldown and a fresh IP' if cooled else ''))
        raise RuntimeError(f'EU Library request failed after {n} tries (last: {last})')

    async def suggest_advertisers(self, name: str, limit: int = 20) -> list[dict[str, str]]:
        """[{name, ids}] advertiser suggestions (what the UI dropdown shows)."""
        out: list[dict[str, str]] = []
        for a in range(3):  # backend is flaky like /search: an empty list is retried
            j = await self._call(lambda: self.c.post(f'{BASE}/api/v1/suggestion', json={'query': name, 'limit': limit, 'suggest_type': '2'},
                                                     headers=self._h(True)), cooldown=True)
            out = [x for x in ((j.get('data') or {}).get('adv_names') or []) if x.get('ids')]
            self._stat(f'suggest_{"ok" if out else "empty"}')
            if out:
                break
            await asyncio.sleep(1.5 * (a + 1))
        return out

    async def search_page(self, query: str, *, region: str = 'all', start: int, end: int, offset: int, search_id: str = '',
                          adv_biz_ids: str = '', order: str = 'last_shown_date,desc', status: int = 0) -> dict[str, Any]:
        body: dict[str, Any] = {'query': query, 'query_type': '1' if query else '', 'adv_biz_ids': adv_biz_ids, 'order': order,
                                'offset': offset, 'search_id': search_id, 'limit': PAGE, 'ad_type': 0, 'ad_status': status,
                                'ages': ['all'], 'ad_reach': ['all'], 'gender': 'ALL'}
        if adv_biz_ids:
            body['query_type'] = '2'  # advertiser mode: query must be the advertiser's exact name
        elif len(query) > 2 and query[0] == '"' and query[-1] == '"':
            body.pop('query')
            body['search_clause'] = {'search_terms': [query[1:-1]], 'search_type': 1}
        params = {'region': region, 'type': 1, 'start_time': start, 'end_time': end}
        return await self._call(lambda: self.c.post(f'{BASE}/api/v1/search', params=params, json=body, headers=self._h(True)), cooldown=True)

    async def search(self, query: str, *, region: str, start: int, end: int, max_ads: int, seen: set[str] | None = None,
                     **kw) -> AsyncIterator[dict[str, Any]]:
        """Yields NEW raw ads (not in `seen`) for ONE slice. Retries short pages; stops on stale pages."""
        seen = seen if seen is not None else set()
        sid, n, offset, stale = '', 0, 0, 0
        self.last_total = None
        while n < max_ads:
            j: dict[str, Any] = {}
            for a in range(SHORT_PAGE_RETRIES + 1):
                try:
                    j = await self.search_page(query, region=region, start=start, end=end, offset=offset, search_id=sid, **kw)
                except RuntimeError:
                    j = {}
                d = j.get('data') or []
                if len(d) >= PAGE or (d and j.get('has_more')):
                    break
                if a < SHORT_PAGE_RETRIES:
                    self._stat('short_page_retry')
                    await asyncio.sleep(1.2 * (a + 1))
            d = j.get('data') or []
            if self.last_total is None:
                self.last_total = j.get('total')
            new = 0
            for ad in d:
                i = str(ad.get('id'))
                if i in seen:
                    continue
                seen.add(i)
                new += 1
                yield ad
                n += 1
                if n >= max_ads:
                    return
            stale = stale + 1 if new == 0 else 0
            if not d or stale >= STALE_PAGES or (len(d) < PAGE and not j.get('has_more')):
                return
            sid, offset = j.get('search_id') or sid, offset + 1
            await asyncio.sleep(self.page_delay)

    async def search_sliced(self, query: str, *, region: str, start: int, end: int, max_ads: int,
                            seen: set[str] | None = None, slices: list | None = None, **kw) -> AsyncIterator[dict[str, Any]]:
        """Auto-slicing past the per-query ceiling: base slice, then order flips, then date halving, then countries.
        `slices` (optional list) receives one dict per slice run for reporting."""
        seen = seen if seen is not None else set()
        n = 0
        plan: list[tuple[str, int, int, str]] = [(region, start, end, o) for o in ORDERS]
        windows = [(start, end)]
        done: set[tuple] = set()
        base_total: int | None = None
        while plan and n < max_ads and len(done) < MAX_SLICES:
            reg, s, e, order = plan.pop(0)
            if (reg, s, e, order) in done:
                continue
            done.add((reg, s, e, order))
            got = 0
            async for ad in self.search(query, region=reg, start=s, end=e, max_ads=max_ads - n, seen=seen, order=order, **kw):
                got += 1
                n += 1
                yield ad
            if slices is not None:
                slices.append({'region': reg, 'start': s, 'end': e, 'order': order, 'newAds': got, 'total': self.last_total})
            if base_total is None and isinstance(self.last_total, int):
                base_total = self.last_total
            if base_total is not None and n >= base_total:
                return  # everything the server reports for the base query is collected; slicing cannot add more
            if plan or n >= max_ads:
                continue
            # base + order flips exhausted -> halve date windows (newest first), then split countries
            nxt = []
            for ws, we in windows:
                if we - ws >= 2 * MIN_WINDOW:
                    mid = (ws + we) // 2
                    nxt += [(mid, we), (ws, mid)]
            if nxt:
                windows = nxt
                plan = [(region, ws, we, 'last_shown_date,desc') for ws, we in windows]
            elif region == 'all':
                region = '_split'
                plan = [(r, start, end, o) for r in (self.regions or EU_REGIONS) for o in ORDERS[:2]]

    async def details(self, ad_id: str, retries: int = 4) -> dict[str, Any]:
        j = await self._call(lambda: self.c.get(f'{BASE}/api/v1/items/{ad_id}/details', params={'lang': 'en-US'}, headers=self._h()),
                             retries=retries)
        return j.get('data') or {}


class SessionPool:
    """Pool of EULibrary sessions, one per proxy IP. Detail fetches use one worker per session (one request in
    flight per IP: a re-mint on an IP invalidates other tokens on it). The search session is left out of the
    detail pool when there are others. Ads whose details hit 421 are deferred and retried at the end of the run."""

    def __init__(self, sessions: list[EULibrary]):
        self.sessions = sessions
        self._i = 0
        self.deferred: set[str] = set()
        self.stats = {'detailOk': 0, 'detailDeferred': 0, 'retryOk': 0, 'retryFailed': 0}

    def next(self) -> EULibrary:
        s = self.sessions[self._i % len(self.sessions)]
        self._i += 1
        return s

    def detail_sessions(self) -> list[EULibrary]:
        return self.sessions[1:] if len(self.sessions) > 1 else self.sessions

    async def details_many(self, ad_ids: list[str], per_session: int = 1, tries: int = DETAIL_FIRST_TRIES,
                           deadline: float | None = None, pace: float = 0.25) -> dict[str, dict[str, Any] | Exception]:
        """Fetch details with a shared work queue. On a busy/failed ad the session cools down (backoff with jitter)
        and the ad is recorded in `deferred`. Stops taking new ads at `deadline` (epoch secs)."""
        import time as _t
        q: asyncio.Queue[str] = asyncio.Queue()
        for i in dict.fromkeys(ad_ids):
            q.put_nowait(i)
        out: dict[str, Any] = {}

        async def worker(s: EULibrary):
            fails = 0
            while True:
                if deadline is not None and _t.time() >= deadline:
                    return
                try:
                    i = q.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    out[i] = await s.details(i, retries=tries)
                    self.deferred.discard(i)
                    fails = 0
                    await asyncio.sleep(pace * (0.5 + random.random()))
                except Exception as ex:  # noqa: BLE001
                    out[i] = ex
                    self.deferred.add(i)
                    fails += 1
                    await asyncio.sleep(backoff(fails, 1.0, 10.0))  # lower this session's rate while TikTok is busy

        await asyncio.gather(*[worker(s) for s in self.detail_sessions() for _ in range(max(1, per_session))])
        return out

    async def retry_deferred(self, deadline: float | None = None) -> dict[str, dict[str, Any] | Exception]:
        """End-of-run pass over deferred ads with fresh IPs and more patient retries."""
        ids = list(self.deferred)
        if not ids:
            return {}
        for s in self.detail_sessions():
            if s.factory is not None:
                await s.rotate(s.c)
        await asyncio.sleep(2.0)
        got = await self.details_many(ids, tries=DETAIL_RETRY_TRIES, deadline=deadline, pace=0.6)
        ok = sum(1 for v in got.values() if isinstance(v, dict))
        self.stats['retryOk'] += ok
        self.stats['retryFailed'] += len(ids) - ok
        return got


def parse_advertiser(v: str) -> dict[str, str]:
    """Accepts: library URL (/ads?adv_name=..&adv_biz_ids=..), 'Name|123', bare numeric biz id, or a name."""
    v = v.strip()
    if v.startswith('http'):
        q = parse_qs(urlparse(v).query)
        return {'name': (q.get('adv_name') or [''])[0], 'ids': (q.get('adv_biz_ids') or [''])[0]}
    if '|' in v:
        a, b = v.rsplit('|', 1)
        return {'name': a.strip(), 'ids': b.strip()}
    if v.isdigit() and len(v) >= 15:
        return {'name': '', 'ids': v}
    return {'name': v, 'ids': ''}


def _iso_ms(v: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(v) / 1000, timezone.utc).isoformat().replace('+00:00', 'Z')
    except (TypeError, ValueError):
        return None


def base_row(ad: dict[str, Any], query: str, scraped: str) -> dict[str, Any]:
    fs, ls = ad.get('first_shown_date'), ad.get('last_shown_date')
    vids = ad.get('videos') or []
    days = int((int(ls) - int(fs)) / 86_400_000) + 1 if fs and ls else None
    return {'rowType': 'ad', 'source': 'euLibrary', 'adId': str(ad.get('id')), 'advertiserName': ad.get('name'),
            'advertiserBizId': None, 'adText': ad.get('title'), 'videoUrl': (vids[0] or {}).get('video_url') if vids else None,
            'coverImageUrl': (vids[0] or {}).get('cover_img') if vids else (ad.get('image_urls') or [None])[0],
            'landingUrl': None, 'landingDomain': None, 'firstShown': _iso_ms(fs), 'lastShown': _iso_ms(ls), 'daysActive': days,
            'isActive': None, 'countries': [], 'reachTotal': ad.get('estimated_audience'), 'reachByCountry': None,
            'targeting': None, 'ctr': None, 'likes': None, 'industry': ad.get('subject'), 'objective': None,
            'adLibraryUrl': f'{BASE}/ads/detail/?ad_id={ad.get("id")}', 'sourceInput': query, 'scrapedAt': scraped}


def apply_details(row: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    ad, adv, tgt = d.get('ad') or {}, d.get('advertiser') or {}, d.get('targeting') or {}
    url = ad.get('external_url')
    row.update({'landingUrl': url or row['landingUrl'], 'landingDomain': urlparse(url).netloc.removeprefix('www.') if url else None,
                'callToAction': ad.get('call_to_action'), 'objective': ad.get('advertising_objective'),
                'advertiserBizId': adv.get('adv_biz_ids') or row['advertiserBizId'],
                'advertiserRegistryLocation': adv.get('registry_location'),
                'tiktokUsername': (adv.get('tt_user') or {}).get('username')})
    loc = tgt.get('location') or {}
    by = {x.get('region'): x.get('impressions') for x in loc.get('data') or [] if x.get('region')}
    if by:
        row['countries'], row['reachByCountry'] = sorted(by), by
    if loc.get('total_impressions'):
        row['reachTotal'] = loc.get('total_impressions')
    row['targeting'] = {k: v for k, v in tgt.items() if k != 'location'} or None
    return row
