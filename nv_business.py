"""Shared dashboard navigation and business views; reuses existing stores and rights.

No provider requests, credentials, external writes or schema changes on page reads.
"""
from urllib.parse import urlencode

from nv_permissions import SECTIONS, allowed

SHOP_URL = "https://nuvemixa.alwaysdata.net/"


def item(label, section, icon="grid", **params):
    return dict(label=label, section=section, icon=icon, params=params,
                href="/dashboard?" + urlencode(dict(section=section, **params)))


GROUPS = [
    ("dashboard", "Dashboard", "home", "#0878f9", [
        item("Overzicht", "dashboard"), item("Meldingen", "dashboard", view="meldingen"),
        item("Taken", "dashboard", view="taken"), item("Recente activiteiten", "dashboard", view="activiteiten")]),
    ("winkel", "Winkel", "box", "#8341dc", [
        item("Alle producten", "producten", "box"), item("Nieuw product", "extra-producten", "box", view="edit"),
        item("Categorieën", "categorieen"), item("Voorraad", "producten", view="products", focus="voorraad"),
        item("Aanbiedingen", "extra-producten", "tag", view="offers"), item("Kortingsacties", "kortingen", "tag"),
        item("Productpublicatie", "publicatie", "upload"), item("Klantbeoordelingen", "beoordelingen"),
        item("Webshopbeheer", "webshopbeheer"), item("Productafbeeldingen", "afbeeldingen", "image"),
        item("Klanten", "klanten", "users"), item("Klantenservice", "klantenservice", "mail")]),
    ("bestellingen", "Bestellingen", "cart", "#0878f9", [
        item("Alle bestellingen", "bestellingen", "cart"), item("Verzendingen", "verzendingen", "truck"),
        item("Track & Trace", "track-trace", "pulse"), item("Retourbeheer", "retourbeheer", "upload"),
        item("Terugbetalingen", "terugbetalingen", "euro")]),
    ("onderzoek", "Onderzoek", "search", "#9340d5", [
        item("Productonderzoek", "onderzoek", "search"), item("Internationaal marktonderzoek", "internationaal", "globe"),
        item("Partners zoeken", "partners", "users"), item("Onderzoeksplatforms & trends", "trends", "trend"),
        item("Kandidaten en concepten", "concepten", "box"), item("Viral Product Finder", "viral", "trend")]),
    ("vindbaarheid", "Vindbaarheid", "trend", "#008f9f", [
        item("SEO & GEO", "seo", "search"), item("RankFix AI", "rankfix", "pulse"),
        item("Google Shopping", "google-shopping", "cart"), item("Google Ads", "google-ads", "megaphone"),
        item("Marketing", "marketing", "megaphone"), item("Sponsor", "sponsor", "megaphone")]),
    ("leveranciers", "Leveranciers", "truck", "#df7900", [
        item("Alle leveranciers", "leveranciers", "truck"), item("Leverancierskoppelingen", "leverancierskoppelingen", "link"),
        item("Verzendinstellingen", "verzendinstellingen", "truck"), item("Retourinstellingen", "retourinstellingen", "sliders")]),
    ("financien", "Financiën", "euro", "#00964f", [
        item("Financieel overzicht", "administratie", "euro"), item("Administratie", "administratie", "euro", tab="transacties"),
        item("Betalingen", "administratie", "euro", tab="bank"), item("Bankkoppelingen", "administratie", "link", tab="koppelingen"),
        item("Facturen", "administratie", "euro", tab="facturen"), item("Creditfacturen", "administratie", "euro", tab="facturen", soort="credit"),
        item("Btw & OSS/IOSS", "administratie", "euro", tab="btw"), item("Prijs- en margecalculator", "calculator", "calc"),
        item("Financiële rapportages", "administratie", "chart", tab="rapportages")]),
    ("beheer", "Beheer", "gear", "#d29b00", [
        item("Bedrijfsprofiel", "bedrijfsprofiel", "box"), item("Accountbeheer", "accountbeheer", "shield"),
        item("Medewerkers & rechten", "accountbeheer", "users", view="rechten"), item("Integraties & koppelingen", "integraties", "link"),
        item("Monitoring", "monitoring", "pulse"), item("Beveiliging", "beveiliging", "shield"),
        item("Instellingen", "instellingen", "sliders"), item("E-mailtemplates", "e-mailtemplates", "mail"),
        item("Catalogus & bezoekersrapportage", "statistieken", "chart"), item("Talen", "talen", "globe"),
        item("WooCommerce", "woocommerce", "link")]),
]


