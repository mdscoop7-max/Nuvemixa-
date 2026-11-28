"""Offers and sponsor management in the existing catalogue store and security boundary."""
import copy
import json
import re
import sqlite3
from decimal import InvalidOperation
from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request
import nv_catalog_manager as catalog
import nv_dashboard_manager as manager
import nv_dashboard_postgres as storage
import nv_promotions as rules

bp = Blueprint('nv_promotions', __name__)


def read(kind, db=None):
    if db is None:
        if not storage.runtime_enabled() and not catalog.DB.is_file():
            return dict(revision=0, draft=rules.defaults(kind), live=None)
        with storage.read_db(catalog.DB, timeout=2) as db:
            return read(kind, db)
    row = (db.execute("SELECT payload FROM catalog_edits WHERE kind='promotion' AND category='settings' AND slug=?", (kind,)).fetchone()
           if storage.table_exists(db, 'catalog_edits') else None)
    return json.loads(row[0]) if row else dict(revision=0, draft=rules.defaults(kind), live=None)


def editor(kind):
    document = read(kind)
    live = document['live']
    return dict(kind=kind, document=document, settings=document['draft'],
                live_count=sum(rules.active(r) for r in live['rows']) if live and live['enabled'] else 0,
                states=[rules.status(r, bool(live and r == live['rows'][i] and live['enabled']))
                        for i, r in enumerate(document['draft']['rows'])])


