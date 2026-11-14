import asyncio, json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from src import creative_center as CC

FM = CC.FilterMap(json.loads((pathlib.Path(__file__).parent / 'fixtures/cc_filters.json').read_text())['data'])


def test_local_sign_shape_and_determinism():
    a = CC.local_sign('00000000-0000-0000-0000-000000000000', 1700000000)
    assert len(a) == 16 and all(c in '0123456789abcdef' for c in a)
    assert a == CC.local_sign('00000000-0000-0000-0000-000000000000', '1700000000')
    assert a != CC.local_sign('00000000-0000-0000-0000-000000000000', 1700000001)
    h = CC.mint_local('u', 5)
    assert h['timestamp'] == '5' and h['anonymous-user-id'] == 'u' and h['_method'] == 'local'


def test_filter_map():
    assert len(FM.top) == 21 and len(FM.objective) == 8 and 'US' in FM.countries
    assert FM.industry_id('Beauty & Personal Care') == 14000000000  # top-level wins over the child of the same name
    assert FM.industry_id('23122000000') == 23122000000
    assert FM.industry_id('label_23122000000') == 23122000000
    assert FM.industry_id('nonsense') is None
    assert FM.objective_id('Conversions') == 3 and FM.objective_id('campaign_objective_traffic') == 1 and FM.objective_id('3') == 3
    assert FM.objective_id('lead generation') == 8
    assert FM.industry_name('label_23122000000')[0] == 'Beauty & Personal Care'
    assert FM.objective_name('campaign_objective_conversion') == 'Conversions'
    assert FM.industry_name('label_14108000000') == ('Beauty & Personal Care', 'Beauty & Personal Care')
    assert FM.objective_name('campaign_objective_app_promotion') == 'App Promotion'


class FakeTA:
    """Pool of ads tagged by (industry leaf, objective); each query returns <=20 by an order-dependent ranking."""
    def __init__(self, pool):
        self.pool, self.calls = pool, 0

    async def list_page(self, *, country, period, order_by, industry=None, objective=None, ad_language=None):
        self.calls += 1
        def match(a):
            ok = True
            if industry:
                ok &= a['ind'] == industry or FM.industry[a['ind']]['parent'] == industry
            if objective:
                ok &= a['obj'] == objective
            return ok
        ms = [a for a in self.pool if match(a)]
        k = CC.ORDERS.index(order_by)
        ms = sorted(ms, key=lambda a: hash((a['id'], k)))
        return [{'id': a['id']} for a in ms[:20]], len(ms)


def test_slicer_covers_pool_past_20():
    kids = [i for p in FM.top for i in FM.children.get(p, [])][:40]
    pool = [{'id': f'a{i}', 'ind': kids[i % len(kids)], 'obj': list(FM.objective)[i % 8]} for i in range(300)]
    ta = FakeTA(pool)
    got, info = asyncio.run(CC.collect_sliced(ta, FM, country='US', period=30, max_ads=1000))
    assert len(got) == 300, info
    assert info['calls'] < 200


def test_slicer_respects_max_ads_and_no_slice():
    pool = [{'id': f'a{i}', 'ind': FM.top[0], 'obj': 1} for i in range(100)]
    got, info = asyncio.run(CC.collect_sliced(FakeTA(pool), FM, country='US', period=30, max_ads=1000, slice_=False))
    assert len(got) == 20 and info['calls'] == 1
    got, _ = asyncio.run(CC.collect_sliced(FakeTA(pool), FM, country='US', period=30, max_ads=30))
    assert 20 <= len(got) <= 60


def test_base_row_and_detail():
    m = {'id': 7, 'ad_title': 't', 'brand_name': '', 'industry_key': 'label_23122000000', 'objective_key': 'campaign_objective_conversion',
         'video_info': {'video_url': {'720p': 'v'}, 'cover': 'c', 'duration': 3}}
    r = CC.base_row(m, 'US / 30d', 'US', 'now', FM, 30)
    assert r['industry'] == 'Beauty & Personal Care' and r['objective'] == 'Conversions' and r['advertiserName'] is None
    CC.apply_detail(r, {'landing_page': 'https://www.x.com/a?b', 'country_code': ['US', 'JP'], 'objectives': [{'label': 'campaign_objective_traffic', 'value': 1}]}, FM)
    assert r['landingDomain'] == 'x.com' and r['countries'] == ['US', 'JP'] and r['objectives'] == ['Traffic']


def test_pw_proxy_split():
    from src.creative_center import _pw_proxy
    assert _pw_proxy(None) is None
    r = _pw_proxy('http://u%2Cx:dummy@host.example:8000')
    assert r['server'] == 'http://host.example:8000' and r['username'] == 'u,x' and 'password' in r
