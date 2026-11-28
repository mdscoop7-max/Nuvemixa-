# NUVEMIXA – Bestellingen, Track & Trace, retourbeheer en terugbetalingen (28-11-2026)

## Architectuur (één systeem)
- **Dashboard (Render, `trendmix.onrender.com`)** bevat alle logica en de opslag (Neon PostgreSQL, schema `nuvemixa_dashboard`).
- **Webshop (Alwaysdata)** krijgt alleen het retourformulier, de volgpagina en "Mijn bestellingen" (`nv_return_pages.py` + 2 templates + CSS/JS).
  De webshop praat met het dashboard via een **ondertekende server-naar-serverkoppeling** (`/api/retouren/v1/*`):
  HMAC-SHA256 over tijdstempel + pad + inhoud, maximaal 5 minuten oud, eenmalige handtekening (replaybescherming), rate limiting.
  De webshop heeft geen databasetoegang nodig.
- **Orderbron**: de live webshop draait op een *simulatiecheckout* (geen echte bestellingen). Er is daarom een eigen orderregister
  (`nv_orders`) met losse bronnen: webshopcheckout (na livegang), WooCommerce-import (alleen als WooCommerce echt de bron wordt), handmatig/test.

## Menu
- **Bestellingen** (nieuw hoofdmenu): Alle bestellingen · Verzendingen · Track & Trace · Retourbeheer · Terugbetalingen.
  Het oude losse menu-item "Bestellingen" onder Winkel is samengevoegd; het bestaande WooCommerce-overzicht en de Mollie-controle staan onder Alle bestellingen.
- **Leveranciers** (nieuw hoofdmenu): Alle leveranciers (bestaand) · Leverancierskoppelingen (bestaande CJ/EPROLO/SaleHoo-koppelingen + retouraanmelding per leverancier) · Verzendinstellingen · Retourinstellingen.
- **Winkel → E-mailtemplates** (13 Nederlandstalige templates, beheerbaar, met voorbeeldweergave en uitgaande wachtrij).

## Wettelijk (BW 6:230o–230s, Richtlijn 2011/83/EU)
- 14 dagen bedenktijd na ontvangst; 14 dagen om terug te sturen; terugbetaling uiterlijk 14 dagen na de herroepingsmelding.
- Opschorting tot ontvangst product óf bewijs van terugzending (wat eerst komt), niet als NUVEMIXA zelf ophaalt.
  Komt het product/bewijs pas na de termijn binnen: direct terugbetalen (rood).
- Standaard leveringskosten terug bij volledige herroeping (niet de meerkosten van een duurdere verzendwijze); slechts één keer per bestelling.
- Terugbetaling via de oorspronkelijke betaalmethode, tenzij de klant uitdrukkelijk instemt (vinkje + registratie).
- Onderscheid: wettelijke herroeping · defect · verkeerde levering · vrijwillige retour. Reden en foto's zijn nooit verplicht.
- Bronnen gecontroleerd: ACM ConsuWijzer (Bedenktijd, Spijt van aankoop), ACM modelinstructie herroeping.
  wetten.overheid.nl en EUR-Lex blokkeerden geautomatiseerd ophalen; laat de tekst juridisch nalezen.
- **Let op:** sinds 19-06-2026 is een online herroepingsknop verplicht (Richtlijn (EU) 2023/2673). Het formulier ondersteunt herroepen zonder reden;
  laat de exacte knoptekst/plaatsing juridisch toetsen.

## Wat nog geactiveerd moet worden (omgevingsvariabelen, nooit in Git)
| Onderdeel | Instelling | Waar |
|---|---|---|
| Webshop ↔ dashboard | `NUVEMIXA_RETURNS_API_SECRET` (≥ 32 tekens, gelijk op beide) | Render + Alwaysdata |
| Webshop → dashboard-adres | `NUVEMIXA_RETURNS_API_URL=https://trendmix.onrender.com` | Alwaysdata |
| Klantmails | `RESEND_API_KEY`, `CONTACT_FROM_EMAIL` + schakelaar "Klantmails echt versturen" | Render + dashboard |
| Terugbetalingen | `MOLLIE_API_KEY` + verbindingstest + uitdrukkelijke toestemming in dashboard | Render + dashboard |
| Leverancier-API | `NUVEMIXA_SUPPLIER_<NAAM>_KEY` + API-adres + verbindingstest | Render + dashboard |
| Tracking automatisch | `NUVEMIXA_17TRACK_API_KEY` of `NUVEMIXA_AFTERSHIP_API_KEY` (+ webhookgeheim) | Render |
| Volglinks in e-mail | `NUVEMIXA_PUBLIC_BASE_URL` (webshopadres) | Render |

Standaard staan alle externe acties **uit**. Testbestellingen (`@example.test`) gaan nooit naar klanten, leveranciers of Mollie.

## Database
- Back-up vooraf: Neon-branch `backup-voor-orderregister-20261128` (kopie van alle data vóór de migratie).
- Migratie `nv_orders_postgres.sql`: alleen `CREATE TABLE/INDEX IF NOT EXISTS` + `GRANT SELECT, INSERT, UPDATE` (geen DELETE). Bestaande tabellen ongewijzigd.
- Op Render wordt tijdelijke SQLite-opslag voor het orderregister geweigerd.

## Screenshots
Zie `docs/screenshots-retour-20261128/` (desktop en mobiel; lokaal gemaakt met fictieve testgegevens).
