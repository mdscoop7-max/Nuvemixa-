"""NUVEMIXA centrale financiële administratie (Beheer → Administratie).

Eén grootboek (``fin_entries``) waarin alle modules automatisch en idempotent boeken:
- bestellingen  → omzet (producten) en ontvangen verzendkosten, korting;
- terugbetalingen → negatieve omzet (volledig/gedeeltelijk), gekoppeld aan bestel-, retour- en betaalreferentie;
- retouren      → verwachte retourkosten van de leverancier;
- Mollie        → transactiekosten; uitbetalingen naar de bank zijn een OVERBOEKING (geen omzet);
- bank          → zakelijke banktransacties; een Mollie-uitbetaling wordt gekoppeld, nooit opnieuw als omzet geboekt;
- handmatig     → inkoop/leveranciersbetalingen, verzend-/retourkosten, advertenties, affiliate- en sponsorinkomsten.

Elke boeking heeft een unieke ``entry_key`` (dubbele boekingen onmogelijk) en een staat:
verwacht → openstaand → bevestigd → ontvangen/betaald/terugbetaald (of geannuleerd).
Testgegevens (``is_test``) tellen NOOIT mee in echte omzet, winst of btw.
Er worden geen betalingen, terugbetalingen of banktransacties uitgevoerd: alleen registratie, proefexport en
(na activering) alleen-lezen ophalen bij Mollie/bank.
"""
import csv
import hashlib
import io
import json
import os
import re
from datetime import date, timedelta

import requests

import nv_orders_store as store
from nv_orders_store import audit, now, one, rows, setting

# ------------------------------------------------------------------ vaste lijsten -----------------------------------
KINDS = {
    # inkomsten (+)
    "omzet": ("Omzet producten", +1, "pl"), "verzend_inkomsten": ("Verzendkosten klant", +1, "pl"),
    "affiliate": ("Affiliate-inkomsten", +1, "pl"), "sponsor": ("Sponsorinkomsten", +1, "pl"),
    "overige_inkomsten": ("Overige inkomsten", +1, "pl"),
    # verminderingen van omzet (−)
    "korting": ("Korting / aanbieding", -1, "pl"), "terugbetaling": ("Terugbetaling aan klant", -1, "pl"),
    # kosten (−)
    "inkoop": ("Inkoop / leveranciersbetaling", -1, "pl"), "verzendkosten": ("Verzendkosten (uitgaand)", -1, "pl"),
    "retourkosten": ("Retourkosten", -1, "pl"), "advertentie": ("Advertentiekosten", -1, "pl"),
    "betaalkosten": ("Transactiekosten (Mollie)", -1, "pl"), "overige_kosten": ("Overige kosten", -1, "pl"),
    # geen resultaat: verplaatsen van geld
    "overboeking": ("Overboeking (bijv. Mollie-uitbetaling)", 0, "balans"),
}
STATES = {"verwacht": "Verwacht", "openstaand": "Openstaand", "bevestigd": "Bevestigd", "ontvangen": "Ontvangen",
          "betaald": "Betaald", "terugbetaald": "Terugbetaald", "geannuleerd": "Geannuleerd"}
FINAL_STATES = frozenset({"ontvangen", "betaald", "terugbetaald"})
SOURCES = ("bestellingen", "terugbetalingen", "retouren", "mollie", "bank", "handmatig", "e-boekhouden", "test")
MANUAL_KINDS = ("inkoop", "verzendkosten", "retourkosten", "advertentie", "betaalkosten", "overige_kosten",
                "affiliate", "sponsor", "overige_inkomsten", "korting")

# Standaard btw-tarieven EU (basispunten). Gecontroleerd 28-11-2026; controleer vóór elke aangifte.
EU_VAT = {"AT": 2000, "BE": 2100, "BG": 2000, "HR": 2500, "CY": 1900, "CZ": 2100, "DK": 2500, "EE": 2400, "FI": 2550,
          "FR": 2000, "DE": 1900, "GR": 2400, "HU": 2700, "IE": 2300, "IT": 2200, "LV": 2100, "LT": 2100, "LU": 1700,
          "MT": 1800, "NL": 2100, "PL": 2300, "PT": 2300, "RO": 2100, "SK": 2300, "SI": 2200, "ES": 2100, "SE": 2500}
OSS_THRESHOLD_CENTS = 1_000_000          # € 10.000 per kalenderjaar (EU-breed, verkopen op afstand)
IOSS_MAX_CENTS = 15_000                  # zendingen ≤ € 150 intrinsieke waarde
VAT_SCHEMES = {"NL": "Binnenland (NL)", "OSS": "OSS – EU-verkoop op afstand", "EU-NL": "EU-verkoop, NL-btw (onder drempel)",
               "IOSS": "IOSS – import ≤ € 150", "BUITEN-EU": "Export buiten de EU (0%)", "GEEN": "Geen btw / niet van toepassing"}


class FinanceError(ValueError):
    pass


def euro(cents):
    value = int(cents or 0)
    sign = "-" if value < 0 else ""
    whole, rest = divmod(abs(value), 100)
    return f"{sign}€{whole:,}".replace(",", ".") + f",{rest:02d}"


def vat_part(gross_cents, rate_bps):
    """Btw-deel van een bedrag inclusief btw (afgerond op centen)."""
    if not rate_bps:
        return 0
    return int(round(int(gross_cents) * rate_bps / (10_000 + rate_bps)))


def day_of(stamp):
    try:
        return date.fromisoformat(str(stamp)[:10]).isoformat()
    except ValueError:
        return date.today().isoformat()


