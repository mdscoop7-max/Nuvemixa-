"""Routes voor bestellingen, verzendingen, Track & Trace, retourbeheer, terugbetalingen en het retourformulier.

Alle beheerroutes controleren rechten via nv_permissions.allowed (eigenaar met 2FA heeft alles). Alle POST-routes
vallen onder de bestaande CSRF-controle van app.py; alleen de webhooks zijn daarvan uitgezonderd en worden
apart geverifieerd (handtekening of terugvragen bij de provider).
"""
import hashlib
import json
import secrets
import time
from collections import defaultdict

from flask import (Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request,
                   session, url_for)

import nv_freeze
import nv_orders as core
import nv_orders_store as store
from nv_orders import OrderError
from nv_orders_store import one, rows
from nv_permissions import allowed

bp = Blueprint("nv_orders", __name__)

ORDER_SECTIONS = ("bestellingen", "verzendingen", "track-trace", "retourbeheer", "terugbetalingen")
SUPPLIER_SECTIONS = ("leverancierskoppelingen", "verzendinstellingen", "retourinstellingen")
OTHER_SECTIONS = ("e-mailtemplates",)
WEBHOOK_ENDPOINTS = ("nv_orders.mollie_webhook", "nv_orders.tracking_webhook")


# ------------------------------------------------------------------ hulpfuncties ------------------------------------
def is_owner():
    from nv_dashboard_manager import admin
    return admin()


def actor():
    from nv_dashboard_manager import staff_current
    if is_owner():
        return "eigenaar"
    staff = staff_current() if current_app.extensions["nuvemixa_admin_configured"]() else None
    return f"medewerker:{staff['username'] or staff['email']}" if staff else "onbekend"


def need(*rights, owner_only=False):
    if owner_only and not is_owner():
        abort(403)
    if not allowed(*rights):
        abort(403)


def back(section, message="", ok=True, **params):
    if message:
        flash(message, "success" if ok else "error")
    return redirect(url_for("control", section=section, **params), code=303)


def _int(name, default=0):
    try:
        return int(request.form.get(name, default))
    except (TypeError, ValueError):
        raise OrderError("Ongeldige invoer.") from None


@bp.before_request
def frozen_guard():
    if request.method == "POST" and nv_freeze.frozen() and request.endpoint not in WEBHOOK_ENDPOINTS:
        return Response("Tijdelijk alleen-lezen (opslagmigratie).", 503)


@bp.errorhandler(store.StoreUnavailable)
def store_down(exc):
    if request.path.startswith("/dashboard"):
        return back(request.args.get("section") or "bestellingen", str(exc), ok=False)
    return jsonify(ok=False, error="Tijdelijk niet beschikbaar."), 503


def _categories():
    api = current_app.extensions.get("nuvemixa_catalog_api")
    return api[0] if api else {}


# ------------------------------------------------------------------ dashboardweergave ------------------------------
def _filter(items, q, keys):
    q = (q or "").strip().lower()
    if not q:
        return items
    return [i for i in items if any(q in str(i.get(k) or "").lower() for k in keys)]


def _sort(items, sort, allowed_keys, default):
    key = sort.lstrip("-") if sort else default
    if key not in allowed_keys:
        key = default
    return sorted(items, key=lambda i: (i.get(key) is None, str(i.get(key) or "")), reverse=sort.startswith("-") if sort else True)


def dashboard_view(section, args):
    """Context voor de nieuwe bestel- en leverancierssecties. Leest alleen; doet geen externe aanroepen."""
    if section not in ORDER_SECTIONS + SUPPLIER_SECTIONS + OTHER_SECTIONS:
        return None
    try:
        with store.connect() as db:
            return _view(db, section, args)
    except store.StoreUnavailable as exc:
        return {"error": str(exc), "section": section}


