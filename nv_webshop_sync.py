"""Opt-in simulation bridge to the existing order register. No schema migration.

Immutable totals and sequence cursor use the existing nv_settings store. No
customer credentials, cart ownership tokens or payment secrets are accepted.
Commercial activation is deliberately not implemented by this release.
"""
import hashlib
import json
import os
import re
from datetime import datetime, timezone

import nv_orders as core
import nv_orders_store as store


def enabled():
    return os.getenv("NUVEMIXA_WEBSHOP_SYNC_TEST", "") == "1"


def metadata(db, number):
    row = store.one(db.execute("SELECT value FROM nv_settings WHERE key=?", ("webshop_sync:" + number,)))
    return json.loads(row["value"]) if row else None


def _int(value, maximum=100_000_000):
    if type(value) is not int or not 0 <= value <= maximum:
        raise core.OrderError("Ongeldig aantal of bedrag in webshopbericht.")
    return value


def ingest(data):
    if not enabled():
        raise core.OrderError("Webshopsynchronisatie is niet geactiveerd.")
    number = data.get("order_number", "")
    if not isinstance(number, str) or not re.fullmatch(r"SIM-[A-F0-9]{20}", number) or data.get("mode") != "simulation":
        raise core.OrderError("Deze koppeling accepteert uitsluitend herkenbare simulatiebestellingen.")
    sequence = _int(data.get("sequence"))
    if sequence < 1 or not isinstance(data.get("country"), str) or not re.fullmatch(r"[A-Z]{2}", data["country"]):
        raise core.OrderError("Ongeldig volgnummer of land.")
    status = data.get("status")
    states = {"pending":"Ontvangen", "paid":"Betaald", "fulfilled":"Verzonden", "cancelled":"Geannuleerd", "failed":"Geannuleerd", "expired":"Geannuleerd", "refunded":"Terugbetaald"}
    if status not in states:
        raise core.OrderError("Ongeldige betaalstatus.")
    lines = data.get("lines")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 100:
        raise core.OrderError("Ongeldige orderregels.")
    subtotal, discount = 0, 0
    net_lines = []
    for line in lines:
        if not isinstance(line, dict):
            raise core.OrderError("Ongeldige orderregel.")
        qty = _int(line.get("qty"), 99)
        unit = _int(line.get("unit_cents"))
        cut = _int(line.get("discount_cents", 0))
        if not qty or cut > qty * unit:
            raise core.OrderError("Ongeldige korting of aantal.")
        for field, limit in (("name", 200), ("sku", 60), ("product_id", 60), ("supplier_slug", 80)):
            if not isinstance(line.get(field, ""), str) or len(line.get(field, "")) > limit:
                raise core.OrderError("Ongeldige productgegevens.")
        if not line.get("name"):
            raise core.OrderError("Productnaam ontbreekt.")
        image = line.get("image", "")
        if not isinstance(image, str) or len(image) > 500:
            raise core.OrderError("Ongeldige productafbeelding.")
        subtotal += qty * unit
        discount += cut
        # Preserve exact paid cents without fractional unit prices: at most two
        # rows per SKU; refunds therefore never exceed the discounted charge.
        net_unit, remainder = divmod(qty * unit - cut, qty)
        for count, price in ((qty - remainder, net_unit), (remainder, net_unit + 1)):
            if count:
                net_lines.append(dict(name=line["name"], sku=line.get("sku", ""), product_id=line.get("product_id", ""),
                                      supplier_slug=line.get("supplier_slug", ""), qty=count, unit_price_cents=price))
    shipping = _int(data.get("shipping_cents"))
    total = _int(data.get("total_cents"))
    if subtotal - discount + shipping != total or _int(data.get("discount_cents")) != discount:
        raise core.OrderError("Orderbedragen sluiten niet aan.")
    email = data.get("email", "")
    if not isinstance(email, str) or not core.EMAIL.fullmatch(email) or not core.is_test_address(email):
        raise core.OrderError("Gebruik uitsluitend een herkenbaar test-e-mailadres.")
    name = data.get("name", "")
    if not isinstance(name, str) or not 1 <= len(name) <= 120:
        raise core.OrderError("Ongeldige klantnaam.")
    try:
        ordered_at = datetime.fromtimestamp(_int(data.get("created"), 4_102_444_800), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OSError, OverflowError):
        raise core.OrderError("Ongeldige besteldatum.") from None
    immutable = dict(lines=lines, subtotal_cents=subtotal, discount_cents=discount, shipping_cents=shipping, total_cents=total,
                     email=email.lower(), name=name, country=data.get("country", "NL"), ordered_at=ordered_at)
    fingerprint = hashlib.sha256(json.dumps(immutable, sort_keys=True).encode()).hexdigest()
    event = {k:v for k,v in data.items() if k not in ("nonce", "client")}
    event_hash = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
    with store.connect() as db:
        if store.backend() == "postgres":
            lock = int.from_bytes(hashlib.sha256(number.encode()).digest()[:8], "big", signed=True)
            db.execute("SELECT pg_advisory_xact_lock(?)", (lock,))
        else:
            db.execute("BEGIN IMMEDIATE")
        previous = metadata(db, number)
        if previous:
            if previous["fingerprint"] != fingerprint:
                raise core.OrderError("Een bestaande bestelling mag niet worden overschreven.")
            if sequence <= previous["sequence"]:
                if sequence == previous["sequence"] and previous["event_hash"] != event_hash:
                    raise core.OrderError("Conflicterende gebeurtenis met hetzelfde volgnummer.")
                return dict(ok=True, duplicate=True, order_number=number)
            transitions = {"pending":{"pending","paid","cancelled","failed","expired"}, "paid":{"paid","fulfilled","refunded"},
                           "fulfilled":{"fulfilled","refunded"}, "refunded":{"refunded"}, "failed":{"failed"}, "cancelled":{"cancelled"}, "expired":{"expired"}}
            if status not in transitions[previous["status"]]:
                raise core.OrderError("Deze statusovergang is niet toegestaan.")
        existing = store.one(db.execute("SELECT * FROM nv_orders WHERE order_number=?", (number,)))
        if existing and not previous:
            raise core.OrderError("Bestelnummer bestaat al in een andere bron.")
        cursor = dict(sequence=sequence, fingerprint=fingerprint, event_hash=event_hash, status=status,
                      subtotal_cents=subtotal, discount_cents=discount, lines=lines)
        db.execute("INSERT INTO nv_settings (key,value,updated_at,updated_by) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                   ("webshop_sync:" + number, json.dumps(cursor), store.now(), "webshop-testkoppeling"))
        if not existing:
            existing, _ = core.create_order(db, dict(order_number=number, is_test=True, customer_email=email, customer_name=name,
                country=immutable["country"], total_cents=total, shipping_cents=shipping, standard_shipping_cents=shipping,
                status=states[status], ordered_at=ordered_at, payment_method="simulatie", payment_provider="simulation"), net_lines,
                "webshop-testkoppeling", "webshop")
        else:
            db.execute("UPDATE nv_orders SET status=?,updated_at=? WHERE id=?", (states[status], store.now(), existing["id"]))
            existing["status"] = states[status]
            core._finance(db, "post_order", existing)
        store.audit(db, "webshop-testkoppeling", "webshop_status_ontvangen", "bestelling", number, {"sequence":sequence, "status":status})
    return dict(ok=True, duplicate=False, order_number=number)


def withdrawal(data):
    if not enabled():
        raise core.OrderError("Webshopsynchronisatie is niet geactiveerd.")
    number = data.get("order_number", "")
    if not isinstance(number, str) or not re.fullmatch(r"SIM-[A-F0-9]{20}", number):
        raise core.OrderError("Ongeldig testbestelnummer.")
    stamp = _int(data.get("created"), 4_102_444_800)
    if stamp > int(datetime.now(timezone.utc).timestamp()) + 300:
        raise core.OrderError("Herroepingsdatum ligt in de toekomst.")
    when = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store.connect() as db:
        order = store.one(db.execute("SELECT * FROM nv_orders WHERE order_number=? AND is_test=1 AND source='webshop'", (number,)))
        if not order or not metadata(db, number):
            raise core.OrderError("Testbestelling is nog niet gesynchroniseerd.")
        existing = store.rows(db.execute("SELECT return_number FROM nv_returns WHERE order_id=? AND kind='herroeping'", (order["id"],)))
        if existing:
            return dict(ok=True, duplicate=True, returns=existing)
        selection = {l["id"]: l["qty"] for l in core.order_lines(db, order["id"])}
        created, _ = core.create_return_request(db, order, selection, "herroeping", "", "Webshop-herroepingsfunctie (TEST)",
                                              order["customer_name"], order["customer_email"], "klant", "webshop-testkoppeling")
        for ret in created:
            db.execute("UPDATE nv_returns SET withdrawal_at=? WHERE id=?", (when, ret["id"]))
        return dict(ok=True, duplicate=False, returns=[dict(return_number=r["return_number"]) for r in created])


def refunds(data):
    if not enabled():
        raise core.OrderError("Webshopsynchronisatie is niet geactiveerd.")
    number = data.get("order_number", "")
    if not isinstance(number, str) or not re.fullmatch(r"SIM-[A-F0-9]{20}", number):
        raise core.OrderError("Ongeldig testbestelnummer.")
    with store.connect() as db:
        order = store.one(db.execute("SELECT * FROM nv_orders WHERE order_number=? AND is_test=1 AND source='webshop'", (number,)))
        if not order or not metadata(db, number):
            raise core.OrderError("Testbestelling is nog niet gesynchroniseerd.")
        amount = store.one(db.execute("SELECT COALESCE(SUM(amount_cents),0) AS amount FROM nv_refunds WHERE order_id=? AND is_test=1 AND status='gesimuleerd'", (order["id"],)))["amount"]
    return dict(ok=True, refunded_cents=int(amount), simulation=True)
