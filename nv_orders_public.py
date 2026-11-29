"""Klantfuncties voor retourformulier en volgen (draait op het dashboard, bij de Neon-database).

De webshop (Alwaysdata) roept deze functies aan via de ondertekende API in nv_orders_api. Alles wat hier wordt
teruggegeven is bedoeld voor de klant zelf: geen interne notities, leveranciersnamen, RMA-gegevens of e-mailadressen.
"""
import base64
import hashlib

from flask import current_app
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.datastructures import FileStorage

import nv_orders as core
import nv_orders_store as store
from nv_orders import OrderError
from nv_orders_store import one, rows

# Reden (optioneel) -> soort retour. Geen reden = wettelijke herroeping (reden is dan nooit verplicht).
REASONS = {
    "bedenktijd": ("Bedenktijd / niet meer nodig", "herroeping"),
    "bevalt_niet": ("Past of bevalt niet", "herroeping"),
    "defect": ("Defect of beschadigd", "defect"),
    "verkeerd": ("Verkeerd product ontvangen", "verkeerd"),
    "anders": ("Anders", "herroeping"),
}
TOKEN_DAYS = 60
PUBLIC_STATUS = {  # klantvriendelijke weergave van de interne retourstatus
    "Nieuw": "Ontvangen", "In behandeling": "In behandeling", "Doorgestuurd naar leverancier": "In behandeling",
    "Bevestigd door leverancier": "Goedgekeurd", "Retourinstructies verzonden": "Retourinstructies verzonden",
    "Retourlabel beschikbaar": "Retourlabel beschikbaar", "Onderweg naar leverancier": "Retourzending onderweg",
    "Verzendbewijs ontvangen": "Verzendbewijs ontvangen", "Retour ontvangen": "Retour ontvangen",
    "Terugbetaling vereist": "Terugbetaling wordt voorbereid", "Terugbetaling in behandeling": "Terugbetaling in behandeling",
    "Terugbetaald": "Terugbetaald", "Afgerond": "Afgerond", "Probleem met retour": "We nemen contact met je op",
}


def nl(value):
    """'2026-11-28...' -> '28-11-2026' voor klantweergave."""
    day = core.parse_day(value)
    return day.strftime("%d-%m-%Y") if day else ""


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="nv-order-track-v1")


def _email_hash(email):
    return hashlib.sha256((email or "").lower().encode()).hexdigest()[:20]


def track_token(order):
    return _serializer().dumps({"o": order["id"], "e": _email_hash(order["customer_email"])})


def _order_from_token(db, token):
    try:
        data = _serializer().loads(token or "", max_age=TOKEN_DAYS * 86400)
    except (BadSignature, SignatureExpired):
        raise OrderError("Deze volglink is ongeldig of verlopen. Vraag een nieuwe aan.") from None
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (data.get("o"),)))
    if not order or _email_hash(order["customer_email"]) != data.get("e"):
        raise OrderError("Deze volglink is ongeldig of verlopen. Vraag een nieuwe aan.")
    return order


def _returnable(db, order):
    lines = core.order_lines(db, order["id"])
    already = core.returned_quantities(db, order["id"])
    from nv_webshop_sync import metadata
    snapshot = metadata(db, order["order_number"]) if order["source"] == "webshop" else None
    media = {(l.get("product_id"), l.get("sku")): l for l in (snapshot or {}).get("lines", [])}
    result = []
    from urllib.parse import urlsplit
    for line in lines:
        source = media.get((line["product_id"], line["sku"]), {})
        image = str(source.get("image") or "")
        parsed = urlsplit(image)
        if not (image.startswith("/static/") or (parsed.scheme == "https" and parsed.hostname == "nuvemixa.alwaysdata.net")):
            image = ""
        result.append({"id": line["id"], "name": line["name"], "sku": line["sku"], "image": image,
                       "qty": line["qty"], "available": max(0, line["qty"] - already.get(line["id"], 0))})
    return result


