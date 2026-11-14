from src import creative_center as CC
from src import eu_library as EU
from src.main import advertiser_summaries

EU_AD = {'id': 1789, 'name': 'Nike', 'first_shown_date': 1727740800000, 'last_shown_date': 1729987200000,
         'videos': [{'video_url': 'https://v/1.mp4', 'cover_img': 'https://c/1.jpg'}], 'estimated_audience': '200K-300K',
         'title': 'Just do it', 'subject': 'Apparel & Accessories'}
EU_DET = {'ad': {'external_url': 'https://www.nike.com/de/x', 'call_to_action': 'Shop now', 'advertising_objective': 'Traffic'},
          'advertiser': {'adv_biz_ids': '7000', 'registry_location': 'NL', 'tt_user': {'username': 'nike'}},
          'targeting': {'location': {'total_impressions': '1M', 'data': [{'region': 'DE', 'impressions': '600K'}, {'region': 'FR', 'impressions': '400K'}]},
                        'age': {'18-24': True}}}
CC_M = {'id': '7300', 'brand_name': 'Acme', 'ad_title': 'Hi', 'ctr': 0.12, 'like': 50, 'industry_key': 'label_x',
        'objective_key': 'campaign_objective_conversion', 'video_info': {'cover': 'c', 'duration': 10, 'video_url': {'720p': 'u'}}}


def test_eu_row():
    r = EU.apply_details(EU.base_row(EU_AD, 'nike', 't'), EU_DET)
    assert r['adId'] == '1789' and r['daysActive'] == 27 and r['landingDomain'] == 'nike.com'
    assert r['countries'] == ['DE', 'FR'] and r['advertiserBizId'] == '7000' and r['targeting'] == {'age': {'18-24': True}}


def test_cc_row_and_summary():
    r = CC.base_row(CC_M, '', 'US', 't')
    assert r['videoUrl'] == 'u' and r['ctr'] == 0.12
    s = advertiser_summaries([r, dict(r, adId='2')])
    assert s[0]['adCount'] == 2 and s[0]['rowType'] == 'advertiserSummary'
