"""TikTok Ads Library Actor. Patterns reused from competitor-ads-monitor:
KV dedupe (only-new), soft-SUCCEEDED status row, advertiser summary rows, charge-limit aware push."""
from __future__ import annotations

import asyncio
import math
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from apify import Actor

from . import creative_center as CC
from . import failsafe
from . import eu_library as EU

STATE_STORE = 'tiktok-ads-library-state'
EV_AD, EV_DET, EV_SUM = 'ad', 'ad-details', 'advertiser-summary'
CC_DETAIL_CONCURRENCY = 4  # uid rotates every 25 requests and on 40100, so a few parallel detail calls are safe
RANGES = {'last7days': 7, 'last30days': 30, 'last90days': 90, 'lastYear': 365}


def _list(v: Any) -> list[str]:
    if isinstance(v, str):
        v = re.split(r'[\n,]', v)
    return list(dict.fromkeys(x.strip() for x in (v or []) if isinstance(x, str) and x.strip()))


def state_key(k: str) -> str:
    return re.sub(r"[^a-zA-Z0-9!\-_.'()]", '-', k.strip())[:200] or 'default'


def window(inp: dict[str, Any]) -> tuple[int, int]:
    end = datetime.now(timezone.utc)
    if inp.get('dateRange') == 'custom' and inp.get('startDate'):
        s = datetime.fromisoformat(inp['startDate'][:10]).replace(tzinfo=timezone.utc)
        e = datetime.fromisoformat(inp['endDate'][:10]).replace(tzinfo=timezone.utc) + timedelta(days=1) if inp.get('endDate') else end
        return int(s.timestamp()), int(e.timestamp())
    return int((end - timedelta(days=RANGES.get(inp.get('dateRange') or 'last30days', 30))).timestamp()), int(end.timestamp())


def status_row(reason: str, hint: str, retry: bool, source: str | None = None) -> dict[str, Any]:
    return {'rowType': 'status', 'source': source, 'reason': reason, 'hint': hint, 'retry': retry,
            'scrapedAt': datetime.now(timezone.utc).isoformat()}


