"""Bestellingen, Track & Trace, retourbeheer, terugbetalingen, retourformulier en de beveiligde webshopkoppeling."""
import base64
import hashlib
import hmac
import io
import json
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from flask import Flask, session

import app as dashboard
import nv_orders as core
import nv_orders_api
import nv_orders_public as public
import nv_orders_store as store
import nv_return_pages
from test_system_check import CSRF_TOKEN, administrator  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
SECRET = "s" * 40


@pytest.fixture(autouse=True)
def orders_db(monkeypatch, tmp_path):
    for name in ("NUVEMIXA_DASHBOARD_BACKEND", "NUVEMIXA_DASHBOARD_DATABASE_URL", "RENDER", "RESEND_API_KEY",
                 "CONTACT_FROM_EMAIL", "MOLLIE_API_KEY", "NUVEMIXA_RETURNS_API_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(store, "ORDERS_DB", tmp_path / "orders.sqlite3")
    store._SQLITE_READY.clear()
    monkeypatch.setenv("NUVEMIXA_RETURNS_API_SECRET", SECRET)
    monkeypatch.setenv("SECRET_KEY", "fixture-only")
    nv_orders_api._ATTEMPTS.clear()
    yield


def make_order(lines=None, delivered_days_ago=3, email="klant@voorbeeld.nl", number="NV-10025", **extra):
    lines = lines or [{"name": "Oordopjes", "sku": "A-1", "qty": 1, "unit_price_cents": 2495, "supplier_slug": "lev-a"},
                      {"name": "Lamp", "sku": "B-1", "qty": 2, "unit_price_cents": 1250, "supplier_slug": "lev-b"}]
    delivered = (date.today() - timedelta(days=delivered_days_ago)).isoformat() + "T10:00:00Z" if delivered_days_ago is not None else None
    data = {"order_number": number, "customer_name": "Sam Klant", "customer_email": email, "shipping_cents": 495,
            "standard_shipping_cents": 495, "payment_method": "iDEAL", "payment_provider": "mollie",
            "payment_reference": "tr_abcdef123", "delivered_at": delivered, **extra}
    with store.connect() as db:
        order, _ = core.create_order(db, data, lines, "test", extra.pop("source", "handmatig"))
    return order


def lines_of(order):
    with store.connect() as db:
        return core.order_lines(db, order["id"])


def jpeg(size=(40, 30)):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(out, "JPEG")
    return out.getvalue()


# ------------------------------------------------------------------ opslag ------------------------------------------
def test_sqlite_refused_on_render(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    with pytest.raises(store.StoreUnavailable):
        with store.connect():
            pass


def test_data_persists_across_restart():
    order = make_order()
    store._SQLITE_READY.clear()           # "herstart": nieuwe verbinding, schema bestaat al
    with store.connect() as db:
        assert store.one(db.execute("SELECT order_number FROM nv_orders WHERE id = ?", (order["id"],)))["order_number"] == "NV-10025"


def test_postgres_migration_is_additive_and_grants_no_delete():
    sql = store.postgres_migration_sql()
    assert "DROP" not in sql.upper() and "DELETE" not in sql.upper() and "TRUNCATE" not in sql.upper()
    assert sql.count("CREATE TABLE IF NOT EXISTS") == len(store.TABLES)
    assert "GRANT SELECT, INSERT, UPDATE ON" in sql


# ------------------------------------------------------------------ retouren & leveranciers ---------------------------
def test_multi_supplier_return_is_split_and_duplicate_blocked():
    order = make_order()
    ls = lines_of(order)
    with store.connect() as db:
        created, new = core.create_return_request(db, order, {ls[0]["id"]: 1, ls[1]["id"]: 2}, "herroeping", "", "", "Sam", "", "klant", "klant")
        again, new_again = core.create_return_request(db, order, {ls[0]["id"]: 1, ls[1]["id"]: 2}, "herroeping", "", "", "Sam", "", "klant", "klant")
    assert new and len(created) == 2 and {r["supplier_slug"] for r in created} == {"lev-a", "lev-b"}
    assert not new_again and [r["id"] for r in again] == [r["id"] for r in created]
    assert all(r["return_number"].startswith("RET-") for r in created)
    with store.connect() as db:
        with pytest.raises(core.OrderError):   # meer dan besteld
            core.create_return_request(db, order, {ls[1]["id"]: 1}, "defect", "", "", "", "", "klant", "klant")


def configure_supplier(slug, method="api", connected=True, auto=True):
    with store.connect() as db:
        core.save_supplier_settings(db, slug, slug.upper(), {"method": method, "api_base_url": "https://api.lev.example",
                                    "api_key_env": "NUVEMIXA_SUPPLIER_TEST_KEY", "return_email": "returns@lev.example"}, "koppeling", "test")
        if connected:
            core._store_supplier_test(db, slug, True, "ok", "test")
            s = core.supplier_settings(db, slug)
            payload = {k: s[k] for k in core.SUPPLIER_DEFAULTS}
            payload["auto_return"] = auto
            db.execute("UPDATE nv_supplier_settings SET payload = ? WHERE slug = ?", (json.dumps(payload), slug))
        store.set_setting(db, "supplier_forward_live", "1", "test")


class FakeResp:
    def __init__(self, code=200, payload=None):
        self.status_code, self._payload, self.content = code, payload or {}, b"x"

    def json(self):
        return self._payload


def test_api_forward_confirmation_only_when_supplier_confirms(monkeypatch):
    monkeypatch.setenv("NUVEMIXA_SUPPLIER_TEST_KEY", "k")
    configure_supplier("lev-a")
    order = make_order()
    with store.connect() as db:
        (ret, *_), _ = core.create_return_request(db, order, {lines_of(order)[0]["id"]: 1}, "herroeping", "", "", "", "", "klant", "klant")
    calls = []

    class Http:
        def post(self, url, json=None, headers=None, **kw):
            calls.append(headers["Idempotency-Key"])
            return FakeResp(202, {"rma": "RMA-1", "status": "received"})   # ontvangen, NIET geaccepteerd
    state, _ = core.forward_return(ret["id"], "test", http=Http())
    assert state == "verzonden"
    with store.connect() as db:
        r = store.one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (ret["id"],)))
    assert r["status"] == "Doorgestuurd naar leverancier" and r["supplier_confirmed_at"] is None and r["supplier_rma"] == "RMA-1"
    # nogmaals aanmelden: atomaire claim voorkomt een tweede verzending
    assert core.forward_return(ret["id"], "test", http=Http())[0] == "al_verwerkt" and len(calls) == 1