def verify(order_number, email):
    """Controleert bestelnummer + e-mailadres en geeft de retourneerbare producten. Zelfde melding bij elke fout."""
    with store.connect() as db:
        order = core.verify_customer_order(db, order_number, email)
        if order is None:
            return {"ok": False, "error": "We vinden geen bestelling met deze combinatie van bestelnummer en e-mailadres."}
        lines = _returnable(db, order)
    delivered = core.parse_day(order["delivered_at"])
    return {"ok": True, "order_number": order["order_number"], "lines": lines,
            "withdrawal_open": delivered is None or (core.today() - delivered).days <= core.WITHDRAWAL_DAYS}


def create(order_number, email, name, line_id, qty, reason_key, note, photos):
    """photos: lijst van {"filename", "content_b64"}. Geeft retournummers en een volgtoken."""
    if reason_key and reason_key not in REASONS:
        raise OrderError("Kies een geldige reden of laat de reden leeg.")
    reason, kind = REASONS.get(reason_key, ("", "herroeping"))
    if not (name or "").strip():
        raise OrderError("Vul je voor- en achternaam in.")
    if len(photos) > core.MAX_PHOTOS:
        raise OrderError(f"Maximaal {core.MAX_PHOTOS} foto's.")
    prepared = []
    for p in photos:
        try:
            raw = base64.b64decode(p.get("content_b64", ""), validate=True)
        except (ValueError, TypeError):
            raise OrderError("Foto kon niet worden gelezen.") from None
        f = core.prepare_upload(FileStorage(stream=__import__("io").BytesIO(raw), filename=str(p.get("filename") or "foto")[:80]), "foto")
        if f:
            prepared.append(f)
    with store.connect() as db:
        order = core.verify_customer_order(db, order_number, email)
        if order is None:
            raise OrderError("We vinden geen bestelling met deze combinatie van bestelnummer en e-mailadres.")
        try:
            line_id, qty = int(line_id), int(qty or 1)
        except (TypeError, ValueError):
            raise OrderError("Selecteer het product en het aantal.") from None
        created, new = core.create_return_request(db, order, {line_id: qty}, kind, reason, (note or "")[:2000],
                                                  name.strip()[:120], order["customer_email"], "klant", "klant")
        if prepared:
            core.save_files(db, created[0]["request_group"], [r["id"] for r in created], prepared, "klant", "klant")
        token = track_token(order)
    for r in created:
        try:
            core.forward_return(r["id"], "automatisch")
        except (OrderError, store.StoreUnavailable):
            current_app.logger.warning("Automatisch doorsturen retour niet gelukt")
    core.deliver_outbox("klant")
    return {"ok": True, "duplicate": not new, "token": token,
            "returns": [{"return_number": r["return_number"], "withdrawal_at": nl(r["withdrawal_at"])} for r in created]}


def customer_orders(email):
    """Voor een ingelogde webshopklant (de webshop heeft de klant al aangemeld en ondertekent het verzoek)."""
    email = (email or "").strip().lower()
    if not core.EMAIL.fullmatch(email):
        return []
    with store.connect() as db:
        orders = rows(db.execute("SELECT * FROM nv_orders WHERE lower(customer_email) = ? ORDER BY id DESC LIMIT 30", (email,)))
        result = []
        for o in orders:
            lines = _returnable(db, o)
            result.append({"order_number": o["order_number"], "ordered_at": nl(o["ordered_at"]), "status": o["status"],
                           "total": core.euro(o["total_cents"]), "token": track_token(o), "lines": lines,
                           "can_return": any(l["available"] for l in lines)})
    return result


