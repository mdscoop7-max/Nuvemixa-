"""Retourbeheer-workflow: fasen, blokkades, uitzonderingen, afwijzen, notities en overzichtskaarten."""
from datetime import date, timedelta

import nv_orders as core
import nv_orders_store as store
import nv_returns_flow as flow
from test_orders_returns import lines_of, make_order, orders_db  # noqa: F401  (fixture)
from test_system_check import CSRF_TOKEN, administrator  # noqa: F401  (fixture)


def new_return(kind="herroeping", delivered_days_ago=3):
    order = make_order(delivered_days_ago=delivered_days_ago)
    with store.connect() as db:
        (ret,), _ = core.create_return_request(db, order, {lines_of(order)[0]["id"]: 1}, kind, "", "", "", "", "klant", "klant")
    return order, ret


def state_of(ret_id):
    with store.connect() as db:
        ret = store.one(db.execute("SELECT * FROM nv_returns WHERE id = ?", (ret_id,)))
        log = store.rows(db.execute("SELECT * FROM nv_return_status_log WHERE return_id = ? ORDER BY id", (ret_id,)))
        refunds = store.rows(db.execute("SELECT * FROM nv_refunds WHERE return_id = ?", (ret_id,)))
        ships = store.rows(db.execute("SELECT * FROM nv_shipments WHERE return_id = ?", (ret_id,)))
    phases, current, facts = flow.phases(ret, log, refunds, ships)
    return {p["key"]: p for p in phases}, current, facts, ret


def post(client, ret_id, action, **data):
    return client.post(f"/dashboard/retouren/{ret_id}/{action}", data={"_csrf_token": CSRF_TOKEN, **data})


def test_new_return_starts_blue_and_blocks_later_steps(administrator):  # noqa: F811
    _, ret = new_return()
    phases, current, facts, _ = state_of(ret["id"])
    assert current == "controleren" and phases["nieuw"]["state"] == "klaar" and phases["nieuw"]["stamp"]["origin"] == "klant"
    assert all(phases[k]["state"] == "open" for k in ("leverancier", "instructies", "terugbetaling", "afgerond"))
    assert not phases["terugbetaling"]["allowed"] and not phases["afgerond"]["allowed"]
    # Stap overslaan wordt server-side geweigerd
    post(administrator, ret["id"], "instructies", instructies="Stuur terug naar adres X")
    assert state_of(ret["id"])[3]["status"] == "Nieuw"
    post(administrator, ret["id"], "afronden")
    assert state_of(ret["id"])[3]["status"] == "Nieuw"


def test_full_happy_path_through_all_phases(administrator):  # noqa: F811
    _, ret = new_return()
    post(administrator, ret["id"], "beoordelen")
    phases, current, *_ = state_of(ret["id"])
    assert current == "leverancier" and phases["controleren"]["stamp"]["actor"] == "eigenaar"
    post(administrator, ret["id"], "handmatig-aangemeld", rma="RMA-9")
    post(administrator, ret["id"], "instructies", instructies="Retouradres: Teststraat 1")
    assert state_of(ret["id"])[1] == "onderweg"
    administrator.post("/dashboard/verzendingen/nieuw", data={"_csrf_token": CSRF_TOKEN, "return_id": ret["id"], "carrier": "postnl",
                                                             "tracking_number": "3SRETOUR987654", "next": "retourbeheer"})
    phases, current, facts, _ = state_of(ret["id"])
    assert current == "ontvangen" and facts["proof"]
    # Uitzondering: met verzendbewijs mag de terugbetaling al vóór ontvangst
    assert phases["terugbetaling"]["allowed"] and phases["terugbetaling"].get("exception")
    post(administrator, ret["id"], "ontvangen", received_at=date.today().isoformat())
    with store.connect() as db:
        rid = core.create_refund(db, ret["id"], 2495, 0, "w" * 20, "t")
        core.confirm_refund_manually(db, rid, "re_WORKFLOW01", "t")
    phases, current, *_ = state_of(ret["id"])
    assert current == "afgerond" and phases["afgerond"]["allowed"]
    post(administrator, ret["id"], "afronden")
    phases, current, facts, r = state_of(ret["id"])
    assert r["status"] == "Afgerond" and current is None and all(p["state"] == "klaar" for p in phases.values())


def test_refund_never_waits_for_supplier_confirmation(administrator):  # noqa: F811
    _, ret = new_return()
    post(administrator, ret["id"], "beoordelen")
    post(administrator, ret["id"], "verzendbewijs", note="Bewijs per mail")
    phases, current, facts, _ = state_of(ret["id"])
    assert not facts["supplier"] and phases["terugbetaling"]["allowed"]       # leverancier nog niet geïnformeerd