def test_failed_api_connection_then_retry_uses_same_idempotency_key(monkeypatch):
    import requests
    monkeypatch.setenv("NUVEMIXA_SUPPLIER_TEST_KEY", "k")
    configure_supplier("lev-a")
    order = make_order()
    with store.connect() as db:
        (ret, *_), _ = core.create_return_request(db, order, {lines_of(order)[0]["id"]: 1}, "defect", "Defect", "", "", "", "klant", "klant")
    keys = []

    class Down:
        def post(self, url, headers=None, **kw):
            keys.append(headers["Idempotency-Key"])
            raise requests.ConnectionError("down")

    class Up:
        def post(self, url, headers=None, **kw):
            keys.append(headers["Idempotency-Key"])
            return FakeResp(200, {"status": "accepted", "rma": "R9"})
    assert core.forward_return(ret["id"], "t", http=Down())[0] == "mislukt"
    with store.connect() as db:
        assert store.one(db.execute("SELECT status, forward_state FROM nv_returns WHERE id = ?", (ret["id"],))) == {"status": "Nieuw", "forward_state": "mislukt"}
    assert core.forward_return(ret["id"], "t", http=Up())[0] == "verzonden"
    assert keys[0] == keys[1]
    with store.connect() as db:
        r = store.one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (ret["id"],)))
        log = store.rows(db.execute("SELECT origin FROM nv_return_status_log WHERE return_id = ?", (ret["id"],)))
    assert r["status"] == "Bevestigd door leverancier" and r["supplier_confirmation_source"] == "api"
    assert {"klant", "automatisch", "leverancier"} <= {e["origin"] for e in log}


