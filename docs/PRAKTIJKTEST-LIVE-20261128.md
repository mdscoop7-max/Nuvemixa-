# Praktijktest live – bestellingen en retourbeheer (28-11-2026)

Omgeving: dashboard https://trendmix.onrender.com (PR #131, commit `96a54f2`, Render-deploy `dep-dc5jbpojo6nc73cth1f0` = live),
webshop https://nuvemixa.alwaysdata.net (ongewijzigd). Alle testgegevens herkenbaar: `TEST-…`, `@example.test`, `TEST:`-notities.
Geen echte betalingen, geen echte e-mails, geen abonnementen. Screenshots: `docs/screenshots-live-20261128/`.

| # | Test | Resultaat |
|---|------|-----------|
| 1 | Webshop: product → winkelwagen → checkout met testgegevens | ✅ Simulatiebestelling `SIM-56090B6BC82BBF87424B`, € 24,95 |
| 1 | Testbetaling (gesimuleerd) | ✅ status `pending → paid`, geen geld |
| 1 | Bestelling automatisch in dashboard | ❌ **Niet mogelijk**: webshop slaat orders lokaal op (`nv_store`, SQLite) zonder koppeling. Plan: `CHECKOUT-KOPPELING-PLAN-20261128.md` (bewust nog niet uitgevoerd) |
| 2 | Orderregister: nummer, klant, producten, aantallen, prijzen, verzendkosten, betaalmethode, leverancier, status | ✅ (testbestelling `TEST-FBCDE`, 2 leveranciers, opslag Neon) |
| 2 | Korting en aparte betaalstatus | ⚠️ Ontbreken nog in het register → onderdeel van het checkoutplan |
| 3 | Testverzending, automatische herkenning PostNL/DHL, 2 pakketten | ✅ |
| 3 | Dubbel trackingnummer | ✅ geweigerd |
| 3 | Statuswijzigingen (onderweg, vertraagd, afgeleverd) met tijd en herkomst | ✅ |
| 3 | Synchronisatie testzending | ✅ weigert echte vervoerderaanvraag |
| 3 | Klant volgt bestelling | ⚠️ Werkt lokaal; live pas na activering `NUVEMIXA_RETURNS_API_SECRET` en plaatsing in de webshop (API meldt nu "Koppeling niet geactiveerd") |
| 4 | Retour met/zonder reden, per leverancier gesplitst | ✅ 3 retouren (`D3KUXN`, `ES2JRZ`, `LXRLGM`) |
| 4 | Dubbele retouraanvraag | ✅ "Bestond al" |
| 4 | Retourformulier/foto vanuit live webshop | ⏸️ Formulier staat bewust niet live (jouw opdracht); getest lokaal (desktop+mobiel) en in geautomatiseerde tests |
| 5 | Retouradres/voorwaarden instellen, instructies met retouradres | ✅ |
| 5 | Leverancierskoppeling e-mail testen | ✅ eerlijk "Mislukt: Resend niet ingesteld" → automatische aanmelding blijft uit |
| 5 | Handmatige aanmelding, bevestiging zonder RMA geweigerd, met RMA geaccepteerd | ✅ |
| 5 | Retour Track & Trace (geldt als verzendbewijs), verzendbewijs registreren, product ontvangen | ✅ status → *Terugbetaling vereist* |
| 5 | Wettelijke termijn | ✅ herroeping 28-11 → deadline 12-12-2026; defect: 14 dagen na ontvangst |
| 6 | Volledige terugbetaling € 24,95 | ✅ geregistreerd, niets naar betaalprovider |
| 6 | Dubbele klik / te hoog bedrag | ✅ geblokkeerd |
| 6 | Gedeeltelijk € 10,00 + rest € 2,50 | ✅ |
| 6 | Verzendkosten | ✅ € 0,00 (niet de volledige bestelling geretourneerd) |
| 6 | Mollie-testkoppeling | ⚠️ "Geen Mollie-sleutel ingesteld"; automatisch terugbetalen kan daardoor niet aan (correct geblokkeerd) |
| 7 | Anoniem: dashboardactie, bestand, webhook zonder handtekening, API zonder geheim | ✅ 403 / 403 / 401 / 503 |
| 7 | E-mails | ✅ 14 berichten *onderdrukt* (testadres), 0 verstuurd |
| – | Dubbele menu's | ✅ geen (38 unieke links, 6 groepen) |
| – | Bestaande onderdelen (producten, klanten, kortingen, WooCommerce, monitoring, onderzoek, leveranciers) | ✅ laden zonder fouten |
| – | Mobiel | ✅ geen horizontaal scrollen |

## Gevonden en hersteld
- Kopje boven de nieuwe pagina's toonde "WINKEL"/"OVERZICHT" → nu "BESTELLINGEN" en "LEVERANCIERS" (deze PR).

## Open punten
- **Snelheid**: pagina's 5–10 s, acties 9–19 s. Oorzaak: Render-dienst in Oregon (VS), Neon in Frankfurt. Advies: dienst naar Frankfurt verhuizen en databaseverbindingen hergebruiken.
- Testgegevens `TEST-FBCDE` staan in de productiedatabase, duidelijk gemarkeerd als TEST; ze worden nooit naar klanten, leveranciers of Mollie gestuurd. Verwijderen kan alleen met de eigenaarsrol (de app mag niets verwijderen); zeg het als je dat wilt.
