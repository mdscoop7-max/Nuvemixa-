"""Behandelingsfasen voor Retourbeheer (visuele workflow). Gebruikt uitsluitend de bestaande retourgegevens.

Regels
- De huidige fase is de eerste fase die nog niet is afgerond; afgeronde fasen tonen datum, tijd en medewerker uit de
  statusgeschiedenis; toekomstige fasen zijn grijs.
- Een fase is pas 'afgerond' op basis van echte gegevens (aanmelding, bevestiging, zending, ontvangst, terugbetaling).
- Wettelijke terugbetaling wordt NOOIT geblokkeerd door een ontbrekende leveranciersbevestiging: zodra product óf
  verzendbewijs binnen is (of NUVEMIXA zelf ophaalt) mag en moet de terugbetaling worden voorbereid.
- Afwijzen kan alleen met een wettelijk toegestane grond en een motivering.
"""
PHASES = (
    # sleutel, titel, kleur, knoptekst, icoon
    ("nieuw", "Nieuwe retouraanvraag", "blauw", "Aanvraag bekijken", "inbox"),
    ("controleren", "Retour controleren", "oranje", "Retour beoordelen", "clipboard"),
    ("leverancier", "Leverancier informeren", "paars", "Leverancier informeren", "truck"),
    ("instructies", "Retourinstructies", "turquoise", "Instructies versturen", "mail"),
    ("onderweg", "Retour onderweg", "indigo", "Retourzending volgen", "route"),
    ("ontvangen", "Retour ontvangen", "donkergroen", "Ontvangst registreren", "box"),
    ("terugbetaling", "Terugbetaling", "oranje", "Terugbetaling voorbereiden", "euro"),
    ("afgerond", "Retour afgerond", "groen", "Dossier afsluiten", "check"),
)
PHASE_OF_STATUS = {
    "Nieuw": "nieuw", "In behandeling": "controleren", "Doorgestuurd naar leverancier": "leverancier",
    "Bevestigd door leverancier": "leverancier", "Retourinstructies verzonden": "instructies", "Retourlabel beschikbaar": "instructies",
    "Onderweg naar leverancier": "onderweg", "Verzendbewijs ontvangen": "onderweg", "Retour ontvangen": "ontvangen",
    "Terugbetaling vereist": "terugbetaling", "Terugbetaling in behandeling": "terugbetaling", "Terugbetaald": "terugbetaling",
    "Afgerond": "afgerond", "Afgewezen (gemotiveerd)": "afgerond",
}
REFUND_DONE = {"bevestigd", "handmatig_bevestigd", "gesimuleerd"}

# Wettelijk toegestane afwijzingsgronden (BW 6:230p e.v.); 'uitzondering' vereist een concrete categorie.
REJECT_GROUNDS = {
    "buiten_termijn": "Herroeping gemeld na de wettelijke bedenktijd van 14 dagen",
    "uitzondering_maatwerk": "Uitzondering: product volgens specificaties van de klant gemaakt (art. 6:230p sub f onder 1°)",
    "uitzondering_hygiene": "Uitzondering: verzegeld product om hygiënische redenen, verzegeling verbroken (sub f onder 3°)",
    "uitzondering_bederfelijk": "Uitzondering: snel bederfelijk product (sub f onder 2°)",
    "uitzondering_media": "Uitzondering: verzegelde audio/video/software geopend (sub g)",
    "vrijwillig_voorwaarden": "Vrijwillige retour valt buiten de NUVEMIXA-retourvoorwaarden",
    "defect_niet_vastgesteld": "Defect/afwijking na onderzoek niet vastgesteld (klant behoudt wettelijke rechten)",
}


def reject_grounds(ret):
    """Welke afwijzingsgronden zijn voor deze retour wettelijk mogelijk?"""
    kind = ret["kind"]
    grounds = []
    if kind == "herroeping":
        if ret.get("within_withdrawal_period") == 0:
            grounds.append("buiten_termijn")
        grounds += ["uitzondering_maatwerk", "uitzondering_hygiene", "uitzondering_bederfelijk", "uitzondering_media"]
    elif kind == "vrijwillig":
        grounds.append("vrijwillig_voorwaarden")
    elif kind in ("defect", "verkeerd"):
        grounds.append("defect_niet_vastgesteld")
    return grounds


def _facts(ret, log, refunds, shipments):
    statuses = [e["to_status"] for e in log]
    return {
        "reviewed": any(s != "Nieuw" for s in statuses) or ret["status"] != "Nieuw",
        "supplier": ret["forward_state"] in ("verzonden", "handmatig", "gesimuleerd"),
        "instructions": any(s in ("Retourinstructies verzonden", "Retourlabel beschikbaar") for s in statuses) or bool(ret["label_url"]),
        "underway": bool(shipments) or bool(ret["proof_received_at"]) or "Onderweg naar leverancier" in statuses,
        "received": bool(ret["product_received_at"]),
        "proof": bool(ret["proof_received_at"]),
        "refunded": any(r["status"] in REFUND_DONE for r in refunds),
        "refund_open": any(r["status"] not in REFUND_DONE and r["status"] != "mislukt" for r in refunds),
        "closed": ret["status"] in ("Afgerond", "Afgewezen (gemotiveerd)"),
        "rejected": ret["status"] == "Afgewezen (gemotiveerd)",
        "collected": bool(ret["collected_by_nuvemixa"]),
        "problem": ret["status"] == "Probleem met retour",
    }


