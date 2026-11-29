import json
import time

import pytest
from werkzeug.datastructures import MultiDict

import app as dashboard
import nv_business as business
import nv_finance as finance
import nv_orders as core
import nv_orders_store as store
import nv_webshop_sync as sync
from test_orders_returns import orders_db, make_order  # noqa: F401
from test_system_check import administrator, CSRF_TOKEN  # noqa: F401
from test_nv_2fa_postgres import databases  # noqa: F401


def test_navigation_has_eight_groups_and_no_duplicate_primary_sections(administrator):
    page = administrator.get('/dashboard').get_data(as_text=True)
    assert page.count('class="nv-main-link') == 8
    assert 'https://nuvemixa.alwaysdata.net/' in page
    assert 'https://nuvemixa.onrender.com/' not in page
    for section, query, group, label in [
        ('administratie', {'tab':'btw'}, 'financien', 'Btw & OSS/IOSS'),
        ('sponsor', {}, 'vindbaarheid', 'Sponsor'),
        ('extra-producten', {'view':'offers'}, 'winkel', 'Aanbiedingen'),
        ('calculator', {}, 'financien', 'Prijs- en margecalculator'),
        ('dashboard', {'view':'activiteiten'}, 'dashboard', 'Recente activiteiten')]:
        with dashboard.app.test_request_context():
            nav = business.navigation(section, MultiDict(query), True)
            assert nav['current']['key'] == group
            assert [i['label'] for i in nav['current']['items'] if i.get('active')] == [label]


def test_every_navigation_destination_renders(administrator):
    with dashboard.app.test_request_context():
        links = business.navigation('dashboard', {}, True)['groups']
    for group in links:
        for entry in group['items']:
            response = administrator.get(entry['href'])
            assert response.status_code == 200, entry['href']
            assert b'aria-label="Hoofdnavigatie"' in response.data
            assert group['label'] in response.get_data(as_text=True)


def test_overview_excludes_test_orders_and_does_not_fake_finance(administrator):
    with store.connect() as db:
        core.create_test_order(db, 'fixture')
    result = business.overview()
    assert result['finance'] is None
    assert result['recent_orders'] == []
    assert next(m for m in result['metrics'] if m['label'] == 'Bestellingen')['value'] == 0
    make_order()
    assert business.overview()['recent_orders'][0]['order_number'] == 'NV-10025'


def test_profile_requires_owner_csrf_and_safe_existing_logo(administrator, monkeypatch):
    form = dict(name='Voorbeeldbedrijf', color='#234abc', logo='/static/logo.svg', email='office@example.invalid')
    assert administrator.post('/admin/business/profile', data=form).status_code == 403
    assert dashboard.app.test_client().post('/admin/business/profile', data=dict(form,_csrf_token=CSRF_TOKEN)).status_code == 403
    for logo in ('https://external.invalid/logo.svg', '/static/../../app.py', '/static/missing.png'):
        administrator.post('/admin/business/profile', data=dict(form,logo=logo,_csrf_token=CSRF_TOKEN))
        assert business.branding()['name'] == 'NUVEMIXA'
    assert administrator.post('/admin/business/profile', data=dict(form,_csrf_token=CSRF_TOKEN)).status_code == 303
    assert business.branding()['name'] == 'Voorbeeldbedrijf'
    assert b'Voorbeeldbedrijf' in administrator.get('/dashboard').data
    monkeypatch.setenv('NUVEMIXA_DASHBOARD_FREEZE','1')
    assert administrator.post('/admin/business/profile', data=dict(form,_csrf_token=CSRF_TOKEN)).status_code == 503


def payload():
    return dict(order_number='SIM-'+'A'*20, mode='simulation',sequence=1,status='pending',created=int(time.time()),
        email='buyer@example.invalid',name='TEST klant',country='NL',shipping_cents=495,total_cents=7233,discount_cents=747,
        lines=[dict(product_id='a',name='TEST oordopjes',sku='TEST-A',supplier_slug='test-a',image='/static/logo.svg',qty=3,unit_cents=2495,discount_cents=747)])


def test_sync_discount_idempotency_sequences_and_real_separation(monkeypatch):
    data = payload()
    monkeypatch.delenv('NUVEMIXA_WEBSHOP_SYNC_TEST',raising=False)
    with pytest.raises(core.OrderError): sync.ingest(data)
    monkeypatch.setenv('NUVEMIXA_WEBSHOP_SYNC_TEST','1')
    assert sync.ingest(data)['duplicate'] is False
    assert sync.ingest(data)['duplicate'] is True
    assert sync.ingest(dict(data, nonce='fresh-envelope'))['duplicate'] is True
    for changed in (dict(data,total_cents=100),dict(data,email='real@customer.nl'),dict(data,status='paid')):
        with pytest.raises(core.OrderError): sync.ingest(changed)
    paid = dict(data,status='paid',sequence=2)
    sync.ingest(paid)
    assert sync.ingest(data)['duplicate'] is True  # delayed old message never reverts status
    with store.connect() as db:
        order = store.one(db.execute('SELECT * FROM nv_orders'))
        assert order['status'] == 'Betaald' and order['is_test'] == 1
        assert sum(l['qty']*l['unit_price_cents'] for l in core.order_lines(db,order['id'])) == 6738
        entries = store.rows(db.execute('SELECT * FROM fin_entries'))
        assert sum(e['amount_cents'] for e in entries) == 7233
        assert next(e for e in entries if e['kind']=='korting')['amount_cents'] == -747
        assert not store.rows(db.execute('SELECT * FROM fin_entries WHERE is_test=0'))
    with pytest.raises(core.OrderError): sync.ingest(dict(data,sequence=3))
    store._SQLITE_READY.clear()
    assert sync.ingest(paid)['duplicate'] is True  # survives new connection/init