def _view(db, section, args):
    q, sort = args.get("q", "")[:80], args.get("sort", "")[:30]
    status_filter = args.get("status", "")[:60]
    warn = int(core.setting(db, "deadline_warning_days") or 3)
    orders = {o["id"]: o for o in rows(db.execute("SELECT * FROM nv_orders ORDER BY id DESC LIMIT 500"))}
    view = {"section": section, "q": q, "sort": sort, "status_filter": status_filter, "error": None,
            "can_manage": allowed("order_manage"), "can_refund": allowed("refund_manage"), "is_owner": is_owner(),
            "settings": {k: core.setting(db, k) for k in store.DEFAULT_SETTINGS}, "backend": store.backend(),
            "statuses": core.RETURN_STATUSES, "kinds": core.RETURN_KINDS, "origins": core.ORIGINS,
            "automatic_origins": core.AUTOMATIC_ORIGINS, "carriers": core.CARRIERS, "shipment_statuses": core.SHIPMENT_STATUSES,
            "refund_statuses": core.REFUND_STATUSES, "euro": core.euro, "mask": core.mask_email, "nonce": secrets.token_urlsafe(18),
            "providers": {k: dict(v, configured=bool(v["env"] and core.os.getenv(v["env"], "").strip())) for k, v in core.TRACKING_PROVIDERS.items()}, "methods": core.SUPPLIER_METHODS,
            "mollie_key": bool(core._mollie_key()), "resend": core.os.getenv("RESEND_API_KEY", "") != "" and core.os.getenv("CONTACT_FROM_EMAIL", "") != ""}
    suppliers = core.known_suppliers(db)
    view["suppliers"] = suppliers
    detail_id = args.get("id", "")
    if section == "bestellingen":
        items = list(orders.values())
        lines = defaultdict(list)
        for l in rows(db.execute("SELECT * FROM nv_order_lines")):
            lines[l["order_id"]].append(l)
        ship = defaultdict(int)
        for s in rows(db.execute("SELECT order_id FROM nv_shipments WHERE kind = 'bestelling'")):
            ship[s["order_id"]] += 1
        rets = defaultdict(int)
        for r in rows(db.execute("SELECT order_id FROM nv_returns")):
            rets[r["order_id"]] += 1
        for o in items:
            o["lines"], o["shipments"], o["returns"] = lines[o["id"]], ship[o["id"]], rets[o["id"]]
            o["suppliers"] = sorted({l["supplier_slug"] or "—" for l in lines[o["id"]]})
        items = _filter(items, q, ("order_number", "customer_name", "customer_email", "status", "source"))
        view["order_filters"] = [("nieuw","Nieuwe bestellingen"),("betaald","Betaald"),("behandeling","In behandeling"),
            ("leverancier","Bij leverancier"),("verzonden","Verzonden"),("geleverd","Geleverd"),("retour","Retour aangevraagd"),("geannuleerd","Geannuleerd")]
        aliases = {"nieuw": {"Ontvangen", "pending", "Nieuw"}, "betaald": {"Betaald", "paid"},
            "behandeling": {"In behandeling", "processing"}, "leverancier": {"Bij leverancier"},
            "verzonden": {"Verzonden", "fulfilled"}, "geleverd": {"Afgeleverd", "Geleverd", "completed"},
            "geannuleerd": {"Geannuleerd", "cancelled", "failed", "expired"}}
        if status_filter == "retour":
            items = [o for o in items if o["returns"]]
        elif status_filter in aliases:
            items = [o for o in items if o["status"] in aliases[status_filter]]
        view["orders"] = _sort(items, sort, ("ordered_at", "order_number", "total_cents", "status"), "ordered_at")
        view["sources"] = _order_sources()
        if detail_id.isdigit() and int(detail_id) in orders:
            view["detail"] = _order_detail(db, orders[int(detail_id)], warn)
    elif section in ("verzendingen", "track-trace"):
        items = rows(db.execute("SELECT * FROM nv_shipments ORDER BY id DESC LIMIT 500"))
        for s in items:
            o = orders.get(s["order_id"], {})
            s.update(order_number=o.get("order_number", ""), customer=o.get("customer_name", ""), is_test=o.get("is_test", 0),
                     carrier_name=core.CARRIERS.get(s["carrier"], (s["carrier"],))[0], issue=core.shipment_issue(s),
                     supplier=suppliers.get(s["supplier_slug"], s["supplier_slug"]))
        if section == "verzendingen":
            items = [s for s in items if s["kind"] == "bestelling"]
        items = _filter(items, q, ("order_number", "tracking_number", "customer", "carrier_name", "last_status", "supplier"))
        if status_filter == "problemen":
            items = [s for s in items if s["issue"]]
        elif status_filter in ("bestelling", "retour"):
            items = [s for s in items if s["kind"] == status_filter]
        view["shipments"] = _sort(items, sort, ("shipped_at", "expected_at", "last_status", "last_sync_at"), "shipped_at")
        view["order_choices"] = list(orders.values())[:200]
        view["return_choices"] = rows(db.execute("SELECT id, return_number, order_id FROM nv_returns ORDER BY id DESC LIMIT 200"))
        if detail_id.isdigit():
            s = one(db.execute("SELECT * FROM nv_shipments WHERE id = ?", (int(detail_id),)))
            if s:
                view["shipment_detail"] = {"shipment": s, "events": rows(db.execute(
                    "SELECT * FROM nv_shipment_events WHERE shipment_id = ? ORDER BY at DESC", (s["id"],)))}
    elif section == "retourbeheer":
        view["stats"] = core.return_stats(db, warn)
        refunds = defaultdict(list)
        for r in rows(db.execute("SELECT * FROM nv_refunds")):
            refunds[r["return_id"]].append(r)
        import nv_returns_flow as flow
        logs, ships = defaultdict(list), defaultdict(list)
        for e in rows(db.execute("SELECT * FROM nv_return_status_log ORDER BY id")):
            logs[e["return_id"]].append(e)
        for sh in rows(db.execute("SELECT * FROM nv_shipments WHERE return_id IS NOT NULL")):
            ships[sh["return_id"]].append(sh)
        items = rows(db.execute("SELECT * FROM nv_returns ORDER BY id DESC LIMIT 500"))
        buckets = {k: 0 for k in flow.BUCKETS}
        for r in items:
            o = orders.get(r["order_id"], {})
            r.update(order_number=o.get("order_number", ""), legal=core.legal_view(r, o, warn, refunds[r["id"]]),
                     supplier=suppliers.get(r["supplier_slug"], r["supplier_slug"] or "Niet gekoppeld"))
            r["deadline_sort"] = str(r["legal"].get("effective") or "9999")
            r["phases"], r["current"], r["facts"] = flow.phases(r, logs[r["id"]], refunds[r["id"]], ships[r["id"]])
            r["bucket"] = flow.bucket(r, r["legal"], r["facts"])
            buckets[r["bucket"]] += 1
        view["buckets"], view["bucket_meta"] = buckets, flow.BUCKETS
        items = _filter(items, q, ("return_number", "order_number", "customer_name", "customer_email", "supplier", "status"))
        if status_filter.startswith("kaart:"):
            items = [r for r in items if r["bucket"] == status_filter[6:]]
        elif status_filter == "open":
            items = [r for r in items if r["status"] in core.OPEN_STATUSES]
        elif status_filter in ("rood", "oranje"):
            items = [r for r in items if r["legal"]["level"] == status_filter and r["status"] in core.OPEN_STATUSES]
        elif status_filter in core.RETURN_STATUSES:
            items = [r for r in items if r["status"] == status_filter]
        view["returns"] = _sort(items, sort, ("created_at", "status", "deadline_sort", "return_number"), "created_at")
        view["order_choices"] = list(orders.values())[:200]
        if not detail_id.isdigit() and view["returns"]:
            first_open = next((r for r in view["returns"] if r["status"] in core.OPEN_STATUSES), view["returns"][0])
            detail_id = str(first_open["id"])
        if detail_id.isdigit():
            r = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (int(detail_id),)))
            if r:
                detail = _return_detail(db, r, orders.get(r["order_id"]) or one(
                    db.execute("SELECT * FROM nv_orders WHERE id = ?", (r["order_id"],))), warn, suppliers)
                detail["phases"], detail["current"], detail["facts"] = flow.phases(
                    r, list(reversed(detail["log"])), detail["refunds"], detail["shipments"])
                detail["current_phase"] = next((p for p in detail["phases"] if p["key"] == detail["current"]), None)
                detail["reject_grounds"] = [(g, flow.REJECT_GROUNDS[g]) for g in flow.reject_grounds(r)]
                detail["discount"] = int(detail["order"].get("discount_cents") or 0)
                view["return_detail"] = detail
        view["email_choices"] = EMAIL_CHOICES
    elif section == "terugbetalingen":
        returns = {r["id"]: r for r in rows(db.execute("SELECT * FROM nv_returns"))}
        refunds = defaultdict(list)
        all_refunds = rows(db.execute("SELECT * FROM nv_refunds ORDER BY id DESC"))
        for r in all_refunds:
            refunds[r["return_id"]].append(r)
        overview = []
        for ret in returns.values():
            o = orders.get(ret["order_id"]) or {}
            if not o:
                continue
            legal = core.legal_view(ret, o, warn, refunds[ret["id"]])
            proposal = core.refund_proposal(db, ret, o)
            overview.append({"ret": ret, "order": o, "legal": legal, "proposal": proposal, "refunds": refunds[ret["id"]],
                             "deadline_sort": str(legal.get("effective") or "9999")})
        overview = [x for x in overview if not q or q.lower() in (x["ret"]["return_number"] + x["order"]["order_number"]).lower()]
        if status_filter in ("rood", "oranje", "groen"):
            overview = [x for x in overview if x["legal"]["level"] == status_filter]
        elif status_filter == "open":
            overview = [x for x in overview if not any(r["status"] in core.REFUND_DONE for r in x["refunds"])]
        view["refund_rows"] = sorted(overview, key=lambda x: x["deadline_sort"])
        view["refunds_total"] = sum(int(r["amount_cents"]) for r in all_refunds if r["status"] in ("bevestigd", "handmatig_bevestigd") and not r["is_test"])
    elif section in SUPPLIER_SECTIONS:
        view["supplier_settings"] = [core.supplier_settings(db, slug) | {"name": name} for slug, name in suppliers.items()]
        view["mappings"] = rows(db.execute("SELECT * FROM nv_product_suppliers ORDER BY product_key LIMIT 300"))
        view["unmapped"] = rows(db.execute("SELECT DISTINCT product_id, sku, name FROM nv_order_lines WHERE supplier_slug = '' LIMIT 50"))
    elif section == "e-mailtemplates":
        view["templates"] = [core.template(db, k) for k in core.EMAIL_TEMPLATES]
        view["placeholders"] = core.PLACEHOLDERS
        view["outbox"] = rows(db.execute("SELECT id, template_key, to_email, subject, status, error, created_at, sent_at"
                                         " FROM nv_email_outbox ORDER BY id DESC LIMIT 60"))
        if args.get("preview") in core.EMAIL_TEMPLATES:
            t = core.template(db, args["preview"])
            sample = core.email_values({"order_number": "NV-VOORBEELD", "customer_name": "Voorbeeldklant"},
                                       {"return_number": "RET-VOORBEELD"}, {"bedrag": "€ 24,95", "trackinglink": "https://jouw.postnl.nl/track-and-trace/3SVOORBEELD",
                                                                           "trackingnummer": "3SVOORBEELD", "vervoerder": "PostNL",
                                                                           "instructies": "Verpak het product zorgvuldig.", "labellink": "https://example.invalid/label"})
            view["preview"] = {"key": t["key"], "subject": core.render_text(t["subject"], sample),
                               "html": core.render_html(core.render_text(t["subject"], sample), core.render_text(t["body"], sample))}
    view["audit"] = rows(db.execute("SELECT * FROM nv_audit_log ORDER BY id DESC LIMIT 25")) if is_owner() else []
    return view


