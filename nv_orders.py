"""NUVEMIXA bestellingen, verzendingen, Track & Trace, retourbeheer en terugbetalingen (domeinlogica).

Uitgangspunten
- Eén centraal orderregister (Neon). Orderbronnen zijn losse koppelingen: de eigen webshopcheckout (nog in
  simulatiemodus), een WooCommerce-import (alleen als WooCommerce echt de bron wordt) en handmatige/testorders.
- Niets wordt als 'bevestigd' getoond zonder echte bevestiging: leveranciersacceptatie alleen na een expliciet
  antwoord van de leverancier (API) of handmatige registratie met RMA; een terugbetaling alleen na bevestiging
  door de betaalprovider (of handmatige registratie van de Mollie-terugbetalings-ID, apart gemarkeerd).
- Externe acties (klantmail, leveranciersaanmelding, terugbetaling) staan standaard UIT. Testgegevens
  (``is_test``) worden nooit naar echte klanten, leveranciers of de betaalprovider gestuurd.
- Wettelijke herroeping (BW 6:230o-230s, Richtlijn 2011/83/EU art. 9-14): 14 dagen bedenktijd na ontvangst,
  14 dagen om terug te sturen, terugbetaling binnen 14 dagen na de herroepingsmelding; opschorting tot ontvangst
  van het product of bewijs van terugzending (wat het eerst komt), tenzij NUVEMIXA zelf ophaalt; standaard
  leveringskosten terug bij volledige herroeping; terugbetaling via de oorspronkelijke betaalmethode.
"""
import base64
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import requests

import nv_orders_store as store
from nv_orders_store import audit, now, one, rows, setting

# ------------------------------------------------------------------ vaste lijsten -----------------------------------
RETURN_STATUSES = (
    "Nieuw", "In behandeling", "Doorgestuurd naar leverancier", "Bevestigd door leverancier",
    "Retourinstructies verzonden", "Retourlabel beschikbaar", "Onderweg naar leverancier",
    "Verzendbewijs ontvangen", "Retour ontvangen", "Terugbetaling vereist", "Terugbetaling in behandeling",
    "Terugbetaald", "Afgerond", "Probleem met retour", "Afgewezen (gemotiveerd)",
)
OPEN_STATUSES = frozenset(RETURN_STATUSES) - {"Terugbetaald", "Afgerond", "Afgewezen (gemotiveerd)"}
RETURN_KINDS = {
    "herroeping": "Wettelijke herroeping (bedenktijd)",
    "defect": "Defect of beschadigd product",
    "verkeerd": "Verkeerde levering",
    "vrijwillig": "Vrijwillige retour (NUVEMIXA-voorwaarden)",
}
ORIGINS = {
    "klant": "Klant (webshop)", "handmatig": "Handmatig (beheerder)", "automatisch": "Automatisch (systeem)",
    "leverancier": "Leverancier (ontvangen bevestiging)", "vervoerder": "Vervoerder (tracking)",
    "betaalprovider": "Betaalprovider (bevestigd)", "test": "TEST / simulatie",
}
AUTOMATIC_ORIGINS = frozenset({"automatisch", "leverancier", "vervoerder", "betaalprovider"})
REFUND_STATUSES = {
    "aangemaakt": "Aangemaakt", "handmatig_uitvoeren": "Handmatig uitvoeren in betaalprovider",
    "in_behandeling": "In behandeling bij betaalprovider", "bevestigd": "Terugbetaald (bevestigd door betaalprovider)",
    "handmatig_bevestigd": "Terugbetaald (handmatig geregistreerd)", "mislukt": "Mislukt",
    "gesimuleerd": "TEST: gesimuleerd, geen echte terugbetaling",
}
REFUND_DONE = frozenset({"bevestigd", "handmatig_bevestigd", "gesimuleerd"})
REFUND_ACTIVE = frozenset(REFUND_STATUSES) - {"mislukt"}
WITHDRAWAL_DAYS = 14
RETURN_SEND_DAYS = 14
REFUND_DAYS = 14

# Vervoerders: openbare trackingpagina (geen API, geen abonnement). Patroonherkenning is een hulpmiddel.
CARRIERS = {
    "postnl": ("PostNL", "https://jouw.postnl.nl/track-and-trace/{code}", r"^3S[A-Z0-9]{8,13}$"),
    "dhl": ("DHL", "https://www.dhl.com/nl-nl/home/tracking/tracking-parcel.html?submit=1&tracking-id={code}",
            r"^(JVGL|JJD)[0-9A-Z]{8,22}$|^[0-9]{10}$"),
    "dpd": ("DPD", "https://tracking.dpd.de/status/nl_NL/parcel/{code}", r"^[0-9]{14}$"),
    "ups": ("UPS", "https://www.ups.com/track?loc=nl_NL&tracknum={code}", r"^1Z[0-9A-Z]{16}$"),
    "gls": ("GLS", "https://gls-group.com/NL/nl/volg-je-pakket?match={code}", r"^[0-9]{11,12}$"),
    "fedex": ("FedEx", "https://www.fedex.com/fedextrack/?trknbr={code}", r"^[0-9]{12}$|^[0-9]{15}$"),
    "bpost": ("bpost", "https://track.bpost.cloud/btr/web/#/search?itemCode={code}&lang=nl", r"^(32|CD)[0-9A-Z]{14,22}$"),
    "internationaal": ("Internationale vervoerder", "https://t.17track.net/nl#nums={code}", r"^[A-Z]{2}[0-9]{9}[A-Z]{2}$"),
    "leverancier": ("Tracking via leverancier", "", r"$^"),
}
SHIPMENT_STATUSES = ("Aangemeld", "Onderweg", "Bij vervoerder in sorteercentrum", "In bezorging", "Afgeleverd",
                     "Vertraagd", "Probleem / uitzondering", "Retour naar afzender")
DELIVERED = "Afgeleverd"

SUPPLIER_DEFAULTS = {
    "auto_return": False, "method": "handmatig", "api_base_url": "", "api_return_path": "/returns",
    "api_status_path": "/returns/{rma}", "api_health_path": "/health", "api_key_env": "",
    "return_email": "", "return_address": "", "warehouse_country": "", "return_conditions": "",
    "return_costs_cents": 0, "return_label": "geen", "rma_required": False, "status_sync": False,
    "connection_status": "Niet ingesteld", "last_test_at": "", "last_test_result": "",
    "carrier_default": "", "handling_days": 0, "delivery_days": 0, "tracking_source": "handmatig",
}
SUPPLIER_METHODS = {"handmatig": "Handmatig vanuit het dashboard", "email": "Automatisch via e-mail", "api": "Automatisch via API"}
ENV_NAME = re.compile(r"^NUVEMIXA_SUPPLIER_[A-Z0-9_]{2,40}$")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")
TEST_DOMAINS = (".test", ".invalid", ".example", "example.com", "example.org", "example.net")


class OrderError(ValueError):
    """Foutmelding die veilig aan beheerder of klant getoond kan worden."""


# ------------------------------------------------------------------ hulpfuncties ------------------------------------
def cents(value):
    """'12,95' / '12.95' / 12.95 -> 1295. Ongeldig -> OrderError."""
    if isinstance(value, int):
        return value
    text = str(value or "").strip().replace("€", "").replace(" ", "")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d{1,2})?", text):
        text = text.replace(".", "")
    text = text.replace(",", ".")
    if not re.fullmatch(r"\d{1,7}(\.\d{1,2})?", text):
        raise OrderError("Ongeldig bedrag.")
    whole, _, frac = text.partition(".")
    return int(whole) * 100 + int((frac + "00")[:2])


def euro(value_cents):
    value = int(value_cents or 0)
    sign = "-" if value < 0 else ""
    value = abs(value)
    return f"{sign}€{value // 100:,}".replace(",", ".") + f",{value % 100:02d}"


def parse_day(value):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def today():
    return datetime.now(timezone.utc).date()


def is_test_address(email):
    email = (email or "").strip().lower()
    return not email or any(email.endswith(d) for d in TEST_DOMAINS)


def mask_email(email):
    name, _, domain = (email or "").partition("@")
    if not domain:
        return ""
    return (name[:1] + "•••" if name else "•••") + "@" + domain


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:60] or "onbekend"


def _random_code(n=6):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))


def log_status(db, return_id, from_status, to_status, origin, actor="", note=""):
    if to_status not in RETURN_STATUSES:
        raise OrderError("Onbekende retourstatus.")
    if origin not in ORIGINS:
        raise OrderError("Onbekende herkomst.")
    db.execute("INSERT INTO nv_return_status_log (return_id, at, from_status, to_status, origin, actor, note)"
               " VALUES (?, ?, ?, ?, ?, ?, ?)", (return_id, now(), from_status or "", to_status, origin, actor[:120], note[:500]))


def set_return_status(db, return_id, to_status, origin, actor="", note="", **fields):
    current = one(db.execute("SELECT status FROM nv_returns WHERE id = ?", (return_id,)))
    if current is None:
        raise OrderError("Retour niet gevonden.")
    allowed_fields = {"product_received_at", "proof_received_at", "supplier_rma", "supplier_confirmed_at",
                      "supplier_confirmation_source", "label_url", "forward_state", "forward_method", "forwarded_at",
                      "forward_error", "collected_by_nuvemixa"}
    sets, params = ["status = ?", "updated_at = ?"], [to_status, now()]
    for key, value in fields.items():
        if key not in allowed_fields:
            raise OrderError("Veld niet toegestaan.")
        sets.append(f"{key} = ?")
        params.append(value)
    db.execute(f"UPDATE nv_returns SET {', '.join(sets)} WHERE id = ?", (*params, return_id))
    if current["status"] != to_status:
        log_status(db, return_id, current["status"], to_status, origin, actor, note)
    elif note:
        log_status(db, return_id, current["status"], to_status, origin, actor, note)


# ------------------------------------------------------------------ orders ------------------------------------------
def create_order(db, data, lines, actor, source):
    if source not in ("webshop", "woocommerce", "handmatig", "test"):
        raise OrderError("Onbekende orderbron.")
    number = str(data.get("order_number") or "").strip().upper()[:40]
    if not re.fullmatch(r"[A-Za-z0-9-]{3,40}", number):
        raise OrderError("Ongeldig bestelnummer.")
    if not lines:
        raise OrderError("Een bestelling heeft minimaal één product.")
    email = str(data.get("customer_email") or "").strip().lower()[:254]
    if email and not EMAIL.fullmatch(email):
        raise OrderError("Ongeldig e-mailadres.")
    stamp = now()
    subtotal = sum(int(l["unit_price_cents"]) * int(l["qty"]) for l in lines)
    shipping = int(data.get("shipping_cents") or 0)
    created = one(db.execute(
        "INSERT INTO nv_orders (order_number, source, is_test, customer_name, customer_email, customer_account_id,"
        " country, currency, total_cents, shipping_cents, standard_shipping_cents, payment_method, payment_provider,"
        " payment_reference, status, ordered_at, delivered_at, external_id, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (order_number) DO NOTHING RETURNING id",
        (number, source, 1 if (source == "test" or data.get("is_test")) else 0, str(data.get("customer_name") or "")[:120],
         email, data.get("customer_account_id"), str(data.get("country") or "")[:2].upper(), "EUR",
         int(data.get("total_cents") or subtotal + shipping), shipping,
         int(data.get("standard_shipping_cents", shipping) or 0), str(data.get("payment_method") or "")[:40],
         str(data.get("payment_provider") or "")[:20], str(data.get("payment_reference") or "")[:60],
         str(data.get("status") or ("Afgeleverd" if data.get("delivered_at") else "Ontvangen"))[:40], data.get("ordered_at") or stamp, data.get("delivered_at"),
         str(data.get("external_id") or "")[:40], stamp, stamp)))
    if created is None:
        return one(db.execute("SELECT * FROM nv_orders WHERE order_number = ?", (number,))), False
    order_id = created["id"]
    for index, line in enumerate(lines, 1):
        qty = int(line["qty"])
        if not 1 <= qty <= 99:
            raise OrderError("Ongeldig aantal.")
        supplier = line.get("supplier_slug") or product_supplier(db, line.get("product_id"), line.get("sku"))
        db.execute("INSERT INTO nv_order_lines (order_id, line_no, product_id, sku, name, qty, unit_price_cents, supplier_slug)"
                   " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (order_id, index, str(line.get("product_id") or "")[:60], str(line.get("sku") or "")[:60],
                    str(line["name"])[:200], qty, int(line["unit_price_cents"]), supplier or ""))
    audit(db, actor, "bestelling_aangemaakt", "bestelling", number, {"bron": source, "regels": len(lines)})
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (order_id,)))
    queue_email(db, "bestelling_ontvangen", order, None, {}, f"order:{order_id}:ontvangen")
    _finance(db, "post_order", order)
    return order, True