# ------------------------------------------------------------------ btw-bepaling ------------------------------------
def eu_distance_sales(db, year, include_test=False):
    """Verkopen op afstand naar andere EU-landen in een kalenderjaar (voor de € 10.000-drempel)."""
    total = 0
    for e in rows(db.execute("SELECT amount_cents, vat_cents, country, kind FROM fin_entries WHERE occurred_on >= ? AND occurred_on <= ?"
                             " AND is_test = ? AND kind IN ('omzet', 'verzend_inkomsten', 'terugbetaling', 'korting') AND state <> 'geannuleerd'",
                             (f"{year}-01-01", f"{year}-12-31", 1 if include_test else 0))):
        if e["country"] in EU_VAT and e["country"] != "NL":
            total += int(e["amount_cents"]) - int(e["vat_cents"])
    return total


def vat_for_sale(db, country, gross_cents, is_test, ships_from_outside_eu=False, day=None):
    """Geeft (tarief_bps, regeling) voor een verkoop aan een consument."""
    country = (country or "NL").upper()
    if ships_from_outside_eu and gross_cents <= IOSS_MAX_CENTS and country in EU_VAT:
        if setting(db, "fin_ioss_registered") == "1":
            return EU_VAT[country], "IOSS"
    if country == "NL":
        return EU_VAT["NL"], "NL"
    if country in EU_VAT:
        year = (day or date.today().isoformat())[:4]
        above = eu_distance_sales(db, year, bool(is_test)) >= OSS_THRESHOLD_CENTS
        if setting(db, "fin_oss_registered") == "1" or above:
            return EU_VAT[country], "OSS"
        return EU_VAT["NL"], "EU-NL"
    if country:
        return 0, "BUITEN-EU"
    return EU_VAT["NL"], "NL"


# ------------------------------------------------------------------ boeken (idempotent) -----------------------------
def post(db, key, kind, state, amount_cents, occurred_on, source, is_test, *, vat_rate_bps=0, vat_cents=None, country="",
         vat_scheme="", order_ref="", return_ref="", invoice_ref="", payment_ref="", refund_ref="", bank_ref="",
         counterparty="", description=""):
    """Maakt een boeking aan of werkt de staat bij. Bedrag en sleutel van een bestaande boeking veranderen nooit
    stilzwijgend (anders zouden eerdere rapportages ongemerkt wijzigen); alleen staat en referenties worden aangevuld."""
    if kind not in KINDS:
        raise FinanceError("Onbekende boekingssoort.")
    if state not in STATES:
        raise FinanceError("Onbekende staat.")
    if source not in SOURCES:
        raise FinanceError("Onbekende bron.")
    sign = KINDS[kind][1]
    amount = abs(int(amount_cents)) * (sign if sign else (1 if int(amount_cents) >= 0 else -1))
    vat = vat_part(amount, vat_rate_bps) if vat_cents is None else int(vat_cents)
    stamp = now()
    created = one(db.execute(
        "INSERT INTO fin_entries (entry_key, is_test, kind, state, occurred_on, amount_cents, vat_cents, vat_rate_bps, country,"
        " vat_scheme, order_ref, return_ref, invoice_ref, payment_ref, refund_ref, bank_ref, counterparty, description, source,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (entry_key) DO NOTHING RETURNING id",
        (key[:120], 1 if is_test else 0, kind, state, day_of(occurred_on), amount, vat, int(vat_rate_bps), country[:2].upper(),
         vat_scheme, order_ref[:60], return_ref[:60], invoice_ref[:60], payment_ref[:80], refund_ref[:80], bank_ref[:80],
         counterparty[:120], description[:300], source, stamp, stamp)))
    if created:
        return created["id"], True
    current = one(db.execute("SELECT * FROM fin_entries WHERE entry_key = ?", (key[:120],)))
    updates = {"state": state} if current["state"] != state and current["state"] not in ("geannuleerd",) else {}
    for field, value in (("invoice_ref", invoice_ref), ("payment_ref", payment_ref), ("refund_ref", refund_ref), ("bank_ref", bank_ref)):
        if value and not current[field]:
            updates[field] = value
    if updates:
        sets = ", ".join(f"{k} = ?" for k in updates)
        db.execute(f"UPDATE fin_entries SET {sets}, updated_at = ? WHERE id = ?", (*updates.values(), stamp, current["id"]))
    return current["id"], False


ORDER_STATES = {"Ontvangen": "bevestigd", "In behandeling": "bevestigd", "Verzonden": "bevestigd", "Afgeleverd": "bevestigd",
                "processing": "bevestigd", "completed": "bevestigd", "paid": "bevestigd", "pending": "openstaand",
                "on-hold": "openstaand", "cancelled": "geannuleerd", "failed": "geannuleerd", "Geannuleerd": "geannuleerd"}
REFUND_STATES = {"aangemaakt": "openstaand", "handmatig_uitvoeren": "openstaand", "in_behandeling": "bevestigd",
                 "bevestigd": "terugbetaald", "handmatig_bevestigd": "terugbetaald", "gesimuleerd": "terugbetaald",
                 "mislukt": "geannuleerd"}