def _order_sources():
    import os
    from nv_woo_bridge import read_configuration_present
    return [
        {"name": "NUVEMIXA-webshop (Alwaysdata)", "state": "Simulatiecheckout",
         "detail": "Eigen checkout in simulatie. De nieuwe testkoppeling gebruikt ondertekende berichten en een permanente wachtrij; installatie en activering op Alwaysdata staan nog open."},
        {"name": "WooCommerce", "state": "Ingesteld (alleen-lezen import)" if read_configuration_present() else "Niet ingesteld",
         "detail": "Alleen gebruiken als WooCommerce werkelijk de orderbron wordt. Import is handmatig en alleen-lezen."},
        {"name": "Mollie (betalingen)", "state": "Sleutel aanwezig" if os.getenv("MOLLIE_API_KEY") else "Niet ingesteld",
         "detail": "Nodig voor terugbetalingen via de oorspronkelijke betaalmethode."},
    ]


def _order_detail(db, order, warn):
    return {"order": order, "lines": core.order_lines(db, order["id"]),
            "shipments": rows(db.execute("SELECT * FROM nv_shipments WHERE order_id = ? ORDER BY id", (order["id"],))),
            "returns": rows(db.execute("SELECT * FROM nv_returns WHERE order_id = ? ORDER BY id", (order["id"],))),
            "refunds": rows(db.execute("SELECT * FROM nv_refunds WHERE order_id = ? ORDER BY id", (order["id"],))),
            "refunded": core.order_refunded(db, order["id"])}


