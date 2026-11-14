"""TikTok Creative Center Top Ads client (ads.tiktok.com/creative_radar_api).

Auth headers: user-sign + timestamp + anonymous-user-id (+ lang). Day-2 findings:
- user-sign = 16-hex XOR fold of md5(f"{SECRET}-{uid}-{ts}") (hi nibble i XOR nibble i+16). Verified byte-equal against
  a sign captured from the real page in headless Chromium, and accepted live -> minted locally, no browser.
- Validity: the server accepts |now - timestamp| <= ~3600 s (past and future; 7200 s and 86400 s are rejected 40101).
  Because local minting is free, we sign every request with a fresh ts. Browser-minted headers (fallback) are cached
  in KV and reused for HEADERS_TTL s.
- Rate limit: code 40100 "too many requests" after ~30 requests / ~40 s per anonymous-user-id. A new uid works
  immediately (same IP) -> rotate uid every ROTATE_EVERY requests and on 40100.
- Anonymous cap: limit<=20 (limit 50 -> 40000), page>=2 returns 0 -> 20 ads per filter combination; pagination.total_count
  is the real pool size, used to decide when to slice. keyword= returns 0 anonymously.
- order_by valid: for_you, ctr, like, impression, play_6s_rate, cvr (engagement/comment/share -> 40000).
- Filters (/filters): country (28 ids), industry (258, 21 top-level with parent_id 0; parent ids also filter their
  children), objective (8 numeric ids), ad_language (16), period (7/30/180). country_code='' = all countries.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from typing import Any, Callable

import httpx

API = 'https://ads.tiktok.com/creative_radar_api/v1/top_ads/v2'
PAGE_URL = 'https://ads.tiktok.com/business/creativecenter/inspiration/topads/pc/en?period=30&region=US'
UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
SIGN_KEYS = ('user-sign', 'timestamp', 'anonymous-user-id', 'web-id')
SECRET = 'A7B&9z#1G6$2K@8M!3'
SERVER_WINDOW = 3600     # measured: ts accepted within ~±3600 s of server time
HEADERS_TTL = 3300       # reuse window for browser-minted (cached) headers, with margin
ROTATE_EVERY = 25        # requests per anonymous-user-id before rotating (40100 after ~30)
ORDERS = ('for_you', 'ctr', 'like', 'impression', 'play_6s_rate', 'cvr')
PERIODS = (7, 30, 180)
PAGE_CAP = 20


class SignError(PermissionError):
    """40101: signature rejected."""


class RateLimited(RuntimeError):
    """40100 persisted after retries."""


class Blocked(RuntimeError):
    """HTTP 403/5xx or non-JSON response (IP block / WAF)."""


def local_sign(uid: str, ts: int | str) -> str:
    d = hashlib.md5(f'{SECRET}-{uid}-{ts}'.encode()).hexdigest()
    return ''.join(format(int(d[i], 16) ^ int(d[i + 16], 16), 'x') for i in range(16))


def mint_local(uid: str | None = None, ts: int | None = None) -> dict[str, str]:
    uid = uid or str(uuid.uuid4())
    ts = int(ts if ts is not None else time.time())
    return {'user-sign': local_sign(uid, ts), 'timestamp': str(ts), 'anonymous-user-id': uid,
            '_mintedAt': str(ts), '_method': 'local'}


def _pw_proxy(proxy_url: str | None) -> dict[str, str] | None:
    """Chromium ignores user:pass inside the proxy server URL, so split credentials out for Playwright."""
    if not proxy_url:
        return None
    from urllib.parse import unquote, urlsplit
    u = urlsplit(proxy_url)
    pw = {'server': f'{u.scheme or "http"}://{u.hostname}:{u.port}' if u.port else f'{u.scheme or "http"}://{u.hostname}'}
    if u.username:
        pw['username'] = unquote(u.username)
    if u.password:
        pw['password'] = unquote(u.password)
    return pw


async def _mint_once(p, proxy_url: str | None) -> dict[str, str]:
    got: dict[str, str] = {}
    b = await p.chromium.launch(headless=True, args=['--no-sandbox'], proxy=_pw_proxy(proxy_url))
    try:
        ctx = await b.new_context(locale='en-US', user_agent=UA)
        pg = await ctx.new_page()
        # Images/media/fonts are irrelevant to signing and slow down proxied loads.
        await pg.route('**/*', lambda route: route.abort() if route.request.resource_type in ('image', 'media', 'font')
                       else route.continue_())

        def on_req(req):
            if 'creative_radar_api' in req.url and req.headers.get('user-sign') and not got:
                got.update({k: req.headers[k] for k in SIGN_KEYS if req.headers.get(k) is not None})
        pg.on('request', on_req)
        try:
            await pg.goto(PAGE_URL, wait_until='commit', timeout=45_000)
        except Exception:  # noqa: BLE001 - a signed XHR may still have fired; checked below
            pass
        for _ in range(60):
            if got:
                break
            await pg.wait_for_timeout(500)
    finally:
        await b.close()
    return got


async def mint_headers(proxy_url: str | None = None, log: Callable[[str], Any] = print) -> dict[str, str]:
    """Fallback: load the Top Ads page in headless Chromium and capture the first signed request.
    Tries via the proxy first, then direct. Any browser failure surfaces as SignError (soft status row)."""
    from playwright.async_api import async_playwright
    got: dict[str, str] = {}
    async with async_playwright() as p:
        for label, px in (('proxy', proxy_url), ('direct', None)) if proxy_url else (('direct', None),):
            t0 = time.time()
            try:
                got = await _mint_once(p, px)
            except Exception as e:  # noqa: BLE001
                log(f'Playwright mint ({label}) failed: {type(e).__name__}')
                got = {}
            if got:
                log(f'Creative Center headers minted via Playwright ({label}, {time.time() - t0:.1f}s)')
                break
    if not got:
        raise SignError('Creative Center did not issue a signed request (no user-sign captured)')
    got['_mintedAt'] = got.get('timestamp') or str(int(time.time()))
    got['_method'] = 'playwright'
    return got


class TopAds:
    """signed=None -> local signing (fresh ts per request, uid rotation). signed=dict -> replay cached browser headers."""

    def __init__(self, client: httpx.AsyncClient, signed: dict[str, str] | None = None,
                 log: Callable[[str], Any] = print, pace: float = 0.15):
        self.c, self.signed, self.log, self.pace = client, signed, log, pace
        self.uid = str(uuid.uuid4())
        self.n = 0
        self.stats: dict[str, int] = {'requests': 0, 'ok': 0, 'rl40100': 0, 'sign40101': 0, 'rotations': 0, 'http_err': 0}

    @property
    def method(self) -> str:
        return (self.signed or {}).get('_method', 'local') if self.signed else 'local'

    def _rotate(self) -> None:
        self.uid = str(uuid.uuid4())
        self.stats['rotations'] += 1

    def _h(self) -> dict[str, str]:
        if self.signed:
            h = {k: v for k, v in self.signed.items() if not k.startswith('_')}
        else:
            h = {k: v for k, v in mint_local(self.uid).items() if not k.startswith('_')}
        h.update({'User-Agent': UA, 'lang': 'en', 'Accept': 'application/json',
                  'Referer': 'https://ads.tiktok.com/business/creativecenter/'})
        return h

    def expired(self) -> bool:
        return bool(self.signed) and time.time() - int(self.signed.get('_mintedAt', 0)) > HEADERS_TTL

    async def _get(self, path: str, **params) -> dict[str, Any]:
        last = None
        for attempt in range(5):
            self.n += 1
            if not self.signed and self.n % ROTATE_EVERY == 0:
                self._rotate()
            self.stats['requests'] += 1
            try:
                r = await self.c.get(f'{API}/{path}', params=params, headers=self._h())
            except httpx.HTTPError as ex:
                self.stats['http_err'] += 1
                last = Blocked(f'{type(ex).__name__}: {ex}'[:200])
                await asyncio.sleep(1 + attempt)
                continue
            if r.status_code in (403, 429) or r.status_code >= 500:
                self.stats['http_err'] += 1
                last = Blocked(f'HTTP {r.status_code}')
                await asyncio.sleep(2 + 2 * attempt)
                continue
            try:
                j = r.json()
            except ValueError:
                self.stats['http_err'] += 1
                last = Blocked(f'non-JSON response (HTTP {r.status_code})')
                await asyncio.sleep(2)
                continue
            code = j.get('code')
            if code == 40100:
                self.stats['rl40100'] += 1
                last = RateLimited('Creative Center rate limit (40100 too many requests)')
                if self.signed:
                    await asyncio.sleep(15)  # cached browser uid cannot be rotated
                else:
                    self._rotate()
                    await asyncio.sleep(0.5)
                continue
            if code == 40101:
                self.stats['sign40101'] += 1
                raise SignError('Creative Center signature rejected (40101)')
            if code not in (0, None):
                raise RuntimeError(f'Creative Center {path}: code={code} {j.get("msg")}')
            self.stats['ok'] += 1
            if self.pace:
                await asyncio.sleep(self.pace)
            return j.get('data') or {}
        raise last or RuntimeError('Creative Center: retries exhausted')

    async def filters(self, period: int = 30) -> dict[str, Any]:
        return await self._get('filters', period=period)

    async def list_page(self, *, country: str = 'US', period: int = 30, order_by: str = 'for_you',
                        industry: Any = None, objective: Any = None, ad_language: str | None = None,
                        keyword: str | None = None) -> tuple[list[dict[str, Any]], int]:
        p: dict[str, Any] = {'period': period, 'page': 1, 'limit': PAGE_CAP, 'order_by': order_by, 'country_code': country}
        if industry:
            p['industry'] = industry
        if objective:
            p['objective'] = objective
        if ad_language:
            p['ad_language'] = ad_language
        if keyword:
            p['keyword'] = keyword
        d = await self._get('list', **p)
        ms = d.get('materials') or []
        total = int((d.get('pagination') or {}).get('total_count') or 0)
        return ms, max(total, len(ms))

    async def list(self, **kw) -> list[dict[str, Any]]:
        return (await self.list_page(**kw))[0]

    async def detail(self, material_id: str) -> dict[str, Any]:
        return await self._get('detail', material_id=material_id)


class FilterMap:
    """Labels <-> ids from /top_ads/v2/filters."""

    def __init__(self, data: dict[str, Any]):
        self.raw = data
        self.industry = {int(i['id']): {'name': i.get('value'), 'parent': int(i.get('parent_id') or 0)}
                         for i in data.get('industry') or []}
        self.top = [i for i, v in self.industry.items() if not v['parent']]
        self.children: dict[int, list[int]] = {}
        for i, v in self.industry.items():
            if v['parent']:
                self.children.setdefault(v['parent'], []).append(i)
        self.objective = {int(o['id']): {'name': o.get('value'), 'label': o.get('label')} for o in data.get('objective') or []}
        self.obj_by_label = {v['label']: k for k, v in self.objective.items()}
        self.countries = {c['id']: c.get('value') for c in data.get('country') or []}
        self.languages = [l['id'] for l in data.get('ad_language') or []]

    @staticmethod
    def _norm(s: str) -> str:
        return ''.join(ch for ch in s.casefold() if ch.isalnum())

    def industry_id(self, v: Any) -> int | None:
        if v in (None, ''):
            return None
        s = str(v).strip()
        if s.isdigit():
            return int(s) if int(s) in self.industry else None
        s = s.removeprefix('label_')
        if s.isdigit():
            return int(s) if int(s) in self.industry else None
        n = self._norm(s)
        hits = [i for i, x in self.industry.items() if self._norm(x['name'] or '') == n]
        return sorted(hits, key=lambda i: self.industry[i]['parent'])[0] if hits else None  # prefer top-level on clash

    def objective_id(self, v: Any) -> int | None:
        if v in (None, ''):
            return None
        s = str(v).strip()
        if s.isdigit():
            return int(s) if int(s) in self.objective else None
        if s in self.obj_by_label:
            return self.obj_by_label[s]
        n = self._norm(s)
        for i, x in self.objective.items():
            if self._norm(x['name'] or '') == n or self._norm(x['label'] or '') == n or self._norm(x['label'] or '').endswith(n):
                return i
        return None

    def industry_name(self, key: str | None) -> tuple[str | None, str | None]:
        """industry_key 'label_23110000000' -> (name, parent name)."""
        if not key:
            return None, None
        s = str(key).removeprefix('label_')
        if not s.isdigit():
            return key, None
        if int(s) not in self.industry:  # legacy leaf ids missing from /filters (e.g. 14108000000) -> top-level by prefix
            top = self.industry.get(int(s[:2] + '0' * (len(s) - 2)))
            return (top['name'], top['name']) if top else (key, None)
        x = self.industry[int(s)]
        return x['name'], (self.industry.get(x['parent']) or {}).get('name')

    def objective_name(self, key: str | None) -> str | None:
        i = self.obj_by_label.get(key or '')
        name = self.objective[i]['name'] if i else key
        return (name or '').removeprefix('campaign_objective_').replace('_', ' ').title() if name and name.startswith('campaign_objective_') else name


async def collect_sliced(ta: TopAds, fm: FilterMap, *, country: str, period: int, max_ads: int,
                         industry: int | None = None, objective: int | None = None, ad_language: str | None = None,
                         first_order: str = 'for_you', slice_: bool = True, max_calls: int = 150,
                         log: Callable[[str], Any] = print) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Union of top-20 pages across order_by x industry tree (x objective) until total_count is covered.
    Returns ({id: material}, info)."""
    got: dict[str, dict[str, Any]] = {}
    orders = [first_order] + [o for o in ORDERS if o != first_order]
    calls = 0
    info: dict[str, Any] = {'slices': 0}

    async def page(ind, obj, order):
        nonlocal calls
        calls += 1
        ms, total = await ta.list_page(country=country, period=period, order_by=order, industry=ind,
                                       objective=obj, ad_language=ad_language)
        for m in ms:
            got.setdefault(str(m.get('id')), m)
        return {str(m.get('id')) for m in ms}, total

    async def node(ind, obj) -> None:
        if len(got) >= max_ads or calls >= max_calls:
            return
        info['slices'] += 1
        ids, total = await page(ind, obj, orders[0])
        if total <= PAGE_CAP or not slice_:
            return
        # sort-order flips first (cheap; also catches ads tagged at the parent-industry level), then split
        can_split = (ind is None and bool(fm.top)) or (ind in fm.children) or obj is None
        for o in orders[1:]:
            if len(ids) >= total or len(got) >= max_ads or calls >= max_calls:
                break
            if can_split and total > 3 * PAGE_CAP and o not in orders[:2]:
                break  # big pool: one flip then split (sort flips plateau ~3x20)
            more, _ = await page(ind, obj, o)
            ids |= more
        if len(ids) >= total or not can_split:
            return
        if ind is None:
            subs = [(i, obj) for i in fm.top]
        elif ind in fm.children:
            subs = [(i, obj) for i in fm.children[ind]]
        else:
            subs = [(ind, o) for o in fm.objective]
        for si, so in subs:
            await node(si, so)

    await node(industry, objective)
    info.update({'calls': calls, 'unique': len(got), 'capped': calls >= max_calls})
    return got, info