def test_sync_split_cents_partial_returns_and_secure_media(monkeypatch):
    monkeypatch.setenv('NUVEMIXA_WEBSHOP_SYNC_TEST','1')
    data=payload(); data['lines'][0]['discount_cents']=748; data['discount_cents']=748; data['total_cents']-=1
    sync.ingest(data)
    import nv_orders_public as public
    with store.connect() as db:
        order=store.one(db.execute('SELECT * FROM nv_orders'))
        lines=core.order_lines(db,order['id'])
        assert len(lines)==2 and sum(l['qty'] for l in lines)==3
    checked=public.verify(data['order_number'],data['email'])
    assert all(l['sku']=='TEST-A' and l['image']=='/static/logo.svg' for l in checked['lines'])
    result=sync.withdrawal(dict(order_number=data['order_number'],created=data['created']))
    assert result['ok'] and len(result['returns'])==1
    assert sync.withdrawal(dict(order_number=data['order_number'],created=data['created']))['duplicate']
    with store.connect() as db:
        ret=store.one(db.execute('SELECT * FROM nv_returns'))
        proposal=core.refund_proposal(db,ret,order)
        assert proposal['products']==6737 and proposal['shipping']==495
    assert sync.refunds(dict(order_number=data['order_number']))['refunded_cents']==0


def test_sync_api_hmac_and_disabled_mode(administrator,monkeypatch):
    import nv_orders_api as api
    path='/api/retouren/v1/order-sync'; stamp=str(int(time.time()))
    raw=json.dumps(payload()).encode()
    assert administrator.post(path,data=raw).status_code==401
    headers={'X-NV-Timestamp':stamp,'X-NV-Signature':api.signature('s'*40,stamp,path,raw)}
    monkeypatch.setenv('NUVEMIXA_WEBSHOP_SYNC_TEST','1')
    assert administrator.post(path,data=raw,headers=headers).json['ok']
    assert administrator.post(path,data=raw,headers=headers).status_code==409


def test_custom_financial_period_and_invalid_range(administrator):
    good=administrator.get('/dashboard?section=administratie&periode=eigen&van=2026-01-03&tot=2026-02-07')
    assert good.status_code==200 and b'03-01-2026' in good.data and b'07-02-2026' in good.data
    bad=administrator.get('/dashboard?section=administratie&periode=eigen&van=2026-02-07&tot=2026-01-03')
    assert bad.status_code==200 and b'Kies een geldige begin-' in bad.data


def test_financial_download_excludes_tests_and_neutralizes_formulas(administrator):
    with store.connect() as db:
        finance.manual_entry(db,dict(kind='overige_kosten',state='betaald',occurred_on='2026-11-29',amount='12.10',vat_rate_bps='2100',nonce='x'*20,description='=UNTRUSTED()'),'fixture',False)
        core.create_test_order(db,'fixture')
    url='/dashboard/administratie/export.csv?periode=eigen&van=2026-11-01&tot=2026-11-30'
    assert dashboard.app.test_client().get(url).status_code==403
    result=administrator.get(url)
    assert result.status_code==200 and result.mimetype=='text/csv'
    text=result.get_data(as_text=True)
    assert "'=UNTRUSTED()" in text and 'TEST-' not in text
    assert 'no-store' in result.headers['Cache-Control']


def test_postgres_bridge_concurrent_duplicate_and_branding(databases,monkeypatch):
    import psycopg
    from contextlib import contextmanager
    from concurrent.futures import ThreadPoolExecutor
    import nv_dashboard_postgres as pg
    dsn=databases()
    with psycopg.connect(dsn) as db:
        db.execute('CREATE SCHEMA nuvemixa_dashboard')
        db.execute('SET LOCAL search_path TO nuvemixa_dashboard,pg_catalog')
        for statement in store.ddl('postgres'):db.execute(statement)
    @contextmanager
    def connection():
        with psycopg.connect(dsn) as db:yield db
    monkeypatch.setattr(pg,'connect',connection)
    monkeypatch.setenv('NUVEMIXA_DASHBOARD_BACKEND','postgres')
    monkeypatch.setenv('NUVEMIXA_WEBSHOP_SYNC_TEST','1')
    data=payload()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:sync.ingest(data),range(4)))
    assert sum(not r['duplicate'] for r in results)==1
    assert business.branding()['name']=='NUVEMIXA'
    with store.connect() as db:
        assert store.one(db.execute('SELECT COUNT(*) AS n FROM nv_orders'))['n']==1
        assert store.one(db.execute('SELECT SUM(amount_cents) AS n FROM fin_entries'))['n']==data['total_cents']