def _return_detail(db, ret, order, warn, suppliers):
    refunds = rows(db.execute("SELECT * FROM nv_refunds WHERE return_id = ? ORDER BY id", (ret["id"],)))
    return {"ret": ret, "order": order, "lines": core.return_lines(db, ret["id"]),
            "log": rows(db.execute("SELECT * FROM nv_return_status_log WHERE return_id = ? ORDER BY id DESC", (ret["id"],))),
            "files": rows(db.execute("SELECT id, kind, filename, mime, size_bytes, uploaded_at FROM nv_return_files"
                                     " WHERE return_id = ? OR (return_id IS NULL AND request_group = ?) ORDER BY id", (ret["id"], ret["request_group"]))),
            "shipments": rows(db.execute("SELECT * FROM nv_shipments WHERE return_id = ? ORDER BY id", (ret["id"],))),
            "siblings": rows(db.execute("SELECT id, return_number, supplier_slug, status FROM nv_returns WHERE request_group = ? AND id <> ?",
                                        (ret["request_group"], ret["id"]))),
            "refunds": refunds, "legal": core.legal_view(ret, order, warn, refunds), "proposal": core.refund_proposal(db, ret, order),
            "supplier": core.supplier_settings(db, ret["supplier_slug"]) if ret["supplier_slug"] else None,
            "supplier_name": suppliers.get(ret["supplier_slug"], ret["supplier_slug"] or "Niet gekoppeld"),
            "mails": rows(db.execute("SELECT template_key, status, created_at FROM nv_email_outbox WHERE return_id = ? ORDER BY id", (ret["id"],)))}


# ------------------------------------------------------------------ beheer: bestellingen ---------------------------
@bp.post("/dashboard/bestellingen/test-bestelling")
def order_test_create():
    need("order_manage")
    multi = request.form.get("multi") != "0"
    with store.connect() as db:
        order = core.create_test_order(db, actor(), ("test-leverancier-a", "test-leverancier-b") if multi else ("test-leverancier-a",))
    core.deliver_outbox(actor())
    return back("bestellingen", f"Testbestelling {order['order_number']} aangemaakt (fictieve klant, niets verstuurd).", id=order["id"])


@bp.post("/dashboard/bestellingen/woocommerce-import")
def order_woo_import():
    need(owner_only=True)
    from nv_woo_bridge import CommerceConnectionError, _fetch, _readonly_config
    try:
        config = _readonly_config()
        if config is None:
            return back("bestellingen", "WooCommerce is niet ingesteld; er is niets geïmporteerd.", ok=False)
        base, key, secret, host = config
        raw = _fetch(base, (key, secret), "orders?per_page=50&orderby=date&order=desc", host)
    except CommerceConnectionError as exc:
        return back("bestellingen", str(exc), ok=False)
    with store.connect() as db:
        created = core.woocommerce_orders_to_register(db, raw, actor())
    return back("bestellingen", f"{created} nieuwe WooCommerce-bestelling(en) overgenomen (alleen-lezen).")


@bp.post("/dashboard/bestellingen/<int:order_id>/afgeleverd")
def order_delivered(order_id):
    need("order_manage")
    try:
        with store.connect() as db:
            core.set_delivered(db, order_id, request.form.get("delivered_at", ""), actor())
    except OrderError as exc:
        return back("bestellingen", str(exc), ok=False, id=order_id)
    return back("bestellingen", "Leverdatum geregistreerd (start bedenktijd).", id=order_id)


