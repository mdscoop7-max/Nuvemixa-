# Centrale financiële administratie + retourworkflow (28-11-2026)

## 1. Beheer → Administratie (centrale financiële administratie)
Bestaande Administratie hergebruikt en uitgebreid (geen tweede systeem). Alleen de eigenaar (2FA) heeft toegang.
Tabbladen: **Overzicht** (dag/week/maand/kwartaal/jaar, winst-en-verlies, per staat) · **Transacties** (zoeken op bestel-,
retour-, factuur- en betaalreferentie; handmatige boekingen) · **Bank & Mollie** · **Facturen** · **Btw & OSS** · **Koppelingen**.
Schakelaar **Echte administratie / Testomgeving**: testgegevens tellen nooit mee in echte omzet, winst of btw.

Automatische, idempotente boekingen (`fin_entries`, unieke sleutel per gebeurtenis):
| Bron | Boeking |
|---|---|
| Bestelling | omzet producten + verzendkosten klant (+ korting zodra de checkout die levert) |
| Terugbetaling | negatieve omzet; openstaand → bevestigd → terugbetaald (alleen na bevestiging provider/handmatige `re_`-registratie) |
| Retour (herroeping) | verwachte retourkosten volgens leveranciersinstelling |
| Mollie-uitbetaling | transactiekosten als kosten; uitbetaling zelf = overboeking (geen omzet); klantbetalingen → ontvangen |
| Bank | Mollie-bijschrijving wordt gekoppeld aan de uitbetaling (geen dubbele omzet); overige regels categoriseren als kosten/inkomsten |
| Handmatig | inkoop/leveranciersbetaling, verzend-/retourkosten, advertenties, affiliate-, sponsor- en overige inkomsten |

Staten: verwacht · openstaand · bevestigd · ontvangen · betaald · terugbetaald · geannuleerd.
Btw: NL 21/9%, BE 21/6%, EU-tarieven; € 10.000-drempel EU-verkopen op afstand (testdata telt niet mee), OSS en IOSS (≤ € 150, van buiten de EU), export 0%.
Facturen: doorlopende nummering per jaar (`NV-JJJJ-00001`), testfacturen apart; creditfactuur verwijst naar de originele factuur.
e-Boekhouden.nl: proefexport (standaard); echte export alleen met `EBOEKHOUDEN_API_TOKEN` + uitdrukkelijke toestemming; nooit testboekingen, nooit dubbel.

## 2. Bestellingen → Retourbeheer (visuele workflow)
8 fasen met kleur en actieknop: Nieuw (blauw) · Controleren (oranje, *Retour beoordelen*) · Leverancier (paars) · Instructies (turquoise) ·
Onderweg (indigo) · Ontvangen (donkergroen) · Terugbetaling (oranje) · Afgerond (groen). Afgerond = groen vinkje met datum/tijd/medewerker;
huidige fase uitgelicht; toekomstige fasen grijs en server-side geblokkeerd (bijv. instructies vóór beoordeling, afsluiten vóór terugbetaling).
Uitzondering: met verzendbewijs mag de terugbetaling vóór ontvangst; de terugbetaling wacht **nooit** op de leverancier.
Extra knoppen: bestelling/klant/leverancier bekijken, e-mail voorbereiden, Track & Trace, interne notitie, aanvullende informatie vragen,
probleem melden, gemotiveerd afwijzen (alleen met wettelijk toegestane grond + motivering + bevestiging), terugbetaling bevestigen, administratie.
9 klikbare overzichtskaarten filteren de lijst. Termijnblok: melding, uiterste terugbetaaldatum, resterende dagen, opschorting, verzendbewijs/ontvangst.
Mobiel: kaarten 2 kolommen, fasen als verticale tijdlijn, geen horizontale scroll. Status altijd ook in tekst (niet alleen kleur).

## Tests
`tests/test_finance.py` (13), `tests/test_returns_workflow.py` (7), bestaande suites bijgewerkt. Lokaal: **984 geslaagd, 0 mislukt**.

## Database (Neon)
Back-up vooraf: branch `backup-voor-administratie-20261128`. Alleen toegevoegd: `fin_entries`, `fin_bank_transactions`, `fin_payouts`,
`fin_invoices`, `fin_counters` (+ indexen, rechten SELECT/INSERT/UPDATE). Bestaande tabellen ongewijzigd.

## Nog te activeren (staat nu op "Nog niet ingesteld")
| Dienst | Instelling | Kosten |
|---|---|---|
| Mollie betalingen/terugbetalingen | `MOLLIE_API_KEY` (eerst `test_…`) + verbindingstest + toestemming | geen abonnement; per transactie |
| Mollie uitbetalingen (alleen-lezen) | `MOLLIE_ORGANIZATION_TOKEN` | gratis |
| Zakelijke bank | CSV-import werkt nu; PSD2-koppeling via aanbieder later | CSV gratis; PSD2 meestal betaald |
| Resend | `RESEND_API_KEY`, `CONTACT_FROM_EMAIL`, SPF/DKIM | gratis tot 3.000 mails/mnd |
| Zakelijke e-mail | mailbox op eigen domein, `NUVEMIXA_EMAIL` | afhankelijk van provider |
| e-Boekhouden.nl | `EBOEKHOUDEN_API_TOKEN`, grootboeknummers afstemmen, export aanzetten | abonnement (niet afgesloten) |

Screenshots: `docs/screenshots-administratie-20261128/`, `docs/screenshots-retourworkflow-20261128/`.
