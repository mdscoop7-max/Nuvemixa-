import json

import pytest

import nv_store as store
import nv_dashboard_sync as sync


@pytest.fixture(autouse=True)
def isolated(monkeypatch,tmp_path):
    monkeypatch.setenv('NUVEMIXA_STORE_DB',str(tmp_path/'commerce.sqlite3'))
    monkeypatch.setenv('NUVEMIXA_WEBSHOP_SYNC_TEST','1')
    monkeypatch.setenv('NUVEMIXA_RETURNS_API_SECRET','test-only-secret-'*4)


def order(email='test@example.invalid'):
    return store.create_order([dict(product_id='a',name='TEST product',unit_cents=2495,qty=3,vat_bps=2100,demo=True,
                                   sku='TEST-A',supplier_id='test-a',image='/static/logo.svg')],
                              dict(name='TEST klant',email=email,country='NL'),'','owner-fixture','unique-idempotency-fixture')


def test_outbox_is_atomic_disabled_by_default_and_persistent(monkeypatch):
    monkeypatch.delenv('NUVEMIXA_WEBSHOP_SYNC_TEST')
    first=order()
    with store.db() as conn: assert conn.execute('SELECT COUNT(*) FROM nv_dashboard_outbox').fetchone()[0]==0
    monkeypatch.setenv('NUVEMIXA_WEBSHOP_SYNC_TEST','1')
    store.transition(first['id'],'fixture-paid-event','paid')
    store.withdraw(first['id'],'test@example.invalid')
    with store.db() as conn:
        events=[dict(e) for e in conn.execute('SELECT * FROM nv_dashboard_outbox ORDER BY id')]
    assert len(events)==2 and events[0]['action']=='order-sync' and events[1]['action']=='withdrawal-sync'
    data=json.loads(events[0]['payload'])
    assert data['mode']=='simulation' and data['status']=='paid' and data['lines'][0]['sku']=='TEST-A'
    assert all(k not in data for k in ('owner_hash','idempotency','coupon_hash','address'))
    store.transition(first['id'],'fixture-paid-event','paid')
    store.withdraw(first['id'],'test@example.invalid')
    with store.db() as conn: assert conn.execute('SELECT COUNT(*) FROM nv_dashboard_outbox').fetchone()[0]==2


def test_no_real_customer_data_is_queued():
    first=order('someone@customer.nl')
    store.transition(first['id'],'fixture-paid-event','paid')
    with store.db() as conn: assert conn.execute('SELECT COUNT(*) FROM nv_dashboard_outbox').fetchone()[0]==0


def test_flush_checks_hmac_no_redirects_and_retries(monkeypatch):
    first=order()
    sent=[]
    class Response:
        status_code=200
        def json(self):return dict(ok=True)
    class Http:
        def post(self,url,**kw):
            sent.append((url,kw));return Response()
    assert sync.flush(http=Http())['sent']==1
    url,kw=sent[0]
    assert url=='https://trendmix.onrender.com/api/retouren/v1/order-sync'
    assert len(kw['headers']['X-NV-Signature'])==64 and kw['allow_redirects'] is False
    assert sync.flush(http=Http())['sent']==0
    store.transition(first['id'],'fixture-paid-event','paid')
    class Broken:
        def post(self,*a,**kw): raise sync.requests.ConnectionError('contains-no-user-data')
    assert sync.flush(http=Broken())['failed']==1
    with store.db() as conn:
        event=conn.execute("SELECT * FROM nv_dashboard_outbox WHERE state='pending'").fetchone()
        assert event['attempts']==1 and event['next_at']>store.now() and 'contains-no-user-data' not in event['last_error']
    monkeypatch.setenv('NUVEMIXA_DASHBOARD_SYNC_URL','https://malicious.invalid')
    with pytest.raises(ValueError):sync.call('order-sync',{},Http())


def test_refund_reconciliation_is_idempotent_and_simulated(monkeypatch):
    first=order();store.transition(first['id'],'fixture-paid-event','paid')
    monkeypatch.setattr(sync,'call',lambda *a,**kw:dict(ok=True,refunded_cents=1000,simulation=True))
    assert sync.reconcile_refund(first['id'])
    assert not sync.reconcile_refund(first['id'])
    with store.db() as conn:
        assert conn.execute('SELECT refunded FROM nv_orders WHERE id=?',(first['id'],)).fetchone()[0]==1000
    monkeypatch.setattr(sync,'call',lambda *a,**kw:dict(ok=True,refunded_cents=2000,simulation=False))
    with pytest.raises(ValueError):sync.reconcile_refund(first['id'])