# ------------------------------------------------------------------ beheer: verzendingen & Track & Trace ----------
@bp.post("/dashboard/verzendingen/nieuw")
def shipment_add():
    need("order_manage")
    target = request.form.get("next", "verzendingen")
    target = target if target in ("verzendingen", "track-trace", "retourbeheer", "bestellingen") else "verzendingen"
    try:
        kind = request.form.get("kind", "bestelling")
        return_id = _int("return_id") or None
        with store.connect() as db:
            if return_id:
                ret = one(db.execute("SELECT order_id, supplier_slug FROM nv_returns WHERE id = ?", (return_id,)))
                if not ret:
                    raise OrderError("Retour niet gevonden.")
                order_id, supplier = ret["order_id"], ret["supplier_slug"]
                kind = "retour"
            else:
                order_id, supplier = _int("order_id"), request.form.get("supplier_slug", "")[:60]
                if not one(db.execute("SELECT id FROM nv_orders WHERE id = ?", (order_id,))):
                    raise OrderError("Kies een bestaande bestelling.")
            shipment = core.add_shipment(db, order_id, request.form.get("carrier", ""), request.form.get("tracking_number", ""),
                                         kind, actor(), "handmatig", return_id, supplier, request.form.get("shipped_at") or None,
                                         request.form.get("expected_at") or None, request.form.get("tracking_url", "").strip())
    except OrderError as exc:
        return back(target, str(exc), ok=False)
    core.deliver_outbox(actor())
    if target == "retourbeheer" and return_id:
        return back(target, "Retourzending geregistreerd.", id=return_id)
    return back(target, f"Zending {shipment['tracking_number']} toegevoegd.", id=shipment["id"] if target != "bestellingen" else order_id)


@bp.post("/dashboard/verzendingen/<int:shipment_id>/status")
def shipment_status(shipment_id):
    need("order_manage")
    try:
        with store.connect() as db:
            core.record_shipment_event(db, shipment_id, request.form.get("status", ""), None,
                                       request.form.get("description", "").strip() or "Handmatig bijgewerkt", "handmatig", actor(),
                                       expected_at=request.form.get("expected_at") or None)
    except OrderError as exc:
        return back("track-trace", str(exc), ok=False, id=shipment_id)
    core.deliver_outbox(actor())
    return back("track-trace", "Status handmatig bijgewerkt.", id=shipment_id)


@bp.post("/dashboard/verzendingen/<int:shipment_id>/sync")
def shipment_sync(shipment_id):
    need("order_manage")
    message = core.sync_shipment(shipment_id, actor())
    core.deliver_outbox(actor())
    return back("track-trace", message, id=shipment_id)


@bp.post("/dashboard/verzendingen/sync-alle")
def shipment_sync_all():
    need("order_manage")
    with store.connect() as db:
        ids = [r["id"] for r in rows(db.execute("SELECT id FROM nv_shipments WHERE last_status <> 'Afgeleverd' ORDER BY id DESC LIMIT 40"))]
    results = [core.sync_shipment(i, actor()) for i in ids]
    core.deliver_outbox(actor())
    return back("track-trace", f"{len(ids)} open zending(en) gecontroleerd." + (f" Laatste melding: {results[-1]}" if results else ""))


# ------------------------------------------------------------------ beheer: retourbeheer ---------------------------
def _selection_from_form():
    selection = {}
    for key, value in request.form.items():
        if key.startswith("qty_") and key[4:].isdigit():
            try:
                selection[int(key[4:])] = int(value or 0)
            except ValueError:
                raise OrderError("Ongeldig aantal.") from None
    return selection


@bp.post("/dashboard/retouren/handmatig")
def return_manual_create():
    need("order_manage")
    try:
        with store.connect() as db:
            order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (_int("order_id"),)))
            if not order:
                raise OrderError("Kies een bestaande bestelling.")
            created, new = core.create_return_request(db, order, _selection_from_form(), request.form.get("kind", ""),
                                                      request.form.get("reason", ""), request.form.get("note", ""), "", "",
                                                      "handmatig", actor(), request.form.get("collected") == "1")
    except OrderError as exc:
        return back("retourbeheer", str(exc), ok=False)
    _auto_forward([r["id"] for r in created])
    core.deliver_outbox(actor())
    return back("retourbeheer", ("Retour aangemaakt: " if new else "Bestond al: ") + ", ".join(r["return_number"] for r in created),
                id=created[0]["id"])


def _auto_forward(return_ids):
    for rid in return_ids:
        try:
            core.forward_return(rid, "automatisch")
        except (OrderError, store.StoreUnavailable):
            current_app.logger.warning("Automatisch doorsturen retour %s niet gelukt", rid)


RETURN_ACTIONS = ("status", "doorsturen", "handmatig-aangemeld", "bevestiging", "ontvangen", "verzendbewijs", "label",
                  "instructies", "afronden", "probleem", "status-sync", "ophalen", "beoordelen", "notitie", "info-vragen",
                  "afwijzen", "email")
# Acties die pas mogen nadat de retour is beoordeeld (fase 'controleren' afgerond).
NEEDS_REVIEW = ("doorsturen", "handmatig-aangemeld", "bevestiging", "label", "instructies", "ontvangen", "verzendbewijs",
                "status-sync", "afwijzen")
EMAIL_CHOICES = ("retourinstructies", "retourlabel_beschikbaar", "aanvullende_informatie", "retour_ontvangen")


def _flow(db, ret):
    import nv_returns_flow as flow
    log = rows(db.execute("SELECT * FROM nv_return_status_log WHERE return_id = ? ORDER BY id", (ret["id"],)))
    refunds = rows(db.execute("SELECT * FROM nv_refunds WHERE return_id = ?", (ret["id"],)))
    shipments = rows(db.execute("SELECT * FROM nv_shipments WHERE return_id = ?", (ret["id"],)))
    return flow.phases(ret, log, refunds, shipments)