def navigation(section, args, owner):
    groups, selected = [], None
    for key, label, icon, color, entries in GROUPS:
        visible = [dict(e) for e in entries if owner or e["section"] == "dashboard" or allowed(*SECTIONS.get(e["section"], ()))]
        if not visible:
            continue
        group = dict(key=key, label=label, icon=icon, color=color, items=visible, active=False)
        candidates = [e for e in visible if e["section"] == section and all(args.get(k) == v for k, v in e["params"].items())]
        if candidates:
            current = max(candidates, key=lambda e: len(e["params"]))
            # A plain section is the default tab; a more specific query wins.
            current["active"] = True
            group["active"] = True
            selected = group
        group["href"] = visible[0]["href"]
        groups.append(group)
    return dict(groups=groups, current=selected or groups[0])


def branding():
    import nv_orders_store as store
    import re
    defaults = dict(name="NUVEMIXA", color="#0878f9", logo="/static/nuvemixa-logo-test.png?v=20261110-logo-test",
                    legal_name="", kvk="", vat="", email="", address="")
    try:
        with store.connect() as db:
            saved = {r["key"].removeprefix("business_"): r["value"] for r in store.rows(
                db.execute("SELECT key,value FROM nv_settings WHERE key LIKE ?", ("business_%",)))}
            defaults.update({k:v for k,v in saved.items() if k in defaults and v})
    except store.StoreUnavailable:
        pass
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", defaults["color"]):
        defaults["color"] = "#0878f9"
    if not re.fullmatch(r"/static/[a-zA-Z0-9_./?=&%-]+", defaults["logo"]) or ".." in defaults["logo"]:
        defaults["logo"] = "/static/nuvemixa-logo-test.png?v=20261110-logo-test"
    return defaults


def overview():
    """Real central records only; unavailable data stays unavailable, never zeroed."""
    import nv_orders_store as store
    import nv_orders as orders
    import nv_finance as fin
    from datetime import date
    result = dict(error=None, metrics=[], tasks=[], activities=[], recent_orders=[], recent_returns=[])
    try:
        with store.connect() as db:
            def count(sql):
                return store.one(db.execute(sql))["n"]
            result["metrics"] = [
                dict(label="Bestellingen", value=count("SELECT COUNT(*) AS n FROM nv_orders WHERE is_test=0"), href="bestellingen", icon="cart"),
                dict(label="Openstaande retouren", value=count("SELECT COUNT(*) AS n FROM nv_returns WHERE is_test=0 AND status NOT IN ('Afgerond','Terugbetaald','Afgewezen (gemotiveerd)','Geannuleerd')"), href="retourbeheer", icon="upload"),
                dict(label="Verzendingen", value=count("SELECT COUNT(*) AS n FROM nv_shipments s JOIN nv_orders o ON o.id=s.order_id WHERE o.is_test=0"), href="verzendingen", icon="truck"),
                dict(label="Openstaande terugbetalingen", value=count("SELECT COUNT(*) AS n FROM nv_refunds WHERE is_test=0 AND status NOT IN ('bevestigd','handmatig_bevestigd','gesimuleerd','geannuleerd')"), href="terugbetalingen", icon="euro"),
                dict(label="Ingestelde leveranciers", value=count("SELECT COUNT(*) AS n FROM nv_supplier_settings"), href="leveranciers", icon="box")]
            result["recent_orders"] = store.rows(db.execute("SELECT id, order_number, customer_name, total_cents, status FROM nv_orders WHERE is_test=0 ORDER BY id DESC LIMIT 5"))
            result["recent_returns"] = store.rows(db.execute("SELECT id, return_number, status FROM nv_returns WHERE is_test=0 ORDER BY id DESC LIMIT 5"))
            result["activities"] = store.rows(db.execute("SELECT at, actor, action, entity, entity_id FROM nv_audit_log ORDER BY id DESC LIMIT 30"))
            for ret in store.rows(db.execute("SELECT * FROM nv_returns WHERE is_test=0 AND status NOT IN ('Afgerond','Terugbetaald','Afgewezen (gemotiveerd)','Geannuleerd')")):
                order = store.one(db.execute("SELECT * FROM nv_orders WHERE id=?", (ret["order_id"],)))
                refunds = store.rows(db.execute("SELECT * FROM nv_refunds WHERE return_id=?", (ret["id"],)))
                legal = orders.legal_view(ret, order, 3, refunds)
                result["tasks"].append(dict(label=ret["return_number"], status=ret["status"], warning=legal["level"] in ("rood", "oranje"),
                                            href="/dashboard?section=retourbeheer&id=" + str(ret["id"])))
            start, end = fin.period_bounds("maand", date.today())
            entries = fin.entries_in(db, start, end, False)
            result["finance"] = fin.profit_and_loss(entries) if entries else None
            result["finance_period"] = start.strftime("%m-%Y")
            result["euro"] = fin.euro
    except store.StoreUnavailable as exc:
        result["error"] = str(exc)
    return result


