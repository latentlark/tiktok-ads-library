import json, pathlib, re
from src import main as M

ROOT = pathlib.Path(__file__).resolve().parents[1]
PRICING = json.loads((ROOT / 'pricing.json').read_text())


def test_event_keys_match_pricing():
    assert {M.EV_AD, M.EV_DET, M.EV_SUM} | {'apify-actor-start'} == set(PRICING)


def test_readme_pricing_matches():
    readme = (ROOT / 'README.md').read_text()
    for ev, tiers in PRICING.items():
        assert f'`{ev}`' in readme
        for v in tiers.values():
            assert f'${v:g}' in readme or f'${v}' in readme, (ev, v)
    for s in ('## Quick start', '## FAQ', '## Pricing', 'More from LatentLark', 'competitor-ads-monitor', 'sheets-export',
              'google-local-services-ads', '421', 'Top Ads brand is often empty', '20 ads per'):
        assert s in readme, s
    assert not re.search(r'[\w.+-]+@(gmail|yahoo|outlook|hotmail)\.', readme)
    assert 'Draft' not in readme and 'day 0' not in readme.lower()


def test_example_inputs_valid():
    schema = json.loads((ROOT / '.actor/input_schema.json').read_text())['properties']
    for p in sorted((ROOT / 'examples').glob('*.json')):
        j = json.loads(p.read_text())
        ex = j.get('input', j)
        assert set(ex) <= set(schema), (p.name, set(ex) - set(schema))
        assert ex.get('maxAdsPerQuery', 200) <= 200
    store = json.loads((ROOT / 'examples/store-example.json').read_text())
    assert store['maxAdsPerQuery'] <= 10 and 'helloWorld' not in store


def test_summary_grouping():
    rows = [
        {'source': 'euLibrary', 'advertiserName': 'A', 'advertiserBizId': '1', 'isNew': True, 'countries': ['DE']},
        {'source': 'euLibrary', 'advertiserName': 'A', 'advertiserBizId': '1', 'isNew': False, 'countries': ['FR']},
        {'source': 'topAds', 'advertiserName': None, 'landingDomain': 'x.com', 'countries': ['US']},
        {'source': 'topAds', 'advertiserName': None, 'landingDomain': 'x.com', 'countries': ['GB']},
        {'source': 'topAds', 'advertiserName': None, 'landingDomain': 'solo.com'},
        {'source': 'topAds', 'advertiserName': None, 'landingDomain': None},
    ]
    out = M.advertiser_summaries(rows)
    by = {(o['source'], o['advertiserName']): o for o in out}
    assert len(out) == 2
    assert by[('euLibrary', 'A')]['adCount'] == 2 and by[('euLibrary', 'A')]['newAdCount'] == 1
    assert by[('topAds', 'x.com')]['groupedBy'] == 'landingDomain' and by[('topAds', 'x.com')]['countries'] == ['GB', 'US']