def post_order(db, order, lines=None):
    """Boekt omzet en ontvangen verzendkosten van één bestelling (staat volgt de bestelling)."""
    lines = lines if lines is not None else rows(db.execute("SELECT * FROM nv_order_lines WHERE order_id = ?", (order["id"],)))
    state = ORDER_STATES.get(order["status"], "bevestigd")
    paid = one(db.execute("SELECT state FROM fin_entries WHERE entry_key = ?", (f"order:{order['id']}:omzet",)))
    if paid and paid["state"] == "ontvangen" and state != "geannuleerd":
        state = "ontvangen"   # betaling al door Mollie/bank bevestigd: niet terugzetten
    products = sum(int(l["unit_price_cents"]) * int(l["qty"]) for l in lines)
    from nv_webshop_sync import metadata
    snapshot = metadata(db, order["order_number"]) if order["source"] == "webshop" else None
    if snapshot:
        products = snapshot["subtotal_cents"]
    rate, scheme = vat_for_sale(db, order["country"] or "NL", products + int(order["shipping_cents"]), order["is_test"], day=order["ordered_at"])
    common = dict(country=order["country"] or "NL", vat_scheme=scheme, vat_rate_bps=rate, order_ref=order["order_number"],
                  payment_ref=order["payment_reference"], counterparty=order["customer_name"])
    post(db, f"order:{order['id']}:omzet", "omzet", state, products, order["ordered_at"], "bestellingen", order["is_test"],
         description=f"Omzet bestelling {order['order_number']}", **common)
    if int(order["shipping_cents"]):
        post(db, f"order:{order['id']}:verzend", "verzend_inkomsten", state, order["shipping_cents"], order["ordered_at"],
             "bestellingen", order["is_test"], description=f"Verzendkosten bestelling {order['order_number']}", **common)
    discount = snapshot["discount_cents"] if snapshot else (int(order.get("discount_cents") or 0) if hasattr(order, "get") else 0)
    if discount:
        post(db, f"order:{order['id']}:korting", "korting", state, discount, order["ordered_at"], "bestellingen",
             order["is_test"], description=f"Korting bestelling {order['order_number']}", **common)


def post_refund(db, refund):
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (refund["order_id"],)))
    ret = one(db.execute("SELECT return_number FROM nv_returns WHERE id = ?", (refund["return_id"],))) if refund["return_id"] else None
    omzet = one(db.execute("SELECT vat_rate_bps, vat_scheme, country FROM fin_entries WHERE entry_key = ?", (f"order:{order['id']}:omzet",)))
    rate = omzet["vat_rate_bps"] if omzet else EU_VAT["NL"]
    post(db, f"refund:{refund['id']}", "terugbetaling", REFUND_STATES.get(refund["status"], "openstaand"), refund["amount_cents"],
         refund["confirmed_at"] or refund["requested_at"], "terugbetalingen", refund["is_test"], vat_rate_bps=rate,
         country=(omzet or {}).get("country", order["country"]), vat_scheme=(omzet or {}).get("vat_scheme", ""),
         order_ref=order["order_number"], return_ref=(ret or {}).get("return_number", ""), payment_ref=order["payment_reference"],
         refund_ref=refund["provider_refund_id"], counterparty=order["customer_name"],
         description=f"{refund['kind'].capitalize()} terugbetaling" + (f" retour {ret['return_number']}" if ret else ""))


def post_return_costs(db, ret):
    s = one(db.execute("SELECT payload FROM nv_supplier_settings WHERE slug = ?", (ret["supplier_slug"],))) if ret["supplier_slug"] else None
    cost = int(json.loads(s["payload"]).get("return_costs_cents") or 0) if s else 0
    if not cost or ret["kind"] != "herroeping":
        return   # bij defect/verkeerde levering draagt de verkoper/leverancier de kosten; alleen herroeping volgens instelling
    order = one(db.execute("SELECT order_number FROM nv_orders WHERE id = ?", (ret["order_id"],)))
    post(db, f"return:{ret['id']}:kosten", "retourkosten", "betaald" if ret["product_received_at"] else "verwacht", cost,
         ret["created_at"], "retouren", ret["is_test"], vat_rate_bps=EU_VAT["NL"], order_ref=order["order_number"],
         return_ref=ret["return_number"], counterparty=ret["supplier_slug"], description=f"Retourkosten {ret['return_number']}")


def sync(db):
    """Vangnet: verwerkt alle bestellingen, terugbetalingen en retouren (idempotent). Geeft aantallen nieuw/bijgewerkt."""
    counts = {"bestellingen": 0, "terugbetalingen": 0, "retouren": 0}
    lines = {}
    for l in rows(db.execute("SELECT * FROM nv_order_lines")):
        lines.setdefault(l["order_id"], []).append(l)
    for o in rows(db.execute("SELECT * FROM nv_orders")):
        post_order(db, o, lines.get(o["id"], []))
        counts["bestellingen"] += 1
    for r in rows(db.execute("SELECT * FROM nv_refunds")):
        post_refund(db, r)
        counts["terugbetalingen"] += 1
    for r in rows(db.execute("SELECT * FROM nv_returns")):
        post_return_costs(db, r)
        counts["retouren"] += 1
    return counts


# ------------------------------------------------------------------ handmatige boekingen ---------------------------
def manual_entry(db, form, actor, is_test):
    kind = form.get("kind", "")
    if kind not in MANUAL_KINDS:
        raise FinanceError("Kies een soort boeking.")
    state = form.get("state", "betaald")
    if state not in STATES:
        raise FinanceError("Ongeldige staat.")
    try:
        day = date.fromisoformat(form.get("occurred_on", ""))
    except ValueError as exc:
        raise FinanceError("Ongeldige datum.") from exc
    amount = parse_cents(form.get("amount", ""))
    if amount <= 0:
        raise FinanceError("Bedrag moet groter zijn dan € 0,00.")
    try:
        rate = int(form.get("vat_rate_bps") or 0)
    except ValueError as exc:
        raise FinanceError("Ongeldig btw-tarief.") from exc
    if rate not in (0, 600, 900, 2100) and rate not in EU_VAT.values():
        raise FinanceError("Ongeldig btw-tarief.")
    nonce = form.get("nonce", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", nonce):
        raise FinanceError("Formulier verlopen; laad de pagina opnieuw.")
    entry_id, new = post(db, f"manual:{nonce}", kind, state, amount, day.isoformat(), "handmatig", is_test, vat_rate_bps=rate,
                         country=(form.get("country") or "NL")[:2], counterparty=form.get("counterparty", "")[:120],
                         description=form.get("description", "")[:300], invoice_ref=form.get("invoice_ref", "")[:60],
                         order_ref=form.get("order_ref", "")[:60], vat_scheme="NL")
    if not new:
        raise FinanceError("Deze boeking bestaat al (dubbele verzending voorkomen).")
    audit(db, actor, "boeking_handmatig", "financien", entry_id, {"soort": kind, "bedrag": amount, "test": bool(is_test)})
    return entry_id


def parse_cents(value):
    text = str(value or "").strip().replace("€", "").replace(" ", "")
    negative = text.startswith("-")
    text = text.lstrip("+-")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d{1,2})?", text):
        text = text.replace(".", "")
    text = text.replace(",", ".")
    if not re.fullmatch(r"\d{1,9}(\.\d{1,2})?", text):
        raise FinanceError("Ongeldig bedrag.")
    whole, _, frac = text.partition(".")
    cents = int(whole) * 100 + int((frac + "00")[:2])
    return -cents if negative else cents


