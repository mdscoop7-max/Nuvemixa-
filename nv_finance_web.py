"""Routes en weergave voor Beheer → Administratie (centrale financiële administratie). Alleen de eigenaar (met 2FA).

Testgegevens en echte gegevens worden strikt gescheiden: de standaardweergave toont uitsluitend echte boekingen;
testgegevens alleen in de expliciete testweergave (?modus=test) met een duidelijke TESTDATA-markering.
"""
import secrets
from datetime import date

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

import nv_finance as fin
import nv_orders_store as store
from nv_finance import FinanceError
from nv_orders_store import one, rows

bp = Blueprint("nv_finance", __name__)
TABS = {"overzicht": "Overzicht", "transacties": "Transacties", "bank": "Bank & Mollie", "facturen": "Facturen",
        "btw": "Btw & OSS/IOSS", "koppelingen": "Koppelingen", "rapportages": "Rapportages"}
WRITE_ENDPOINTS = ("nv_finance.manual", "nv_finance.bank_import", "nv_finance.bank_category", "nv_finance.payout_simulate",
                   "nv_finance.mollie_sync", "nv_finance.invoice_create", "nv_finance.credit_create", "nv_finance.ebh_export",
                   "nv_finance.settings", "nv_finance.process", "nv_finance.bank_simulate")


def _owner():
    from nv_dashboard_manager import admin
    if not admin():
        abort(403)