def _finance(db, name, record):
    """Boekt automatisch in de centrale administratie (nv_finance), in dezelfde transactie."""
    import nv_finance
    getattr(nv_finance, name)(db, record)


def product_supplier(db, product_id, sku=""):
    for key in (f"sku:{sku}" if sku else "", f"id:{product_id}" if product_id else ""):
        if key:
            row = one(db.execute("SELECT supplier_slug FROM nv_product_suppliers WHERE product_key = ?", (key,)))
            if row:
                return row["supplier_slug"]
    return ""


def map_product_supplier(db, product_key, supplier_slug, actor):
    if not re.fullmatch(r"(sku|id):[A-Za-z0-9._-]{1,60}", product_key or ""):
        raise OrderError("Gebruik sku:<code> of id:<nummer>.")
    slug = slugify(supplier_slug)
    db.execute("INSERT INTO nv_product_suppliers (product_key, supplier_slug, updated_at) VALUES (?, ?, ?)"
               " ON CONFLICT (product_key) DO UPDATE SET supplier_slug = excluded.supplier_slug, updated_at = excluded.updated_at",
               (product_key, slug, now()))
    # Open orderregels zonder leverancier krijgen de koppeling alsnog.
    kind, _, value = product_key.partition(":")
    column = "sku" if kind == "sku" else "product_id"
    db.execute(f"UPDATE nv_order_lines SET supplier_slug = ? WHERE {column} = ? AND supplier_slug = ''", (slug, value))
    audit(db, actor, "product_leverancier_gekoppeld", "product", product_key, {"leverancier": slug})


def create_test_order(db, actor, suppliers=("test-leverancier-a", "test-leverancier-b"), delivered_days_ago=3):
    """Testbestelling met fictieve klant (@example.test) en, standaard, producten van twee leveranciers."""
    code = _random_code(5)
    delivered = (datetime.now(timezone.utc) - timedelta(days=delivered_days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [{"product_id": f"test-{i}", "sku": f"TEST-SKU-{i}", "name": name, "qty": qty, "unit_price_cents": price,
              "supplier_slug": suppliers[(i - 1) % len(suppliers)]}
             for i, (name, qty, price) in enumerate((("Testproduct A (fictief)", 1, 2495),
                                                     ("Testproduct B (fictief)", 2, 1250),
                                                     ("Testproduct C (fictief)", 1, 3999)), 1)]
    data = {"order_number": f"TEST-{code}", "customer_name": "Test Klant", "customer_email": f"klant.{code.lower()}@example.test",
            "country": "NL", "shipping_cents": 495, "standard_shipping_cents": 495, "payment_method": "iDEAL (test)",
            "payment_provider": "mollie", "payment_reference": f"tr_TEST{code}", "delivered_at": delivered,
            "status": "Afgeleverd" if delivered_days_ago is not None else "Ontvangen", "is_test": True}
    order, _ = create_order(db, data, lines, actor, "test")
    return order


def order_lines(db, order_id):
    return rows(db.execute("SELECT * FROM nv_order_lines WHERE order_id = ? ORDER BY line_no", (order_id,)))


def returned_quantities(db, order_id, exclude_return=None):
    result = {}
    for r in rows(db.execute("SELECT rl.order_line_id, rl.qty, r.id AS rid FROM nv_return_lines rl"
                             " JOIN nv_returns r ON r.id = rl.return_id WHERE r.order_id = ?", (order_id,))):
        if r["rid"] != exclude_return:
            result[r["order_line_id"]] = result.get(r["order_line_id"], 0) + int(r["qty"])
    return result


def verify_customer_order(db, order_number, email):
    order = one(db.execute("SELECT * FROM nv_orders WHERE order_number = ?", ((order_number or "").strip().upper(),)))
    given = (email or "").strip().lower().encode()
    stored = (order or {}).get("customer_email", "").encode() or b"\x00"
    if order is None or not given or not hmac.compare_digest(given, stored):
        return None
    return order


def set_delivered(db, order_id, when, actor, origin="handmatig"):
    day = parse_day(when)
    if day is None or day > today():
        raise OrderError("Ongeldige leverdatum.")
    stamp = day.isoformat() + "T12:00:00Z"
    db.execute("UPDATE nv_orders SET delivered_at = ?, status = 'Afgeleverd', updated_at = ? WHERE id = ?", (stamp, now(), order_id))
    _finance(db, "post_order", one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (order_id,))))
    audit(db, actor, "levering_geregistreerd", "bestelling", order_id, {"datum": day.isoformat(), "herkomst": origin})


# ------------------------------------------------------------------ WooCommerce-import (optionele bron) -------------
def woocommerce_orders_to_register(db, raw_orders, actor):
    """Neemt WooCommerce-orders over in het register (alleen als WooCommerce werkelijk de orderbron is)."""
    created = 0
    for raw in raw_orders:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        billing = raw.get("billing") or {}
        lines = [{"product_id": str(li.get("product_id") or ""), "sku": str(li.get("sku") or ""),
                  "name": str(li.get("name") or "Product")[:200], "qty": max(1, int(li.get("quantity") or 1)),
                  "unit_price_cents": cents(str(li.get("price") or "0"))}
                 for li in raw.get("line_items") or [] if isinstance(li, dict)]
        if not lines:
            continue
        try:
            shipping = cents(str(raw.get("shipping_total") or "0"))
            _, new = create_order(db, {
                "order_number": f"WC-{int(raw['id'])}", "external_id": str(raw["id"]),
                "customer_name": f"{billing.get('first_name', '')} {billing.get('last_name', '')}".strip(),
                "customer_email": str(billing.get("email") or "").lower(), "country": billing.get("country", ""),
                "total_cents": cents(str(raw.get("total") or "0")), "shipping_cents": shipping,
                "standard_shipping_cents": shipping, "payment_method": raw.get("payment_method_title", ""),
                "payment_provider": "mollie" if "mollie" in str(raw.get("payment_method", "")) else str(raw.get("payment_method", ""))[:20],
                "payment_reference": str(raw.get("transaction_id") or ""), "status": str(raw.get("status") or "")[:40],
                "ordered_at": str(raw.get("date_created_gmt") or now())[:19] + "Z"}, lines, actor, "woocommerce")
            created += int(new)
        except OrderError:
            continue
    return created


# ------------------------------------------------------------------ leveranciers ------------------------------------
def supplier_settings(db, slug):
    row = one(db.execute("SELECT * FROM nv_supplier_settings WHERE slug = ?", (slug,)))
    payload = dict(SUPPLIER_DEFAULTS)
    if row:
        try:
            payload.update(json.loads(row["payload"]))
        except ValueError:
            pass
    payload["slug"] = slug
    payload["name"] = row["name"] if row else slug
    payload["api_key_present"] = bool(payload["api_key_env"] and os.getenv(payload["api_key_env"], "").strip())
    return payload


def known_suppliers(db):
    """Alle leveranciers uit het register, de koppelingsmodule en de retourinstellingen (zonder dubbelingen)."""
    found = {}
    try:
        import nv_supplier_integrations as links
        for slug, s in links.SUPPLIERS.items():
            if s.get("role", "supplier") != "directory" and slug != "salehoo":
                found[slug] = s.get("name", slug)
    except Exception:  # noqa: BLE001
        pass
    try:
        from nuvemixa_admin_store import list_suppliers
        for r in list_suppliers():
            found.setdefault(slugify(r["name"]), r["name"])
    except Exception:  # noqa: BLE001
        pass
    for r in rows(db.execute("SELECT slug, name FROM nv_supplier_settings")):
        found[r["slug"]] = r["name"]
    for r in rows(db.execute("SELECT DISTINCT supplier_slug FROM nv_order_lines WHERE supplier_slug <> ''")):
        found.setdefault(r["supplier_slug"], r["supplier_slug"])
    return dict(sorted(found.items(), key=lambda kv: kv[1].lower()))


def _validate_api_url(url):
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise OrderError("API-adres moet een HTTPS-adres zonder inloggegevens of parameters zijn.")
    return url.rstrip("/")


def save_supplier_settings(db, slug, name, form, group, actor):
    slug = slugify(slug)
    current = supplier_settings(db, slug)
    new = {k: current[k] for k in SUPPLIER_DEFAULTS}
    text = lambda k, n=500: str(form.get(k, "") or "").strip()[:n]  # noqa: E731
    flag = lambda k: form.get(k) in ("1", "on", "true", "ja")  # noqa: E731
    if group == "koppeling":
        method = text("method", 20)
        if method not in SUPPLIER_METHODS:
            raise OrderError("Onbekende aanmeldmethode.")
        env = text("api_key_env", 60).upper()
        if env and not ENV_NAME.fullmatch(env):
            raise OrderError("Naam van de omgevingsvariabele moet beginnen met NUVEMIXA_SUPPLIER_ (de sleutel zelf nooit invullen).")
        email = text("return_email", 254).lower()
        if email and not EMAIL.fullmatch(email):
            raise OrderError("Ongeldig retour-e-mailadres.")
        for path_key in ("api_return_path", "api_status_path", "api_health_path"):
            value = text(path_key, 120) or SUPPLIER_DEFAULTS[path_key]
            if not value.startswith("/") or ".." in value or "//" in value:
                raise OrderError("API-paden moeten met / beginnen.")
            new[path_key] = value
        new.update(method=method, api_base_url=_validate_api_url(text("api_base_url", 300)), api_key_env=env,
                   return_email=email, auto_return=flag("auto_return"), status_sync=flag("status_sync"))
        if method == "handmatig":
            new["auto_return"] = False
        changed = any(new[k] != current[k] for k in ("method", "api_base_url", "api_key_env", "return_email"))
        if changed:
            # Nieuwe verbindingsgegevens: opnieuw testen voordat automatische aanmelding weer aan kan.
            new.update(connection_status="Niet getest", last_test_result="", last_test_at="", auto_return=False)
    elif group == "retour":
        country = text("warehouse_country", 2).upper()
        if country and not re.fullmatch(r"[A-Z]{2}", country):
            raise OrderError("Gebruik een landcode van twee letters (bijv. NL, DE, CN).")
        label = text("return_label", 20)
        if label not in ("geen", "leverancier", "nuvemixa"):
            raise OrderError("Onbekende labeloptie.")
        new.update(return_address=text("return_address", 600), warehouse_country=country,
                   return_conditions=text("return_conditions", 2000), return_label=label,
                   return_costs_cents=cents(form.get("return_costs") or "0"), rma_required=flag("rma_required"))
    elif group == "verzending":
        carrier = text("carrier_default", 20)
        if carrier and carrier not in CARRIERS:
            raise OrderError("Onbekende vervoerder.")
        source = text("tracking_source", 20)
        if source not in ("handmatig", "leverancier_api", "vervoerder"):
            raise OrderError("Onbekende trackingbron.")
        try:
            handling, delivery = int(form.get("handling_days") or 0), int(form.get("delivery_days") or 0)
        except ValueError as exc:
            raise OrderError("Gebruik hele dagen.") from exc
        if not (0 <= handling <= 60 and 0 <= delivery <= 90):
            raise OrderError("Onrealistisch aantal dagen.")
        new.update(carrier_default=carrier, tracking_source=source, handling_days=handling, delivery_days=delivery)
    else:
        raise OrderError("Onbekende instellingengroep.")
    if group == "koppeling" and flag("auto_return") and (new["connection_status"] != "Verbonden" or new["method"] == "handmatig"):
        new["auto_return"] = False
        raise_later = "Automatische aanmelding kan pas aan na een geslaagde verbindingstest."
    else:
        raise_later = ""
    display = (name or current["name"] or slug).strip()[:120]
    db.execute("INSERT INTO nv_supplier_settings (slug, name, payload, updated_at) VALUES (?, ?, ?, ?)"
               " ON CONFLICT (slug) DO UPDATE SET name = excluded.name, payload = excluded.payload, updated_at = excluded.updated_at",
               (slug, display, json.dumps(new, ensure_ascii=False), now()))
    audit(db, actor, f"leverancier_{group}_opgeslagen", "leverancier", slug,
          {k: new[k] for k in new if new[k] != current.get(k) and k != "last_test_result"})
    return raise_later