@bp.post("/dashboard/retouren/<int:return_id>/<action>")
def return_action(return_id, action):
    need("order_manage")
    if action not in RETURN_ACTIONS:
        abort(404)
    who, message = actor(), ""
    try:
        if action == "doorsturen":
            _, message = core.forward_return(return_id, who)
        elif action == "status-sync":
            message = core.sync_supplier_status(return_id, who)
        else:
            with store.connect() as db:
                ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
                if not ret:
                    raise OrderError("Retour niet gevonden.")
                order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (ret["order_id"],)))
                note = request.form.get("note", "").strip()[:500]
                phase_list, _current, facts = _flow(db, ret)
                if action in NEEDS_REVIEW and not facts["reviewed"]:
                    raise OrderError("Beoordeel eerst de retour (fase 2) voordat je deze stap uitvoert.")
                if facts["closed"] and action not in ("notitie",):
                    raise OrderError("Dit dossier is afgesloten; alleen een interne notitie is nog mogelijk.")
                if action == "afronden" and not next(p for p in phase_list if p["key"] == "afgerond")["allowed"]:
                    raise OrderError("Afsluiten kan pas na een bevestigde terugbetaling of een gemotiveerde afwijzing.")
                if action == "beoordelen":
                    if facts["reviewed"]:
                        raise OrderError("Deze retour is al beoordeeld.")
                    core.set_return_status(db, return_id, "In behandeling", "handmatig", who, note or "Retour beoordeeld en in behandeling genomen.")
                    message = "Retour beoordeeld. Volgende stap: leverancier informeren."
                elif action == "notitie":
                    if len(note) < 3:
                        raise OrderError("Schrijf een notitie.")
                    core.log_status(db, return_id, ret["status"], ret["status"], "handmatig", who, "Interne notitie: " + note)
                    message = "Interne notitie opgeslagen (niet zichtbaar voor de klant)."
                elif action == "info-vragen":
                    question = request.form.get("vraag", "").strip()[:2000]
                    if len(question) < 10:
                        raise OrderError("Beschrijf welke informatie je nodig hebt.")
                    core.queue_email(db, "aanvullende_informatie", order, ret, {"instructies": question},
                                     f"return:{return_id}:info:{hashlib.sha256(question.encode()).hexdigest()[:10]}")
                    core.log_status(db, return_id, ret["status"], ret["status"], "handmatig", who, "Aanvullende informatie gevraagd aan klant.")
                    message = "Vraag aan de klant in de e-mailwachtrij gezet."
                elif action == "afwijzen":
                    import nv_returns_flow as flow
                    ground = request.form.get("grond", "")
                    motivation = request.form.get("motivering", "").strip()[:2000]
                    if ground not in flow.reject_grounds(ret):
                        raise OrderError("Deze afwijzingsgrond is voor deze retour wettelijk niet toegestaan.")
                    if facts["refunded"] or facts["refund_open"]:
                        raise OrderError("Er is al een terugbetaling gestart; afwijzen is niet meer mogelijk.")
                    if len(motivation) < 20 or request.form.get("bevestigd") != "1":
                        raise OrderError("Geef een duidelijke motivering (minimaal 20 tekens) en bevestig de afwijzing.")
                    reason = f"{flow.REJECT_GROUNDS[ground]}. {motivation}"
                    core.set_return_status(db, return_id, "Afgewezen (gemotiveerd)", "handmatig", who, reason[:500])
                    core.queue_email(db, "retour_afgewezen", order, ret, {"instructies": reason}, f"return:{return_id}:afgewezen")
                    message = "Retour gemotiveerd afgewezen; bericht aan de klant in de wachtrij."
                elif action == "email":
                    key = request.form.get("template", "")
                    if key not in EMAIL_CHOICES:
                        raise OrderError("Kies een e-mailtemplate.")
                    text = request.form.get("instructies", "").strip()[:3000]
                    core.queue_email(db, key, order, ret, {"instructies": text, "labellink": ret["label_url"]},
                                     f"return:{return_id}:mail:{key}:{request.form.get('nonce', '')[:20]}")
                    core.log_status(db, return_id, ret["status"], ret["status"], "handmatig", who, f"E-mail '{key}' voorbereid.")
                    message = "E-mail voorbereid en in de wachtrij gezet (verzending volgt de testfase-instellingen)."
                elif action == "status":
                    core.set_return_status(db, return_id, request.form.get("status", ""), "handmatig", who, note or "Handmatig gewijzigd.")
                    message = "Status gewijzigd."
                elif action == "handmatig-aangemeld":
                    core.forward_manual(db, return_id, request.form.get("rma", ""), who)
                    message = "Handmatige aanmelding bij de leverancier geregistreerd."
                elif action == "bevestiging":
                    core.confirm_by_supplier(db, return_id, request.form.get("rma", ""), who)
                    message = "Bevestiging van de leverancier geregistreerd."
                elif action == "ontvangen":
                    core.mark_received(db, return_id, request.form.get("received_at", ""), "handmatig", who)
                    message = "Ontvangst van het retourproduct geregistreerd."
                elif action == "verzendbewijs":
                    core.mark_proof(db, return_id, "handmatig", who, note or "Verzendbewijs ontvangen (handmatig geregistreerd).")
                    message = "Verzendbewijs geregistreerd."
                elif action == "label":
                    url = request.form.get("label_url", "").strip()
                    if not url.startswith("https://"):
                        raise OrderError("Labellink moet met https:// beginnen.")
                    core.set_return_status(db, return_id, "Retourlabel beschikbaar", "handmatig", who, "Retourlabel toegevoegd.", label_url=url[:500])
                    core.queue_email(db, "retourlabel_beschikbaar", order, ret, {"labellink": url}, f"return:{return_id}:label")
                    message = "Retourlabel opgeslagen; klantmail in de wachtrij."
                elif action == "instructies":
                    text = request.form.get("instructies", "").strip()[:3000]
                    s = core.supplier_settings(db, ret["supplier_slug"]) if ret["supplier_slug"] else {}
                    if not text:
                        text = "\n".join(x for x in (f"Retouradres: {s.get('return_address')}" if s.get("return_address") else "",
                                                     f"Voorwaarden: {s.get('return_conditions')}" if s.get("return_conditions") else "",
                                                     f"RMA/retournummer: {ret['supplier_rma']}" if ret["supplier_rma"] else "") if x)
                    if not text:
                        raise OrderError("Vul retourinstructies in of stel het retouradres van de leverancier in.")
                    core.set_return_status(db, return_id, "Retourinstructies verzonden", "handmatig", who, "Retourinstructies naar klant.")
                    core.queue_email(db, "retourinstructies", order, ret, {"instructies": text}, f"return:{return_id}:instructies:{hashlib.sha256(text.encode()).hexdigest()[:10]}")
                    message = "Retourinstructies in de wachtrij gezet."
                elif action == "ophalen":
                    db.execute("UPDATE nv_returns SET collected_by_nuvemixa = 1 WHERE id = ?", (return_id,))
                    core.log_status(db, return_id, ret["status"], ret["status"], "handmatig", who,
                                    "NUVEMIXA haalt het product zelf op: geen opschorting van de terugbetaling.")
                    message = "Ophalen door NUVEMIXA geregistreerd."
                elif action == "afronden":
                    core.set_return_status(db, return_id, "Afgerond", "handmatig", who, note or "Retour afgerond.")
                    core.queue_email(db, "retour_afgerond", order, ret, {}, f"return:{return_id}:afgerond")
                    message = "Retour afgerond."
                elif action == "probleem":
                    core.set_return_status(db, return_id, "Probleem met retour", "handmatig", who, note or "Probleem gemeld.")
                    message = "Probleem geregistreerd."
                store.audit(db, who, f"retour_{action}", "retour", ret["return_number"], note)
    except OrderError as exc:
        return back("retourbeheer", str(exc), ok=False, id=return_id)
    core.deliver_outbox(who)
    return back("retourbeheer", message, id=return_id)