def validate(form, kind, upload_db):
    settings = rules.defaults(kind)
    settings["locations"] = form.getlist("locations") or [form.get("placement", "all")]
    if set(settings["locations"]) - rules.LOCATIONS.keys():
        raise ValueError("Onbekende weergavelocatie.")
    if kind == "sponsors":
        for group in settings["group_modes"]:
            mode = form.get("mode_" + group, "general")
            if mode not in {"general", "own", "none"}:
                raise ValueError("Onbekende categorie-instelling.")
            settings["group_modes"][group] = mode
            settings["group_products"][group] = form.get("products_"+group) == "1"
    settings['enabled'] = form.get('enabled') == '1'
    settings['placement'] = form.get('placement', 'all')
    if settings['placement'] not in {'all', 'home', 'category', 'product'}:
        raise ValueError('Kies een geldige weergavelocatie.')
    settings['categories'] = form.getlist('placement_categories')
    import app
    products = list(app.catalog_items())
    product_keys = {p['product_url'] for p in products}
    categories = set(app.CATEGORIES)
    if set(settings['categories']) - categories:
        raise ValueError('Onbekende weergavecategorie.')
    for i, row in enumerate(settings['rows']):
        prefix = f'r{i}_'
        row['enabled'] = form.get(prefix + 'enabled') == '1'
        if kind == 'sponsors':
            row['name'] = form.get(prefix+'name', row['name']).strip()
            if len(row['name']) > 120 or row['enabled'] and not row['name']:
                raise ValueError('Vul een geldige sponsornaam in.')
            row['locations'] = form.getlist(prefix+'locations') or ['all']
            if set(row['locations']) - rules.LOCATIONS.keys():
                raise ValueError('Onbekende weergavelocatie.')
            row['position'] = int(form.get(prefix+'position', str(row['position'])))
            if row['position'] not in range(4):
                raise ValueError('Kies sponsorpositie 1, 2, 3 of 4.')
        for key, length in [('title', 120), ('subtitle', 160), ('description', 300), ('offer_text', 100),
                            ('button', 60), ('image', 2000), ('logo', 2000), ('link', 2000), ('website', 2000),
                            ('affiliate', 2000), ('partnership', 80), ('commission', 200), ('notes', 4000)]:
            value = form.get(prefix + key, row.get(key, '')).strip()
            if len(value) > length:
                raise ValueError(f'{row["name"]}: {key} is te lang.')
            row[key] = value
        for key in ('background', 'color'):
            row[key] = form.get(prefix + key, row[key])
            if not re.fullmatch(r'#[0-9a-fA-F]{6}', row[key]):
                raise ValueError('Gebruik een geldige kleur.')
        for key in ('image', 'logo'):
            upload = catalog.processed_upload(request.files.get(prefix + key + '_file'))
            if upload:
                ident, data = upload
                catalog.save(upload_db, 'image', 'upload', ident, {'data': data})
                row[key] = '/img/extra/' + ident + '.webp'
            if row[key] and not (rules.https_link(row[key]) or re.fullmatch(r'/img/extra/[0-9a-f]{24}\.webp', row[key])
                                 or row[key].startswith('/static/') and catalog.valid_image(row[key])):
                raise ValueError('Gebruik een geldige HTTPS-afbeelding of upload een foto.')
        row['start'], row['end'] = form.get(prefix+'start', ''), form.get(prefix+'end', '')
        if row['start'] or row['end'] or row['enabled']:
            try:
                if rules.stamp(row['end']) <= rules.stamp(row['start']):
                    raise ValueError
            except (ValueError, TypeError):
                raise ValueError(f'{row["name"]}: kies een geldige begin- en eindtijd (Amsterdam).') from None
        if kind == 'offers':
            row['kind'] = form.get(prefix+'kind', row['kind'])
            if row['kind'] not in rules.KINDS:
                raise ValueError('Onbekend kortingstype.')
            row['amount'] = rules.cents(form.get(prefix+'amount', '0'))
            if row['kind'] == 'percent' and row['amount'] >= 10000:
                raise ValueError('Het kortingspercentage mag lager dan 100 zijn.')
            row['products'], row['categories'] = form.getlist(prefix+'products'), form.getlist(prefix+'categories')
            if set(row['products']) - product_keys or set(row['categories']) - categories:
                raise ValueError('Kies bestaande producten en categorieën.')
            row['position'] = int(form.get(prefix+'position', str(i)))
            if row['position'] not in (0, 1):
                raise ValueError('Kies links of rechts.')
            if not rules.internal_link(row['link']):
                raise ValueError('Aanbiedingen moeten naar een interne NUVEMIXA-winkelpagina verwijzen.')
            if row['enabled']:
                selected = [p for p in products if rules.matches(row, p) and not p.get('hidden')]
                if not selected:
                    raise ValueError('Selecteer minstens één zichtbaar product of een gevulde categorie.')
                if row['kind']=='fixed' and any(row['amount'] >= rules.cents(p['price']) for p in selected):
                    raise ValueError('Een vast kortingsbedrag moet lager zijn dan iedere geselecteerde productprijs.')
                if row['kind'] not in {'bogo', 'three_two'} and not row['amount']:
                    raise ValueError('Vul een korting of actieprijs in.')
                if any(rules.discounted_total(row, rules.cents(p['price']), 2 if row['kind']=='bogo' else 3) >=
                       rules.cents(p['price']) * (2 if row['kind']=='bogo' else 3) for p in selected):
                    raise ValueError('De actie moet voor ieder geselecteerd product een echte korting opleveren.')
                # Generate the claim from the executable rule; free text cannot invent a discount.
                row['offer_text'] = ('1+1 GRATIS' if row['kind']=='bogo' else '2+1 GRATIS' if row['kind']=='three_two'
                                     else f'−{row["amount"]/100:g}%' if row['kind']=='percent'
                                     else f'€ {row["amount"]/100:.2f}' if row['kind']=='price'
                                     else f'€ {row["amount"]/100:.2f} korting')
        else:
            row['discount_percent'] = rules.cents(form.get(prefix+'discount_percent', '0'))
            if row['discount_percent'] > 10000:
                raise ValueError('Controleer het sponsorpercentage.')
            for key in ('website', 'affiliate'):
                if row[key] and not rules.https_link(row[key]):
                    raise ValueError('Sponsorlinks moeten geldige HTTPS-links zijn.')
            row['link'] = row['affiliate'] or row['website']
            if row['enabled'] and (not row['link'] or not row['logo'] or not row['image'] or row['partnership'] != 'Bevestigd'):
                raise ValueError(f'{row["name"]}: bevestig de samenwerking en stel link, toegestaan logo en afbeelding in.')
        if row['enabled'] and not row['title']:
            raise ValueError('Vul een titel in.')
    if kind == 'sponsors':
        for group in rules.GROUPS:
            if len({r['position'] for r in settings['rows'] if r['group']==group}) != 4:
                raise ValueError('Gebruik binnen iedere sponsorgroep vier verschillende posities.')
    if kind == 'offers' and len({r['position'] for r in settings['rows']}) != 2:
        raise ValueError('Kies voor de banners twee verschillende posities.')
    return settings