def _store_supplier_test(db, slug, ok, message, actor):
    s = supplier_settings(db, slug)
    payload = {k: s[k] for k in SUPPLIER_DEFAULTS}
    payload.update(connection_status="Verbonden" if ok else "Verbindingsfout", last_test_at=now(), last_test_result=message[:300])
    if not ok:
        payload["auto_return"] = False
    db.execute("INSERT INTO nv_supplier_settings (slug, name, payload, updated_at) VALUES (?, ?, ?, ?)"
               " ON CONFLICT (slug) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at",
               (slug, s["name"], json.dumps(payload, ensure_ascii=False), now()))
    audit(db, actor, "leverancier_verbinding_getest", "leverancier", slug, {"ok": ok, "melding": message[:200]})


def test_supplier_connection(slug, actor, http=requests):
    """Echte, alleen-lezen controle. API: GET health-pad met sleutel. E-mail: adres + uitgaande mail ingesteld."""
    with store.connect() as db:
        s = supplier_settings(db, slug)
    ok, message = False, ""
    if s["method"] == "handmatig":
        ok, message = True, "Handmatige aanmelding: geen externe verbinding nodig."
    elif s["method"] == "email":
        if not s["return_email"]:
            message = "Geen retour-e-mailadres ingesteld."
        elif not (os.getenv("RESEND_API_KEY") and os.getenv("CONTACT_FROM_EMAIL")):
            message = "Uitgaande e-mail (Resend) is niet ingesteld."
        else:
            ok, message = True, "Adres en uitgaande e-mail ingesteld (er is geen testmail verstuurd)."
    else:
        key = os.getenv(s["api_key_env"], "").strip() if s["api_key_env"] else ""
        if not s["api_base_url"]:
            message = "Geen API-adres ingesteld."
        elif not key:
            message = f"API-sleutel ontbreekt: zet {s['api_key_env'] or 'NUVEMIXA_SUPPLIER_…'} als omgevingsvariabele op Render."
        else:
            try:
                resp = http.get(s["api_base_url"] + s["api_health_path"], headers={"Authorization": f"Bearer {key}",
                                "Accept": "application/json", "User-Agent": "NUVEMIXA-Retouren/1.0"},
                                timeout=(4, 10), allow_redirects=False)
                ok = 200 <= resp.status_code < 300
                message = "Verbinding geslaagd." if ok else f"Leverancier antwoordde met HTTP {resp.status_code}."
            except requests.RequestException as exc:
                message = f"Geen verbinding ({exc.__class__.__name__})."
    with store.connect() as db:
        _store_supplier_test(db, slug, ok, message, actor)
    return ok, message


# ------------------------------------------------------------------ retouraanvragen ---------------------------------
def create_return_request(db, order, selection, kind, reason, note, name, email, origin, actor, collected=False):
    """Maakt per leverancier één retour aan. Geeft (retouren, nieuw?) terug. Herhaalde aanvraag = zelfde retouren."""
    if kind not in RETURN_KINDS:
        raise OrderError("Kies het soort retour.")
    lines = {l["id"]: l for l in order_lines(db, order["id"])}
    # Herhaalde (identieke) aanvraag, bv. dubbelklik of opnieuw verzenden na een time-out: bestaande retouren teruggeven.
    try:
        wanted = sorted((int(k), int(v)) for k, v in selection.items() if int(v) > 0)
    except (TypeError, ValueError):
        raise OrderError("Ongeldig aantal.") from None
    group = hashlib.sha256(json.dumps({"o": order["id"], "k": kind, "s": wanted}, sort_keys=True).encode()).hexdigest()[:24]
    existing = rows(db.execute("SELECT * FROM nv_returns WHERE request_group = ? ORDER BY id", (group,)))
    if existing:
        return existing, False
    already = returned_quantities(db, order["id"])
    chosen = {}
    for line_id, qty in selection.items():
        line = lines.get(int(line_id))
        qty = int(qty)
        if line is None:
            raise OrderError("Product hoort niet bij deze bestelling.")
        if qty <= 0:
            continue
        if qty > line["qty"] - already.get(line["id"], 0):
            raise OrderError(f"U kunt van '{line['name']}' maximaal {line['qty'] - already.get(line['id'], 0)} stuks retourneren.")
        chosen[line["id"]] = qty
    if not chosen:
        raise OrderError("Selecteer minimaal één product en aantal.")
    by_supplier = {}
    for line_id, qty in chosen.items():
        by_supplier.setdefault(lines[line_id]["supplier_slug"] or "onbekend", {})[line_id] = qty
    stamp = now()
    delivered = parse_day(order.get("delivered_at"))
    within = None if delivered is None else int((today() - delivered).days <= WITHDRAWAL_DAYS)
    created, results = False, []
    for supplier, picked in sorted(by_supplier.items()):
        key = f"{group}:{supplier}"
        number = f"RET-{today().strftime('%y%m%d')}-{_random_code()}"
        row = one(db.execute(
            "INSERT INTO nv_returns (return_number, order_id, supplier_slug, request_group, kind, status, is_test,"
            " customer_name, customer_email, reason, note, withdrawal_at, within_withdrawal_period, collected_by_nuvemixa,"
            " idempotency_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'Nieuw', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
            (number, order["id"], supplier if supplier != "onbekend" else "", group, kind, order["is_test"],
             (name or order["customer_name"])[:120], (email or order["customer_email"]).lower()[:254],
             (reason or "")[:120], (note or "")[:2000], stamp, within, int(bool(collected)), key, stamp, stamp)))
        if row is None:
            results.append(one(db.execute("SELECT * FROM nv_returns WHERE idempotency_key = ?", (key,))))
            continue
        created = True
        for line_id, qty in picked.items():
            db.execute("INSERT INTO nv_return_lines (return_id, order_line_id, qty) VALUES (?, ?, ?)", (row["id"], line_id, qty))
        note_text = "Aangemeld via het retourformulier." if origin == "klant" else "Aangemaakt door beheerder."
        if kind == "herroeping" and within == 0:
            note_text += " Let op: herroeping lijkt na de wettelijke bedenktijd van 14 dagen te zijn gemeld; controleer."
        log_status(db, row["id"], "", "Nieuw", origin, actor, note_text)
        audit(db, actor, "retour_aangemaakt", "retour", number, {"bestelling": order["order_number"], "leverancier": supplier,
                                                                "soort": kind, "regels": len(picked)})
        ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (row["id"],)))
        results.append(ret)
        queue_email(db, "retour_ontvangen", order, ret, {}, f"return:{row['id']}:ontvangen")
    return results, created


def return_lines(db, return_id):
    return rows(db.execute(
        "SELECT rl.qty, rl.order_line_id, ol.name, ol.sku, ol.unit_price_cents, ol.supplier_slug, ol.product_id"
        " FROM nv_return_lines rl JOIN nv_order_lines ol ON ol.id = rl.order_line_id WHERE rl.return_id = ? ORDER BY ol.line_no",
        (return_id,)))


# ------------------------------------------------------------------ bestanden (foto's, verzendbewijs) --------------
MAX_FILE = 5 * 1024 * 1024
MAX_PHOTOS, MAX_PROOFS = 6, 2


def _sniff(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"):
        return "image/heic"
    if data[:5] == b"%PDF-":
        return "application/pdf"
    return ""


def prepare_upload(storage_file, kind):
    """Controleert inhoud (niet de bestandsnaam). Foto's worden verkleind en ontdaan van EXIF/GPS (AVG)."""
    data = storage_file.read(MAX_FILE + 1)
    if not data:
        return None
    if len(data) > MAX_FILE:
        raise OrderError("Een bestand mag maximaal 5 MB zijn.")
    mime = _sniff(data)
    allowed = {"foto": {"image/jpeg", "image/png", "image/webp", "image/heic"},
               "verzendbewijs": {"image/jpeg", "image/png", "image/webp", "image/heic", "application/pdf"}}[kind]
    if mime not in allowed:
        raise OrderError("Alleen JPG, PNG, WEBP of HEIC" + (" of PDF" if kind == "verzendbewijs" else "") + " is toegestaan.")
    if mime in ("image/jpeg", "image/png", "image/webp"):
        try:
            from PIL import Image, ImageOps
            with Image.open(io.BytesIO(data)) as img:
                img = ImageOps.exif_transpose(img)
                img.thumbnail((1800, 1800))
                out = io.BytesIO()
                img.convert("RGB").save(out, "JPEG", quality=82, optimize=True)
                data, mime = out.getvalue(), "image/jpeg"
        except Exception as exc:  # noqa: BLE001
            raise OrderError("Afbeelding kon niet worden gelezen.") from exc
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", storage_file.filename or kind)[-80:] or kind
    return {"kind": kind, "filename": filename, "mime": mime, "content": data,
            "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def save_files(db, group, return_ids, files, origin, actor):
    for f in files:
        exists = one(db.execute("SELECT id FROM nv_return_files WHERE request_group = ? AND sha256 = ?", (group, f["sha256"])))
        if exists:
            continue
        db.execute("INSERT INTO nv_return_files (return_id, request_group, kind, filename, mime, size_bytes, sha256, content, uploaded_at)"
                   " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (return_ids[0] if len(return_ids) == 1 else None, group, f["kind"],
                   f["filename"], f["mime"], f["size_bytes"], f["sha256"], f["content"], now()))
    if any(f["kind"] == "verzendbewijs" for f in files):
        for rid in return_ids:
            mark_proof(db, rid, origin, actor, "Verzendbewijs geüpload.")


def mark_proof(db, return_id, origin, actor, note):
    ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
    if ret["proof_received_at"]:
        return
    status = ret["status"] if ret["status"] in ("Retour ontvangen", "Terugbetaling vereist", "Terugbetaling in behandeling",
                                                "Terugbetaald", "Afgerond") else "Verzendbewijs ontvangen"
    set_return_status(db, return_id, status, origin, actor, note, proof_received_at=now())
    _after_trigger(db, return_id, actor)
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (ret["order_id"],)))
    queue_email(db, "verzendbewijs_ontvangen", order, ret, {}, f"return:{return_id}:bewijs")