def phases(ret, log, refunds, shipments):
    """Lijst met fasen: state = klaar | huidig | open | overgeslagen, plus datum/medewerker en of de actie mag."""
    f = _facts(ret, log, refunds, shipments)
    done = {
        "nieuw": True, "controleren": f["reviewed"], "leverancier": f["supplier"], "instructies": f["instructions"],
        "onderweg": f["underway"] or f["received"], "ontvangen": f["received"], "terugbetaling": f["refunded"], "afgerond": f["closed"],
    }
    # Uitzonderingen: met verzendbewijs mag terugbetaald worden vóór ontvangst; bij afwijzing vervallen de tussenfasen.
    refund_allowed = f["reviewed"] and (f["received"] or f["proof"] or f["collected"]) and not f["rejected"]
    allowed = {
        "nieuw": True, "controleren": not f["closed"], "leverancier": f["reviewed"] and not f["closed"],
        "instructies": f["reviewed"] and not f["closed"], "onderweg": f["reviewed"] and not f["closed"],
        "ontvangen": f["reviewed"] and not f["closed"], "terugbetaling": refund_allowed,
        "afgerond": (f["refunded"] or f["rejected"]) and not f["closed"],
    }
    blocked_reason = {
        "leverancier": "Beoordeel eerst de retour.", "instructies": "Beoordeel eerst de retour.",
        "onderweg": "Beoordeel eerst de retour.", "ontvangen": "Beoordeel eerst de retour.",
        "terugbetaling": "Mogelijk zodra het product of een verzendbewijs is ontvangen (of NUVEMIXA zelf ophaalt).",
        "afgerond": "Mogelijk na een bevestigde terugbetaling of een gemotiveerde afwijzing.",
    }
    stamps = {}
    for e in log:
        key = PHASE_OF_STATUS.get(e["to_status"])
        if key and key not in stamps:
            stamps[key] = e
    if f["reviewed"] and "nieuw" in stamps:
        stamps.setdefault("controleren", None)
    out, current = [], None
    for key, title, color, button, icon in PHASES:
        skipped = f["rejected"] and key in ("leverancier", "instructies", "onderweg", "ontvangen", "terugbetaling") and not done[key]
        if done[key]:
            state = "klaar"
        elif skipped:
            state = "overgeslagen"
        elif current is None:
            state, current = "huidig", key
        else:
            state = "open"
        out.append({"key": key, "title": title, "color": color, "button": button, "icon": icon, "state": state,
                    "allowed": allowed[key] and not done[key], "blocked": blocked_reason.get(key, ""),
                    "stamp": stamps.get(key)})
    # Uitzondering: verzendbewijs aanwezig maar product nog niet ontvangen → terugbetalen mag nu al (wettelijk).
    if current in ("leverancier", "instructies", "onderweg", "ontvangen") and refund_allowed and not f["refunded"]:
        for p in out:
            if p["key"] == "terugbetaling":
                p["exception"] = "Verzendbewijs ontvangen: terugbetaling mag al vóór ontvangst van het product."
    return out, current, f


BUCKETS = {
    "nieuw": ("Nieuwe retouren", "blauw", "inbox"), "behandeling": ("In behandeling", "oranje", "gear"),
    "leverancier": ("Wacht op leverancier", "paars", "box"), "klant": ("Wacht op klant", "turquoise", "users"),
    "onderweg": ("Retour onderweg", "indigo", "route"), "ontvangen": ("Retour ontvangen", "donkergroen", "box"),
    "terugbetaling": ("Wacht op terugbetaling", "oranje", "euro"), "afgerond": ("Afgerond", "groen", "check"),
    "problemen": ("Problemen / verlopen", "rood", "alert"),
}


def bucket(ret, legal, f):
    """Eén overzichtskaart per retour (voor de klikbare kaarten bovenaan)."""
    if f["problem"] or (legal.get("level") == "rood" and not f["closed"] and not f["refunded"]):
        return "problemen"
    if f["closed"] or (f["refunded"] and ret["status"] == "Terugbetaald"):
        return "afgerond"
    if f["refund_open"] or ret["status"] in ("Terugbetaling vereist", "Terugbetaling in behandeling"):
        return "terugbetaling"
    if f["received"]:
        return "ontvangen"
    if f["underway"]:
        return "onderweg"
    if f["instructions"] or ret["status"] == "In behandeling" and f["supplier"] and ret["supplier_confirmed_at"]:
        return "klant"
    if f["supplier"] and not ret["supplier_confirmed_at"]:
        return "leverancier"
    if not f["reviewed"]:
        return "nieuw"
    return "behandeling"