def test_reject_only_with_legal_ground(administrator):  # noqa: F811
    _, ret = new_return(delivered_days_ago=3)
    post(administrator, ret["id"], "beoordelen")
    post(administrator, ret["id"], "afwijzen", grond="buiten_termijn", motivering="Te laat gemeld volgens onze gegevens.", bevestigd="1")
    assert state_of(ret["id"])[3]["status"] == "In behandeling"                # binnen termijn: deze grond mag niet
    post(administrator, ret["id"], "afwijzen", grond="uitzondering_hygiene", motivering="kort", bevestigd="1")
    assert state_of(ret["id"])[3]["status"] == "In behandeling"                # motivering te kort
    post(administrator, ret["id"], "afwijzen", grond="uitzondering_hygiene",
         motivering="Verzegeling van het hygiëneproduct is verbroken (foto's in dossier).", bevestigd="1")
    phases, current, facts, r = state_of(ret["id"])
    assert r["status"] == "Afgewezen (gemotiveerd)" and phases["terugbetaling"]["state"] == "overgeslagen"
    assert phases["afgerond"]["state"] == "klaar"
    with store.connect() as db:
        assert store.one(db.execute("SELECT template_key FROM nv_email_outbox WHERE template_key = 'retour_afgewezen'"))
    late = make_order(delivered_days_ago=30, number="NV-LATE1")
    with store.connect() as db:
        (r2,), _ = core.create_return_request(db, late, {lines_of(late)[0]["id"]: 1}, "herroeping", "", "", "", "", "klant", "klant")
    assert "buiten_termijn" in flow.reject_grounds(r2)


def test_note_info_request_and_email_preparation(administrator):  # noqa: F811
    _, ret = new_return()
    post(administrator, ret["id"], "notitie", note="Klant belde, pakket al verstuurd.")
    post(administrator, ret["id"], "info-vragen", vraag="Kun je een foto van de verpakking sturen?")
    post(administrator, ret["id"], "email", template="retour_ontvangen", nonce="abc123")
    with store.connect() as db:
        notes = [e["note"] for e in store.rows(db.execute("SELECT note FROM nv_return_status_log WHERE return_id = ?", (ret["id"],)))]
        mails = {m["template_key"] for m in store.rows(db.execute("SELECT template_key FROM nv_email_outbox"))}
    assert any(n.startswith("Interne notitie") for n in notes) and "aanvullende_informatie" in mails
    assert state_of(ret["id"])[3]["status"] == "Nieuw"                          # notities wijzigen de status niet


def test_overview_cards_filter_and_page_render(administrator):  # noqa: F811
    _, ret = new_return()
    page = administrator.get("/dashboard?section=retourbeheer").get_data(as_text=True)
    for label in ("Nieuwe retouren", "In behandeling", "Wacht op leverancier", "Wacht op klant", "Retour onderweg",
                  "Retour ontvangen", "Wacht op terugbetaling", "Afgerond", "Problemen / verlopen",
                  "Retour beoordelen", "Bestelling bekijken", "Klantgegevens bekijken", "Leverancier bekijken",
                  "E-mail voorbereiden", "Track &amp; Trace bekijken", "Interne notitie toevoegen",
                  "Aanvullende informatie vragen", "Probleem melden", "Terugbetaling bevestigen", "Administratie bekijken",
                  "Uiterste terugbetaling", "Resterende dagen", "Opschorting", "Nog niet ingesteld"):
        assert label in page, label
    filtered = administrator.get("/dashboard?section=retourbeheer&status=kaart:afgerond").get_data(as_text=True)
    assert "Geen retouraanvragen voor dit filter." in filtered
    nieuw = administrator.get("/dashboard?section=retourbeheer&status=kaart:nieuw").get_data(as_text=True)
    assert ret["return_number"] in nieuw


def test_expired_deadline_goes_to_problem_card():
    order, ret = new_return()
    with store.connect() as db:
        old = (date.today() - timedelta(days=20)).isoformat() + "T09:00:00Z"
        db.execute("UPDATE nv_returns SET withdrawal_at = ?, product_received_at = ?, status = 'Retour ontvangen' WHERE id = ?", (old, old, ret["id"]))
    phases, current, facts, r = state_of(ret["id"])
    legal = core.legal_view(r, order)
    assert legal["level"] == "rood" and flow.bucket(r, legal, facts) == "problemen"