@bp.get("/dashboard/retouren/bestand/<int:file_id>")
def return_file(file_id):
    need("order_view", "order_manage")
    with store.connect() as db:
        f = one(db.execute("SELECT * FROM nv_return_files WHERE id = ?", (file_id,)))
        if f:
            store.audit(db, actor(), "bestand_bekeken", "retourbestand", file_id)
    if not f:
        abort(404)
    resp = Response(bytes(f["content"]), mimetype=f["mime"])
    disposition = "inline" if f["mime"].startswith("image/") else "attachment"
    resp.headers["Content-Disposition"] = f'{disposition}; filename="{f["filename"]}"'
    resp.headers.update({"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
                         "Content-Security-Policy": "default-src 'none'; img-src 'self'; sandbox"})
    return resp


# ------------------------------------------------------------------ beheer: terugbetalingen ------------------------
@bp.post("/dashboard/terugbetalingen/nieuw")
def refund_create():
    need("refund_manage")
    try:
        return_id = _int("return_id")
        amount, shipping = core.cents(request.form.get("amount", "")), core.cents(request.form.get("shipping", "0") or "0")
        with store.connect() as db:
            refund_id = core.create_refund(db, return_id, amount, shipping, request.form.get("nonce", ""), actor(),
                                           request.form.get("other_method_consent") == "1", request.form.get("note", ""))
    except OrderError as exc:
        return back("terugbetalingen", str(exc), ok=False)
    state, message = core.execute_refund(refund_id, actor())
    core.deliver_outbox(actor())
    return back("terugbetalingen", message, ok=state != "mislukt")


@bp.post("/dashboard/terugbetalingen/<int:refund_id>/<action>")
def refund_action(refund_id, action):
    need("refund_manage")
    try:
        if action == "status":
            message = core.refresh_refund(refund_id, actor())
        elif action == "bevestigen":
            with store.connect() as db:
                core.confirm_refund_manually(db, refund_id, request.form.get("provider_reference", ""), actor())
            message = "Terugbetaling als uitgevoerd geregistreerd."
        else:
            abort(404)
    except OrderError as exc:
        return back("terugbetalingen", str(exc), ok=False)
    core.deliver_outbox(actor())
    return back("terugbetalingen", message)


@bp.post("/dashboard/terugbetalingen/provider-test")
def refund_provider_test():
    need(owner_only=True)
    from nuvemixa_integrations import mollie_readonly_check
    result = mollie_readonly_check()
    ok = result.get("state") in ("connected_test", "connected_live_credentials")
    with store.connect() as db:
        store.set_setting(db, "refunds_provider_tested", "1" if ok else "0", actor())
        if not ok:
            store.set_setting(db, "refunds_auto_enabled", "0", actor())
    return back("terugbetalingen", f"Mollie-verbindingstest: {result.get('message', '')}", ok=ok)