def mark_received(db, return_id, when, origin, actor):
    day = parse_day(when) or today()
    if day > today():
        raise OrderError("Ontvangstdatum ligt in de toekomst.")
    ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
    set_return_status(db, return_id, "Retour ontvangen", origin, actor, "Retourproduct ontvangen.",
                      product_received_at=day.isoformat() + "T12:00:00Z")
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (ret["order_id"],)))
    queue_email(db, "retourproduct_ontvangen", order, ret, {}, f"return:{return_id}:ontvangen_product")
    _after_trigger(db, return_id, actor)


def _after_trigger(db, return_id, actor):
    """Na ontvangst van product of bewijs vervalt het opschortingsrecht: terugbetaling wordt vereist."""
    ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
    has_refund = one(db.execute("SELECT id FROM nv_refunds WHERE return_id = ? AND status <> 'mislukt'", (return_id,)))
    if not has_refund and ret["status"] not in ("Terugbetaald", "Afgerond", "Probleem met retour"):
        set_return_status(db, return_id, "Terugbetaling vereist", "automatisch", actor,
                          "Product of verzendbewijs ontvangen: opschorting vervalt, terugbetaling zonder onnodige vertraging.")


# ------------------------------------------------------------------ doorsturen naar leverancier ---------------------
def _supplier_payload(db, ret, order):
    return {"return_number": ret["return_number"], "order_number": order["order_number"], "type": ret["kind"],
            "reason": ret["reason"], "customer_name": ret["customer_name"], "created_at": ret["created_at"],
            "lines": [{"sku": l["sku"], "name": l["name"], "qty": l["qty"]} for l in return_lines(db, ret["id"])]}


def forward_return(return_id, actor, http=requests, mailer=None):
    """Automatische aanmelding bij de leverancier. Dubbele aanmelding wordt voorkomen door een atomaire claim en
    dezelfde Idempotency-Key bij elke nieuwe poging. Geeft (resultaatcode, melding)."""
    with store.connect() as db:
        ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
        if ret is None:
            raise OrderError("Retour niet gevonden.")
        s = supplier_settings(db, ret["supplier_slug"]) if ret["supplier_slug"] else None
        if s is None:
            return "geen_leverancier", "Geen leverancier gekoppeld aan deze producten: koppel eerst het product aan een leverancier."
        if s["method"] == "handmatig" or not s["auto_return"]:
            return "handmatig", "Automatische aanmelding staat uit voor deze leverancier: meld handmatig aan."
        if s["connection_status"] != "Verbonden":
            return "niet_getest", "De leverancierskoppeling is niet (succesvol) getest."
        claimed = db.execute("UPDATE nv_returns SET forward_state = 'bezig', forward_attempts = forward_attempts + 1,"
                             " updated_at = ? WHERE id = ? AND forward_state IN ('niet_gestart', 'mislukt')", (now(), return_id))
        if claimed.rowcount != 1:
            return "al_verwerkt", "Deze retour is al (of wordt nu) aangemeld bij de leverancier; er is niets dubbel verstuurd."
        order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (ret["order_id"],)))
        payload = _supplier_payload(db, ret, order)
        live = setting(db, "supplier_forward_live") == "1"
    if ret["is_test"] or not live:
        with store.connect() as db:
            if ret["is_test"]:
                set_return_status(db, return_id, "Doorgestuurd naar leverancier", "test", actor,
                                  f"SIMULATIE via {SUPPLIER_METHODS[s['method']].lower()}: niets echt verstuurd.",
                                  forward_state="gesimuleerd", forward_method=s["method"], forwarded_at=now(), forward_error="")
                return "gesimuleerd", "Testretour: aanmelding gesimuleerd (niets verstuurd)."
            db.execute("UPDATE nv_returns SET forward_state = 'niet_gestart', forward_error = ? WHERE id = ?",
                       ("Echt doorsturen naar leveranciers staat uit (testfase).", return_id))
            return "uit", "Echt doorsturen naar leveranciers staat uit in de instellingen. Meld handmatig aan of zet het aan."
    error, confirmed, rma, label = "", False, "", ""
    try:
        if s["method"] == "email":
            body = (f"Retouraanmelding {payload['return_number']} (bestelling {payload['order_number']})\n"
                    f"Soort: {RETURN_KINDS[ret['kind']]}\nReden: {payload['reason'] or 'niet opgegeven'}\n\n"
                    + "\n".join(f"- {l['qty']} x {l['name']} (SKU {l['sku'] or 'onbekend'})" for l in payload["lines"])
                    + "\n\nGraag een retournummer (RMA) en retourinstructies terugsturen. Met vriendelijke groet, NUVEMIXA")
            (mailer or send_mail)(s["return_email"], f"Retouraanmelding {payload['return_number']} – NUVEMIXA", body,
                                  idempotency_key=ret["idempotency_key"])
        else:
            key = os.getenv(s["api_key_env"], "").strip()
            if not key:
                raise OrderError("API-sleutel ontbreekt op de server.")
            resp = http.post(s["api_base_url"] + s["api_return_path"], json=payload,
                             headers={"Authorization": f"Bearer {key}", "Idempotency-Key": ret["idempotency_key"],
                                      "Accept": "application/json", "User-Agent": "NUVEMIXA-Retouren/1.0"},
                             timeout=(4, 15), allow_redirects=False)
            if not 200 <= resp.status_code < 300:
                raise OrderError(f"Leverancier weigerde de aanmelding (HTTP {resp.status_code}).")
            try:
                answer = resp.json()
            except ValueError:
                answer = {}
            answer = answer if isinstance(answer, dict) else {}
            rma = str(answer.get("rma") or answer.get("rma_number") or answer.get("return_id") or "")[:60]
            confirmed = str(answer.get("status", "")).lower() in ("accepted", "approved", "confirmed", "geaccepteerd")
            label = str(answer.get("label_url") or "")[:500]
            if label and urlsplit(label).scheme != "https":
                label = ""
    except (OrderError, requests.RequestException, MailError) as exc:
        error = str(exc) if isinstance(exc, (OrderError, MailError)) else f"Verbindingsfout ({exc.__class__.__name__})"
    with store.connect() as db:
        if error:
            db.execute("UPDATE nv_returns SET forward_state = 'mislukt', forward_error = ?, updated_at = ? WHERE id = ?",
                       (error[:300], now(), return_id))
            log_status(db, return_id, ret["status"], ret["status"], "automatisch", actor, f"Aanmelding mislukt: {error[:200]}")
            audit(db, actor, "retour_doorsturen_mislukt", "retour", ret["return_number"], error[:200])
            return "mislukt", error
        set_return_status(db, return_id, "Doorgestuurd naar leverancier", "automatisch", actor,
                          f"Aangemeld via {SUPPLIER_METHODS[s['method']].lower()}.", forward_state="verzonden",
                          forward_method=s["method"], forwarded_at=now(), forward_error="", supplier_rma=rma)
        if confirmed:
            set_return_status(db, return_id, "Bevestigd door leverancier", "leverancier", actor,
                              f"Leverancier bevestigde via API{' (RMA ' + rma + ')' if rma else ''}.",
                              supplier_confirmed_at=now(), supplier_confirmation_source="api")
        if label:
            set_return_status(db, return_id, "Retourlabel beschikbaar", "leverancier", actor, "Retourlabel ontvangen van leverancier.",
                              label_url=label)
            order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (ret["order_id"],)))
            queue_email(db, "retourlabel_beschikbaar", order, ret, {"labellink": label}, f"return:{return_id}:label")
        audit(db, actor, "retour_doorgestuurd", "retour", ret["return_number"], {"methode": s["method"], "rma": rma})
    return "verzonden", "Aangemeld bij de leverancier." + (" Leverancier heeft bevestigd." if confirmed else " Wacht op bevestiging.")


def forward_manual(db, return_id, rma, actor):
    ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
    if ret["forward_state"] in ("verzonden", "handmatig"):
        raise OrderError("Deze retour is al aangemeld bij de leverancier.")
    set_return_status(db, return_id, "Doorgestuurd naar leverancier", "handmatig", actor,
                      "Handmatig aangemeld bij de leverancier.", forward_state="handmatig", forward_method="handmatig",
                      forwarded_at=now(), forward_error="", supplier_rma=(rma or "")[:60])


def confirm_by_supplier(db, return_id, rma, actor, source="handmatig"):
    ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
    if ret["forward_state"] not in ("verzonden", "handmatig", "gesimuleerd"):
        raise OrderError("Een retour kan pas bevestigd worden nadat deze bij de leverancier is aangemeld.")
    s = supplier_settings(db, ret["supplier_slug"]) if ret["supplier_slug"] else SUPPLIER_DEFAULTS
    rma = (rma or ret["supplier_rma"] or "").strip()[:60]
    if s.get("rma_required") and not rma:
        raise OrderError("Deze leverancier werkt met RMA-nummers: vul het RMA-nummer in.")
    origin = "test" if ret["forward_state"] == "gesimuleerd" else source
    set_return_status(db, return_id, "Bevestigd door leverancier", origin, actor,
                      "Bevestiging van de leverancier handmatig geregistreerd." if origin == "handmatig" else "Bevestiging (simulatie).",
                      supplier_rma=rma, supplier_confirmed_at=now(), supplier_confirmation_source=origin)


def sync_supplier_status(return_id, actor, http=requests):
    with store.connect() as db:
        ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
        s = supplier_settings(db, ret["supplier_slug"])
    if not (s["status_sync"] and s["method"] == "api" and s["connection_status"] == "Verbonden" and ret["supplier_rma"]):
        return "Statussynchronisatie niet beschikbaar (API, RMA en geslaagde test vereist)."
    if ret["is_test"]:
        return "Testretour: geen synchronisatie met een echte leverancier."
    key = os.getenv(s["api_key_env"], "").strip()
    try:
        resp = http.get(s["api_base_url"] + s["api_status_path"].replace("{rma}", quote(ret["supplier_rma"], safe="")),
                        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"}, timeout=(4, 10),
                        allow_redirects=False)
        answer = resp.json() if resp.status_code == 200 else {}
    except (requests.RequestException, ValueError) as exc:
        return f"Synchronisatie mislukt ({exc.__class__.__name__})."
    mapped = {"accepted": "Bevestigd door leverancier", "approved": "Bevestigd door leverancier",
              "in_transit": "Onderweg naar leverancier", "received": "Retour ontvangen",
              "rejected": "Probleem met retour"}.get(str((answer or {}).get("status", "")).lower())
    if not mapped:
        return "Geen nieuwe status van de leverancier."
    with store.connect() as db:
        if mapped == "Retour ontvangen":
            mark_received(db, return_id, today().isoformat(), "leverancier", actor)
        elif mapped == "Bevestigd door leverancier":
            set_return_status(db, return_id, mapped, "leverancier", actor, "Status via API van de leverancier.",
                              supplier_confirmed_at=now(), supplier_confirmation_source="api")
        else:
            set_return_status(db, return_id, mapped, "leverancier", actor, "Status via API van de leverancier.")
    return f"Status bijgewerkt: {mapped}."