def integrations(woo):
    """Presence is 'Actie vereist', never 'Verbinding actief'. No automatic calls."""
    import os
    env = lambda k: bool(os.getenv(k, "").strip())
    cards = []
    def add(group, name, detail, section, configured=False, state=None, **query):
        cards.append(dict(group=group, name=name, detail=detail,
                          state=state or ("Actie vereist" if configured else "Voorbereid"),
                          href="/dashboard?" + urlencode(dict(section=section, **query)),
                          action="Instellingen bekijken", verified=False))
    add("Webshops", "NUVEMIXA Alwaysdata", "Eigen webshop. Synchronisatie en checkout moeten afzonderlijk worden geverifieerd.", "webshopbeheer", state="Actie vereist")
    add("Webshops", "WooCommerce", woo["label"] + ". " + woo["detail"], "woocommerce", state={"connected":"Verbinding actief", "error":"Verbinding mislukt", "configured_untested":"Actie vereist"}.get(woo["state"], "Niet gekoppeld"))
    cards[-1]["verified"] = woo["state"] == "connected"
    add("Betalingen", "Mollie", "Betalingen, webhooks en terugbetalingen; geen transacties vanuit dit overzicht.", "administratie", env("MOLLIE_API_KEY"), tab="koppelingen")
    add("Banken", "Zakelijke bank", "CSV-import en betaalafstemming beschikbaar. Automatische bankkoppeling nog niet aangesloten.", "administratie", tab="bank")
    add("E-mail", "Resend", "Templates en uitgaande wachtrij. Sleutel en afzender zijn geen bevestiging van aflevering.", "e-mailtemplates", env("RESEND_API_KEY") and env("CONTACT_FROM_EMAIL"))
    for name, key in (("Sendcloud", "SENDCLOUD_API_KEY"), ("AfterShip", "AFTERSHIP_API_KEY"), ("17TRACK", "TRACK17_API_KEY")):
        add("Verzendingen", name, "Trackingbron instellen; uitsluitend bevestigde gebeurtenissen tonen.", "verzendinstellingen", env(key))
    add("Verzendingen", "PostNL · DHL · DPD · UPS · GLS · FedEx · bpost", "Handmatige trackinglinks beschikbaar; automatische vervoerderskoppeling per aanbieder.", "track-trace")
    add("Administratie", "e-Boekhouden.nl", "Boekhoudexport voorbereiden en grootboeknummers afstemmen. Abonnement kan vereist zijn.", "administratie", env("EBOEKHOUDEN_API_TOKEN"), tab="koppelingen")
    from nv_supplier_integrations import view as supplier_view
    try:
        supplier_states = {s["name"]:s for s in supplier_view()["suppliers"]}
    except (RuntimeError, OSError):
        supplier_states = {}
    for name in ("EPROLO", "CJdropshipping", "BigBuy", "Syncee", "SaleHoo", "Nedis"):
        add("Leveranciers", name, "Leveranciersregister en bestaande koppelprocedure. Geen leveranciersbestelling uitvoeren.", "leverancierskoppelingen")
        if name in supplier_states:
            supplier = supplier_states[name]
            cards[-1]["state"] = {"Verbonden":"Verbinding actief", "Verbindingsfout":"Verbinding mislukt"}.get(supplier["status"], supplier["status"])
            cards[-1]["verified"] = supplier["status"] == "Verbonden"
            cards[-1]["last_sync"] = supplier["test"].get("at", "Niet bevestigd")
            cards[-1]["logo"] = supplier["logo"]
    for name in ("TikTok", "Instagram", "Facebook", "Threads", "YouTube", "Pinterest", "Google Ads", "Google Merchant Center"):
        add("Marketing", name, "Nog geen geverifieerde campagnebron. Geen betaalde campagnes geactiveerd.", "google-shopping" if name == "Google Merchant Center" else "marketing", state="Niet gekoppeld")
    add("AI en onderzoek", "OpenAI", "Bestaande AI-zoekfuncties met ongewijzigde budgetbeveiliging.", "onderzoek", env("OPENAI_API_KEY"))
    add("AI en onderzoek", "RankFix AI", "Afzonderlijke beveiligde applicatie; een ingestelde sleutel bevestigt geen werkende API.", "rankfix", env("RANKFIX_API_TOKEN"))
    return cards
