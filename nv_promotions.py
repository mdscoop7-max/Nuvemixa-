"""Shared promotion rules. Integer cents, Amsterdam schedules, no stacked discounts."""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlsplit, unquote
from zoneinfo import ZoneInfo
import re

KINDS = {'percent': 'Procentuele korting', 'fixed': 'Vast kortingsbedrag',
         'price': 'Speciale actieprijs', 'bogo': '1+1 gratis', 'three_two': '2+1 gratis'}
PARTNERS = ('NordVPN', 'Saily', 'pCloud', 'GetYourGuide')
GROUPS = {'general': 'Algemeen', 'gadgets': 'Gadgets', 'smart-home': 'Smart Home',
          'beauty-care': 'Beauty & Care', 'home-living': 'Home & Living', 'lifestyle-sport': 'Lifestyle & Sport'}
LOCATIONS = {'all': 'Algemeen – alle openbare winkelpagina’s', 'home': 'Alleen homepage', 'shop': 'Shop / Alle producten',
             'category': 'Alle categoriepagina’s', 'product': 'Alle productpagina’s',
             **{k: v for k, v in GROUPS.items() if k != 'general'}, 'offers': 'Aanbiedingen', 'search': 'Zoekresultaten'}


def now():
    return datetime.now(ZoneInfo('Europe/Amsterdam'))


def stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        # Reject ambiguous/nonexistent local clock times around DST changes.
        zone = ZoneInfo('Europe/Amsterdam')
        first, second = parsed.replace(tzinfo=zone, fold=0), parsed.replace(tzinfo=zone, fold=1)
        if first.utcoffset() != second.utcoffset():
            raise ValueError('Kies een tijd buiten de overgang naar zomer- of wintertijd.')
        parsed = first
    return parsed


def active(row, at=None):
    if not row.get('enabled') or not row.get('start') or not row.get('end'):
        return False
    try:
        at = at or now()
        return stamp(row['start']) <= at < stamp(row['end'])
    except (ValueError, TypeError):
        return False


def status(row, published=True, at=None):
    at = at or now()
    if not published:
        return 'Concept'
    if not row.get('enabled'):
        return 'Uitgeschakeld'
    try:
        if stamp(row['start']) > at:
            return 'Gepland'
        remaining = (stamp(row['end']) - at).total_seconds()
        return 'Verlopen' if remaining <= 0 else 'Verloopt binnenkort' if remaining < 86400 else 'Actief'
    except (ValueError, KeyError, TypeError):
        return 'Fout'


def internal_link(value):
    decoded = unquote(value)
    parsed = urlsplit(decoded)
    return (value.startswith('/') and not decoded.startswith('//') and not parsed.scheme
            and not parsed.netloc and not any(c in decoded for c in ('\\', '\r', '\n', '\t'))
            and decoded.split('?')[0].split('/')[1] not in
            {'admin', 'dashboard', 'api', 'account', 'afrekenen', 'checkout', 'orders'})


def https_link(value):
    parsed = urlsplit(value)
    return bool(parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password
                and not any(c in value for c in ('\\', '\r', '\n', '\t')))


def cents(value):
    d = Decimal(str(value).replace(',', '.'))
    if not d.is_finite() or d < 0 or d > 9999999 or d * 100 != (d * 100).to_integral_value():
        raise ValueError('Gebruik een geldig bedrag met maximaal twee decimalen.')
    return int(d * 100)


def matches(rule, product):
    key = product.get('product_url') or '/' + product.get('category_slug', '') + '/' + product.get('slug', '')
    return key in rule.get('products', []) or product.get('category_slug', product.get('category')) in rule.get('categories', [])


def discounted_total(rule, regular, quantity):
    gross = regular * quantity
    kind, amount = rule['kind'], rule.get('amount', 0)
    if kind == 'percent':
        unit = int((Decimal(regular) * (10000 - amount) / 10000).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        return max(1, unit) * quantity
    if kind == 'fixed':
        return max(1, regular - amount) * quantity
    if kind == 'price':
        return min(regular, max(1, amount)) * quantity
    group = 2 if kind == 'bogo' else 3
    return regular * (quantity - quantity // group)


def price_product(product, rules):
    result = dict(product)
    current = cents(product['price'])
    regular = cents(product.get('regular_price', product['price']))
    applicable = [r for r in rules if active(r) and matches(r, product)]
    singles = [discounted_total(r, regular, 1) for r in applicable if r['kind'] not in {'bogo', 'three_two'}]
    best = min([current] + singles)
    result.update(price=best / 100, promotion_regular_cents=regular, promotion_existing_cents=current, promotion_rules=applicable)
    if best < current:
        # No invented prior price / percentage reference: preserve historical reference only.
        result.update(old_price=None, badge='Actieprijs', on_offer=True, offer_list=True)
    if applicable:
        result['promotion_label'] = ' · '.join(KINDS[r['kind']] for r in applicable)
    return result


def line_discount(line, at=None):
    current = int(line['unit_cents']) * int(line['qty'])
    regular = int(line.get('promotion_regular_cents', line['unit_cents']))
    candidates = [int(line.get('promotion_existing_cents',line['unit_cents'])) * int(line['qty'])]
    candidates += [discounted_total(r, regular, int(line['qty']))
                  for r in line.get('promotion_rules', []) if active(r, at) and matches(r, line)]
    return current - min([current] + candidates)


def defaults(kind):
    rows = []
    names = ('Tijdelijke Korting', 'Tijdelijke Aanbieding') if kind == 'offers' else (*PARTNERS, *([''] * 20))
    for i, name in enumerate(names):
        rows.append(dict(id=str(i), name=name, enabled=False, title=name, subtitle='', description='',
                         offer_text='', button='Profiteer nu' if i == 0 else 'Bekijk de deal', image='', logo='',
                         background=('#c90020', '#500bc4')[i] if kind == 'offers' else ('#062f76', '#ffe000', '#93eff9', '#ff4a21')[i % 4],
                         color='#000000' if kind == 'sponsors' and i in (1, 2) else '#ffffff',
                         link='/aanbiedingen' if kind == 'offers' else '', website='', affiliate='',
                         start='', end='', kind='percent' if i == 0 else 'bogo', amount=0,
                         products=[], categories=[], position=i if kind=='offers' else i % 4,
                         group=list(GROUPS)[i // 4] if kind=='sponsors' else 'general', locations=['all'],
                         partnership='Nog niet bevestigd', commission='', notes=''))
    return dict(enabled=False, placement='all', locations=['all'], categories=[], rows=rows,
                group_modes={k: 'general' for k in GROUPS if k != 'general'},
                group_products={k: True for k in GROUPS if k != 'general'})
