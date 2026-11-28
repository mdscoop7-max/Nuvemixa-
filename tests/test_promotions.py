from datetime import timedelta
import json
import pytest
import app as mod
import nv_promotions as rules
import nv_store as store
import nv_storefront_promotions as public
from test_local_platform import isolated, line, addr, post


def rule(kind='bogo', amount=0, **extra):
    return dict(id='0', name='Test', title='Testactie', subtitle='', description='Op geselecteerde testartikelen', offer_text='1+1 GRATIS',
                button='Bekijk de deal', link='/aanbiedingen', image='', logo='', background='#c90020', color='#ffffff',
                enabled=True,start=(rules.now()-timedelta(days=1)).isoformat(),end=(rules.now()+timedelta(days=1)).isoformat(),
                kind=kind,amount=amount,categories=['gadgets'],products=[],position=0,group='general',**extra)


def test_quantity_discount_keeps_shipping_and_order_snapshot(isolated):
    with store.db(True) as db:
        db.execute("INSERT OR REPLACE INTO nv_settings VALUES('shipping',?)", (json.dumps({'NL':695}),))
    rows = [line(unit_cents=2495,qty=5,demo=False,promotion_regular_cents=2495,promotion_rules=[rule()])]
    quote = store.quotation(rows,'NL')
    assert quote['discount_cents']==4990 and quote['shipping_cents']==695
    assert quote['total_cents']==8180 and quote['lines'][0]['total_cents']==7485
    order = store.create_order(rows,addr(),None,'test-owner','promotion-idempotency-123')
    assert json.loads(order['totals'])['total_cents']==8180
    assert json.loads(order['items'])[0]['discount_cents']==4990
    expired=rule();expired['end']=(rules.now()-timedelta(seconds=1)).isoformat()
    rows[0]['promotion_rules']=[expired]
    assert store.quotation(rows,'NL')['discount_cents']==0


def test_best_discount_does_not_stack_existing_price_or_rules(isolated):
    p=rules.price_product(dict(price=80,regular_price=100,category_slug='gadgets',product_url='/gadgets/test'),[rule('percent',4000),rule()])
    assert p['price']==60
    rows=[line(**{k:v for k,v in p.items() if k not in {'price'}},unit_cents=6000,qty=2)]
    # 1+1 at the regular 100 beats 2 x 60; it does not halve 2 x 60 again.
    quote=store.quotation(rows,'NL')
    assert quote['total_cents']==10000 and quote['discount_cents']==10000


def test_shop_cart_checkout_and_banners_share_server_rules(isolated,monkeypatch):
    promo=rule('percent',4000)
    monkeypatch.setattr(public,'fetch',lambda:{'offers':[promo],'sponsors':[]})
    with mod.app.test_request_context('/'):
        product=mod.find_product('1')
        regular=product['promotion_regular_cents']
        expected=int((__import__('decimal').Decimal(regular)*__import__('decimal').Decimal('.6')).quantize(__import__('decimal').Decimal('1'),rounding=__import__('decimal').ROUND_HALF_UP))
        assert product['price_cents']==expected
    client=mod.app.test_client()
    home=client.get('/')
    assert 'Testactie' in home.text and home.text.count('aria-label="Aanbiedingen en digitale diensten"')==1
    assert post(client,'/winkelwagen',{'action':'add','product_id':'1'}).status_code in {302,303}
    cart=client.get('/winkelwagen')
    assert 'Procentuele korting' in cart.text
    checkout=client.get('/afrekenen')
    assert checkout.status_code==200 and 'class="nv-deal ' not in checkout.text
    monkeypatch.setattr(public,'fetch',lambda:{'offers':[],'sponsors':[]})
    with mod.app.test_request_context('/'):
        assert mod.find_product('1')['price_cents']==regular
    assert 'Testactie' not in client.get('/').text


def test_category_priority_none_multilocations_and_single_strip(isolated,monkeypatch):
    general=[{**rule(), 'id':str(i), 'name':'Algemeen '+str(i), 'link':'https://example.com', 'position':i} for i in range(4)]
    own=[{**rule(), 'id':str(i+4), 'name':'Eigen '+str(i), 'group':'gadgets','link':'https://example.com','position':i} for i in range(4)]
    groups={'general':{'mode':'general','rows':general}, 'gadgets':{'mode':'own','include_products':True,'rows':own}}
    data={'offers':[],'sponsors':general,'sponsor_groups':groups}
    monkeypatch.setattr(public,'fetch',lambda:data)
    client=mod.app.test_client()
    page=client.get('/gadgets')
    assert 'Eigen 0' in page.text and 'Algemeen 0' not in page.text
    assert page.text.count('class="nv-sponsor-strip"')==1
    assert page.text.count('rel="sponsored noopener noreferrer"')==4
    assert 'Advertentie' in page.text
    assert 'Eigen 0' not in client.get('/smart-home').text
    groups['gadgets']['mode']='none'
    assert 'class="nv-sponsor-strip"' not in client.get('/gadgets').text
    assert 'Algemeen 0' in client.get('/smart-home').text
    general[0]['locations']=['home','offers']
    assert 'Algemeen 0' in client.get('/aanbiedingen').text
    assert 'Algemeen 0' not in client.get('/smart-home').text


def test_feed_fails_closed_and_no_stale_cache(monkeypatch):
    monkeypatch.setattr(public,'urlopen',lambda *a,**kw: (_ for _ in ()).throw(OSError('offline')))
    assert public.fetch()=={'offers':[],'sponsors':[]}
