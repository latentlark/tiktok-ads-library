import asyncio
from src import eu_library as EU


def test_parse_advertiser():
    assert EU.parse_advertiser('https://library.tiktok.com/ads?adv_name=Nike%2C%20Inc.&region=all&query_type=2&adv_biz_ids=6876449221579375362') == {'name': 'Nike, Inc.', 'ids': '6876449221579375362'}
    assert EU.parse_advertiser('Nike, Inc.|6876449221579375362') == {'name': 'Nike, Inc.', 'ids': '6876449221579375362'}
    assert EU.parse_advertiser('6876449221579375362') == {'name': '', 'ids': '6876449221579375362'}
    assert EU.parse_advertiser('nike') == {'name': 'nike', 'ids': ''}


class Fake(EU.EULibrary):
    """Server with a hard per-slice ceiling of 24 ads, distinct ads per (order, window)."""
    def __init__(self):
        super().__init__(None, page_delay=0)
        self.bodies = []

    async def search_page(self, query, *, region='all', start, end, offset, search_id='', adv_biz_ids='', order='', status=0):
        self.bodies.append((region, start, end, order, offset))
        if offset >= 2:
            return {'data': [], 'has_more': False, 'total': 5000}
        key = f'{region}-{start}-{end}-{order}'
        return {'data': [{'id': f'{key}-{offset}-{i}'} for i in range(12)], 'has_more': offset < 1, 'total': 5000, 'search_id': 'x'}


def test_slicing_goes_past_ceiling(monkeypatch):
    async def nosleep(*a, **k): return None
    monkeypatch.setattr(EU.asyncio, 'sleep', nosleep)
    f = Fake()
    async def go():
        return [a async for a in f.search_sliced('nike', region='DE', start=0, end=30 * 86400, max_ads=150)]
    ads = asyncio.run(go())
    assert len(ads) == 150 and len({a['id'] for a in ads}) == 150
    orders = {b[3] for b in f.bodies}
    assert set(EU.ORDERS) <= orders                    # order flips used
    assert any(b[2] - b[1] < 30 * 86400 for b in f.bodies)  # date halving used


def test_body_modes():
    sent = {}
    class C:
        async def post(self, url, params=None, json=None, headers=None):
            sent.update(json)
            class R:
                status_code = 200
                headers = {'content-type': 'application/json'}
                def json(self): return {'code': 0, 'data': []}
                def raise_for_status(self): pass
            return R()
    eu = EU.EULibrary(C()); eu.token = 't'
    asyncio.run(eu.search_page('Nike, Inc.', start=0, end=1, offset=0, adv_biz_ids='123'))
    assert sent['query_type'] == '2' and sent['query'] == 'Nike, Inc.' and sent['adv_biz_ids'] == '123'
    sent.clear(); asyncio.run(eu.search_page('"nike"', start=0, end=1, offset=0))
    assert 'query' not in sent and sent['search_clause'] == {'search_terms': ['nike'], 'search_type': 1}
