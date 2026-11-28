"""Centrale financiële administratie: boekingen, scheiding test/echt, Mollie/bank, facturen, btw/OSS, export."""
from datetime import date

import pytest

import app as dashboard
import nv_finance as fin
import nv_orders as core
import nv_orders_store as store
from test_orders_returns import FakeResp, lines_of, make_order, orders_db  # noqa: F401  (fixture)
from test_system_check import CSRF_TOKEN, administrator  # noqa: F401  (fixture)


def entries(**where):
    with store.connect() as db:
        out = store.rows(db.execute("SELECT * FROM fin_entries ORDER BY id"))
    return [e for e in out if all(e[k] == v for k, v in where.items())]


def test_order_is_posted_automatically_with_references_and_vat():
    order = make_order()                       # NL, 1×24,95 + 2×12,50 + 4,95 verzending
    omzet = entries(entry_key=f"order:{order['id']}:omzet")[0]
    assert omzet["amount_cents"] == 4995 and omzet["vat_rate_bps"] == 2100 and omzet["vat_cents"] == 867
    assert omzet["order_ref"] == "NV-10025" and omzet["payment_ref"] == "tr_abcdef123" and omzet["is_test"] == 0
    assert entries(entry_key=f"order:{order['id']}:verzend")[0]["amount_cents"] == 495
    with store.connect() as db:                # opnieuw verwerken: geen dubbele boekingen
        fin.sync(db)
        fin.sync(db)
    assert len(entries(order_ref="NV-10025")) == 2


def test_test_orders_never_count_as_real():
    with store.connect() as db:
        core.create_test_order(db, "t")
        real = fin.profit_and_loss(fin.entries_in(db, date(2000, 1, 1), date(2100, 1, 1), False))
        test = fin.profit_and_loss(fin.entries_in(db, date(2000, 1, 1), date(2100, 1, 1), True))
        vat = fin.vat_report(fin.entries_in(db, date(2000, 1, 1), date(2100, 1, 1), False))
    assert real["netto_omzet"] == 0 and real["resultaat"] == 0 and vat["nl_due"] == 0
    assert test["netto_omzet"] > 0


def test_refunds_full_partial_states_and_links():
    order = make_order()
    ls = lines_of(order)
    with store.connect() as db:
        (ret,), _ = core.create_return_request(db, order, {ls[1]["id"]: 2}, "herroeping", "", "", "", "", "klant", "klant")
        part = core.create_refund(db, ret["id"], 1000, 0, "p" * 20, "t")
        rest = core.create_refund(db, ret["id"], 1500, 0, "q" * 20, "t")
    refund = entries(entry_key=f"refund:{part}")[0]
    assert refund["amount_cents"] == -1000 and refund["state"] == "openstaand" and refund["return_ref"] == ret["return_number"]
    assert refund["vat_cents"] == -174 and refund["order_ref"] == "NV-10025"
    with store.connect() as db:
        core.confirm_refund_manually(db, rest, "re_ABCDEF12", "t")
    confirmed = entries(entry_key=f"refund:{rest}")[0]
    assert confirmed["state"] == "terugbetaald" and confirmed["refund_ref"] == "re_ABCDEF12"


def test_mollie_payout_and_bank_credit_are_not_revenue():
    order = make_order()
    with store.connect() as db:
        fin.record_payout(db, "stl_A1", date.today().isoformat(), 5490, 0, 99, False)
        fin.mark_payments_received(db, {"tr_abcdef123"}, "stl_A1")
        raw = f"datum;bedrag;omschrijving;tegenpartij;iban\n{date.today().isoformat()};53,91;Uitbetaling stl_A1;Stichting Mollie Payments;NL11ABNA0123456789\n".encode()
        assert fin.import_bank_csv(db, raw, "t", False) == (1, 0)
        assert fin.import_bank_csv(db, raw, "t", False) == (0, 1)        # dubbele import
        payout = store.one(db.execute("SELECT * FROM fin_payouts"))
        pl = fin.profit_and_loss(fin.entries_in(db, date(2000, 1, 1), date(2100, 1, 1), False))
    assert payout["status"] == "op_bank_ontvangen"
    assert entries(entry_key=f"order:{order['id']}:omzet")[0]["state"] == "ontvangen"
    assert [e["kind"] for e in entries(source="bank")] == ["overboeking"]
    # omzet = bestelling excl. btw; de uitbetaling van 53,91 telt niet nog eens mee, Mollie-kosten wel
    assert pl["netto_omzet"] == (4995 - 867) + (495 - 86) and pl["lines"]["betaalkosten"]["real"] == -99
    assert pl["resultaat"] == pl["netto_omzet"] - 99