def test_email_forward_and_failed_mail(monkeypatch):
    configure_supplier("lev-a", method="email")
    order = make_order()
    with store.connect() as db:
        (ret, *_), _ = core.create_return_request(db, order, {lines_of(order)[0]["id"]: 1}, "herroeping", "", "", "", "", "klant", "klant")

    def failing(*a, **k):
        raise core.MailError("E-maildienst weigerde het bericht (HTTP 500).")
    assert core.forward_return(ret["id"], "t", mailer=failing)[0] == "mislukt"
    sent = []
    assert core.forward_return(ret["id"], "t", mailer=lambda to, subject, body, idempotency_key="": sent.append((to, idempotency_key)))[0] == "verzonden"
    assert sent[0][0] == "returns@lev.example"
    with store.connect() as db:
        assert store.one(db.execute("SELECT status FROM nv_returns WHERE id = ?", (ret["id"],)))["status"] == "Doorgestuurd naar leverancier"


def test_manual_supplier_flow_and_auto_off_by_default():
    order = make_order()
    with store.connect() as db:
        (ret, *_), _ = core.create_return_request(db, order, {lines_of(order)[0]["id"]: 1}, "herroeping", "", "", "", "", "klant", "klant")
    assert core.forward_return(ret["id"], "t")[0] == "handmatig"
    with store.connect() as db:
        with pytest.raises(core.OrderError):
            core.confirm_by_supplier(db, ret["id"], "", "t")      # niet bevestigen zonder aanmelding
        core.forward_manual(db, ret["id"], "RMA-7", "t")
        core.confirm_by_supplier(db, ret["id"], "", "t")
        r = store.one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (ret["id"],)))
    assert r["status"] == "Bevestigd door leverancier" and r["supplier_confirmation_source"] == "handmatig"


def test_auto_return_cannot_be_enabled_without_successful_test():
    with store.connect() as db:
        warning = core.save_supplier_settings(db, "lev-x", "X", {"method": "api", "api_base_url": "https://a.example",
                                              "api_key_env": "NUVEMIXA_SUPPLIER_XKEY", "auto_return": "1"}, "koppeling", "t")
        assert warning and core.supplier_settings(db, "lev-x")["auto_return"] is False
        with pytest.raises(core.OrderError):
            core.save_supplier_settings(db, "lev-x", "X", {"method": "api", "api_key_env": "SECRET_KEY"}, "koppeling", "t")


# ------------------------------------------------------------------ Track & Trace ----------------------------------
def test_tracking_multiple_parcels_delivery_and_return_shipment_counts_as_proof():
    order = make_order(delivered_days_ago=None)
    with store.connect() as db:
        s1 = core.add_shipment(db, order["id"], "", "3SABCD1234567", "bestelling", "t", supplier="lev-a")
        s2 = core.add_shipment(db, order["id"], "dhl", "JVGL0123456789", "bestelling", "t", supplier="lev-b")
        assert s1["carrier"] == "postnl" and "3SABCD1234567" in s1["tracking_url"]
        with pytest.raises(core.OrderError):
            core.add_shipment(db, order["id"], "postnl", "3SABCD1234567", "bestelling", "t")
        core.record_shipment_event(db, s1["id"], "Afgeleverd", None, "Bezorgd", "vervoerder", "t")
        assert store.one(db.execute("SELECT delivered_at FROM nv_orders WHERE id = ?", (order["id"],)))["delivered_at"] is None
        core.record_shipment_event(db, s2["id"], "Afgeleverd", None, "Bezorgd", "vervoerder", "t")
        assert store.one(db.execute("SELECT delivered_at FROM nv_orders WHERE id = ?", (order["id"],)))["delivered_at"]
        (ret, *_), _ = core.create_return_request(db, order, {lines_of(order)[0]["id"]: 1}, "herroeping", "", "", "", "", "klant", "klant")
        core.add_shipment(db, order["id"], "dpd", "01234567890123", "retour", "klant", "klant", ret["id"])
        r = store.one(db.execute("SELECT status, proof_received_at FROM nv_returns WHERE id = ?", (ret["id"],)))
    assert r["proof_received_at"] and r["status"] == "Terugbetaling vereist"