def advertiser_summaries(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per advertiser. Top Ads often has no brand name, so those ads are grouped by landing domain and
    only groups with 2+ ads get a (charged) summary row; ads with neither brand nor domain are not summarised."""
    by: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        key = r.get('advertiserBizId') or r.get('advertiserName')
        grouped = 'advertiser'
        if not key and r.get('source') == 'topAds' and r.get('landingDomain'):
            key, grouped = f"domain:{r['landingDomain']}", 'landingDomain'
        if not key:
            continue
        by[(r['source'], key, grouped)].append(r)
    out = []
    for (src, key, grouped), rs in by.items():
        if src == 'topAds' and len(rs) < 2:
            continue
        fs = [r['firstShown'] for r in rs if r.get('firstShown')]
        ls = [r['lastShown'] for r in rs if r.get('lastShown')]
        out.append({'rowType': 'advertiserSummary', 'source': src, 'groupedBy': grouped,
                    'advertiserName': rs[0].get('advertiserName') or (key[7:] if grouped == 'landingDomain' else None),
                    'advertiserBizId': rs[0].get('advertiserBizId'), 'adCount': len(rs),
                    'newAdCount': sum(1 for r in rs if r.get('isNew')), 'firstShown': min(fs) if fs else None,
                    'lastShown': max(ls) if ls else None, 'countries': sorted({c for r in rs for c in r.get('countries') or []}),
                    'industries': sorted({r['industry'] for r in rs if r.get('industry')}),
                    'landingDomains': sorted({r['landingDomain'] for r in rs if r.get('landingDomain')})})
    return out


class Output:
    def __init__(self, seen: dict[str, str], had_state: bool, only_new: bool):
        self.seen, self.had_state, self.only_new = seen, had_state, only_new
        self.new_state: dict[str, str] = {}
        self.rows: list[dict[str, Any]] = []
        self.cm = Actor.get_charging_manager()
        self.limit_hit = False

    def _price(self, event: str) -> float:
        try:
            info = self.cm.get_pricing_info()
            ev = (getattr(info, 'per_event_prices', None) or {}).get(event)
            return float(ev or 0)
        except Exception:
            return 0.0

    def _remaining(self) -> float | None:
        try:
            info = self.cm.get_pricing_info()
            mx = getattr(info, 'max_total_charge_usd', None)
            if mx is None or math.isinf(float(mx)):
                return None
            return float(mx) - float(self.cm.calculate_total_charged_amount())
        except Exception:
            return None

    def skip(self, row: dict[str, Any]) -> bool:
        key = f"{row['source']}:{row['adId']}"
        known = key in self.seen or key in self.new_state
        row['isNew'] = (key not in self.seen) if self.had_state else True
        self.new_state[key] = row.get('lastShown') or row['scrapedAt']
        return self.only_new and known

    async def push(self, rows: list[dict[str, Any]], event: str = EV_AD, details: bool = False) -> int:
        if not rows:
            return 0
        allowed = self.cm.calculate_max_event_charge_count_within_limit(event)
        if details and allowed is not None:
            # ad + ad-details are charged together; keep both inside the user's max-charge limit
            price_ad = self._price(event)
            price_det = self._price(EV_DET)
            budget = self._remaining()
            if budget is not None and (price_ad + price_det) > 0:
                allowed = min(allowed, int(budget // (price_ad + price_det)))
        if allowed is not None and allowed < len(rows):
            rows, self.limit_hit = rows[:max(0, int(allowed))], True
        if rows:
            await Actor.push_data(rows, charged_event_name=event)
            n_det = sum(1 for r in rows if r.get('detailsFetched')) if details else 0
            if n_det:
                await self.cm.charge(EV_DET, count=n_det)  # only ads whose detail fetch succeeded
            if event == EV_AD:
                self.rows.extend(rows)
        return len(rows)


async def resolve_advertiser(eu: EU.EULibrary, raw: str) -> list[dict[str, str]]:
    """-> [{name, ids}]. adv_biz_ids only filters together with the advertiser's exact name (query_type=2)."""
    a = EU.parse_advertiser(raw)
    if a['name'] and a['ids']:
        return [a]
    if not a['name']:
        return []  # bare id: the API needs the exact name too -> caller emits a status row
    sug = await eu.suggest_advertisers(a['name'])
    want = a['name'].casefold().strip()
    exact = [x for x in sug if (x.get('name') or '').casefold().strip() == want]
    return exact or sug[:1]


DEADLINE: float | None = None  # epoch secs; graceful time budget (set in main)


def _time_left() -> float | None:
    return None if DEADLINE is None else DEADLINE - time.time()


async def run_eu(inp, pool: EU.SessionPool, out, summary, scraped):
    """Ads whose detail fetch hit TikTok's 421 'system busy' are held back and retried once at the end of the run
    (fresh proxy IPs, patient backoff, inside the time budget), then pushed with or without details."""
    pending: dict[str, dict[str, Any]] = {}
    try:
        await _run_eu(inp, pool, out, summary, scraped, pending)
    finally:
        await _flush_deferred(pool, out, summary, pending, inp.get('includeDetails', True))


async def _flush_deferred(pool: EU.SessionPool, out, summary, pending: dict[str, dict[str, Any]], details: bool) -> None:
    if not pending:
        return
    info: dict[str, Any] = {'source': 'euLibrary', 'deferredDetails': len(pending)}
    left = _time_left()
    if details and (left is None or left > 45) and not out.limit_hit:
        await Actor.set_status_message(f'Retrying details for {len(pending)} ads TikTok answered "busy" for')
        try:
            got = await asyncio.wait_for(pool.retry_deferred(deadline=None if DEADLINE is None else DEADLINE - 20),
                                         timeout=None if left is None else max(5.0, left - 15))
        except asyncio.TimeoutError:
            got = {}
        for i, r in pending.items():
            d = got.get(i)
            if isinstance(d, dict):
                r['detailsFetched'] = True
                EU.apply_details(r, d)
    else:
        info['retrySkipped'] = 'time budget' if details else 'details off'
    info['recovered'] = sum(1 for r in pending.values() if r.get('detailsFetched'))
    info['adsOutput'] = await out.push(list(pending.values()), details=details)
    pending.clear()
    summary.append(info)


async def _run_eu(inp, pool: EU.SessionPool, out, summary, scraped, pending: dict[str, dict[str, Any]]):
    eu = pool.sessions[0]  # searches stay on one session/IP; details fan out across the pool
    start, end = window(inp)
    countries = [c.upper() for c in _list(inp.get('countries'))] or ['all']
    jobs: list[tuple[str, str, str]] = [(q, q, '') for q in _list(inp.get('keywords'))]
    for raw in _list(inp.get('advertisers')):
        try:
            found = await resolve_advertiser(eu, raw)
        except Exception as ex:
            # TikTok busy/blocked is not a bad input: say so (retryable) instead of "advertiser not resolved".
            Actor.log.warning(f'advertiser lookup {raw}: {ex}')
            summary.append({'source': 'euLibrary', 'input': raw, 'error': f'advertiser_lookup_failed: {type(ex).__name__}'})
            await Actor.push_data(status_row('eu_library_busy', f'TikTok did not answer the advertiser lookup for "{raw}" '
                                             '(system busy). Retry later or switch proxy group.', True, 'euLibrary'))
            continue
        if not found:
            summary.append({'source': 'euLibrary', 'input': raw, 'error': 'advertiser_not_resolved'})
            await Actor.push_data(status_row('advertiser_not_resolved', 'Pass the advertiser name, "Name|bizId", or the advertiser link '
                                             'from an ad detail page (bare biz ids need the exact name too).', False, 'euLibrary'))
        for a in found:
            jobs.append((raw, a['name'], a['ids']))
    max_per = int(inp.get('maxAdsPerQuery') or 200)
    details = inp.get('includeDetails', True)
    status = 1 if inp.get('onlyActive') else 0
    for label, q, biz in jobs:
        seen: set[str] = set()
        for region in countries:
            if out.limit_hit:
                return
            info: dict[str, Any] = {'source': 'euLibrary', 'input': label, 'region': region}
            left = _time_left()
            if left is not None and left <= 0:
                info['error'] = 'skipped_time_limit'
                summary.append(info)
                await Actor.push_data(status_row('skipped_time_limit', f'Run time budget reached before {label} / {region}: not searched, '
                                                 'not charged. Raise the run timeout or lower maxAdsPerQuery.', True, 'euLibrary'))
                continue
            await Actor.set_status_message(f'Searching {label} / {region} ({len(out.rows)} ads saved so far)')
            if biz:
                info.update(advertiserName=q, advertiserBizId=biz)
            slices: list[dict[str, Any]] = []
            try:
                rows = []
                async for ad in eu.search_sliced(q, region=region, start=start, end=end, max_ads=max_per, seen=seen,
                                                 slices=slices, status=status, adv_biz_ids=biz):
                    rows.append(EU.base_row(ad, label, scraped))
                    tl = _time_left()
                    if tl is not None and tl < 90:
                        info['searchStopped'] = 'time budget'
                        break
                info['adsFound'], info['slices'] = len(rows), len(slices)
                info['serverTotal'] = slices[0].get('total') if slices else None
                rows = [r for r in rows if not out.skip(r)]
                left = _time_left()
                held: list[dict[str, Any]] = []
                if details and rows and (left is None or left > 60):
                    try:
                        got = await asyncio.wait_for(
                            pool.details_many([r['adId'] for r in rows], deadline=None if DEADLINE is None else DEADLINE - 40),
                            timeout=None if left is None else left - 30)
                    except asyncio.TimeoutError:
                        got = {}  # time budget: ads are kept without details; ad-details is not charged for them
                        info['detailsSkipped'] = 'time budget'
                    for r in rows:
                        d = got.get(r['adId'])
                        r['detailsFetched'] = isinstance(d, dict)
                        if isinstance(d, dict):
                            EU.apply_details(r, d)
                        elif r['adId'] in pool.deferred:
                            held.append(r)  # busy: retried at the end of the run
                        else:
                            Actor.log.debug(f'EU details {r["adId"]}: {d}')
                    info['detailsOk'] = sum(1 for r in rows if r.get('detailsFetched'))
                    info['detailsDeferred'] = len(held)
                    held_ids = {id(r) for r in held}
                    rows = [r for r in rows if id(r) not in held_ids]
                    for r in held:
                        pending[r['adId']] = r
                info['adsOutput'] = await out.push(rows, details=details)
            except EU.Captcha as ex:
                info['error'] = f'CAPTCHA: {ex}'
                await Actor.push_data(status_row(
                    'eu_library_captcha',
                    f'TikTok is currently blocking EU Ad Library search with a CAPTCHA (for "{label}" in {region}). '
                    'Switch Source to Top Ads (Creative Center), which still works, or retry the EU source later.',
                    True, 'euLibrary'))
            except EU.Busy as ex:
                info['error'] = str(ex)
                await Actor.push_data(status_row('eu_library_busy', f'TikTok EU Library answered 421 (system busy) for "{label}" in {region}, also after a cooldown and a fresh IP. Other queries are unaffected; retry this one later or switch proxy group.', True, 'euLibrary'))
            except Exception as ex:
                info['error'] = f'{type(ex).__name__}: {ex}'[:300]
                Actor.log.warning(f'EU {label}/{region}: {info["error"]}')
            summary.append(info)


def _as_list(v: Any) -> list[Any]:
    if v in (None, '', []):
        return []
    return list(v) if isinstance(v, (list, tuple)) else [x.strip() for x in str(v).split(',') if x.strip()] if isinstance(v, str) else [v]


async def cc_session(hc, store, proxy_url, force_browser: bool = False) -> 'tuple[CC.TopAds, CC.FilterMap]':
    """Local sign first (free, per-request ts, uid rotation). On 40101 fall back to cached / fresh Playwright headers."""
    ta = CC.TopAds(hc, None, log=Actor.log.info)
    try:
        if force_browser:  # diagnostics only (hidden input _forceBrowserMint)
            raise CC.SignError('forced browser mint')
        fdata = await ta.filters(30)
    except CC.SignError:
        Actor.log.warning('Creative Center rejected the local signature (40101); falling back to a headless-browser mint.')
        signed = await store.get_value('CC_SIGNED_HEADERS')
        ta = CC.TopAds(hc, signed, log=Actor.log.info) if signed else None
        if not ta or ta.expired():
            signed = await CC.mint_headers(proxy_url, log=Actor.log.info)
            await store.set_value('CC_SIGNED_HEADERS', signed)
            ta = CC.TopAds(hc, signed, log=Actor.log.info)
        try:
            fdata = await ta.filters(30)
        except CC.SignError:
            await store.set_value('CC_SIGNED_HEADERS', None)
            signed = await CC.mint_headers(proxy_url, log=Actor.log.info)
            await store.set_value('CC_SIGNED_HEADERS', signed)
            ta = CC.TopAds(hc, signed, log=Actor.log.info)
            fdata = await ta.filters(30)
    await store.set_value('CC_FILTERS', {'fetchedAt': int(time.time()), 'data': fdata})
    return ta, CC.FilterMap(fdata)


async def run_cc(inp, hc, out, summary, scraped, proxy_url, store):
    f = inp.get('topAds') or {}
    try:
        ta, fm = await cc_session(hc, store, proxy_url, bool(inp.get('_forceBrowserMint')))
    except CC.RateLimited:
        await Actor.push_data(status_row('top_ads_rate_limited', 'Creative Center rate-limited every attempt. Retry in a few minutes.', True, 'topAds'))
        summary.append({'source': 'topAds', 'error': 'rate_limited'})
        return
    except CC.Blocked as ex:
        await Actor.push_data(status_row('top_ads_blocked', f'Creative Center blocked the request ({ex}). Retry, or try another proxy group.', True, 'topAds'))
        summary.append({'source': 'topAds', 'error': f'blocked: {ex}'})
        return
    except ImportError:
        await Actor.push_data(status_row('top_ads_sign_failed', 'Local signature rejected and no browser available for the fallback mint. Retry later.', True, 'topAds'))
        summary.append({'source': 'topAds', 'error': 'sign_failed_no_browser'})
        return
    except CC.SignError as ex:
        await Actor.push_data(status_row('top_ads_sign_failed', 'Could not sign Creative Center requests. Retry later.', True, 'topAds'))
        summary.append({'source': 'topAds', 'error': f'sign_failed: {ex}'})
        return
    raw_c = [c.upper() for c in _list(inp.get('countries'))] or ['US']
    countries, bad = [], []
    for c in raw_c:
        if c in ('ALL', '*'):
            countries.append('')
        elif c in fm.countries:
            countries.append(c)
        else:
            bad.append(c)
    if bad:
        await Actor.push_data(status_row('top_ads_unsupported_country', f'Top Ads has no data for {", ".join(bad)}. Supported: {", ".join(sorted(fm.countries))} or ALL.', False, 'topAds'))
    periods = [int(p) for p in _as_list(f.get('period')) if str(p).isdigit() and int(p) in CC.PERIODS] or [30]
    sort = f.get('sortBy') if f.get('sortBy') in CC.ORDERS else 'for_you'
    inds, bad_f = [], []
    for v in _as_list(f.get('industry')):
        i = fm.industry_id(v)
        (inds.append(i) if i else bad_f.append(f'industry {v}'))
    objs = []
    for v in _as_list(f.get('objective')):
        o = fm.objective_id(v)
        (objs.append(o) if o else bad_f.append(f'objective {v}'))
    if bad_f:
        await Actor.push_data(status_row('top_ads_unknown_filter', f'Unknown Top Ads filter(s): {"; ".join(bad_f)}. Use a label from TikTok\'s filter list or a numeric id (full list: key-value store tiktok-ads-library-state, record CC_FILTERS).', False, 'topAds'))
        if (_as_list(f.get('industry')) and not inds) or (_as_list(f.get('objective')) and not objs):
            summary.append({'source': 'topAds', 'error': 'unknown_filter', 'filters': bad_f})
            return
    lang = f.get('adLanguage') if f.get('adLanguage') in fm.languages else None
    do_slice = f.get('slice', True) is not False
    kw_filter = [k.strip('"').casefold() for k in _list(inp.get('keywords'))] if f.get('matchKeywords') else []
    max_ads = int(inp.get('maxAdsPerQuery') or 200)
    details = inp.get('includeDetails', True)
    for c in countries:
        for per in periods:
            for ind in (inds or [None]):
                for obj in (objs or [None]):
                    if out.limit_hit:
                        return
                    info: dict[str, Any] = {'source': 'topAds', 'region': c or 'ALL', 'period': per, 'industry': ind,
                                            'objective': obj, 'signMethod': ta.method}
                    try:
                        got, sinfo = await CC.collect_sliced(ta, fm, country=c, period=per, max_ads=max_ads, industry=ind,
                                                             objective=obj, ad_language=lang, first_order=sort,
                                                             slice_=do_slice, log=Actor.log.info)
                        info.update(sinfo)
                        label = ' / '.join(x for x in [c or 'ALL', f'{per}d', fm.industry_name(str(ind))[0] if ind else '',
                                                       fm.objective[obj]['name'] if obj else ''] if x)
                        rows = [CC.base_row(m, label, c, scraped, fm, per) for m in got.values()]
                        if kw_filter:
                            rows = [r for r in rows if any(k in f"{r.get('adText') or ''} {r.get('advertiserName') or ''}".casefold() for k in kw_filter)]
                        rows = rows[:max_ads]
                        info['adsFound'] = len(rows)
                        if not rows:
                            await Actor.push_data(status_row('top_ads_no_results', f'No Top Ads for {label}'
                                                             + (' matching matchKeywords' if kw_filter else '')
                                                             + '. Try a longer period, a parent industry, or fewer filters.', False, 'topAds'))
                        rows = [r for r in rows if not out.skip(r)]
                        if details:
                            sem = asyncio.Semaphore(CC_DETAIL_CONCURRENCY)

                            async def one(r):
                                async with sem:
                                    try:
                                        CC.apply_detail(r, await ta.detail(r['adId']), fm)
                                        r['detailsFetched'] = True
                                        return 1
                                    except (CC.RateLimited, CC.Blocked, RuntimeError) as ex:
                                        r['detailsFetched'] = False
                                        Actor.log.debug(f'CC detail {r["adId"]}: {ex}')
                                        return 0
                            info['details'] = sum(await asyncio.gather(*(one(r) for r in rows)))
                        info['adsOutput'] = await out.push(rows, details=details)
                    except CC.SignError as ex:
                        info['error'] = str(ex)
                        await store.set_value('CC_SIGNED_HEADERS', None)
                        await Actor.push_data(status_row('top_ads_sign_failed', 'Creative Center signature rejected mid-run. Retry later.', True, 'topAds'))
                        summary.append(info)
                        return
                    except CC.RateLimited as ex:
                        info['error'] = str(ex)
                        await Actor.push_data(status_row('top_ads_rate_limited', f'Rate-limited on {info["region"]}/{per}d; partial results kept.', True, 'topAds'))
                    except CC.Blocked as ex:
                        info['error'] = f'blocked: {ex}'
                        await Actor.push_data(status_row('top_ads_blocked', f'Blocked on {info["region"]}/{per}d ({ex}); partial results kept.', True, 'topAds'))
                    except Exception as ex:
                        info['error'] = f'{type(ex).__name__}: {ex}'[:300]
                    summary.append(info)
    summary.append({'source': 'topAds', 'ccStats': ta.stats, 'signMethod': ta.method})


async def main() -> None:
    async with Actor, failsafe.guard(lambda err: status_row('stopped_early', f'Run stopped early: {err}. Retry or check the input.', True)):
        inp: dict[str, Any] = await Actor.get_input() or {}
        source = inp.get('source') or 'euLibrary'
        global DEADLINE
        t_at = Actor.configuration.timeout_at
        if t_at is not None:
            DEADLINE = t_at.timestamp() - max(45.0, min(240.0, (t_at.timestamp() - time.time()) * 0.1))
        if not _list(inp.get('keywords')) and not _list(inp.get('advertisers')) and source == 'euLibrary':
            await Actor.push_data(status_row('no_input', 'Add at least one keyword or advertiser business ID.', False))
            await Actor.set_status_message('No keywords or advertisers given.', is_terminal=True)
            return
        store = await Actor.open_key_value_store(name=STATE_STORE)
        only_new = bool(inp.get('onlyNewSinceLastRun'))
        skey = state_key(inp.get('monitorKey') or 'default')
        prev = await store.get_value(skey) if only_new else None
        out = Output(dict(prev or {}), prev is not None, only_new)
        scraped = datetime.now(timezone.utc).isoformat()
        summary: list[dict[str, Any]] = []
        pcfg = await Actor.create_proxy_configuration(actor_proxy_input=inp.get('proxyConfiguration')) if inp.get('proxyConfiguration') else None
        # one EU session per proxy IP (sticky session id). Without a proxy there is only one IP -> one session.
        n_sess = max(1, min(int(inp.get('detailSessions') or 7), 8)) if pcfg else 1
        purls = [await pcfg.new_url(session_id=f'tt{i}_{int(time.time())}') for i in range(n_sess)] if pcfg else [None]
        purl = purls[0]
        timeout = httpx.Timeout(40, connect=20)
        clients = [httpx.AsyncClient(timeout=timeout, proxy=u) for u in purls]
        hc = clients[0]
        rot = {'n': n_sess}

        async def new_client() -> httpx.AsyncClient:
            # a new sticky proxy session id = a new IP for a session TikTok keeps answering 421 on
            rot['n'] += 1
            c = httpx.AsyncClient(timeout=timeout, proxy=await pcfg.new_url(session_id=f"tt{rot['n']}_{int(time.time())}"))
            clients.append(c)
            return c

        pool = EU.SessionPool([EU.EULibrary(c, log=Actor.log.info, factory=new_client if pcfg else None) for c in clients])
        try:
            if source in ('euLibrary', 'both'):
                await run_eu(inp, pool, out, summary, scraped)
            if source in ('topAds', 'both'):
                try:
                    await run_cc(inp, hc, out, summary, scraped, purl, store)
                except Exception as ex:
                    summary.append({'source': 'topAds', 'error': f'{type(ex).__name__}: {ex}'[:300]})
                    await Actor.push_data(status_row('top_ads_failed', 'Creative Center step failed unexpectedly; see SUMMARY. Retry later.', True, 'topAds'))
        finally:
            for c in clients:
                try:
                    await c.aclose()
                except Exception:  # noqa: BLE001
                    pass
        summary.append({'euSessions': [{'mints': e.mints, 'rotations': e.rotations, 'stats': e.stats} for e in pool.sessions],
                        'detailRetry': pool.stats})
        if inp.get('outputAdvertiserSummary', True) and out.rows:
            await out.push(advertiser_summaries(out.rows), event=EV_SUM)
        if only_new:
            merged = {**out.seen, **out.new_state}
            if len(merged) > 200_000:
                merged = dict(sorted(merged.items(), key=lambda kv: kv[1] or '', reverse=True)[:200_000])
            await store.set_value(skey, merged)
        await Actor.set_value('SUMMARY', {'totalOutput': len(out.rows), 'inputs': summary})
        n_ads = sum(1 for r in out.rows if r.get('rowType', 'ad') == 'ad')
        no_det = sum(1 for r in out.rows if r.get('source') == 'euLibrary' and r.get('detailsFetched') is False)
        busy = sum(1 for s in summary if 'error' in s and '421' in str(s.get('error')))
        msg = f'Saved {n_ads} ads.'
        if no_det:
            msg += f' {no_det} saved without details (TikTok busy; not charged for details).'
        captcha = sum(1 for s in summary if str(s.get('error') or '').startswith('CAPTCHA'))
        if busy:
            msg += f' {busy} queries skipped: TikTok busy (421); see the eu_library_busy rows.'
        if captcha:
            msg += f' {captcha} EU queries skipped: TikTok is blocking EU Ad Library search with a CAPTCHA; switch Source to Top Ads or retry later.'
        if out.limit_hit:
            msg += ' Stopped early: max charge reached.'
        if not out.rows and captcha:
            msg = 'No ads saved: TikTok is currently blocking EU Ad Library search with a CAPTCHA. Switch Source to Top Ads, or retry later.'
        elif not out.rows and any('error' in s for s in summary):
            await Actor.push_data(status_row('no_results_errors', 'All queries failed; see SUMMARY.', True))
            msg = 'No ads saved: every query failed (see SUMMARY and the status rows). Retry later.'
        elif not out.rows:
            await Actor.push_data(status_row('no_ads_found', 'No ads matched these keywords/advertisers, countries and dates. Try a wider date range or more countries.', False))
            msg = 'No ads found for this input (free status row saved). Try a wider date range or more countries.'

        await Actor.set_status_message(msg, is_terminal=True)