def test_bank_costs_categorized_with_input_vat():
    with store.connect() as db:
        raw = "datum;bedrag;omschrijving;tegenpartij;iban\n2026-11-20;-121,00;Inkoop partij;Leverancier A;NL22RABO0123456789\n".encode()
        fin.import_bank_csv(db, raw, "t", False)
        tx = store.one(db.execute("SELECT * FROM fin_bank_transactions"))
        with pytest.raises(fin.FinanceError):
            fin.categorize_bank_tx(db, tx["id"], "affiliate", "t")      # inkomsten bij een afschrijving: geweigerd
        fin.categorize_bank_tx(db, tx["id"], "inkoop", "t", 2100)
        with pytest.raises(fin.FinanceError):
            fin.categorize_bank_tx(db, tx["id"], "inkoop", "t", 2100)   # niet dubbel boeken
        vat = fin.vat_report(fin.entries_in(db, date(2026, 11, 1), date(2026, 11, 30), False))
    assert vat["input_vat"] == 2100 and entries(kind="inkoop")[0]["amount_cents"] == -12100


def test_vat_rules_nl_eu_threshold_oss_non_eu_and_ioss():
    with store.connect() as db:
        assert fin.vat_for_sale(db, "NL", 5000, False) == (2100, "NL")
        assert fin.vat_for_sale(db, "BE", 5000, False) == (2100, "EU-NL")       # onder drempel: NL-btw
        assert fin.vat_for_sale(db, "US", 5000, False) == (0, "BUITEN-EU")
        store.set_setting(db, "fin_oss_registered", "1", "t")
        assert fin.vat_for_sale(db, "DE", 5000, False) == (1900, "OSS")
        assert fin.vat_for_sale(db, "BE", 5000, False) == (2100, "OSS")
        store.set_setting(db, "fin_ioss_registered", "1", "t")
        assert fin.vat_for_sale(db, "FR", 9000, False, ships_from_outside_eu=True) == (2000, "IOSS")
        assert fin.vat_for_sale(db, "FR", 20000, False, ships_from_outside_eu=True) == (2000, "OSS")   # > € 150


def test_threshold_switches_to_oss_after_10000_eu_sales():
    with store.connect() as db:
        fin.post(db, "x:1", "omzet", "ontvangen", 1_300_000, date.today().isoformat(), "handmatig", False, vat_rate_bps=2100, country="DE")
        assert fin.vat_for_sale(db, "DE", 5000, False)[1] == "OSS"
        assert fin.vat_for_sale(db, "DE", 5000, True)[1] == "EU-NL"            # testgegevens beïnvloeden de echte drempel niet


def test_invoices_gapless_numbering_and_credit_note():
    order = make_order()
    ls = lines_of(order)
    with store.connect() as db:
        inv, new = fin.create_invoice(db, order["id"], "t")
        again, new_again = fin.create_invoice(db, order["id"], "t")
        test_order = core.create_test_order(db, "t")
        test_inv, _ = fin.create_invoice(db, test_order["id"], "t")
        (ret,), _ = core.create_return_request(db, order, {ls[0]["id"]: 1}, "herroeping", "", "", "", "", "klant", "klant")
        rid = core.create_refund(db, ret["id"], 2495, 0, "c" * 20, "t")
        core.confirm_refund_manually(db, rid, "re_CREDIT001", "t")
        credit, _ = fin.create_credit_note(db, rid, "t")
    year = date.today().year
    assert new and not new_again and again["number"] == inv["number"] == f"NV-{year}-00001"
    assert inv["gross_cents"] == 5490 and inv["vat_cents"] == 953 and inv["net_cents"] == 4537
    assert test_inv["number"] == f"TEST-{year}-00001"
    assert credit["number"] == f"NV-{year}-00002" and credit["credit_of"] == inv["number"] and credit["gross_cents"] == -2495
    assert entries(entry_key=f"refund:{rid}")[0]["invoice_ref"] == credit["number"]