# ------------------------------------------------------------------ Track & Trace -----------------------------------
def detect_carrier(code):
    code = (code or "").strip().upper()
    for slug, (_, _, pattern) in CARRIERS.items():
        if re.fullmatch(pattern, code):
            return slug
    return ""


def tracking_url(carrier, code):
    template = CARRIERS.get(carrier, ("", "", ""))[1]
    return template.replace("{code}", quote(code, safe="")) if template else ""


def add_shipment(db, order_id, carrier, number, kind, actor, source="handmatig", return_id=None, supplier="",
                 shipped_at=None, expected_at=None, url=""):
    number = re.sub(r"\s+", "", (number or "")).upper()[:60]
    if not re.fullmatch(r"[A-Z0-9-]{6,60}", number):
        raise OrderError("Ongeldig trackingnummer.")
    carrier = carrier or detect_carrier(number) or "internationaal"
    if carrier not in CARRIERS:
        raise OrderError("Onbekende vervoerder.")
    if kind not in ("bestelling", "retour"):
        raise OrderError("Onbekend zendingtype.")
    if url and urlsplit(url).scheme != "https":
        raise OrderError("Trackinglink moet met https:// beginnen.")
    for value in (shipped_at, expected_at):
        if value and parse_day(value) is None:
            raise OrderError("Ongeldige datum.")
    row = one(db.execute(
        "INSERT INTO nv_shipments (order_id, return_id, kind, supplier_slug, carrier, tracking_number, tracking_url,"
        " shipped_at, expected_at, last_status, last_status_at, source, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Aangemeld', ?, ?, ?) ON CONFLICT (carrier, tracking_number, kind) DO NOTHING RETURNING id",
        (order_id, return_id, kind, supplier, carrier, number, url or tracking_url(carrier, number),
         shipped_at or today().isoformat(), expected_at, now(), source, now())))
    if row is None:
        raise OrderError("Dit trackingnummer is al geregistreerd.")
    audit(db, actor, "zending_toegevoegd", "zending", number, {"bestelling": order_id, "soort": kind, "bron": source})
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (order_id,)))
    shipment = one(db.execute("SELECT * FROM nv_shipments WHERE id = ?", (row["id"],)))
    if kind == "bestelling":
        if order["status"] in ("Ontvangen", "In behandeling", ""):
            db.execute("UPDATE nv_orders SET status = 'Verzonden', updated_at = ? WHERE id = ?", (now(), order_id))
        extra = {"trackinglink": shipment["tracking_url"], "trackingnummer": number, "vervoerder": CARRIERS[carrier][0]}
        queue_email(db, "bestelling_verzonden", order, None, extra, f"order:{order_id}:verzonden")
        queue_email(db, "track_trace_beschikbaar", order, None, extra, f"shipment:{row['id']}:tt")
    elif return_id:
        ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
        if ret["status"] not in ("Retour ontvangen", "Terugbetaling vereist", "Terugbetaling in behandeling", "Terugbetaald", "Afgerond"):
            set_return_status(db, return_id, "Onderweg naar leverancier", source if source in ORIGINS else "automatisch",
                              actor, f"Retourzending {CARRIERS[carrier][0]} {number} geregistreerd.")
        queue_email(db, "retourzending_onderweg", order, ret, {"trackinglink": shipment["tracking_url"], "trackingnummer": number,
                    "vervoerder": CARRIERS[carrier][0]}, f"return:{return_id}:onderweg")
        # Een trackingnummer van de retourzending is een bewijs van terugzending (opschorting vervalt).
        mark_proof(db, return_id, source if source in ORIGINS else "automatisch", actor,
                   "Trackingnummer van de retourzending geldt als verzendbewijs.")
    return shipment


def record_shipment_event(db, shipment_id, status, at, description, source, actor, location="", expected_at=None):
    if status not in SHIPMENT_STATUSES:
        raise OrderError("Onbekende zendingstatus.")
    at = at or now()
    fingerprint = hashlib.sha256(f"{shipment_id}|{at}|{status}|{description}".encode()).hexdigest()
    inserted = one(db.execute("INSERT INTO nv_shipment_events (shipment_id, at, status, description, location, source, fingerprint)"
                              " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (fingerprint) DO NOTHING RETURNING id",
                              (shipment_id, at, status, description[:300], location[:120], source, fingerprint)))
    shipment = one(db.execute("SELECT * FROM nv_shipments WHERE id = ?", (shipment_id,)))
    if inserted is None:
        return shipment
    if shipment["last_status_at"] and at < shipment["last_status_at"] and shipment["last_status"] != "Aangemeld":
        return shipment  # ouder event: geschiedenis aangevuld, laatste status blijft
    problem = description[:200] if status in ("Vertraagd", "Probleem / uitzondering", "Retour naar afzender") else ""
    db.execute("UPDATE nv_shipments SET last_status = ?, last_status_at = ?, problem = ?, expected_at = COALESCE(?, expected_at),"
               " delivered_at = CASE WHEN ? = 'Afgeleverd' THEN ? ELSE delivered_at END WHERE id = ?",
               (status, at, problem, expected_at, status, at, shipment_id))
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (shipment["order_id"],)))
    extra = {"trackinglink": shipment["tracking_url"], "trackingnummer": shipment["tracking_number"],
             "vervoerder": CARRIERS.get(shipment["carrier"], ("",))[0]}
    if shipment["kind"] == "bestelling":
        if status == DELIVERED:
            open_left = one(db.execute("SELECT COUNT(*) AS n FROM nv_shipments WHERE order_id = ? AND kind = 'bestelling'"
                                       " AND last_status <> 'Afgeleverd'", (order["id"],)))["n"]
            if open_left == 0 and not order["delivered_at"]:
                db.execute("UPDATE nv_orders SET delivered_at = ?, status = 'Afgeleverd', updated_at = ? WHERE id = ?",
                           (at, now(), order["id"]))
                queue_email(db, "bestelling_afgeleverd", order, None, extra, f"order:{order['id']}:afgeleverd")
        elif status == "Vertraagd":
            queue_email(db, "vertraagde_levering", order, None, extra, f"shipment:{shipment_id}:vertraagd")
    audit(db, actor, "zending_status", "zending", shipment["tracking_number"], {"status": status, "bron": source})
    return one(db.execute("SELECT * FROM nv_shipments WHERE id = ?", (shipment_id,)))


def shipment_issue(shipment):
    if shipment["problem"]:
        return shipment["problem"]
    expected = parse_day(shipment["expected_at"])
    if expected and expected < today() and shipment["last_status"] != DELIVERED:
        return f"Verwachte leverdatum ({expected.strftime('%d-%m-%Y')}) verstreken"
    if shipment["last_status"] == "Aangemeld" and (parse_day(shipment["shipped_at"]) or today()) < today() - timedelta(days=5):
        return "Al 5 dagen geen scan van de vervoerder"
    return ""


# Trackingproviders: alleen actief als de eigenaar zelf een sleutel instelt (geen abonnement afgesloten).
TRACKING_PROVIDERS = {
    "17track": {"name": "17TRACK API", "env": "NUVEMIXA_17TRACK_API_KEY", "webhook_env": "NUVEMIXA_17TRACK_API_KEY",
                "info": "Gratis quotum beschikbaar na registratie; daarboven betaald. Ondersteunt 3.000+ vervoerders."},
    "aftership": {"name": "AfterShip Tracking API", "env": "NUVEMIXA_AFTERSHIP_API_KEY", "webhook_env": "NUVEMIXA_AFTERSHIP_WEBHOOK_SECRET",
                  "info": "API vereist een AfterShip-account; API-toegang alleen in betaalde abonnementen."},
    "sendcloud": {"name": "Sendcloud", "env": "", "webhook_env": "",
                  "info": "Alleen zinvol als NUVEMIXA zelf labels via Sendcloud maakt; bij dropshipping verzendt de leverancier."},
}
_STATUS_17 = {"NotFound": "Aangemeld", "InfoReceived": "Aangemeld", "InTransit": "Onderweg", "Expired": "Probleem / uitzondering",
              "AvailableForPickup": "In bezorging", "OutForDelivery": "In bezorging", "DeliveryFailure": "Probleem / uitzondering",
              "Delivered": "Afgeleverd", "Exception": "Probleem / uitzondering"}
_STATUS_AS = {"Pending": "Aangemeld", "InfoReceived": "Aangemeld", "InTransit": "Onderweg", "OutForDelivery": "In bezorging",
              "AttemptFail": "Probleem / uitzondering", "Delivered": "Afgeleverd", "AvailableForPickup": "In bezorging",
              "Exception": "Probleem / uitzondering", "Expired": "Probleem / uitzondering"}


def fetch_tracking(provider, number, http=requests):
    """Geeft (status, tijdstip, omschrijving, locatie, verwachte_datum) of gooit OrderError."""
    spec = TRACKING_PROVIDERS.get(provider)
    key = os.getenv(spec["env"], "").strip() if spec and spec["env"] else ""
    if not key:
        raise OrderError("Geen trackingprovider gekoppeld (sleutel ontbreekt).")
    try:
        if provider == "17track":
            http.post("https://api.17track.net/track/v2.2/register", json=[{"number": number}],
                      headers={"17token": key}, timeout=(4, 10))
            resp = http.post("https://api.17track.net/track/v2.2/gettrackinfo", json=[{"number": number}],
                             headers={"17token": key}, timeout=(4, 10))
            item = ((resp.json().get("data") or {}).get("accepted") or [{}])[0]
            info = item.get("track_info") or {}
            latest = info.get("latest_event") or {}
            status = _STATUS_17.get((info.get("latest_status") or {}).get("status"), "Onderweg")
            eta = (((info.get("time_metrics") or {}).get("estimated_delivery_date") or {}).get("from") or "")[:10] or None
            return status, (latest.get("time_utc") or now())[:19] + "Z", latest.get("description", ""), latest.get("location", "") or "", eta
        resp = http.get("https://api.aftership.com/tracking/2024-04/trackings", params={"tracking_numbers": number},
                        headers={"as-api-key": key}, timeout=(4, 10))
        item = ((resp.json().get("data") or {}).get("trackings") or [{}])[0]
        points = item.get("checkpoints") or [{}]
        latest = points[-1]
        status = _STATUS_AS.get(item.get("tag"), "Onderweg")
        eta = (item.get("expected_delivery") or "")[:10] or None
        return status, (latest.get("checkpoint_time") or now())[:19] + "Z", latest.get("message", ""), latest.get("location", "") or "", eta
    except (requests.RequestException, ValueError, AttributeError, IndexError, TypeError) as exc:
        raise OrderError(f"Trackingprovider gaf geen bruikbaar antwoord ({exc.__class__.__name__}).") from exc


def sync_shipment(shipment_id, actor, http=requests):
    with store.connect() as db:
        shipment = one(db.execute("SELECT * FROM nv_shipments WHERE id = ?", (shipment_id,)))
        provider = setting(db, "tracking_provider")
        order = one(db.execute("SELECT is_test FROM nv_orders WHERE id = ?", (shipment["order_id"],)))
    if order["is_test"]:
        message = "Testzending: geen aanvraag bij een echte vervoerder."
    elif provider not in ("17track", "aftership"):
        message = "Geen trackingprovider gekoppeld: status handmatig bijwerken of open de trackinglink."
    else:
        try:
            status, at, description, location, eta = fetch_tracking(provider, shipment["tracking_number"], http)
            with store.connect() as db:
                record_shipment_event(db, shipment_id, status, at, description or status, "vervoerder", actor, location, eta)
            message = f"Bijgewerkt via {TRACKING_PROVIDERS[provider]['name']}: {status}."
        except OrderError as exc:
            message = str(exc)
    with store.connect() as db:
        db.execute("UPDATE nv_shipments SET last_sync_at = ?, last_sync_result = ? WHERE id = ?", (now(), message[:200], shipment_id))
    return message