@bp.get("/dashboard/administratie/export.csv")
def export_csv():
    """Owner-only bookkeeping download. Test/real selection and formula safety."""
    _owner()
    import csv
    import io
    context = view(request.args)
    if context["error"]:
        abort(400)
    with store.connect() as db:
        entries = fin.entries_in(db, context["start"], context["end"], context["is_test"])
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";")
    columns = ("occurred_on", "kind", "state", "amount_cents", "vat_cents", "country", "order_ref", "return_ref", "invoice_ref", "description", "is_test")
    writer.writerow(columns)
    def cell(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value
    writer.writerows([cell(e[k]) for k in columns] for e in entries)
    mode = "test" if context["is_test"] else "echt"
    return Response("\ufeff" + output.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="administratie-{mode}.csv"', "Cache-Control":"private, no-store"})


def _test_mode():
    return (request.values.get("modus") or "") == "test"


def _back(tab, message, ok=True):
    flash(message, "success" if ok else "error")
    params = {"section": "administratie", "tab": tab}
    if _test_mode():
        params["modus"] = "test"
    return redirect(url_for("control", **params), code=303)


def view(args):
    """Context voor de administratiepagina. Verwerkt eerst idempotent alle nieuwe financiële gebeurtenissen."""
    is_test = args.get("modus") == "test"
    tab = args.get("tab", "overzicht") if args.get("tab") in TABS else "overzicht"
    periods = dict(fin.PERIODS, eigen="Eigen periode")
    kind = args.get("periode", "maand") if args.get("periode") in periods else "maand"
    try:
        ref = date.fromisoformat(args.get("datum", ""))
    except ValueError:
        ref = date.today()
    start, end = fin.period_bounds(kind, ref)
    try:
        if kind == "eigen":
            try:
                start, end = date.fromisoformat(args.get("van", "")), date.fromisoformat(args.get("tot", ""))
                if start > end or (end-start).days > 3660:
                    raise ValueError()
            except ValueError:
                raise FinanceError("Kies een geldige begin- en einddatum voor de eigen periode (maximaal tien jaar).") from None
        with store.connect() as db:
            processed = fin.sync(db)
            entries = fin.entries_in(db, start, end, is_test)
            ctx = {"error": None, "processed": processed, "pl": fin.profit_and_loss(entries), "vat": fin.vat_report(entries),
                   "series": fin.series(db, kind, ref, is_test) if kind != "eigen" else []}
            if kind == "eigen":
                ctx["series"] = [dict(start=start, end=end, **{k:ctx["pl"][v] for k,v in (("omzet","netto_omzet"),("kosten","kosten"),("resultaat","resultaat"))})]
            if tab == "transacties":
                q = args.get("q", "").strip().lower()[:60]
                state = args.get("staat", "")
                ctx["entries"] = [e for e in reversed(entries) if (not q or q in " ".join(str(e[k]) for k in (
                    "order_ref", "return_ref", "invoice_ref", "payment_ref", "refund_ref", "description", "counterparty")).lower())
                    and (not state or e["state"] == state)][:300]
            if tab == "bank":
                ctx["bank"] = rows(db.execute("SELECT * FROM fin_bank_transactions WHERE is_test = ? ORDER BY booked_on DESC, id DESC LIMIT 200", (1 if is_test else 0,)))
                ctx["payouts"] = rows(db.execute("SELECT * FROM fin_payouts WHERE is_test = ? ORDER BY settled_on DESC LIMIT 50", (1 if is_test else 0,)))
            if tab == "facturen":
                ctx["invoices"] = rows(db.execute("SELECT * FROM fin_invoices WHERE is_test = ? ORDER BY id DESC LIMIT 200", (1 if is_test else 0,)))
                ctx["orders_without_invoice"] = rows(db.execute(
                    "SELECT o.id, o.order_number, o.customer_name FROM nv_orders o WHERE o.is_test = ? AND NOT EXISTS"
                    " (SELECT 1 FROM fin_invoices i WHERE i.source_key = 'order:' || o.id) ORDER BY o.id DESC LIMIT 50", (1 if is_test else 0,)))
                ctx["refunds_without_credit"] = rows(db.execute(
                    "SELECT r.id, r.amount_cents, r.status, o.order_number FROM nv_refunds r JOIN nv_orders o ON o.id = r.order_id"
                    " WHERE r.is_test = ? AND r.status IN ('bevestigd', 'handmatig_bevestigd', 'gesimuleerd') AND NOT EXISTS"
                    " (SELECT 1 FROM fin_invoices i WHERE i.source_key = 'refund:' || r.id) ORDER BY r.id DESC LIMIT 50", (1 if is_test else 0,)))
                if args.get("soort") == "credit":
                    ctx["invoices"] = [i for i in ctx["invoices"] if i["kind"] == "credit"]
            if tab == "btw":
                year = str(ref.year)
                ctx["eu_sales"] = fin.eu_distance_sales(db, year, is_test)
            ctx["settings"] = {k: store.setting(db, k) for k in ("fin_oss_registered", "fin_ioss_registered", "fin_ebh_export_enabled", "fin_invoice_prefix")}
            ctx["ebh_pending"] = one(db.execute("SELECT COUNT(*) AS n FROM fin_entries WHERE is_test = 0 AND ebh_state = 'niet_geexporteerd'"
                                                " AND state IN ('ontvangen', 'betaald', 'terugbetaald', 'bevestigd')"))["n"]
            ctx["test_count"] = one(db.execute("SELECT COUNT(*) AS n FROM fin_entries WHERE is_test = 1"))["n"]
    except (store.StoreUnavailable, FinanceError) as exc:
        ctx = {"error": str(exc)}
    ctx.update(tab=tab, tabs=TABS, is_test=is_test, periode=kind, datum=ref.isoformat(), start=start, end=end, periods=periods,
               kinds=fin.KINDS, states=fin.STATES, manual_kinds=fin.MANUAL_KINDS, euro=fin.euro, schemes=fin.VAT_SCHEMES,
               bank_categories=fin.BANK_CATEGORIES, eu_vat=fin.EU_VAT, oss_threshold=fin.OSS_THRESHOLD_CENTS,
               connections=fin.connections(), nonce=secrets.token_urlsafe(18), q=args.get("q", ""), staat=args.get("staat", ""))
    return ctx


# ------------------------------------------------------------------ acties (alleen eigenaar) ------------------------
@bp.post("/dashboard/administratie/verwerken")
def process():
    _owner()
    with store.connect() as db:
        counts = fin.sync(db)
    return _back("overzicht", f"Verwerkt: {counts['bestellingen']} bestellingen, {counts['terugbetalingen']} terugbetalingen, {counts['retouren']} retouren (dubbele boekingen uitgesloten).")


@bp.post("/dashboard/administratie/boeking")
def manual():
    _owner()
    try:
        with store.connect() as db:
            fin.manual_entry(db, request.form, "eigenaar", _test_mode())
    except FinanceError as exc:
        return _back("transacties", str(exc), ok=False)
    return _back("transacties", "Boeking opgeslagen.")


@bp.post("/dashboard/administratie/bank/import")
def bank_import():
    _owner()
    upload = request.files.get("bestand")
    if not upload or not upload.filename:
        return _back("bank", "Kies een CSV-bestand.", ok=False)
    raw = upload.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        return _back("bank", "Bestand is groter dan 2 MB.", ok=False)
    try:
        with store.connect() as db:
            added, skipped = fin.import_bank_csv(db, raw, "eigenaar", _test_mode())
    except (FinanceError, ValueError) as exc:
        return _back("bank", f"Import mislukt: {exc}", ok=False)
    return _back("bank", f"{added} nieuwe banktransactie(s), {skipped} al aanwezig (niet dubbel geboekt).")


@bp.post("/dashboard/administratie/bank/test")
def bank_simulate():
    _owner()
    if not _test_mode():
        return _back("bank", "Gesimuleerde banktransacties kunnen alleen in de testweergave.", ok=False)
    raw = ("datum;bedrag;omschrijving;tegenpartij;iban\n"
           f"{date.today().isoformat()};-45,50;TEST inkoop leverancier A;TEST Leverancier A;NL00TEST0000000001\n"
           f"{date.today().isoformat()};-25,00;TEST Google Ads campagne;Google Ireland (TEST);IE00TEST0000000002\n"
           f"{date.today().isoformat()};15,00;TEST affiliatevergoeding;TEST Affiliate Netwerk;NL00TEST0000000003\n").encode()
    with store.connect() as db:
        added, skipped = fin.import_bank_csv(db, raw, "eigenaar", True, source="test")
    return _back("bank", f"TEST: {added} gesimuleerde banktransactie(s) toegevoegd, {skipped} al aanwezig.")


@bp.post("/dashboard/administratie/bank/<int:tx_id>/categorie")
def bank_category(tx_id):
    _owner()
    try:
        rate = int(request.form.get("vat_rate_bps") or 0)
        with store.connect() as db:
            fin.categorize_bank_tx(db, tx_id, request.form.get("category", ""), "eigenaar", rate)
    except (FinanceError, ValueError) as exc:
        return _back("bank", str(exc), ok=False)
    return _back("bank", "Banktransactie geboekt.")


@bp.post("/dashboard/administratie/mollie/test-uitbetaling")
def payout_simulate():
    _owner()
    if not _test_mode():
        return _back("bank", "Gesimuleerde uitbetalingen kunnen alleen in de testweergave.", ok=False)
    try:
        with store.connect() as db:
            ref = fin.simulate_payout(db, "eigenaar")
    except FinanceError as exc:
        return _back("bank", str(exc), ok=False)
    return _back("bank", f"TEST: Mollie-uitbetaling {ref} gesimuleerd en op de testbankrekening bijgeschreven (als overboeking, geen omzet).")


@bp.post("/dashboard/administratie/mollie/ophalen")
def mollie_sync():
    _owner()
    try:
        settlements = fin.mollie_fetch_settlements()
        with store.connect() as db:
            n = 0
            for s in settlements:
                amount = int(round(float((s.get("amount") or {}).get("value", "0")) * 100))
                if fin.record_payout(db, s.get("id", ""), (s.get("settledAt") or s.get("createdAt") or "")[:10] or date.today().isoformat(),
                                     amount, 0, 0, False):
                    n += 1
    except FinanceError as exc:
        return _back("bank", str(exc), ok=False)
    return _back("bank", f"{n} nieuwe Mollie-uitbetaling(en) opgehaald (alleen-lezen).")


@bp.post("/dashboard/administratie/factuur/<int:order_id>")
def invoice_create(order_id):
    _owner()
    try:
        with store.connect() as db:
            inv, new = fin.create_invoice(db, order_id, "eigenaar")
    except FinanceError as exc:
        return _back("facturen", str(exc), ok=False)
    return _back("facturen", f"Factuur {inv['number']} {'aangemaakt' if new else 'bestond al'}.")


@bp.post("/dashboard/administratie/creditfactuur/<int:refund_id>")
def credit_create(refund_id):
    _owner()
    try:
        with store.connect() as db:
            inv, new = fin.create_credit_note(db, refund_id, "eigenaar")
    except FinanceError as exc:
        return _back("facturen", str(exc), ok=False)
    return _back("facturen", f"Creditfactuur {inv['number']} {'aangemaakt' if new else 'bestond al'}.")


@bp.get("/dashboard/administratie/factuur/bekijken/<number>")
def invoice_view(number):
    _owner()
    with store.connect() as db:
        inv = one(db.execute("SELECT * FROM fin_invoices WHERE number = ?", (number,)))
    if not inv:
        abort(404)
    import json
    resp = Response(render_template("nv_invoice.html", inv=inv, lines=json.loads(inv["lines"]), euro=fin.euro, schemes=fin.VAT_SCHEMES))
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.post("/dashboard/administratie/e-boekhouden")
def ebh_export():
    _owner()
    try:
        with store.connect() as db:
            result = fin.ebh_export(db, "eigenaar")
    except FinanceError as exc:
        return _back("koppelingen", str(exc), ok=False)
    if result["mode"] == "proef":
        return _back("koppelingen", f"Proefexport: {result['count']} echte boeking(en) klaar voor e-Boekhouden.nl. Er is niets verzonden.")
    return _back("koppelingen", f"{result['count']} boeking(en) naar e-Boekhouden.nl geëxporteerd.")


@bp.post("/dashboard/administratie/instellingen")
def settings():
    _owner()
    key, value = request.form.get("key", ""), request.form.get("value", "")
    with store.connect() as db:
        if key in ("fin_oss_registered", "fin_ioss_registered"):
            store.set_setting(db, key, "1" if value == "1" else "0", "eigenaar")
        elif key == "fin_ebh_export_enabled":
            if value == "1" and request.form.get("consent") != "1":
                return _back("koppelingen", "Bevestig eerst uitdrukkelijk dat je toestemming geeft.", ok=False)
            store.set_setting(db, key, "1" if value == "1" else "0", "eigenaar")
        elif key == "fin_invoice_prefix" and value.isalnum() and 1 <= len(value) <= 6:
            store.set_setting(db, key, value.upper(), "eigenaar")
        else:
            return _back("btw", "Onbekende instelling.", ok=False)
    return _back("btw" if key.startswith(("fin_oss", "fin_ioss")) else "koppelingen", "Instelling opgeslagen.")