def test_periods_and_manual_entry_dedup():
    assert fin.period_bounds("week", date(2026, 11, 28)) == (date(2026, 11, 23), date(2026, 11, 29))
    assert fin.period_bounds("maand", date(2026, 2, 10)) == (date(2026, 2, 1), date(2026, 2, 28))
    assert fin.period_bounds("kwartaal", date(2026, 11, 28)) == (date(2026, 10, 1), date(2026, 12, 31))
    assert fin.period_bounds("jaar", date(2026, 5, 1)) == (date(2026, 1, 1), date(2026, 12, 31))
    form = {"kind": "advertentie", "state": "betaald", "occurred_on": "2026-11-28", "amount": "60,50", "vat_rate_bps": "2100", "nonce": "n" * 16}
    with store.connect() as db:
        fin.manual_entry(db, form, "t", False)
        with pytest.raises(fin.FinanceError):
            fin.manual_entry(db, form, "t", False)
        pl = fin.profit_and_loss(fin.entries_in(db, date(2026, 11, 1), date(2026, 11, 30), False))
    assert pl["lines"]["advertentie"]["real"] == -5000


def test_e_boekhouden_proef_and_real_export_never_test(monkeypatch):
    make_order()
    with store.connect() as db:
        core.create_test_order(db, "t")
        result = fin.ebh_export(db, "t")
    assert result["mode"] == "proef" and result["count"] == 2           # alleen de 2 echte boekingen
    monkeypatch.setenv("EBOEKHOUDEN_API_TOKEN", "tok")
    calls = []

    class Http:
        def post(self, url, json=None, headers=None, **kw):
            calls.append(url)
            return FakeResp(200, {"token": "sess"} if url.endswith("/session") else {"id": len(calls)})
    with store.connect() as db:
        store.set_setting(db, "fin_ebh_export_enabled", "1", "t")
        real = fin.ebh_export(db, "t", http=Http())
        assert fin.ebh_export(db, "t", http=Http())["count"] == 0          # niet dubbel exporteren
    assert real == {"mode": "echt", "count": 2, "payloads": []} and calls.count("https://api.e-boekhouden.nl/v1/mutation") == 2


def test_simulated_payout_only_in_test(administrator):  # noqa: F811
    with store.connect() as db:
        core.create_test_order(db, "t")
    reply = administrator.post("/dashboard/administratie/mollie/test-uitbetaling", data={"_csrf_token": CSRF_TOKEN})
    assert reply.status_code == 303
    with store.connect() as db:
        assert store.rows(db.execute("SELECT * FROM fin_payouts")) == []
    administrator.post("/dashboard/administratie/mollie/test-uitbetaling", data={"_csrf_token": CSRF_TOKEN, "modus": "test"})
    with store.connect() as db:
        payout = store.one(db.execute("SELECT * FROM fin_payouts"))
        bank = store.one(db.execute("SELECT * FROM fin_bank_transactions"))
    assert payout["is_test"] == 1 and bank["payout_ref"] == payout["settlement_ref"] and bank["amount_cents"] == payout["amount_cents"]


def test_admin_pages_render_and_separate_test_data(administrator, monkeypatch):  # noqa: F811
    monkeypatch.setattr(dashboard, "recent_woo_orders", lambda: (None, "WooCommerce niet gekoppeld."))
    with store.connect() as db:
        core.create_test_order(db, "t")
    for tab in ("overzicht", "transacties", "bank", "facturen", "btw", "koppelingen"):
        real = administrator.get(f"/dashboard?section=administratie&tab={tab}").get_data(as_text=True)
        assert "TESTDATA" not in real and "TEST-" not in real.split("Testomgeving")[1], tab
        test = administrator.get(f"/dashboard?section=administratie&tab={tab}&modus=test")
        assert test.status_code == 200 and "TESTDATA" in test.get_data(as_text=True), tab
    assert "Omzet bestelling TEST-" in administrator.get("/dashboard?section=administratie&tab=transacties&modus=test").get_data(as_text=True)


def test_finance_is_owner_only(monkeypatch):
    client = dashboard.app.test_client()
    with client.session_transaction() as s:
        s["_tm_csrf"] = CSRF_TOKEN
    for url in ("/dashboard/administratie/boeking", "/dashboard/administratie/bank/import", "/dashboard/administratie/e-boekhouden"):
        assert client.post(url, data={"_csrf_token": CSRF_TOKEN}).status_code == 403
    assert client.get("/dashboard/administratie/factuur/bekijken/NV-2026-00001").status_code == 403