def verify_tracking_webhook(provider, raw_body, headers):
    spec = TRACKING_PROVIDERS.get(provider) or {}
    secret = os.getenv(spec.get("webhook_env") or "", "").strip()
    if not secret:
        return False
    if provider == "17track":
        expected = hashlib.sha256(raw_body + b"/" + secret.encode()).hexdigest()
        return hmac.compare_digest(expected, headers.get("sign", ""))
    if provider == "aftership":
        expected = base64.b64encode(hmac.new(secret.encode(), raw_body, hashlib.sha256).digest()).decode()
        return hmac.compare_digest(expected, headers.get("aftership-hmac-sha256", ""))
    return False


def handle_tracking_webhook(provider, payload, actor="webhook"):
    """Verwerkt een geverifieerde webhook: zoekt de zending op trackingnummer en voegt het event toe."""
    if provider == "17track":
        data = payload.get("data") or {}
        number, info = data.get("number", ""), data.get("track_info") or {}
        latest = info.get("latest_event") or {}
        status = _STATUS_17.get((info.get("latest_status") or {}).get("status"), "Onderweg")
        at, desc, loc = (latest.get("time_utc") or now())[:19] + "Z", latest.get("description", ""), latest.get("location", "") or ""
    else:
        msg = (payload.get("msg") or payload.get("data") or {})
        number = msg.get("tracking_number", "")
        points = msg.get("checkpoints") or [{}]
        status = _STATUS_AS.get(msg.get("tag"), "Onderweg")
        at, desc, loc = (points[-1].get("checkpoint_time") or now())[:19] + "Z", points[-1].get("message", ""), points[-1].get("location", "") or ""
    event_key = hashlib.sha256(f"{provider}|{number}|{at}|{status}".encode()).hexdigest()
    with store.connect() as db:
        fresh = one(db.execute("INSERT INTO nv_webhook_events (provider, event_key, received_at, verified, detail)"
                               " VALUES (?, ?, ?, 1, ?) ON CONFLICT (event_key) DO NOTHING RETURNING id",
                               (provider, event_key, now(), number[:60])))
        if fresh is None:
            return "dubbel"
        updated = 0
        for shipment in rows(db.execute("SELECT id FROM nv_shipments WHERE tracking_number = ?", (re.sub(r"\s+", "", number).upper(),))):
            record_shipment_event(db, shipment["id"], status, at, desc or status, "vervoerder", actor, loc)
            updated += 1
    return "verwerkt" if updated else "onbekend"


# ------------------------------------------------------------------ termijnen en terugbetaling ----------------------
def legal_view(ret, order, warn_days=3, refunds=()):
    """Berekent alle termijnen voor één retour. Geen datumrekenkunde in de templates."""
    withdrawal = parse_day(ret["withdrawal_at"])
    received, proof = parse_day(ret["product_received_at"]), parse_day(ret["proof_received_at"])
    triggers = [d for d in (received, proof) if d]
    trigger = min(triggers) if triggers else None
    done = any(r["status"] in REFUND_DONE for r in refunds)
    in_progress = any(r["status"] in ("in_behandeling", "handmatig_uitvoeren", "aangemaakt") for r in refunds)
    view = {"withdrawal": withdrawal, "received": received, "proof": proof, "trigger": trigger,
            "return_by": withdrawal + timedelta(days=RETURN_SEND_DAYS) if withdrawal else None,
            "delivered": parse_day(order.get("delivered_at")), "legal": ret["kind"] == "herroeping"}
    if view["delivered"]:
        view["withdrawal_ends"] = view["delivered"] + timedelta(days=WITHDRAWAL_DAYS)
    if ret["kind"] == "herroeping":
        deadline = withdrawal + timedelta(days=REFUND_DAYS)
        withhold = not ret["collected_by_nuvemixa"] and trigger is None
        effective = deadline if (trigger is None or trigger <= deadline) else trigger
        view.update(deadline=deadline, effective=effective, withhold=withhold,
                    rule="Uiterlijk 14 dagen na de herroepingsmelding; opschorting tot ontvangst product of verzendbewijs.")
    else:
        effective = (trigger + timedelta(days=REFUND_DAYS)) if trigger else None
        view.update(deadline=effective, effective=effective, withhold=trigger is None,
                    rule="Geen wettelijke herroeping: NUVEMIXA-streeftermijn 14 dagen na ontvangst/beoordeling.")
    if done:
        level, label = "groen", "Terugbetaald"
    elif ret["status"] in ("Afgerond",):
        level, label = "groen", "Afgerond"
    elif view["withhold"]:
        overdue = view["deadline"] and today() > view["deadline"]
        level, label = ("oranje", "Opgeschort tot product of verzendbewijs (wettelijk toegestaan)") if overdue else \
                       ("groen", "Wacht op product of verzendbewijs")
    else:
        days_left = (view["effective"] - today()).days if view["effective"] else None
        if days_left is None:
            level, label = "oranje", "Termijn onbekend"
        elif days_left < 0 or (trigger and view["deadline"] and trigger > view["deadline"] and not in_progress):
            level, label = "rood", "Termijn overschreden of directe actie vereist"
        elif days_left <= warn_days:
            level, label = "oranje", f"Deadline nadert ({days_left} dag{'en' if days_left != 1 else ''})"
        else:
            level, label = "groen", f"Nog {days_left} dagen"
        view["days_left"] = days_left
    if ret["status"] == "Probleem met retour":
        level, label = "rood", "Probleem met retour: actie vereist"
    view.update(level=level, label=label)
    return view


def refund_proposal(db, ret, order):
    """Terug te betalen bedrag: productprijs van de geretourneerde aantallen + eventueel leveringskosten."""
    lines = return_lines(db, ret["id"])
    products = sum(int(l["unit_price_cents"]) * int(l["qty"]) for l in lines)
    all_lines = order_lines(db, order["id"])
    returned = returned_quantities(db, order["id"])
    whole_order = all(returned.get(l["id"], 0) >= l["qty"] for l in all_lines)
    shipping_paid = one(db.execute("SELECT COALESCE(SUM(shipping_refund_cents), 0) AS s FROM nv_refunds WHERE order_id = ?"
                                   " AND status <> 'mislukt'", (order["id"],)))["s"]
    shipping, why = 0, "Geen leveringskosten: niet de volledige bestelling geretourneerd."
    if ret["kind"] == "herroeping" and whole_order:
        shipping = min(int(order["shipping_cents"]), int(order["standard_shipping_cents"]))
        why = "Volledige herroeping: standaard leveringskosten worden terugbetaald (extra kosten duurdere levering niet)."
    elif ret["kind"] in ("defect", "verkeerd") and whole_order:
        shipping = int(order["shipping_cents"])
        why = "Non-conformiteit, volledige bestelling: leveringskosten worden terugbetaald."
    elif ret["kind"] == "vrijwillig":
        why = "Vrijwillige retour: leveringskosten volgens NUVEMIXA-voorwaarden niet inbegrepen."
    shipping = max(0, shipping - int(shipping_paid))
    already = one(db.execute("SELECT COALESCE(SUM(amount_cents), 0) AS s FROM nv_refunds WHERE return_id = ? AND status <> 'mislukt'",
                             (ret["id"],)))["s"]
    return {"products": products, "shipping": shipping, "total": max(0, products + shipping - int(already)),
            "already": int(already), "shipping_why": why, "whole_order": whole_order, "lines": lines}


def order_refunded(db, order_id):
    return int(one(db.execute("SELECT COALESCE(SUM(amount_cents), 0) AS s FROM nv_refunds WHERE order_id = ? AND status <> 'mislukt'",
                              (order_id,)))["s"])


def create_refund(db, return_id, amount_cents, shipping_cents, nonce, actor, other_method_consent=False, note=""):
    ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (return_id,)))
    if ret is None:
        raise OrderError("Retour niet gevonden.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", nonce or ""):
        raise OrderError("Formulier verlopen; laad de pagina opnieuw.")
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (ret["order_id"],)))
    proposal = refund_proposal(db, ret, order)
    amount = int(amount_cents)
    shipping = int(shipping_cents)
    if amount <= 0:
        raise OrderError("Het bedrag moet groter zijn dan € 0,00.")
    if shipping < 0 or shipping > amount or shipping > proposal["shipping"]:
        raise OrderError("Ongeldig bedrag voor verzendkosten.")
    if amount > proposal["total"]:
        raise OrderError(f"Maximaal {euro(proposal['total'])} terug te betalen voor deze retour (voorkomt dubbele terugbetaling).")
    if order_refunded(db, order["id"]) + amount > int(order["total_cents"]):
        raise OrderError("Het totaal van de terugbetalingen zou hoger worden dan het betaalde bedrag.")
    method = order["payment_method"] or "Oorspronkelijke betaalmethode"
    if other_method_consent:
        method = "Andere methode (klant heeft uitdrukkelijk ingestemd)"
    kind = "volledig" if amount >= proposal["total"] else "gedeeltelijk"
    row = one(db.execute(
        "INSERT INTO nv_refunds (return_id, order_id, kind, amount_cents, shipping_refund_cents, currency, method, provider,"
        " status, idempotency_key, is_test, requested_at, actor, note) VALUES (?, ?, ?, ?, ?, 'EUR', ?, ?, 'aangemaakt', ?, ?, ?, ?, ?)"
        " ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
        (return_id, order["id"], kind, amount, shipping, method, order["payment_provider"] or "handmatig",
         f"refund:{return_id}:{nonce}", order["is_test"], now(), actor, note[:300])))
    if row is None:
        raise OrderError("Deze terugbetaling is al aangemaakt (dubbele klik voorkomen).")
    set_return_status(db, return_id, "Terugbetaling in behandeling", "handmatig", actor, f"{kind.capitalize()} terugbetaling {euro(amount)} aangemaakt.")
    _finance(db, "post_refund", one(db.execute("SELECT * FROM nv_refunds WHERE id = ?", (row["id"],))))
    audit(db, actor, "terugbetaling_aangemaakt", "terugbetaling", row["id"], {"retour": ret["return_number"], "bedrag": amount, "soort": kind})
    return row["id"]


def _mollie_key():
    key = os.getenv("MOLLIE_API_KEY", "").strip()
    return key if key.startswith(("test_", "live_")) else ""