def test_tracking_webhook_signature(monkeypatch):
    monkeypatch.setenv("NUVEMIXA_AFTERSHIP_WEBHOOK_SECRET", "whsec")
    body = json.dumps({"msg": {"tracking_number": "1Z999AA10123456784", "tag": "Delivered", "checkpoints": [{"checkpoint_time": "2026-11-28T10:00:00", "message": "Delivered"}]}}).encode()
    good = base64.b64encode(hmac.new(b"whsec", body, hashlib.sha256).digest()).decode()
    assert core.verify_tracking_webhook("aftership", body, {"aftership-hmac-sha256": good})
    assert not core.verify_tracking_webhook("aftership", body, {"aftership-hmac-sha256": "x"})
    client = dashboard.app.test_client()
    assert client.post("/webhooks/nuvemixa/tracking/aftership", data=body, headers={"aftership-hmac-sha256": "bad"}).status_code == 401
    order = make_order()
    with store.connect() as db:
        core.add_shipment(db, order["id"], "ups", "1Z999AA10123456784", "bestelling", "t")
    reply = client.post("/webhooks/nuvemixa/tracking/aftership", data=body, headers={"aftership-hmac-sha256": good})
    assert reply.status_code == 200 and reply.json["result"] == "verwerkt"
    assert client.post("/webhooks/nuvemixa/tracking/aftership", data=body, headers={"aftership-hmac-sha256": good}).json["result"] == "dubbel"


def test_delay_detected():
    shipment = {"problem": "", "expected_at": (date.today() - timedelta(days=1)).isoformat(), "last_status": "Onderweg", "shipped_at": None}
    assert "verstreken" in core.shipment_issue(shipment)


# ------------------------------------------------------------------ wettelijke termijnen ---------------------------
def test_legal_deadlines_and_withholding():
    order = make_order()
    base = {"kind": "herroeping", "collected_by_nuvemixa": 0, "status": "Nieuw", "product_received_at": None, "proof_received_at": None}
    w = (date.today() - timedelta(days=5)).isoformat() + "T09:00:00Z"
    v = core.legal_view(dict(base, withdrawal_at=w), order)
    assert v["deadline"] == date.today() + timedelta(days=9) and v["return_by"] == v["deadline"] and v["withhold"] and v["level"] == "groen"
    # bewijs vóór product: opschorting vervalt, deadline blijft 14 dagen na herroeping
    v = core.legal_view(dict(base, withdrawal_at=w, proof_received_at=date.today().isoformat()), order)
    assert not v["withhold"] and v["effective"] == date.today() + timedelta(days=9)
    # zelf ophalen: geen opschorting
    assert not core.legal_view(dict(base, withdrawal_at=w, collected_by_nuvemixa=1), order)["withhold"]
    # bijna verlopen: oranje; overschreden: rood
    w2 = (date.today() - timedelta(days=12)).isoformat() + "T09:00:00Z"
    assert core.legal_view(dict(base, withdrawal_at=w2, proof_received_at=w2), order)["level"] == "oranje"
    w3 = (date.today() - timedelta(days=20)).isoformat() + "T09:00:00Z"
    assert core.legal_view(dict(base, withdrawal_at=w3, product_received_at=w3), order)["level"] == "rood"
    # pas na de termijn ontvangen: direct actie (rood) en direct betalen
    late = core.legal_view(dict(base, withdrawal_at=w3, proof_received_at=date.today().isoformat()), order)
    assert late["level"] == "rood" and late["effective"] == date.today()