@bp.post('/admin/nv/promotions/<kind>')
@manager.require_admin
def update(kind):
    if kind not in {'offers', 'sponsors'}:
        abort(404)
    destination = '/dashboard?section=sponsor' if kind == 'sponsors' else '/dashboard?section=extra-producten&view=offers'
    try:
        operation = request.form.get('op', '')
        target = None
        if ':' in operation:
            operation, target = operation.split(':', 1)
            target = int(target)
            if not 0 <= target < (24 if kind=='sponsors' else 2):
                abort(400)
        if operation == 'link' and kind == 'sponsors' and target is not None:
            from nv_sponsor_link import check
            link = request.form.get(f'r{target}_affiliate') or request.form.get(f'r{target}_website', '')
            message = check(link)
            return render_template('nv_promotion_error.html', message=message, destination=destination, link_check=True)
        with manager.connect() as db:
            if not storage.runtime_enabled():
                db.execute('CREATE TABLE IF NOT EXISTS catalog_edits(kind TEXT NOT NULL, category TEXT NOT NULL, slug TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(kind,category,slug))')
            storage.lock_catalog(db)
            document = read(kind, db)
            if str(document['revision']) != request.form.get('revision'):
                return 'Deze instellingen zijn intussen gewijzigd. Herlaad de pagina.', 409
            if operation not in {'save', 'publish', 'disable', 'preview', 'save-row', 'preview-row'}:
                abort(400)
            if operation == 'disable':
                document['draft']['enabled'] = False
                if document['live']:
                    document['live']['enabled'] = False
            else:
                settings = validate(request.form, kind, db)
                if operation in {'preview', 'preview-row'}:
                    # Uploads in previews are deliberately saved to the existing image store.
                    rows = ([settings['rows'][target]] if target is not None else
                            [r for r in settings['rows'] if r.get('group','general') == request.form.get('preview_group','general')])
                    return render_template('nv_promotion_preview.html', promotion_offers=rows if kind=='offers' else [],
                                           promotion_sponsors=rows if kind=='sponsors' else [], preview=True)
                if operation == 'save-row' and target is not None:
                    document['draft']['rows'][target] = settings['rows'][target]
                else:
                    document['draft'] = settings
                if operation == 'publish':
                    document['live'] = copy.deepcopy(settings)
            document['revision'] += 1
            catalog.save(db, 'promotion', 'settings', kind, document)
        from flask import flash
        flash('Uitgeschakeld.' if operation=='disable' else 'Gepubliceerd.' if operation=='publish' else 'Concept opgeslagen.', 'success')
    except (ValueError, InvalidOperation) as exc:
        return render_template('nv_promotion_error.html', message='Controleer de invoer. '+str(exc), destination=destination), 422
    except (sqlite3.Error, OSError):
        current_app.logger.error('Aanbiedingen-/sponsoropslag niet beschikbaar')
        return 'De instellingen konden niet worden opgeslagen. Probeer opnieuw.', 503
    return redirect(destination, code=303)


PUBLIC_FIELDS = {'id', 'name', 'title', 'subtitle', 'description', 'offer_text', 'button', 'image', 'logo', 'background', 'color',
                 'link', 'start', 'end', 'enabled', 'kind', 'amount', 'products', 'categories', 'position', 'locations', 'group'}


def public_settings():
    result = {'version': 1, 'offers': [], 'sponsors': [], 'sponsor_groups': {}}
    for kind in ('offers', 'sponsors'):
        live = read(kind)['live']
        if not live or not live['enabled']:
            continue
        public_rows = [{**{k: v for k, v in r.items() if k in PUBLIC_FIELDS},
                         'placement': live['placement'], 'placement_categories': live['categories'], 'global_locations': live.get('locations',['all'])}
                        for r in sorted(live['rows'], key=lambda r: r['position']) if rules.active(r)]
        if kind == 'offers':
            result[kind] = public_rows
        else:
            for group in rules.GROUPS:
                result['sponsor_groups'][group] = dict(mode=live.get('group_modes',{}).get(group,'general'),
                    include_products=live.get('group_products',{}).get(group,True),
                    rows=[r for r in public_rows if r.get('group','general')==group])
            result['sponsors'] = result['sponsor_groups']['general']['rows']
    return result


@bp.get('/api/public/promotions')
def public_feed():
    try:
        response = jsonify(public_settings())
    except (sqlite3.Error, OSError, ValueError):
        response = jsonify(version=1, offers=[], sponsors=[])
        response.status_code = 503
    response.headers['Cache-Control'] = 'no-store'
    return response


def register(app):
    app.register_blueprint(bp)
    app.jinja_env.globals.update(promotion_editor=editor, promotion_kinds=rules.KINDS, promotion_groups=rules.GROUPS, promotion_locations=rules.LOCATIONS)
