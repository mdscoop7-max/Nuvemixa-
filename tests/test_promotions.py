from datetime import timedelta
import json
import pytest
import app
import nv_promotions as rules
import nv_promotions_web as web
from test_extra_producten import local_db, administrator
from test_system_check import CSRF_TOKEN


def fields(kind='offers'):
    values = {'revision': '0', 'op': 'publish', 'enabled': '1', 'placement': 'all', '_csrf_token': CSRF_TOKEN}
    for i, row in enumerate(rules.defaults(kind)['rows']):
        for key, value in row.items():
            if key not in {'products', 'categories'}:
                values[f'r{i}_{key}'] = value if isinstance(value,list) else str(value)
        values[f'r{i}_amount'] = '40' if i == 0 else '0'
        values[f'r{i}_start'] = (rules.now() - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')
        values[f'r{i}_end'] = (rules.now() + timedelta(days=2)).strftime('%Y-%m-%dT%H:%M')
    values.update(r0_enabled='1', r0_categories=['gadgets'])
    return values


def test_save_publish_disable_conflict_and_public_allowlist(administrator, local_db):
    data = fields()
    data['op'] = 'save'
    assert administrator.post('/admin/nv/promotions/offers', data=data).status_code == 303
    assert app.app.test_client().get('/api/public/promotions').json['offers'] == []
    data.update(op='publish', revision='1', r0_notes='PRIVATE-NOTE', r0_commission='PRIVATE-COMMISSION')
    assert administrator.post('/admin/nv/promotions/offers', data=data).status_code == 303
    public = app.app.test_client().get('/api/public/promotions')
    assert public.headers['Cache-Control'] == 'no-store'
    row = public.json['offers'][0]
    assert row['offer_text'] == '−40%' and row['amount'] == 4000
    assert not {'notes', 'commission', 'affiliate', 'website', 'partnership'} & row.keys()
    assert administrator.post('/admin/nv/promotions/offers', data=data).status_code == 409
    assert administrator.post('/admin/nv/promotions/offers', data=dict(revision='2', op='disable', _csrf_token=CSRF_TOKEN)).status_code == 303
    assert app.app.test_client().get('/api/public/promotions').json['offers'] == []


@pytest.mark.parametrize('change', [dict(r0_link='//evil.example'), dict(r0_link='/%2fevil.example'),
                                  dict(r0_amount='NaN'), dict(r0_amount='101'), dict(r0_end='2020-01-01T00:00'),
                                  dict(r0_categories=['unknown']), dict(r0_products=['/made-up']),
                                  dict(r0_background='red;position:fixed'), dict(r1_position='0')])
def test_invalid_publication_is_atomic(administrator, local_db, change):
    assert administrator.post('/admin/nv/promotions/offers', data={**fields(), **change}).status_code == 422
    assert web.read('offers')['revision'] == 0


def test_admin_csrf_preview_and_existing_menus(administrator, local_db):
    assert app.app.test_client().post('/admin/nv/promotions/offers', data=fields()).status_code in {302, 303, 403}
    assert administrator.post('/admin/nv/promotions/offers', data={'op': 'disable', 'revision': '0'}).status_code == 403
    page = administrator.get('/dashboard?section=extra-producten&view=offers')
    assert page.status_code == 200
    assert 'Tijdelijke aanbiedingen' in page.text and 'Geselecteerde producten' in page.text
    with app.app.test_request_context('/'):
        product = next(iter(app.catalog_items()))
    assert product['product_url'] in page.text
    sponsor = administrator.get('/dashboard?section=sponsor')
    assert sponsor.status_code == 200
    for label in ['Google Ads', 'Marketing', 'Google Shopping', 'RankFix', 'SEO &amp; GEO', 'Sponsor', 'Interne notities']:
        assert label in sponsor.text
    preview = administrator.post('/admin/nv/promotions/offers', data={**fields(), 'op': 'preview'})
    assert preview.status_code == 200 and web.read('offers')['revision'] == 0


def test_sponsors_fixed_four_confirmed_assets_required(administrator, local_db):
    data = fields('sponsors')
    data.update(r0_categories=[], r0_website='https://nordvpn.com/')
    assert administrator.post('/admin/nv/promotions/sponsors', data=data).status_code == 422
    for i in range(4):
        data.update({f'r{i}_enabled': '1', f'r{i}_website': 'https://example.com/partner',
                     f'r{i}_logo': 'https://example.com/logo.png', f'r{i}_image': 'https://example.com/banner.webp',
                     f'r{i}_partnership': 'Bevestigd', f'r{i}_notes': 'SECRET', f'r{i}_commission': 'SECRET'})
    assert administrator.post('/admin/nv/promotions/sponsors', data=data).status_code == 303
    feed = app.app.test_client().get('/api/public/promotions').json
    assert [r['name'] for r in feed['sponsors']] == list(rules.PARTNERS)
    assert 'SECRET' not in json.dumps(feed)
    assert len(web.read('sponsors')['draft']['rows']) == 24
    assert all(not r['enabled'] and not r['name'] for r in web.read('sponsors')['draft']['rows'][4:])
    # Existing catalogue data remains the sole storage; no schema or auth changes.
    data.update(revision='1', mode_gadgets='own', **{'products_gadgets':'1', 'r4_name':'Zelf gekozen digitale dienst',
                'r4_title':'Mijn dienst', 'r4_enabled':'1', 'r4_website':'https://example.com/custom',
                'r4_logo':'https://example.com/logo.png', 'r4_image':'https://example.com/scene.webp', 'r4_partnership':'Bevestigd'})
    data['locations'] = ['home', 'gadgets', 'product']
    assert administrator.post('/admin/nv/promotions/sponsors', data=data).status_code == 303
    groups = app.app.test_client().get('/api/public/promotions').json['sponsor_groups']
    assert groups['gadgets']['mode']=='own' and groups['gadgets']['include_products']
    assert groups['gadgets']['rows'][0]['name']=='Zelf gekozen digitale dienst'
    assert len(groups['general']['rows'])==4


def test_link_checker_never_connects_to_internal_host(monkeypatch):
    import socket
    import nv_sponsor_link
    calls=[]
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**k:[(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1',443))])
    monkeypatch.setattr(socket,'create_connection',lambda *a,**k:calls.append(a))
    assert 'niet bevestigd' in nv_sponsor_link.check('https://internal.example/path')
    assert not calls


def test_per_card_draft_and_preview_do_not_publish(administrator, local_db):
    data=fields()
    data.update(op='save-row:0',r0_title='Aangepast',r1_title='Niet opslaan')
    assert administrator.post('/admin/nv/promotions/offers',data=data).status_code==303
    saved=web.read('offers')
    assert saved['draft']['rows'][0]['title']=='Aangepast'
    assert saved['draft']['rows'][1]['title']=='Tijdelijke Aanbieding' and saved['live'] is None
    data.update(op='preview-row:0',revision='1')
    response=administrator.post('/admin/nv/promotions/offers',data=data)
    assert response.status_code==200 and 'Aangepast' in response.text and 'Niet opslaan' not in response.text


def test_full_multipart_form_and_anonymous_limits(administrator, local_db):
    import io
    data=fields('sponsors')
    data.update(op='save',r0_enabled='0')
    # The browser posts all 24 cards, including empty file inputs, as multipart.
    for i in range(24):
        data[f'r{i}_image_file']=(io.BytesIO(b''),'')
        data[f'r{i}_logo_file']=(io.BytesIO(b''),'')
    response=administrator.post('/admin/nv/promotions/sponsors',data=data,content_type='multipart/form-data')
    assert response.status_code==303, response.text
    assert web.read('sponsors')['revision']==1
    anonymous=app.app.test_client()
    response=anonymous.post('/admin/nv/promotions/sponsors',data={'large':'x'*70000})
    assert response.status_code==413


def rule(kind='percent', amount=4000):
    return dict(enabled=True, start=(rules.now()-timedelta(days=1)).isoformat(), end=(rules.now()+timedelta(days=1)).isoformat(),
                kind=kind, amount=amount, categories=['gadgets'], products=[])


def test_integer_math_best_offer_scope_and_expiry():
    p = dict(price=80, regular_price=100, category_slug='gadgets', product_url='/gadgets/example')
    result = rules.price_product(p, [rule(), rule('percent', 1000)])
    assert result['price'] == 60                 # 40% of regular 100; no 40% on existing 80.
    assert rules.price_product({**p, 'category_slug':'beauty-care'}, [rule()])['price'] == 80
    line = dict(result, unit_cents=6000, qty=3)
    assert rules.line_discount(line) == 0        # Unit discount is not taken a second time.
    bogo = rule('bogo', 0)
    assert rules.discounted_total(bogo, 999, 5) == 2997
    assert rules.discounted_total(rule('three_two', 0), 999, 7) == 4995
    assert rules.discounted_total(rule('fixed', 250), 999, 3) == 2247
    assert rules.discounted_total(rule('price', 500), 999, 3) == 1500
    bogo['end'] = rules.now().isoformat()
    assert not rules.active(bogo)
    assert rules.price_product(p, [bogo])['price'] == 80
    assert rules.status(rule(), False) == 'Concept'
    with pytest.raises(ValueError):
        rules.stamp('2026-10-25T02:30')