def test_refund_amounts_shipping_partial_full_and_double_protection():
    order = make_order()
    ls = lines_of(order)
    with store.connect() as db:
        (ra,), _ = core.create_return_request(db, order, {ls[0]["id"]: 1}, "herroeping", "", "", "", "", "klant", "klant")
        p = core.refund_proposal(db, ra, order)
        assert p["products"] == 2495 and p["shipping"] == 0          # niet de hele bestelling: geen verzendkosten
        (rb,), _ = core.create_return_request(db, order, {ls[1]["id"]: 2}, "herroeping", "", "", "", "", "klant", "klant")
        p = core.refund_proposal(db, rb, order)
        assert p["products"] == 2500 and p["shipping"] == 495         # nu volledig herroepen: standaard verzendkosten
        part = core.create_refund(db, rb["id"], 1000, 0, "n" * 20, "t")
        with pytest.raises(core.OrderError):
            core.create_refund(db, rb["id"], 1000, 0, "n" * 20, "t")        # dubbele klik
        with pytest.raises(core.OrderError):
            core.create_refund(db, rb["id"], 2500, 0, "m" * 20, "t")         # meer dan resterend
        rest = core.create_refund(db, rb["id"], 1995, 495, "k" * 20, "t")
        refs = {r["id"]: r for r in store.rows(db.execute("SELECT * FROM nv_refunds"))}
    assert refs[part]["kind"] == "gedeeltelijk" and refs[rest]["kind"] == "volledig"
    # automatisch terugbetalen staat uit: alleen 'handmatig uitvoeren', nooit 'bevestigd'
    assert core.execute_refund(part, "t")[0] == "handmatig_uitvoeren"
    with store.connect() as db:
        with pytest.raises(core.OrderError):
            core.confirm_refund_manually(db, part, "geen-id", "t")
        core.confirm_refund_manually(db, part, "re_ABC12345", "t")
        assert store.one(db.execute("SELECT status FROM nv_refunds WHERE id = ?", (part,)))["status"] == "handmatig_bevestigd"


def test_mollie_refund_only_marked_paid_after_provider_confirmation(monkeypatch):
    monkeypatch.setenv("MOLLIE_API_KEY", "test_abcdefghijklmnop")
    order = make_order()
    with store.connect() as db:
        store.set_setting(db, "refunds_provider_tested", "1", "t")
        store.set_setting(db, "refunds_auto_enabled", "1", "t")
        (r,), _ = core.create_return_request(db, order, {lines_of(order)[0]["id"]: 1}, "defect", "", "", "", "", "klant", "klant")
        rid = core.create_refund(db, r["id"], 2495, 0, "z" * 20, "t")
    seen = {}

    class Mollie:
        def post(self, url, json=None, headers=None, **kw):
            seen["key"] = headers["Idempotency-Key"]
            return FakeResp(201, {"id": "re_test123", "status": "pending"})

        def get(self, url, **kw):
            return FakeResp(200, {"status": "refunded"})
    assert core.execute_refund(rid, "t", http=Mollie())[0] == "in_behandeling"
    with store.connect() as db:
        assert store.one(db.execute("SELECT status FROM nv_refunds WHERE id = ?", (rid,)))["status"] == "in_behandeling"
    assert core.execute_refund(rid, "t", http=Mollie())[1] == "Deze terugbetaling is al verwerkt."
    core.refresh_refund(rid, "t", http=Mollie())
    with store.connect() as db:
        assert store.one(db.execute("SELECT status FROM nv_refunds WHERE id = ?", (rid,)))["status"] == "bevestigd"
        assert store.one(db.execute("SELECT status FROM nv_returns WHERE id = ?", (r["id"],)))["status"] == "Terugbetaald"