# ------------------------------------------------------------------ beheer: instellingen -----------------------------
SWITCHES = {"customer_emails_live": "Klantmails echt versturen", "supplier_forward_live": "Retouren echt naar leveranciers sturen",
            "refunds_auto_enabled": "Automatische terugbetalingen via Mollie"}


@bp.post("/dashboard/bestellingen/instellingen")
def order_settings():
    need(owner_only=True)
    target = request.form.get("next", "retourbeheer")
    target = target if target in ORDER_SECTIONS + OTHER_SECTIONS + SUPPLIER_SECTIONS else "retourbeheer"
    key, value = request.form.get("key", ""), request.form.get("value", "0")
    with store.connect() as db:
        if key in SWITCHES:
            if value == "1" and request.form.get("consent") != "1":
                return back(target, "Bevestig eerst uitdrukkelijk dat je toestemming geeft.", ok=False)
            if key == "refunds_auto_enabled" and value == "1" and core.setting(db, "refunds_provider_tested") != "1":
                return back(target, "Test eerst de Mollie-verbinding.", ok=False)
            store.set_setting(db, key, "1" if value == "1" else "0", actor())
        elif key == "tracking_provider" and value in ("geen", "17track", "aftership"):
            store.set_setting(db, key, value, actor())
        elif key == "deadline_warning_days" and value.isdigit() and 1 <= int(value) <= 10:
            store.set_setting(db, key, value, actor())
        else:
            return back(target, "Onbekende instelling.", ok=False)
    return back(target, "Instelling opgeslagen.")


# ------------------------------------------------------------------ beheer: leveranciers --------------------------
@bp.post("/dashboard/leveranciers/instellingen/<slug>/<group>")
def supplier_save(slug, group):
    target = {"koppeling": "leverancierskoppelingen", "verzending": "verzendinstellingen", "retour": "retourinstellingen"}.get(group)
    if target is None:
        abort(404)
    if group == "koppeling":
        need(owner_only=True)   # API-configuratie: alleen de eigenaar
    else:
        need("supplier_manage")
    try:
        with store.connect() as db:
            warning = core.save_supplier_settings(db, slug, request.form.get("name", ""), request.form, group, actor())
    except OrderError as exc:
        return back(target, str(exc), ok=False)
    return back(target, warning or "Instellingen opgeslagen.", ok=not warning)


@bp.post("/dashboard/leveranciers/instellingen/<slug>/test")
def supplier_test(slug):
    need(owner_only=True)
    ok, message = core.test_supplier_connection(core.slugify(slug), actor())
    return back("leverancierskoppelingen", f"{'Geslaagd' if ok else 'Mislukt'}: {message}", ok=ok)


@bp.post("/dashboard/leveranciers/product-koppeling")
def supplier_map_product():
    need("supplier_manage")
    try:
        with store.connect() as db:
            core.map_product_supplier(db, request.form.get("product_key", "").strip(), request.form.get("supplier_slug", ""), actor())
    except OrderError as exc:
        return back("retourinstellingen", str(exc), ok=False)
    return back("retourinstellingen", "Product gekoppeld aan leverancier.")


# ------------------------------------------------------------------ beheer: e-mailtemplates ------------------------
@bp.post("/dashboard/e-mailtemplates/<key>")
def template_save(key):
    need("order_manage")
    try:
        with store.connect() as db:
            core.save_template(db, key, request.form.get("subject", ""), request.form.get("body", ""), actor())
    except OrderError as exc:
        return back("e-mailtemplates", str(exc), ok=False)
    return back("e-mailtemplates", "Template opgeslagen.", preview=key)


@bp.post("/dashboard/e-mailtemplates/wachtrij/<int:mail_id>")
def outbox_retry(mail_id):
    need("order_manage")
    state = (core.deliver_outbox(actor(), only_id=mail_id) or ["niet gevonden"])[0]
    return back("e-mailtemplates", f"Resultaat: {state}.", ok=state in ("verzonden", "onderdrukt", "testmodus"))


# ------------------------------------------------------------------ webhooks -----------------------------------------
_HITS = defaultdict(list)


def _rate_limited(bucket, limit=60, window=60):
    stamp = time.monotonic()
    hits = [t for t in _HITS[bucket] if stamp - t < window]
    hits.append(stamp)
    _HITS[bucket] = hits
    return len(hits) > limit


@bp.post("/webhooks/nuvemixa/mollie")
def mollie_webhook():
    if _rate_limited("mollie"):
        return Response(status=429)
    result = core.handle_mollie_webhook(request.form.get("id", ""))
    return Response(status=200 if result != "ongeldig" else 400)


@bp.post("/webhooks/nuvemixa/tracking/<provider>")
def tracking_webhook(provider):
    if provider not in ("17track", "aftership") or _rate_limited("tracking:" + provider):
        abort(404)
    raw = request.get_data(cache=False)[:200_000]
    if not core.verify_tracking_webhook(provider, raw, {k.lower(): v for k, v in request.headers.items()}):
        with store.connect() as db:
            store.audit(db, "webhook", "webhook_geweigerd", "webhook", provider, "Ongeldige of ontbrekende handtekening")
        return Response(status=401)
    try:
        payload = json.loads(raw)
    except ValueError:
        return Response(status=400)
    return jsonify(result=core.handle_tracking_webhook(provider, payload if isinstance(payload, dict) else {}))