def base_row(m: dict[str, Any], query: str, country: str, scraped: str, fm: FilterMap | None = None,
             period: int | None = None) -> dict[str, Any]:
    vi = m.get('video_info') or {}
    vu = vi.get('video_url') or {}
    ind, ind_parent = fm.industry_name(m.get('industry_key')) if fm else (m.get('industry_key'), None)
    return {'rowType': 'ad', 'source': 'topAds', 'adId': str(m.get('id')), 'advertiserName': m.get('brand_name') or None,
            'advertiserBizId': None, 'adText': m.get('ad_title'),
            'videoUrl': vu.get('720p') or vu.get('1080p') or next(iter(vu.values()), None), 'coverImageUrl': vi.get('cover'),
            'landingUrl': None, 'landingDomain': None, 'firstShown': None, 'lastShown': None, 'daysActive': None,
            'isActive': None, 'countries': [country] if country else [], 'reachTotal': None, 'reachByCountry': None,
            'targeting': None, 'ctr': m.get('ctr'), 'likes': m.get('like'), 'industry': ind, 'industryParent': ind_parent,
            'industryKey': m.get('industry_key'),
            'objective': fm.objective_name(m.get('objective_key')) if fm else m.get('objective_key'),
            'costLevel': m.get('cost'), 'isSearchAd': m.get('is_search'), 'videoDurationSec': vi.get('duration'),
            'topAdsPeriodDays': period, 'topAdsUrl': f'https://ads.tiktok.com/business/creativecenter/topads/{m.get("id")}/pc/en',
            'sourceInput': query, 'scrapedAt': scraped}


def apply_detail(r: dict[str, Any], d: dict[str, Any], fm: FilterMap | None = None) -> None:
    from urllib.parse import urlparse
    lp = d.get('landing_page') or None
    r['landingUrl'] = lp
    r['landingDomain'] = (urlparse(lp).hostname or '').removeprefix('www.') or None if lp else None
    r['countries'] = d.get('country_code') or r['countries']
    r['keywords'] = d.get('keyword_list')
    r['comments'] = d.get('comment')
    r['shares'] = d.get('share')
    r['objectives'] = [fm.objective_name(o.get('label')) if fm else o.get('label') for o in d.get('objectives') or []]
    r['highlightText'] = d.get('highlight_text') or None
    r['adSource'] = d.get('source')
    r['patternLabels'] = d.get('pattern_label') or []
