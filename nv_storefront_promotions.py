"""Public dashboard configuration; failures disable promotions, never reuse stale rules."""
import json
import logging
from urllib.request import urlopen
from urllib.parse import urljoin
from flask import g, has_request_context, request
import nv_promotions as rules

ORIGIN = 'https://trendmix.onrender.com/'


def fetch():
    try:
        with urlopen(ORIGIN + 'api/public/promotions', timeout=5) as response:
            data = json.loads(response.read(256000))
        if data.get('version') != 1:
            raise ValueError('version')
        groups = data.get('sponsor_groups', {})
        if set(groups) - rules.GROUPS.keys():
            raise ValueError('groups')
        all_sponsors = []
        for key, group in groups.items():
            if group.get('mode') not in {'general','own','none'} or len(group.get('rows',[])) > 4:
                raise ValueError('group')
            all_sponsors.extend(group.get('rows',[]))
        result = {}
        for kind, maximum in [('offers', 2), ('sponsors', 4)]:
            rows = all_sponsors if kind=='sponsors' and groups else data[kind]
            if not isinstance(rows, list) or len(rows) > (24 if kind=='sponsors' and groups else maximum):
                raise ValueError('rows')
            result[kind] = []
            for row in rows:
                if not rules.active(row):
                    continue
                if not (rules.internal_link(row['link']) if kind=='offers' else rules.https_link(row['link'])):
                    raise ValueError('link')
                import re
                if not all(re.fullmatch(r'#[0-9a-fA-F]{6}', row[k]) for k in ('background','color')):
                    raise ValueError('color')
                if kind=='offers' and (row['kind'] not in rules.KINDS or type(row['amount']) is not int or row['amount'] < 0
                                       or row['kind']=='percent' and row['amount'] > 10000):
                    raise ValueError('rule')
                row = dict(row)
                for key in ('image', 'logo'):
                    if row.get(key):
                        row[key] = urljoin(ORIGIN, row[key])
                        if not rules.https_link(row[key]):
                            raise ValueError('image')
                result[kind].append(row)
        result['sponsor_groups'] = {key: {**group, 'rows': [r for r in result['sponsors'] if r.get('group','general')==key]} for key,group in groups.items()}
        result['sponsors'] = [r for r in result['sponsors'] if r.get('group','general')=='general'][:4]
        return result
    except Exception:
        logging.getLogger(__name__).warning('NUVEMIXA actiefeed niet beschikbaar; acties uitgeschakeld')
        return {'offers': [], 'sponsors': []}


def settings():
    if not has_request_context():
        return {'offers': [], 'sponsors': []}
    if 'nv_promotions' not in g:
        g.nv_promotions = fetch()
    return g.nv_promotions


def location_matches(locations):
    if 'all' in locations:
        return True
    category = (request.view_args or {}).get('category_slug') or request.path.strip('/').split('/')[0]
    endpoint = request.endpoint or ''
    product = endpoint in {'product_detail', 'product_page'}
    category_page = endpoint == 'category_page' or request.path in ['/'+k for k in rules.GROUPS if k!='general']
    return bool('home' in locations and request.path=='/' or 'shop' in locations and request.path in {'/shop','/products'}
                or 'offers' in locations and request.path=='/aanbiedingen' or 'search' in locations and bool(request.args.get('q'))
                or 'product' in locations and product or 'category' in locations and category_page
                or category in locations and (product or category_page))


def visible(row):
    return (location_matches(row.get('global_locations', [row.get('placement','all')]))
            and location_matches(row.get('locations',['all'])))


def sponsors_for_page(data):
    category = (request.view_args or {}).get('category_slug') or request.path.strip('/').split('/')[0]
    groups = data.get('sponsor_groups', {})
    group = groups.get(category)
    product = request.endpoint in {'product_detail','product_page'}
    if group and group['mode']=='none':
        return []
    if group and group['mode']=='own':
        if product and not group.get('include_products',True):
            return []
        rows = group['rows']
    else:
        rows = groups.get('general',{}).get('rows',data['sponsors'])
    return [r for r in sorted(rows,key=lambda r:r['position']) if visible(r)][:4]


def register(app):
    @app.context_processor
    def context():
        # Shopping pages only. No banners in checkout, accounts, orders or administration.
        forbidden = ('/afrekenen', '/checkout', '/account', '/orders', '/admin', '/dashboard', '/control',
                     '/herroepen', '/retour', '/api/', '/catalogus-overzicht')
        if request.path.startswith(forbidden):
            return {'promotion_offers': [], 'promotion_sponsors': []}
        data = settings()
        return {'promotion_offers': [r for r in data['offers'] if visible(r)],
                'promotion_sponsors': sponsors_for_page(data)}