def execute_refund(refund_id, actor, http=requests):
    """Voert uit via Mollie als dat expliciet is toegestaan én getest; anders 'handmatig uitvoeren'."""
    with store.connect() as db:
        refund = one(db.execute("SELECT * FROM nv_refunds WHERE id = ?", (refund_id,)))
        order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (refund["order_id"],)))
        if refund["status"] != "aangemaakt":
            return refund["status"], "Deze terugbetaling is al verwerkt."
        auto = setting(db, "refunds_auto_enabled") == "1" and setting(db, "refunds_provider_tested") == "1"
        if refund["is_test"]:
            db.execute("UPDATE nv_refunds SET status = 'handmatig_uitvoeren', note = ? WHERE id = ?",
                       ("TEST: geen echte betaalprovider aangeroepen.", refund_id))
            return "handmatig_uitvoeren", "Testbestelling: er is niets naar de betaalprovider gestuurd."
        if not (auto and refund["provider"] == "mollie" and _mollie_key() and re.fullmatch(r"tr_[A-Za-z0-9]{6,40}", order["payment_reference"] or "")):
            db.execute("UPDATE nv_refunds SET status = 'handmatig_uitvoeren' WHERE id = ?", (refund_id,))
            audit(db, actor, "terugbetaling_handmatig", "terugbetaling", refund_id, "Automatische terugbetaling uit of niet beschikbaar")
            return "handmatig_uitvoeren", "Automatische terugbetaling staat uit: voer de terugbetaling uit in Mollie en registreer daarna de bevestiging."
        claimed = db.execute("UPDATE nv_refunds SET status = 'in_behandeling' WHERE id = ? AND status = 'aangemaakt'", (refund_id,))
        if claimed.rowcount != 1:
            return "in_behandeling", "Wordt al verwerkt."
    try:
        resp = http.post(f"https://api.mollie.com/v2/payments/{order['payment_reference']}/refunds",
                         json={"amount": {"currency": "EUR", "value": f"{refund['amount_cents'] / 100:.2f}"},
                               "description": f"NUVEMIXA retour {refund['return_id']}"},
                         headers={"Authorization": f"Bearer {_mollie_key()}", "Idempotency-Key": refund["idempotency_key"]},
                         timeout=(4, 15))
        data = resp.json() if resp.content else {}
        if resp.status_code not in (200, 201) or not str(data.get("id", "")).startswith("re_"):
            raise OrderError(f"Mollie weigerde de terugbetaling (HTTP {resp.status_code}): {str(data.get('detail', ''))[:150]}")
    except (requests.RequestException, ValueError, OrderError) as exc:
        message = str(exc) if isinstance(exc, OrderError) else f"Verbinding met Mollie mislukt ({exc.__class__.__name__}); status onbekend, controleer in Mollie."
        with store.connect() as db:
            # Bij een verbindingsfout kan Mollie de opdracht toch hebben ontvangen: niet als mislukt markeren.
            state = "mislukt" if isinstance(exc, OrderError) else "in_behandeling"
            db.execute("UPDATE nv_refunds SET status = ?, error = ? WHERE id = ?", (state, message[:300], refund_id))
            audit(db, actor, "terugbetaling_fout", "terugbetaling", refund_id, message[:200])
        return state, message
    with store.connect() as db:
        db.execute("UPDATE nv_refunds SET provider_refund_id = ?, error = '' WHERE id = ?", (data["id"], refund_id))
        _apply_mollie_status(db, refund_id, data.get("status", ""), actor)
    return "in_behandeling", f"Terugbetaling aangevraagd bij Mollie ({data['id']}); wacht op bevestiging."


def _apply_mollie_status(db, refund_id, mollie_status, actor):
    refund = one(db.execute("SELECT * FROM nv_refunds WHERE id = ?", (refund_id,)))
    if refund["status"] in REFUND_DONE:
        return
    if mollie_status == "refunded":
        db.execute("UPDATE nv_refunds SET status = 'bevestigd', confirmed_at = ?, confirmation_source = 'Mollie API' WHERE id = ?",
                   (now(), refund_id))
        _refund_completed(db, refund, "betaalprovider", actor)
    elif mollie_status in ("failed", "canceled"):
        db.execute("UPDATE nv_refunds SET status = 'mislukt', error = ? WHERE id = ?", (f"Mollie-status: {mollie_status}", refund_id))
        _finance(db, "post_refund", one(db.execute("SELECT * FROM nv_refunds WHERE id = ?", (refund_id,))))
        if refund["return_id"]:
            set_return_status(db, refund["return_id"], "Terugbetaling vereist", "betaalprovider", actor, f"Mollie meldt: {mollie_status}.")
    else:
        db.execute("UPDATE nv_refunds SET status = 'in_behandeling' WHERE id = ?", (refund_id,))


def _refund_completed(db, refund, origin, actor):
    _finance(db, "post_refund", one(db.execute("SELECT * FROM nv_refunds WHERE id = ?", (refund["id"],))))
    if refund["return_id"]:
        set_return_status(db, refund["return_id"], "Terugbetaald", origin, actor, f"Terugbetaling {euro(refund['amount_cents'])} bevestigd.")
        ret = one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (refund["return_id"],)))
        order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (refund["order_id"],)))
        queue_email(db, "terugbetaling_uitgevoerd", order, ret, {"bedrag": euro(refund["amount_cents"])}, f"refund:{refund['id']}:uitgevoerd")
    audit(db, actor, "terugbetaling_bevestigd", "terugbetaling", refund["id"], {"herkomst": origin})


def refresh_refund(refund_id, actor, http=requests):
    with store.connect() as db:
        refund = one(db.execute("SELECT * FROM nv_refunds WHERE id = ?", (refund_id,)))
        order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (refund["order_id"],)))
    if refund["is_test"] or not refund["provider_refund_id"] or not _mollie_key():
        return "Geen status op te halen (geen Mollie-terugbetaling of sleutel)."
    try:
        resp = http.get(f"https://api.mollie.com/v2/payments/{order['payment_reference']}/refunds/{refund['provider_refund_id']}",
                        headers={"Authorization": f"Bearer {_mollie_key()}"}, timeout=(4, 10))
        status = resp.json().get("status", "") if resp.status_code == 200 else ""
    except (requests.RequestException, ValueError) as exc:
        return f"Mollie niet bereikbaar ({exc.__class__.__name__})."
    with store.connect() as db:
        _apply_mollie_status(db, refund_id, status, actor)
    return f"Mollie-status: {status or 'onbekend'}."


def confirm_refund_manually(db, refund_id, provider_reference, actor):
    refund = one(db.execute("SELECT * FROM nv_refunds WHERE id = ?", (refund_id,)))
    if refund is None or refund["status"] in REFUND_DONE or refund["status"] == "mislukt":
        raise OrderError("Deze terugbetaling kan niet (meer) bevestigd worden.")
    if refund["is_test"]:
        db.execute("UPDATE nv_refunds SET status = 'gesimuleerd', confirmed_at = ?, confirmation_source = 'TEST-simulatie' WHERE id = ?",
                   (now(), refund_id))
        _refund_completed(db, refund, "test", actor)
        return
    ref = (provider_reference or "").strip()
    if not re.fullmatch(r"re_[A-Za-z0-9]{6,40}", ref):
        raise OrderError("Vul de terugbetalings-ID uit Mollie in (begint met re_).")
    db.execute("UPDATE nv_refunds SET status = 'handmatig_bevestigd', provider_refund_id = ?, confirmed_at = ?,"
               " confirmation_source = ? WHERE id = ?", (ref, now(), f"Handmatig geregistreerd door {actor}", refund_id))
    _refund_completed(db, refund, "handmatig", actor)


def handle_mollie_webhook(payment_id, actor="mollie-webhook", http=requests):
    """Mollie ondertekent webhooks niet; verificatie gebeurt door de status zelf bij Mollie op te halen."""
    if not re.fullmatch(r"tr_[A-Za-z0-9]{6,40}", payment_id or ""):
        return "ongeldig"
    with store.connect() as db:
        refunds = rows(db.execute("SELECT r.id FROM nv_refunds r JOIN nv_orders o ON o.id = r.order_id WHERE o.payment_reference = ?"
                                  " AND r.provider_refund_id <> '' AND r.status = 'in_behandeling'", (payment_id,)))
    for r in refunds:
        refresh_refund(r["id"], actor, http)
    return "verwerkt"


# ------------------------------------------------------------------ e-mail ------------------------------------------
class MailError(RuntimeError):
    pass


EMAIL_TEMPLATES = {
    "bestelling_ontvangen": ("Bestelling ontvangen", "We hebben je bestelling {{bestelnummer}} ontvangen – NUVEMIXA",
        "Hallo {{klant}},\n\nBedankt voor je bestelling bij NUVEMIXA. We hebben bestelling {{bestelnummer}} goed ontvangen en gaan ermee aan de slag.\n\nJe bestelling volgen kan via: {{volglink}}"),
    "bestelling_verzonden": ("Bestelling verzonden", "Je bestelling {{bestelnummer}} is verzonden",
        "Hallo {{klant}},\n\nGoed nieuws: (een deel van) bestelling {{bestelnummer}} is verzonden met {{vervoerder}}."),
    "track_trace_beschikbaar": ("Track & Trace beschikbaar", "Volg je pakket – bestelling {{bestelnummer}}",
        "Hallo {{klant}},\n\nJe pakket is onderweg. Trackingnummer: {{trackingnummer}} ({{vervoerder}}).\nVolg je pakket: {{trackinglink}}"),
    "vertraagde_levering": ("Vertraagde levering", "Je bestelling {{bestelnummer}} heeft vertraging",
        "Hallo {{klant}},\n\nHelaas loopt de levering van bestelling {{bestelnummer}} vertraging op. Onze excuses daarvoor. We houden de zending in de gaten.\nActuele status: {{trackinglink}}"),
    "bestelling_afgeleverd": ("Bestelling afgeleverd", "Je bestelling {{bestelnummer}} is afgeleverd",
        "Hallo {{klant}},\n\nVolgens de vervoerder is je bestelling {{bestelnummer}} afgeleverd. Veel plezier ermee!\n\nWil je toch iets terugsturen? Je hebt 14 dagen bedenktijd. Retour aanmelden: {{retourlink}}"),
    "retour_ontvangen": ("Retouraanvraag ontvangen", "Retouraanvraag {{retournummer}} ontvangen",
        "Hallo {{klant}},\n\nWe hebben je retouraanvraag ontvangen.\nRetournummer: {{retournummer}}\nBestelling: {{bestelnummer}}\nDatum melding: {{meldingsdatum}}\n\nJe ontvangt zo snel mogelijk de retourinstructies. Stuur het product binnen 14 dagen na je melding terug. Bewaar je verzendbewijs.\nStatus volgen: {{volglink}}"),
    "retourinstructies": ("Retourinstructies", "Retourinstructies voor {{retournummer}}",
        "Hallo {{klant}},\n\nHieronder vind je de instructies voor retour {{retournummer}}:\n\n{{instructies}}\n\nVermeld het retournummer {{retournummer}} op of in het pakket."),
    "retourlabel_beschikbaar": ("Retourlabel beschikbaar", "Je retourlabel voor {{retournummer}} staat klaar",
        "Hallo {{klant}},\n\nHet retourlabel voor {{retournummer}} staat klaar: {{labellink}}"),
    "retourzending_onderweg": ("Retourzending onderweg", "Je retourzending {{retournummer}} is onderweg",
        "Hallo {{klant}},\n\nWe zien dat je retourzending onderweg is ({{vervoerder}} {{trackingnummer}}). Volgen: {{trackinglink}}"),
    "verzendbewijs_ontvangen": ("Verzendbewijs ontvangen", "Verzendbewijs ontvangen voor {{retournummer}}",
        "Hallo {{klant}},\n\nWe hebben je bewijs van terugzending voor {{retournummer}} ontvangen. We betalen je zo snel mogelijk terug."),
    "retourproduct_ontvangen": ("Retourproduct ontvangen", "Je retour {{retournummer}} is ontvangen",
        "Hallo {{klant}},\n\nJe geretourneerde product(en) voor {{retournummer}} zijn ontvangen. De terugbetaling wordt verwerkt."),
    "terugbetaling_uitgevoerd": ("Terugbetaling uitgevoerd", "Terugbetaling van {{bedrag}} uitgevoerd",
        "Hallo {{klant}},\n\nWe hebben {{bedrag}} terugbetaald voor retour {{retournummer}} via je oorspronkelijke betaalmethode. Afhankelijk van je bank kan het enkele dagen duren voordat het bedrag zichtbaar is."),
    "retour_afgerond": ("Retour afgerond", "Retour {{retournummer}} is afgerond",
        "Hallo {{klant}},\n\nRetour {{retournummer}} is afgerond. Bedankt voor je geduld en tot ziens bij NUVEMIXA."),
    "aanvullende_informatie": ("Aanvullende informatie gevraagd", "Vraag over je retour {{retournummer}}",
        "Hallo {{klant}},\n\nOm je retour {{retournummer}} goed af te handelen hebben we nog wat informatie nodig:\n\n{{instructies}}\n\nJe kunt eenvoudig antwoorden op deze e-mail. Je wettelijke rechten blijven ongewijzigd."),
    "retour_afgewezen": ("Retour afgewezen (gemotiveerd)", "Besluit over je retour {{retournummer}}",
        "Hallo {{klant}},\n\nWe hebben je retour {{retournummer}} zorgvuldig beoordeeld en kunnen deze helaas niet accepteren.\n\nReden: {{instructies}}\n\nBen je het hier niet mee eens? Neem dan contact met ons op; je wettelijke rechten blijven onverminderd van kracht."),
}
PLACEHOLDERS = ("klant", "bestelnummer", "retournummer", "trackinglink", "trackingnummer", "vervoerder", "bedrag",
                "instructies", "labellink", "volglink", "retourlink", "meldingsdatum")


