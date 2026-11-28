# Plan: echte webshopbestellingen koppelen aan het centrale orderregister (NOG NIET UITGEVOERD)

Status 28-11-2026: alleen onderzoek. De live webshop (Alwaysdata) is niet gewijzigd.

## Wat de webshop nu doet (gecontroleerd op de live site en in branch `nuvemixa-webshop-20261123`)
- Checkout = **simulatie**: `/afrekenen` maakt een `SIM-…`-bestelling (bijv. `SIM-56090B6BC82BBF87424B`) met gesimuleerde betaling
  (`pending → paid`), bestelbon, "Overeenkomst herroepen" en een lokale testpostbus. Geen geld, geen echte e-mail.
- Opslag: `nv_store.py` → SQLite `instance/commerce.sqlite3` (tabellen `nv_orders`, `nv_withdrawals`, `nv_refund_lines`, `nv_mail`, `nv_coupons`, `nv_suppliers`, …).
  Bedragen in centen, statusovergangen `pending → paid → fulfilled` (+ cancelled/failed/expired), idempotentie per bestelling, kortingscodes en btw per regel.
- `nv_store.readiness()` blokkeert commerciële verkoop zolang bedrijfsgegevens, verzendtarieven, geverifieerde producten, e-mail en betaalprovider ontbreken.
- De webshop heeft al een eigen herroepknop (`/herroepen`, `nv_withdrawals`), verplicht sinds 19-06-2026.
- Er is **geen** koppeling naar het dashboard: een webshopbestelling verschijnt daar daarom niet.

## Doel
Eén bron van waarheid per onderwerp, zonder tweede retoursysteem:
- **Webshop (`nv_store`)** blijft eigenaar van winkelwagen, prijs/korting/btw, betaling en de wettelijke herroepknop.
- **Dashboard (Neon)** is eigenaar van fulfilment, leveranciers, Track & Trace, retourafhandeling en terugbetalingsbeheer.

## Stappen
1. **Orderregister uitbreiden** (additieve migratie): `discount_cents`, `vat_cents`, `payment_status`, `paid_at`, `coupon_code_hash`,
   `source_event_seq`. Zo komen korting, btw en betaalstatus apart binnen (nu ontbreken korting en aparte betaalstatus).
2. **Uitgaande adapter in de webshop** (`nv_dashboard_sync.py`, klein en los): na elke statusovergang in `nv_store.transition()` en na
   `create_order()` een gebeurtenis in een lokale *outbox*-tabel (`nv_sync_outbox`) schrijven, in dezelfde transactie.
   Een achtergrondtaak (of de volgende request) verstuurt de outbox naar het dashboard met de bestaande HMAC-koppeling
   (`/api/retouren/v1/order-sync`). Opnieuw proberen met exponentiële wachttijd; nooit de checkout laten wachten op Render.
3. **Nieuwe API-acties in het dashboard**: `order-sync` (idempotent op `SIM-/NV-ordernummer + volgnummer`, maakt/actualiseert `nv_orders`
   met `source='webshop'`), `withdrawal-sync` (herroeping uit de webshopknop → retour van het soort *herroeping* in Retourbeheer, één per
   leverancier, met de herroepingsdatum van de webshop als wettelijke startdatum).
4. **Productkoppeling**: `nv_store.nv_products.supplier_id` meesturen per regel → leverancier in het register (geen handmatige mapping meer).
5. **Terugbetalingen**: uitvoering blijft één plek. Advies: Mollie-terugbetaling in het dashboard (al gebouwd, standaard uit) en het
   resultaat terugmelden naar `nv_store.refund()` via een omgekeerde, ondertekende aanroep, zodat de klantpagina het juiste bedrag toont.
6. **Testen in testmodus**: Mollie *test*-sleutel, webshop en dashboard met eigen testdatabase/branch van Neon, end-to-end: bestellen →
   betalen (test) → verzenden → herroepen → retour → terugbetalen (test) → statussen aan beide kanten gelijk.
7. **Pas daarna** (met jouw toestemming): deploy naar Alwaysdata volgens het bestaande deploy-workflow (back-up, `--ff-only`), eerst
   met `NUVEMIXA_ENV=production` en commerciële release nog uit; daarna `readiness()` stap voor stap afronden.

## Risico's en afspraken
- Netwerkfouten: outbox + idempotentie voorkomen dubbele of verloren bestellingen.
- Privacy (AVG): alleen naam, e-mail, adres en orderregels synchroniseren; geen wachtwoorden/tokens.
- Prestatie: Render draait in Oregon (VS), Neon in Frankfurt. Elke databasevraag kost ~150 ms; acties duren nu 9–19 s.
  Advies: dashboard-service in regio Frankfurt laten draaien (nieuwe Render-service; zelfde plan/kosten) en verbindingen hergebruiken (pool).
- Geen livegang zonder: bedrijfsgegevens, verzendtarieven, geverifieerde producten, Mollie-acceptatie, juridische eindcontrole.