def track(token):
    with store.connect() as db:
        order = _order_from_token(db, token)
        shipments = rows(db.execute("SELECT * FROM nv_shipments WHERE order_id = ? ORDER BY id", (order["id"],)))
        events = rows(db.execute("SELECT e.shipment_id, e.at, e.status, e.description, e.location FROM nv_shipment_events e"
                                 " JOIN nv_shipments s ON s.id = e.shipment_id WHERE s.order_id = ? ORDER BY e.at DESC", (order["id"],)))
        returns = rows(db.execute("SELECT * FROM nv_returns WHERE order_id = ? ORDER BY id", (order["id"],)))
        out_returns = []
        for r in returns:
            log = rows(db.execute("SELECT to_status, at FROM nv_return_status_log WHERE return_id = ? ORDER BY id", (r["id"],)))
            seen, steps = set(), []
            for e in log:
                label = PUBLIC_STATUS.get(e["to_status"], e["to_status"])
                if label not in seen:
                    seen.add(label)
                    steps.append({"label": label, "at": nl(e["at"])})
            out_returns.append({"return_number": r["return_number"], "status": PUBLIC_STATUS.get(r["status"], r["status"]),
                                "created_at": nl(r["created_at"]), "label_url": r["label_url"],
                                "needs_proof": not r["proof_received_at"] and not r["product_received_at"] and r["status"] not in ("Terugbetaald", "Afgerond"),
                                "lines": [{"name": l["name"], "qty": l["qty"]} for l in core.return_lines(db, r["id"])],
                                "steps": steps, "return_by": (core.parse_day(r["withdrawal_at"]) + core.timedelta(days=core.RETURN_SEND_DAYS)).strftime("%d-%m-%Y")})
        lines = _returnable(db, order)
    return {"ok": True, "order_number": order["order_number"], "ordered_at": nl(order["ordered_at"]),
            "status": order["status"], "delivered_at": nl(order["delivered_at"]), "lines": lines,
            "shipments": [{"kind": s["kind"], "carrier": core.CARRIERS.get(s["carrier"], (s["carrier"],))[0],
                           "tracking_number": s["tracking_number"], "tracking_url": s["tracking_url"], "status": s["last_status"],
                           "shipped_at": nl(s["shipped_at"]), "expected_at": nl(s["expected_at"]),
                           "events": [{"at": e["at"][:16].replace("T", " "), "status": e["status"], "description": e["description"],
                                       "location": e["location"]} for e in events if e["shipment_id"] == s["id"]][:15]}
                          for s in shipments],
            "returns": out_returns}


def add_proof(token, return_number, filename, content_b64, tracking_number="", carrier=""):
    """Klant levert bewijs van terugzending: een bestand en/of het trackingnummer van de retourzending."""
    with store.connect() as db:
        order = _order_from_token(db, token)
        ret = one(db.execute("SELECT * FROM nv_returns WHERE order_id = ? AND return_number = ?", (order["id"], (return_number or "").upper())))
        if not ret:
            raise OrderError("Retour niet gevonden.")
        if content_b64:
            try:
                raw = base64.b64decode(content_b64, validate=True)
            except (ValueError, TypeError):
                raise OrderError("Bestand kon niet worden gelezen.") from None
            f = core.prepare_upload(FileStorage(stream=__import__("io").BytesIO(raw), filename=(filename or "verzendbewijs")[:80]), "verzendbewijs")
            if f:
                db.execute("INSERT INTO nv_return_files (return_id, request_group, kind, filename, mime, size_bytes, sha256, content, uploaded_at)"
                           " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (ret["id"], ret["request_group"], "verzendbewijs", f["filename"],
                           f["mime"], f["size_bytes"], f["sha256"], f["content"], store.now()))
                core.mark_proof(db, ret["id"], "klant", "klant", "Verzendbewijs geüpload door klant.")
        if tracking_number:
            core.add_shipment(db, order["id"], carrier if carrier in core.CARRIERS else "", tracking_number, "retour", "klant",
                              "klant", ret["id"], ret["supplier_slug"])
        if not content_b64 and not tracking_number:
            raise OrderError("Voeg een verzendbewijs of trackingnummer toe.")
    core.deliver_outbox("klant")
    return {"ok": True}