def template(db, key):
    label, subject, body = EMAIL_TEMPLATES[key]
    row = one(db.execute("SELECT subject, body, updated_at, updated_by FROM nv_email_templates WHERE key = ?", (key,)))
    return {"key": key, "label": label, "subject": row["subject"] if row else subject, "body": row["body"] if row else body,
            "custom": bool(row), "updated_at": row["updated_at"] if row else "", "updated_by": row["updated_by"] if row else ""}


def save_template(db, key, subject, body, actor):
    if key not in EMAIL_TEMPLATES:
        raise OrderError("Onbekende template.")
    subject, body = (subject or "").strip()[:200], (body or "").strip()[:5000]
    if not subject or not body:
        raise OrderError("Onderwerp en tekst zijn verplicht.")
    unknown = set(re.findall(r"\{\{\s*([a-z_]+)\s*\}\}", subject + body)) - set(PLACEHOLDERS)
    if unknown:
        raise OrderError("Onbekende velden: " + ", ".join(sorted(unknown)))
    db.execute("INSERT INTO nv_email_templates (key, subject, body, updated_at, updated_by) VALUES (?, ?, ?, ?, ?)"
               " ON CONFLICT (key) DO UPDATE SET subject = excluded.subject, body = excluded.body, updated_at = excluded.updated_at,"
               " updated_by = excluded.updated_by", (key, subject, body, now(), actor))
    audit(db, actor, "template_opgeslagen", "e-mailtemplate", key)


def render_text(text, values):
    return re.sub(r"\{\{\s*([a-z_]+)\s*\}\}", lambda m: str(values.get(m.group(1), "")), text)


def render_html(subject, body):
    """NUVEMIXA-huisstijl; alle waarden zijn al ingevuld en worden hier ge-escaped."""
    paragraphs = "".join(
        "<p style=\"margin:0 0 14px;line-height:1.6\">" + re.sub(
            r"(https://[^\s<]+)", r'<a href="\1" style="color:#0866f5">\1</a>', html.escape(p).replace("\n", "<br>")) + "</p>"
        for p in body.split("\n\n"))
    return ("<!doctype html><html lang=\"nl\"><body style=\"margin:0;background:#f7fbff;font-family:Inter,Segoe UI,Arial,sans-serif;color:#101b35\">"
            "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\"><tr><td align=\"center\" style=\"padding:24px 12px\">"
            "<table role=\"presentation\" width=\"100%\" style=\"max-width:600px;background:#fff;border:1px solid #e2edf9;border-radius:16px\">"
            "<tr><td style=\"padding:22px 26px;background:linear-gradient(120deg,#02baf0,#0667e8);border-radius:16px 16px 0 0;color:#fff;"
            "font-size:24px;font-weight:800;letter-spacing:-.5px\">NUVE<span style=\"color:#dff3ff\">MIXA</span></td></tr>"
            f"<tr><td style=\"padding:26px\"><h1 style=\"font-size:20px;margin:0 0 16px\">{html.escape(subject)}</h1>{paragraphs}</td></tr>"
            "<tr><td style=\"padding:16px 26px;border-top:1px solid #e2edf9;font-size:12px;color:#61738d\">NUVEMIXA · Je ontvangt deze e-mail "
            "omdat je een bestelling of retour bij ons hebt.</td></tr></table></td></tr></table></body></html>")


def _base_url():
    return (os.getenv("NUVEMIXA_PUBLIC_BASE_URL", "").strip().rstrip("/") or "https://nuvemixa.onrender.com")


def email_values(order, ret, extra):
    values = {"klant": (ret or {}).get("customer_name") or (order or {}).get("customer_name") or "klant",
              "bestelnummer": (order or {}).get("order_number", ""), "retournummer": (ret or {}).get("return_number", ""),
              "volglink": _base_url() + "/bestelling-volgen", "retourlink": _base_url() + "/retour-aanmelden",
              "meldingsdatum": (parse_day((ret or {}).get("withdrawal_at")) or today()).strftime("%d-%m-%Y")}
    values.update({k: v for k, v in (extra or {}).items() if k in PLACEHOLDERS})
    return values


def queue_email(db, key, order, ret, extra, dedupe):
    to = ((ret or {}).get("customer_email") or (order or {}).get("customer_email") or "").strip().lower()
    if not to:
        return None
    t = template(db, key)
    values = email_values(order, ret, extra)
    row = one(db.execute(
        "INSERT INTO nv_email_outbox (template_key, to_email, subject, body, order_id, return_id, status, dedupe_key, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 'wachtrij', ?, ?) ON CONFLICT (dedupe_key) DO NOTHING RETURNING id",
        (key, to, render_text(t["subject"], values), render_text(t["body"], values), (order or {}).get("id"),
         (ret or {}).get("id"), dedupe, now())))
    return row["id"] if row else None


def send_mail(to, subject, text, idempotency_key="", http=requests):
    api_key, sender = os.getenv("RESEND_API_KEY", "").strip(), os.getenv("CONTACT_FROM_EMAIL", "").strip()
    if not api_key or not sender:
        raise MailError("Uitgaande e-mail (Resend) is niet ingesteld.")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key[:256]
    try:
        resp = http.post("https://api.resend.com/emails", json={"from": sender, "to": [to], "subject": subject, "text": text,
                         "html": render_html(subject, text)}, headers=headers, timeout=(4, 12))
    except requests.RequestException as exc:
        raise MailError(f"E-maildienst niet bereikbaar ({exc.__class__.__name__}).") from exc
    if resp.status_code not in (200, 201, 202):
        raise MailError(f"E-maildienst weigerde het bericht (HTTP {resp.status_code}).")


def deliver_outbox(actor="systeem", limit=20, http=requests, only_id=None):
    """Verstuurt wachtende klantmails alleen als dat aan staat en het geen test-/fictief adres is."""
    with store.connect() as db:
        live = setting(db, "customer_emails_live") == "1"
        where = "id = ? AND status IN ('wachtrij', 'mislukt', 'testmodus')" if only_id else "status = 'wachtrij'"
        pending = rows(db.execute(f"SELECT o.*, (SELECT is_test FROM nv_orders WHERE id = o.order_id) AS is_test FROM nv_email_outbox o"
                                  f" WHERE {where} ORDER BY id LIMIT {int(limit)}", (only_id,) if only_id else ()))
    results = []
    for mail in pending:
        if mail["is_test"] or is_test_address(mail["to_email"]):
            state, error = "onderdrukt", "Test-/fictief adres: niet verstuurd."
        elif not live:
            state, error = "testmodus", "Klantmails staan uit (testfase): niet verstuurd."
        else:
            try:
                send_mail(mail["to_email"], mail["subject"], mail["body"], f"nv-mail-{mail['dedupe_key']}", http)
                state, error = "verzonden", ""
            except MailError as exc:
                state, error = "mislukt", str(exc)
        with store.connect() as db:
            db.execute("UPDATE nv_email_outbox SET status = ?, error = ?, sent_at = ? WHERE id = ?",
                       (state, error[:300], now() if state == "verzonden" else None, mail["id"]))
            if state == "mislukt":
                audit(db, actor, "e-mail_mislukt", "e-mail", mail["id"], error[:200])
        results.append(state)
    return results


# ------------------------------------------------------------------ overzicht en statistiek -------------------------
def return_stats(db, warn_days=3):
    all_returns = rows(db.execute("SELECT * FROM nv_returns"))
    orders = {o["id"]: o for o in rows(db.execute("SELECT * FROM nv_orders"))}
    refunds = rows(db.execute("SELECT * FROM nv_refunds"))
    by_return = {}
    for r in refunds:
        by_return.setdefault(r["return_id"], []).append(r)
    levels = {"rood": 0, "oranje": 0}
    for ret in all_returns:
        if ret["status"] in OPEN_STATUSES:
            lv = legal_view(ret, orders.get(ret["order_id"], {}), warn_days, by_return.get(ret["id"], ()))["level"]
            if lv in levels:
                levels[lv] += 1
    count = lambda *s: sum(1 for r in all_returns if r["status"] in s)  # noqa: E731
    sold = rows(db.execute("SELECT supplier_slug, name, SUM(qty) AS q FROM nv_order_lines GROUP BY supplier_slug, name"))
    back = rows(db.execute("SELECT ol.supplier_slug, ol.name, SUM(rl.qty) AS q FROM nv_return_lines rl"
                           " JOIN nv_order_lines ol ON ol.id = rl.order_line_id GROUP BY ol.supplier_slug, ol.name"))
    def rate(key):
        total, returned = {}, {}
        for r in sold:
            total[r[key]] = total.get(r[key], 0) + int(r["q"])
        for r in back:
            returned[r[key]] = returned.get(r[key], 0) + int(r["q"])
        return sorted(((k or "Onbekend", returned.get(k, 0), v, round(100 * returned.get(k, 0) / v, 1) if v else 0)
                       for k, v in total.items()), key=lambda x: -x[3])[:12]
    return {
        "nieuw": count("Nieuw"), "open": sum(1 for r in all_returns if r["status"] in OPEN_STATUSES),
        "onderweg": count("Onderweg naar leverancier"), "ontvangen": count("Retour ontvangen"),
        "refund_open": count("Terugbetaling vereist", "Terugbetaling in behandeling"),
        "deadline_nadert": levels["oranje"], "deadline_over": levels["rood"], "afgerond": count("Afgerond", "Terugbetaald"),
        "terugbetaald": sum(int(r["amount_cents"]) for r in refunds if r["status"] in ("bevestigd", "handmatig_bevestigd") and not r["is_test"]),
        "terugbetaald_test": sum(int(r["amount_cents"]) for r in refunds if r["status"] == "gesimuleerd"),
        "per_leverancier": rate("supplier_slug"), "per_product": rate("name"),
    }