# ------------------------------------------------------------------ bank ---------------------------------------------
BANK_CATEGORIES = {"onbekend": "Nog te koppelen", "mollie_uitbetaling": "Mollie-uitbetaling (overboeking, geen omzet)",
                   "inkoop": "Inkoop / leverancier", "verzendkosten": "Verzendkosten", "retourkosten": "Retourkosten",
                   "advertentie": "Advertentiekosten", "affiliate": "Affiliate-inkomsten", "sponsor": "Sponsorinkomsten",
                   "overige_kosten": "Overige kosten", "overige_inkomsten": "Overige inkomsten",
                   "prive": "Privé / eigen inleg (geen resultaat)"}


def mask_iban(iban):
    iban = re.sub(r"\s+", "", iban or "").upper()
    return (iban[:4] + "…" + iban[-4:]) if len(iban) > 8 else iban


def import_bank_csv(db, raw, actor, is_test, source="csv"):
    """CSV met kolommen datum, bedrag, omschrijving, tegenpartij, iban (kopregel verplicht). Dubbele regels worden
    herkend op een vingerafdruk (datum, bedrag, omschrijving, tegenrekening, volgnummer binnen het bestand)."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    sample = text[:2000]
    dialect = csv.Sniffer().sniff(sample, delimiters=";,\t") if sample.strip() else csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    fields = {f.strip().lower(): f for f in reader.fieldnames or []}
    need = ("datum", "bedrag", "omschrijving")
    if not all(n in fields for n in need):
        raise FinanceError("Kolommen datum, bedrag en omschrijving zijn verplicht.")
    added = skipped = 0
    seen = {}
    for row in reader:
        get = lambda k: (row.get(fields.get(k, ""), "") or "").strip()  # noqa: E731
        raw_day = get("datum")
        try:
            booked = (date.fromisoformat(raw_day) if "-" in raw_day and len(raw_day) == 10 and raw_day[4] == "-"
                      else date(int(raw_day[6:10]), int(raw_day[3:5]), int(raw_day[0:2])))
        except (ValueError, IndexError):
            raise FinanceError(f"Ongeldige datum in bankbestand: {raw_day[:12]!r}") from None
        amount = parse_cents(get("bedrag"))
        base = f"{booked}|{amount}|{get('omschrijving')}|{mask_iban(get('iban'))}"
        seen[base] = seen.get(base, 0) + 1
        fingerprint = hashlib.sha256(f"{base}|{seen[base]}".encode()).hexdigest()
        ok = add_bank_tx(db, fingerprint, booked.isoformat(), amount, get("tegenpartij"), get("iban"), get("omschrijving"),
                         source, is_test)
        added, skipped = added + int(ok), skipped + int(not ok)
    audit(db, actor, "bank_import", "financien", source, {"nieuw": added, "dubbel": skipped, "test": bool(is_test)})
    return added, skipped


def add_bank_tx(db, fingerprint, booked_on, amount, counterparty, iban, description, source, is_test):
    category = "mollie_uitbetaling" if re.search(r"mollie|stichting mollie payments", f"{counterparty} {description}", re.I) and amount > 0 else "onbekend"
    created = one(db.execute(
        "INSERT INTO fin_bank_transactions (fingerprint, is_test, booked_on, amount_cents, counterparty, iban_masked, description,"
        " category, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (fingerprint) DO NOTHING RETURNING id",
        (fingerprint, 1 if is_test else 0, booked_on, amount, counterparty[:120], mask_iban(iban), description[:300], category,
         source, now())))
    if created and category == "mollie_uitbetaling":
        match_payout(db, created["id"])
    return bool(created)


def match_payout(db, tx_id):
    """Koppelt een bankbijschrijving van Mollie aan de uitbetaling (zelfde bedrag, ±5 dagen). Geen nieuwe omzet."""
    tx = one(db.execute("SELECT * FROM fin_bank_transactions WHERE id = ?", (tx_id,)))
    day = date.fromisoformat(tx["booked_on"])
    for p in rows(db.execute("SELECT * FROM fin_payouts WHERE amount_cents = ? AND bank_fingerprint = '' AND is_test = ?",
                             (tx["amount_cents"], tx["is_test"]))):
        if abs((date.fromisoformat(p["settled_on"]) - day).days) <= 5:
            db.execute("UPDATE fin_payouts SET bank_fingerprint = ?, status = 'op_bank_ontvangen' WHERE id = ?", (tx["fingerprint"], p["id"]))
            db.execute("UPDATE fin_bank_transactions SET payout_ref = ?, category = 'mollie_uitbetaling' WHERE id = ?",
                       (p["settlement_ref"], tx_id))
            post(db, f"bank:{tx['fingerprint'][:40]}", "overboeking", "ontvangen", tx["amount_cents"], tx["booked_on"], "bank",
                 tx["is_test"], bank_ref=tx["fingerprint"][:40], payment_ref=p["settlement_ref"],
                 counterparty="Mollie", description=f"Mollie-uitbetaling {p['settlement_ref']} op zakelijke rekening")
            return p["settlement_ref"]
    return ""


def categorize_bank_tx(db, tx_id, category, actor, vat_rate_bps=0):
    if category not in BANK_CATEGORIES:
        raise FinanceError("Onbekende categorie.")
    tx = one(db.execute("SELECT * FROM fin_bank_transactions WHERE id = ?", (tx_id,)))
    if tx is None:
        raise FinanceError("Banktransactie niet gevonden.")
    if tx["entry_key"]:
        raise FinanceError("Deze transactie is al geboekt.")
    key = ""
    if category in KINDS:
        if KINDS[category][1] > 0 and tx["amount_cents"] < 0 or KINDS[category][1] < 0 and tx["amount_cents"] > 0:
            raise FinanceError("Categorie past niet bij af/bij-schrijving.")
        key = f"bank:{tx['fingerprint'][:40]}"
        post(db, key, category, "betaald" if tx["amount_cents"] < 0 else "ontvangen", tx["amount_cents"], tx["booked_on"], "bank",
             tx["is_test"], vat_rate_bps=vat_rate_bps, bank_ref=tx["fingerprint"][:40], counterparty=tx["counterparty"],
             description=tx["description"], country="NL", vat_scheme="NL")
    elif category == "mollie_uitbetaling":
        if not match_payout(db, tx_id):
            raise FinanceError("Geen Mollie-uitbetaling met dit bedrag gevonden (± 5 dagen).")
        key = f"bank:{tx['fingerprint'][:40]}"
    else:
        key = f"bank:{tx['fingerprint'][:40]}:{category}"
        post(db, key, "overboeking", "ontvangen" if tx["amount_cents"] > 0 else "betaald", tx["amount_cents"], tx["booked_on"],
             "bank", tx["is_test"], bank_ref=tx["fingerprint"][:40], description=f"{BANK_CATEGORIES[category]}: {tx['description']}")
    db.execute("UPDATE fin_bank_transactions SET category = ?, entry_key = ? WHERE id = ?", (category, key, tx_id))
    audit(db, actor, "bank_gecategoriseerd", "financien", tx_id, category)


# ------------------------------------------------------------------ Mollie ------------------------------------------
def record_payout(db, settlement_ref, settled_on, payments, refunds, fees, is_test, source="mollie"):
    """Mollie-uitbetaling: betalingen − terugbetalingen − kosten = bedrag naar de bank. Kosten worden als kosten geboekt;
    de uitbetaling zelf is geen omzet. Betalingen in de uitbetaling bevestigen dat klantgeld is ontvangen."""
    amount = int(payments) - int(refunds) - int(fees)
    created = one(db.execute(
        "INSERT INTO fin_payouts (settlement_ref, is_test, settled_on, amount_cents, payments_cents, refunds_cents, fees_cents,"
        " status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'uitbetaald', ?) ON CONFLICT (settlement_ref) DO NOTHING RETURNING id",
        (settlement_ref, 1 if is_test else 0, settled_on, amount, payments, refunds, fees, now())))
    if not created:
        return None
    if fees:
        post(db, f"payout:{settlement_ref}:kosten", "betaalkosten", "betaald", fees, settled_on, source, is_test,
             vat_rate_bps=0, payment_ref=settlement_ref, counterparty="Mollie", vat_scheme="GEEN",
             description=f"Transactiekosten Mollie-uitbetaling {settlement_ref} (vrijgesteld van btw)")
    return created["id"]


def mark_payments_received(db, payment_refs, settlement_ref):
    """Klantbetalingen die in een uitbetaling zitten zijn daadwerkelijk ontvangen (staat → ontvangen)."""
    n = 0
    for ref in payment_refs:
        for e in rows(db.execute("SELECT id FROM fin_entries WHERE payment_ref = ? AND kind IN ('omzet', 'verzend_inkomsten', 'korting')"
                                 " AND state IN ('verwacht', 'openstaand', 'bevestigd')", (ref,))):
            db.execute("UPDATE fin_entries SET state = 'ontvangen', updated_at = ? WHERE id = ?", (now(), e["id"]))
            n += 1
    return n


def simulate_payout(db, actor):
    """TEST: bundelt bevestigde testbetalingen in een gesimuleerde Mollie-uitbetaling + bijschrijving op de bank."""
    entries = rows(db.execute("SELECT * FROM fin_entries WHERE is_test = 1 AND kind IN ('omzet', 'verzend_inkomsten') AND state = 'bevestigd'"))
    if not entries:
        raise FinanceError("Geen bevestigde testbetalingen om uit te betalen.")
    refunds = rows(db.execute("SELECT * FROM fin_entries WHERE is_test = 1 AND kind = 'terugbetaling' AND state = 'terugbetaald'"
                              " AND bank_ref = '' AND payment_ref <> ''"))
    payments = sum(int(e["amount_cents"]) for e in entries)
    refunded = -sum(int(e["amount_cents"]) for e in refunds)
    fees = 29 * len({e["payment_ref"] for e in entries}) + int(payments * 0.012)
    ref = "stl_TEST" + hashlib.sha256(now().encode() + str(payments).encode()).hexdigest()[:10]
    day = date.today().isoformat()
    record_payout(db, ref, day, payments, refunded, fees, True, source="test")
    mark_payments_received(db, {e["payment_ref"] for e in entries if e["payment_ref"]}, ref)
    for r in refunds:
        db.execute("UPDATE fin_entries SET bank_ref = ? WHERE id = ?", (ref, r["id"]))
    add_bank_tx(db, hashlib.sha256(f"sim|{ref}".encode()).hexdigest(), (date.today() + timedelta(days=1)).isoformat(),
                payments - refunded - fees, "Stichting Mollie Payments (TEST)", "NL00TEST0000000000", f"Uitbetaling {ref}", "test", True)
    audit(db, actor, "mollie_uitbetaling_gesimuleerd", "financien", ref, {"bedrag": payments - refunded - fees})
    return ref


def mollie_fetch_settlements(http=requests):
    """Alleen-lezen: haalt de laatste Mollie-uitbetalingen op (vereist een organisatie-token, niet de betaalsleutel)."""
    token = os.getenv("MOLLIE_ORGANIZATION_TOKEN", "").strip()
    if not token.startswith("access_"):
        raise FinanceError("Mollie-organisatietoken (MOLLIE_ORGANIZATION_TOKEN) is niet ingesteld.")
    resp = http.get("https://api.mollie.com/v2/settlements?limit=25", headers={"Authorization": f"Bearer {token}"}, timeout=(4, 15))
    if resp.status_code != 200:
        raise FinanceError(f"Mollie gaf HTTP {resp.status_code}.")
    return (resp.json().get("_embedded") or {}).get("settlements", [])


# ------------------------------------------------------------------ facturen ----------------------------------------
def _next_number(db, prefix, year, is_test):
    key = f"invoice:{'TEST' if is_test else prefix}:{year}"
    db.execute("INSERT INTO fin_counters (key, value) VALUES (?, 0) ON CONFLICT (key) DO NOTHING", (key,))
    value = one(db.execute("UPDATE fin_counters SET value = value + 1 WHERE key = ? RETURNING value", (key,)))["value"]
    return f"{'TEST' if is_test else prefix}-{year}-{int(value):05d}"


def create_invoice(db, order_id, actor):
    order = one(db.execute("SELECT * FROM nv_orders WHERE id = ?", (order_id,)))
    if order is None:
        raise FinanceError("Bestelling niet gevonden.")
    existing = one(db.execute("SELECT * FROM fin_invoices WHERE source_key = ?", (f"order:{order_id}",)))
    if existing:
        return existing, False
    post_order(db, order)
    lines = rows(db.execute("SELECT * FROM nv_order_lines WHERE order_id = ? ORDER BY line_no", (order_id,)))
    omzet = one(db.execute("SELECT vat_rate_bps, vat_scheme FROM fin_entries WHERE entry_key = ?", (f"order:{order_id}:omzet",)))
    rate, scheme = omzet["vat_rate_bps"], omzet["vat_scheme"]
    items = [{"omschrijving": l["name"], "aantal": l["qty"], "stukprijs": l["unit_price_cents"], "bedrag": l["qty"] * l["unit_price_cents"]} for l in lines]
    if order["shipping_cents"]:
        items.append({"omschrijving": "Verzendkosten", "aantal": 1, "stukprijs": order["shipping_cents"], "bedrag": order["shipping_cents"]})
    gross = sum(i["bedrag"] for i in items)
    vat = vat_part(gross, rate)
    number = _next_number(db, setting(db, "fin_invoice_prefix") or "NV", day_of(order["ordered_at"])[:4], order["is_test"])
    db.execute("INSERT INTO fin_invoices (number, kind, is_test, source_key, order_ref, issued_on, customer_name, country, lines,"
               " net_cents, vat_cents, gross_cents, vat_scheme, payment_ref, created_at) VALUES (?, 'factuur', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (number, order["is_test"], f"order:{order_id}", order["order_number"], date.today().isoformat(), order["customer_name"],
                order["country"] or "NL", json.dumps(items, ensure_ascii=False), gross - vat, vat, gross, scheme,
                order["payment_reference"], now()))
    db.execute("UPDATE fin_entries SET invoice_ref = ? WHERE order_ref = ? AND invoice_ref = '' AND source = 'bestellingen'",
               (number, order["order_number"]))
    audit(db, actor, "factuur_aangemaakt", "financien", number, {"bestelling": order["order_number"]})
    return one(db.execute("SELECT * FROM fin_invoices WHERE number = ?", (number,))), True


def create_credit_note(db, refund_id, actor):
    refund = one(db.execute("SELECT * FROM nv_refunds WHERE id = ?", (refund_id,)))
    if refund is None:
        raise FinanceError("Terugbetaling niet gevonden.")
    existing = one(db.execute("SELECT * FROM fin_invoices WHERE source_key = ?", (f"refund:{refund_id}",)))
    if existing:
        return existing, False
    original, _ = create_invoice(db, refund["order_id"], actor)
    ret = one(db.execute("SELECT return_number FROM nv_returns WHERE id = ?", (refund["return_id"],))) if refund["return_id"] else None
    gross = -int(refund["amount_cents"])
    rate = one(db.execute("SELECT vat_rate_bps FROM fin_entries WHERE entry_key = ?", (f"order:{refund['order_id']}:omzet",)))["vat_rate_bps"]
    vat = vat_part(gross, rate)
    number = _next_number(db, setting(db, "fin_invoice_prefix") or "NV", date.today().isoformat()[:4], refund["is_test"])
    items = [{"omschrijving": f"Creditering {refund['kind']} terugbetaling" + (f" retour {ret['return_number']}" if ret else ""),
              "aantal": 1, "stukprijs": gross, "bedrag": gross}]
    db.execute("INSERT INTO fin_invoices (number, kind, is_test, source_key, order_ref, return_ref, credit_of, issued_on, customer_name,"
               " country, lines, net_cents, vat_cents, gross_cents, vat_scheme, payment_ref, created_at)"
               " VALUES (?, 'creditfactuur', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (number, refund["is_test"], f"refund:{refund_id}", original["order_ref"], (ret or {}).get("return_number", ""),
                original["number"], date.today().isoformat(), original["customer_name"], original["country"],
                json.dumps(items, ensure_ascii=False), gross - vat, vat, gross, original["vat_scheme"], original["payment_ref"], now()))
    db.execute("UPDATE fin_entries SET invoice_ref = ? WHERE entry_key = ?", (number, f"refund:{refund_id}"))
    audit(db, actor, "creditfactuur_aangemaakt", "financien", number, {"origineel": original["number"]})
    return one(db.execute("SELECT * FROM fin_invoices WHERE number = ?", (number,))), True


# ------------------------------------------------------------------ rapportages ------------------------------------
PERIODS = {"dag": "Dag", "week": "Week", "maand": "Maand", "kwartaal": "Kwartaal", "jaar": "Jaar"}


def period_bounds(kind, ref):
    ref = ref if isinstance(ref, date) else date.fromisoformat(ref)
    if kind == "dag":
        return ref, ref
    if kind == "week":
        start = ref - timedelta(days=ref.weekday())
        return start, start + timedelta(days=6)
    if kind == "maand":
        start = ref.replace(day=1)
        nxt = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        return start, nxt - timedelta(days=1)
    if kind == "kwartaal":
        q = (ref.month - 1) // 3
        start = date(ref.year, 3 * q + 1, 1)
        end_month = 3 * q + 3
        nxt = date(ref.year + (end_month == 12), 1 if end_month == 12 else end_month + 1, 1)
        return start, nxt - timedelta(days=1)
    return date(ref.year, 1, 1), date(ref.year, 12, 31)


def entries_in(db, start, end, is_test):
    return rows(db.execute("SELECT * FROM fin_entries WHERE occurred_on >= ? AND occurred_on <= ? AND is_test = ? ORDER BY occurred_on, id",
                           (start.isoformat(), end.isoformat(), 1 if is_test else 0)))


def profit_and_loss(entries):
    """Winst-en-verlies exclusief btw. 'Realisatie' = alles behalve verwacht/geannuleerd; 'verwacht' apart."""
    lines = {k: {"label": v[0], "real": 0, "expected": 0, "vat": 0} for k, v in KINDS.items() if v[2] == "pl"}
    by_state = {s: 0 for s in STATES}
    for e in entries:
        if e["kind"] not in lines:
            continue
        net = int(e["amount_cents"]) - int(e["vat_cents"])
        if e["state"] == "geannuleerd":
            continue
        by_state[e["state"]] += int(e["amount_cents"])
        bucket = "expected" if e["state"] == "verwacht" else "real"
        lines[e["kind"]][bucket] += net
        if bucket == "real":
            lines[e["kind"]]["vat"] += int(e["vat_cents"])
    revenue = sum(lines[k]["real"] for k in ("omzet", "verzend_inkomsten", "korting", "terugbetaling"))
    other_income = sum(lines[k]["real"] for k in ("affiliate", "sponsor", "overige_inkomsten"))
    costs = sum(lines[k]["real"] for k in ("inkoop", "verzendkosten", "retourkosten", "advertentie", "betaalkosten", "overige_kosten"))
    expected = sum(v["expected"] for v in lines.values())
    return {"lines": lines, "netto_omzet": revenue, "overige_inkomsten": other_income, "kosten": costs,
            "resultaat": revenue + other_income + costs, "verwacht": expected, "per_staat": by_state}


def vat_report(entries):
    """Btw per regeling, land en tarief. Verschuldigd over verkopen (−terugbetalingen), voorbelasting over kosten (NL)."""
    groups, input_vat = {}, 0
    for e in entries:
        if e["state"] in ("geannuleerd", "verwacht"):
            continue
        kind = e["kind"]
        if kind in ("omzet", "verzend_inkomsten", "korting", "terugbetaling"):
            key = (e["vat_scheme"] or "NL", e["country"] or "NL", int(e["vat_rate_bps"]))
            g = groups.setdefault(key, {"scheme": key[0], "country": key[1], "rate": key[2], "base": 0, "vat": 0})
            g["base"] += int(e["amount_cents"]) - int(e["vat_cents"])
            g["vat"] += int(e["vat_cents"])
        elif KINDS.get(kind, ("", 0))[1] < 0 and kind != "betaalkosten":
            input_vat += -int(e["vat_cents"])
    out = sorted(groups.values(), key=lambda g: (g["scheme"], g["country"], -g["rate"]))
    nl_due = sum(g["vat"] for g in out if g["scheme"] in ("NL", "EU-NL"))
    oss_due = sum(g["vat"] for g in out if g["scheme"] == "OSS")
    ioss_due = sum(g["vat"] for g in out if g["scheme"] == "IOSS")
    return {"groups": out, "nl_due": nl_due, "input_vat": input_vat, "nl_balance": nl_due - input_vat,
            "oss_due": oss_due, "ioss_due": ioss_due}


def series(db, kind, ref, is_test, steps=6):
    """Resultaat voor de huidige en voorgaande perioden (voor het overzicht per dag/week/maand/kwartaal/jaar)."""
    out = []
    start, end = period_bounds(kind, ref)
    for _ in range(steps):
        pl = profit_and_loss(entries_in(db, start, end, is_test))
        out.append({"start": start, "end": end, "omzet": pl["netto_omzet"], "kosten": pl["kosten"], "resultaat": pl["resultaat"]})
        start, end = period_bounds(kind, start - timedelta(days=1))
    return list(reversed(out))


# ------------------------------------------------------------------ e-Boekhouden.nl ---------------------------------
EBH_LEDGER = {"omzet": "8000", "verzend_inkomsten": "8010", "korting": "8090", "terugbetaling": "8000", "affiliate": "8200",
              "sponsor": "8210", "overige_inkomsten": "8900", "inkoop": "7000", "verzendkosten": "7100", "retourkosten": "7110",
              "advertentie": "4600", "betaalkosten": "4910", "overige_kosten": "4990", "overboeking": "1100"}


def ebh_payload(entry):
    """Mutatie in het formaat van de e-Boekhouden.nl REST API (v1). Grootboeknummers zijn standaardvoorstellen:
    afstemmen met het rekeningschema in e-Boekhouden vóór activering."""
    gross = int(entry["amount_cents"])
    return {"type": 1 if gross >= 0 else 2, "date": entry["occurred_on"], "description": entry["description"][:200],
            "invoiceNumber": entry["invoice_ref"] or entry["order_ref"] or entry["entry_key"][:50],
            "ledgerId": EBH_LEDGER.get(entry["kind"], "4990"), "rows": [{
                "ledgerId": EBH_LEDGER.get(entry["kind"], "4990"), "amount": round(abs(gross - int(entry["vat_cents"])) / 100, 2),
                "vatAmount": round(abs(int(entry["vat_cents"])) / 100, 2), "vatCode": f"HOOG_VERK_{entry['vat_rate_bps'] // 100}"
                if entry["vat_rate_bps"] else "GEEN", "description": entry["description"][:200]}]}


def ebh_export(db, actor, http=requests, limit=100):
    """Proefexport (standaard) of echte export als e-Boekhouden is ingesteld én expliciet aangezet. Nooit testboekingen."""
    pending = rows(db.execute("SELECT * FROM fin_entries WHERE is_test = 0 AND ebh_state = 'niet_geexporteerd'"
                              " AND state IN ('ontvangen', 'betaald', 'terugbetaald', 'bevestigd') ORDER BY occurred_on, id LIMIT ?", (limit,)))
    payloads = [ebh_payload(e) for e in pending]
    token = os.getenv("EBOEKHOUDEN_API_TOKEN", "").strip()
    live = setting(db, "fin_ebh_export_enabled") == "1" and token
    if not live:
        audit(db, actor, "e-boekhouden_proefexport", "financien", "", {"aantal": len(payloads)})
        return {"mode": "proef", "count": len(payloads), "payloads": payloads[:20]}
    try:
        session = http.post("https://api.e-boekhouden.nl/v1/session", json={"accessToken": token, "source": "NUVEMIXA"}, timeout=(4, 15))
        session_token = session.json().get("token", "")
        if session.status_code != 200 or not session_token:
            raise FinanceError(f"e-Boekhouden weigerde de sessie (HTTP {session.status_code}).")
        sent = 0
        for entry, payload in zip(pending, payloads):
            r = http.post("https://api.e-boekhouden.nl/v1/mutation", json=payload, headers={"Authorization": session_token}, timeout=(4, 15))
            if r.status_code not in (200, 201):
                raise FinanceError(f"e-Boekhouden weigerde boeking {entry['entry_key']} (HTTP {r.status_code}).")
            ref = str((r.json() or {}).get("id", ""))[:40]
            db.execute("UPDATE fin_entries SET ebh_state = 'geexporteerd', ebh_ref = ? WHERE id = ?", (ref, entry["id"]))
            sent += 1
    except (requests.RequestException, ValueError) as exc:
        raise FinanceError(f"e-Boekhouden niet bereikbaar ({exc.__class__.__name__}).") from exc
    audit(db, actor, "e-boekhouden_export", "financien", "", {"aantal": sent})
    return {"mode": "echt", "count": sent, "payloads": []}


# ------------------------------------------------------------------ koppelingen -----------------------------------
def connections():
    env = lambda k: bool(os.getenv(k, "").strip())  # noqa: E731
    return [
        {"name": "Mollie – betalingen en terugbetalingen", "ok": env("MOLLIE_API_KEY"), "needs": "MOLLIE_API_KEY (test_… eerst)",
         "cost": "Geen abonnement; per transactie (iDEAL circa € 0,29). Zie mollie.com/nl/pricing."},
        {"name": "Mollie – uitbetalingen (alleen-lezen)", "ok": env("MOLLIE_ORGANIZATION_TOKEN"), "needs": "MOLLIE_ORGANIZATION_TOKEN (organization access token, alleen leesrechten settlements)",
         "cost": "Gratis (onderdeel van Mollie-account)."},
        {"name": "Zakelijke bank (PSD2/CSV)", "ok": False, "needs": "Voorlopig CSV-import uit de bankomgeving. Automatische PSD2-koppeling vereist een aanbieder (bijv. via e-Boekhouden-bankkoppeling of een licentiehouder).",
         "cost": "CSV gratis; PSD2-aanbieders meestal betaald (niet afgesloten)."},
        {"name": "Resend – uitgaande e-mail", "ok": env("RESEND_API_KEY") and env("CONTACT_FROM_EMAIL"), "needs": "RESEND_API_KEY, CONTACT_FROM_EMAIL en DNS (SPF/DKIM) voor het zakelijke domein",
         "cost": "Gratis tot 3.000 mails/maand (100/dag); daarboven vanaf circa $ 20/maand."},
        {"name": "Zakelijke e-mail (domein)", "ok": env("NUVEMIXA_EMAIL"), "needs": "NUVEMIXA_EMAIL + mailbox bij een e-mailprovider op het eigen domein",
         "cost": "Afhankelijk van provider (vaak € 2–6 per mailbox/maand); niet afgesloten."},
        {"name": "e-Boekhouden.nl", "ok": env("EBOEKHOUDEN_API_TOKEN"), "needs": "EBOEKHOUDEN_API_TOKEN (API-token uit e-Boekhouden) + grootboeknummers afstemmen + export aanzetten",
         "cost": "Abonnement e-Boekhouden.nl (betaald; niet afgesloten)."},
    ]