def test_test_orders_never_reach_real_services(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    monkeypatch.setenv("CONTACT_FROM_EMAIL", "shop@nuvemixa.nl")
    with store.connect() as db:
        store.set_setting(db, "customer_emails_live", "1", "t")
        order = core.create_test_order(db, "t")
    called = []
    monkeypatch.setattr(core.requests, "post", lambda *a, **k: called.append(a))
    assert set(core.deliver_outbox("t")) == {"onderdrukt"} and not called


# ------------------------------------------------------------------ e-mail -------------------------------------------
def test_email_templates_edit_render_and_failure(monkeypatch):
    with store.connect() as db:
        with pytest.raises(core.OrderError):
            core.save_template(db, "retour_ontvangen", "Onderwerp {{ onbekend }}", "x", "t")
        core.save_template(db, "retour_ontvangen", "Retour {{retournummer}}", "Hoi {{klant}} <script>", "t")
        t = core.template(db, "retour_ontvangen")
    html = core.render_html(core.render_text(t["subject"], {"retournummer": "RET-1"}), core.render_text(t["body"], {"klant": "Sam"}))
    assert "NUVE" in html and "&lt;script&gt;" in html and "RET-1" in html
    assert len(core.EMAIL_TEMPLATES) == 15
    order = make_order()
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    monkeypatch.setenv("CONTACT_FROM_EMAIL", "shop@nuvemixa.nl")
    with store.connect() as db:
        store.set_setting(db, "customer_emails_live", "1", "t")
    monkeypatch.setattr(core.requests, "post", lambda *a, **k: FakeResp(500))
    assert "mislukt" in core.deliver_outbox("t")
    with store.connect() as db:
        failed = store.one(db.execute("SELECT * FROM nv_email_outbox WHERE status = 'mislukt'"))
    assert failed and "HTTP 500" in failed["error"] and failed["order_id"] == order["id"]


# ------------------------------------------------------------------ dashboard & rechten ----------------------------
SECTIONS = ("bestellingen", "verzendingen", "track-trace", "retourbeheer", "terugbetalingen",
            "leverancierskoppelingen", "verzendinstellingen", "retourinstellingen", "e-mailtemplates")


def test_all_new_dashboard_sections_render(administrator):  # noqa: F811
    page = administrator.get("/dashboard?section=bestellingen").get_data(as_text=True)
    for label in ("Alle bestellingen", "Verzendingen", "Track &amp; Trace", "Retourbeheer", "Terugbetalingen",
                  "Leverancierskoppelingen", "Verzendinstellingen", "Retourinstellingen"):
        assert label in page
    assert page.count(">Retourbeheer<") >= 1 and "Retouren</a>" not in page   # geen apart retourmenu
    administrator.post("/dashboard/bestellingen/test-bestelling", data={"_csrf_token": CSRF_TOKEN, "multi": "1"})
    for section in SECTIONS:
        response = administrator.get(f"/dashboard?section={section}")
        assert response.status_code == 200, section
        assert "Orderregister niet beschikbaar" not in response.get_data(as_text=True)


def test_dashboard_end_to_end_return_flow(administrator):  # noqa: F811
    administrator.post("/dashboard/bestellingen/test-bestelling", data={"_csrf_token": CSRF_TOKEN, "multi": "1"})
    with store.connect() as db:
        order = store.one(db.execute("SELECT * FROM nv_orders"))
        ls = core.order_lines(db, order["id"])
    form = {"_csrf_token": CSRF_TOKEN, "order_id": order["id"], "kind": "herroeping", f"qty_{ls[0]['id']}": "1", f"qty_{ls[1]['id']}": "1"}
    assert administrator.post("/dashboard/retouren/handmatig", data=form).status_code == 303
    with store.connect() as db:
        rets = store.rows(db.execute("SELECT * FROM nv_returns"))
    assert len(rets) == 2
    rid = rets[0]["id"]
    page = administrator.get(f"/dashboard?section=retourbeheer&id={rid}").get_data(as_text=True)
    assert rets[0]["return_number"] in page and "Tijdlijn" in page
    administrator.post(f"/dashboard/retouren/{rid}/beoordelen", data={"_csrf_token": CSRF_TOKEN})
    administrator.post(f"/dashboard/retouren/{rid}/handmatig-aangemeld", data={"_csrf_token": CSRF_TOKEN, "rma": "R1"})
    administrator.post(f"/dashboard/retouren/{rid}/ontvangen", data={"_csrf_token": CSRF_TOKEN, "received_at": date.today().isoformat()})
    page = administrator.get("/dashboard?section=terugbetalingen").get_data(as_text=True)
    assert rets[0]["return_number"] in page
    administrator.post("/dashboard/terugbetalingen/nieuw", data={"_csrf_token": CSRF_TOKEN, "return_id": rid, "amount": "24,95",
                                                                  "shipping": "0", "nonce": "x" * 24})
    with store.connect() as db:
        ref = store.one(db.execute("SELECT * FROM nv_refunds"))
    assert ref["status"] == "handmatig_uitvoeren" and ref["is_test"] == 1
    administrator.post(f"/dashboard/terugbetalingen/{ref['id']}/bevestigen", data={"_csrf_token": CSRF_TOKEN})
    with store.connect() as db:
        assert store.one(db.execute("SELECT status FROM nv_refunds"))["status"] == "gesimuleerd"
        assert store.one(db.execute("SELECT status FROM nv_returns WHERE id = ?", (rid,)))["status"] == "Terugbetaald"
        assert store.rows(db.execute("SELECT * FROM nv_audit_log"))


def test_employee_rights_and_anonymous_blocked(monkeypatch):
    client = dashboard.app.test_client()
    assert client.post("/dashboard/bestellingen/test-bestelling", data={"_csrf_token": "x"}).status_code in (403, 400)
    with client.session_transaction() as s:
        s["_tm_csrf"] = CSRF_TOKEN
    assert client.post("/dashboard/bestellingen/test-bestelling", data={"_csrf_token": CSRF_TOKEN}).status_code == 403
    assert client.post("/dashboard/terugbetalingen/nieuw", data={"_csrf_token": CSRF_TOKEN}).status_code == 403
    assert client.get("/dashboard/retouren/bestand/1").status_code == 403
    import nv_permissions
    assert "retourbeheer" in nv_permissions.SECTIONS and "leverancierskoppelingen" not in nv_permissions.SECTIONS


# ------------------------------------------------------------------ webshop: beveiligde koppeling & formulier ---
def signed(client, action, payload, ts=None, secret=SECRET):
    body = json.dumps(payload).encode()
    ts = str(ts or int(time.time()))
    path = f"/api/retouren/v1/{action}"
    return client.post(path, data=body, headers={"X-NV-Timestamp": ts, "X-NV-Signature": nv_orders_api.signature(secret, ts, path, body),
                                                 "Content-Type": "application/json"})


def test_api_rejects_unsigned_replayed_and_stale_requests(monkeypatch):
    client = dashboard.app.test_client()
    make_order()
    assert client.post("/api/retouren/v1/verify", json={}).status_code == 401
    assert signed(client, "verify", {}, secret="x" * 40).status_code == 401
    assert signed(client, "verify", {}, ts=int(time.time()) - 900).status_code == 401
    ok = signed(client, "verify", {"order_number": "nv-10025", "email": "KLANT@voorbeeld.nl", "client": "c"})
    assert ok.status_code == 200 and ok.json["ok"] and len(ok.json["lines"]) == 2
    wrong = signed(client, "verify", {"order_number": "NV-10025", "email": "ander@voorbeeld.nl", "client": "c"})
    assert wrong.json["ok"] is False and "customer_email" not in wrong.get_data(as_text=True)
    monkeypatch.delenv("NUVEMIXA_RETURNS_API_SECRET")
    assert signed(client, "verify", {}).status_code == 503


@pytest.fixture
def webshop(monkeypatch):
    """Mini-webshop zoals op Alwaysdata: alleen nv_return_pages, gekoppeld via de ondertekende API aan het dashboard."""
    shop = Flask("webshop", template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
    shop.secret_key = "webshop-secret"
    shop.register_blueprint(nv_return_pages.bp)
    shop.add_url_rule("/account", "account", lambda: "account")
    shop.extensions["nuvemixa_current_customer"] = lambda: None
    shop.context_processor(lambda: {"csrf_token": lambda: "tok"})
    api = dashboard.app.test_client()

    class Http:
        def post(self, url, data=None, headers=None, **kw):
            r = api.post(url.replace("https://dashboard.example", ""), data=data, headers=headers)
            return FakeResp(r.status_code, r.json)
    monkeypatch.setattr(nv_return_pages.call, "__defaults__", (Http(),))
    monkeypatch.setenv("NUVEMIXA_RETURNS_API_URL", "https://dashboard.example")
    monkeypatch.delenv("NUVEMIXA_RETURNS_DIRECT", raising=False)
    return shop.test_client()


def test_webshop_return_form_guest_end_to_end(webshop):
    order = make_order()
    page = webshop.get("/retour-aanmelden").get_data(as_text=True)
    for text in ("Product retourneren", "Voor- en achternaam", "E-mailadres", "Bestelnummer", "Welk product wil je retourneren?",
                 "Reden van retour", "Toelichting", "Foto toevoegen", "Goed om te weten", "Retour aanmelden",
                 "14 dagen bedenktijd na ontvangst", "14 kalenderdagen", "nuvemixa-logo-test.png"):
        assert text in page, text
    # productmenu vullen na controle
    bad = webshop.post("/retour-aanmelden/producten", data={"email": "x@y.nl", "order_number": "NV-10025"})
    assert bad.status_code == 404
    good = webshop.post("/retour-aanmelden/producten", data={"email": "klant@voorbeeld.nl", "order_number": "nv-10025"})
    assert good.json["ok"] and [l["available"] for l in good.json["lines"]] == [1, 2]
    lamp = good.json["lines"][1]["id"]
    # reden en foto zijn optioneel
    form = {"name": "Sam Klant", "email": "klant@voorbeeld.nl", "order_number": "NV-10025", "product": str(lamp), "qty": "2"}
    form["photos"] = [(io.BytesIO(jpeg()), "kapot.jpg"), (io.BytesIO(jpeg((60, 60))), "doos.png")]
    done = webshop.post("/retour-aanmelden", data=form, content_type="multipart/form-data")
    assert done.status_code == 303
    confirmation = webshop.get(done.headers["Location"]).get_data(as_text=True)
    assert "Retour aangemeld" in confirmation and "RET-" in confirmation
    with store.connect() as db:
        ret = store.one(db.execute("SELECT * FROM nv_returns"))
        files = store.rows(db.execute("SELECT kind, mime FROM nv_return_files"))
        mails = store.rows(db.execute("SELECT template_key FROM nv_email_outbox"))
    assert ret["kind"] == "herroeping" and ret["reason"] == "" and ret["supplier_slug"] == "lev-b" and ret["order_id"] == order["id"]
    assert [f["kind"] for f in files] == ["foto", "foto"] and all(f["mime"] == "image/jpeg" for f in files)
    assert "retour_ontvangen" in {m["template_key"] for m in mails}
    # dubbel aanmelden: zelfde retour, geen tweede
    form["photos"] = []
    webshop.post("/retour-aanmelden", data=form, content_type="multipart/form-data")
    with store.connect() as db:
        assert store.one(db.execute("SELECT COUNT(*) AS n FROM nv_returns"))["n"] == 1
    # retour volgen en verzendbewijs vóór ontvangst product
    track_url = [l for l in confirmation.split('"') if "/bestelling-volgen/" in l][0]
    view = webshop.get(track_url).get_data(as_text=True)
    assert ret["return_number"] in view and "Verzendbewijs of trackingnummer doorgeven" in view
    token = track_url.rsplit("/", 1)[1]
    webshop.post(f"/bestelling-volgen/{token}/verzendbewijs", data={"return_number": ret["return_number"],
                 "tracking_number": "3SRETOUR123456"}, content_type="multipart/form-data")
    with store.connect() as db:
        r = store.one(db.execute("SELECT * FROM nv_returns"))
        ship = store.one(db.execute("SELECT * FROM nv_shipments WHERE kind = 'retour'"))
    assert r["proof_received_at"] and r["product_received_at"] is None and ship["carrier"] == "postnl"
    assert "Retourzending" in webshop.get(track_url).get_data(as_text=True)


def test_webshop_rejects_wrong_order_and_bad_upload(webshop):
    make_order()
    wrong = webshop.post("/retour-aanmelden", data={"name": "A", "email": "a@b.nl", "order_number": "NV-10025", "product": "1"})
    assert wrong.status_code == 400 and "We vinden geen bestelling" in wrong.get_data(as_text=True)
    lines = webshop.post("/retour-aanmelden/producten", data={"email": "klant@voorbeeld.nl", "order_number": "NV-10025"}).json["lines"]
    bad = webshop.post("/retour-aanmelden", data={"name": "A", "email": "klant@voorbeeld.nl", "order_number": "NV-10025",
                                                  "product": str(lines[0]["id"]), "photos": [(io.BytesIO(b"<svg/>"), "x.svg")]},
                       content_type="multipart/form-data")
    assert bad.status_code == 400 and "JPG" in bad.get_data(as_text=True)
    page = webshop.get("/bestelling-volgen/" + "a" * 40)
    assert page.status_code == 403


def test_webshop_shows_unavailable_when_link_not_configured(webshop, monkeypatch):
    monkeypatch.delenv("NUVEMIXA_RETURNS_API_URL")
    reply = webshop.post("/retour-aanmelden", data={"name": "A", "email": "a@b.nl", "order_number": "NV-1", "product": "1"})
    assert reply.status_code == 400 and "tijdelijk niet beschikbaar" in reply.get_data(as_text=True)
