# Business Dashboard: architectuur en gecontroleerde vervolgstappen

## Huidige release

De bestaande Flask-app en beheerroutes zijn behouden. `nv_business` levert één
navigatiemodel voor acht hoofdmenu's en de horizontale submenu's. Het dashboard
blijft één template gebruiken. Financiën gebruikt het bestaande `fin_entries`-
grootboek; oude administratie-URL's blijven geldig. Bedrijfsprofiel en branding
gebruiken de bestaande `nv_settings`-tabel. Er is geen nieuwe productiedatabase
en geen schemawijziging voor deze dashboardrelease.

De echte webshop is https://nuvemixa.alwaysdata.net/. De Render-webshop is een
afzonderlijke testomgeving. De eigen checkout gebruikt `nv_store` en maakt SIM-
bestellingen; WooCommerce is optioneel en wordt niet als echte bron aangenomen.
Het centrale dashboardregister blijft eigenaar van fulfilment, retouren,
Track & Trace en financiële afhandeling. De productcatalogus/promotie-API blijft
de bestaande route; er is geen tweede sponsor- of aanbiedingenregister gebouwd.

## Webshopkoppeling: getest, afzonderlijke installatie vereist

`nv_dashboard_sync` schrijft order- en herroepingsgebeurtenissen in een SQLite-
outbox in dezelfde transactie als de oorspronkelijke winkelactie. De checkout
wacht nooit op een netwerkverbinding. De expliciete synchronisatieopdracht
verstuurt begrensde batches via HMAC-SHA256 naar de bestaande retour-API.
Tijdstempel, nonce en replaycontrole beschermen het transport. Zakelijke
volgnummers, onveranderlijke orderbedragen en transactie-locks beschermen tegen
vertraagde of dubbele berichten. Pogingen krijgen exponentiële wachttijden;
fouten bevatten geen credentials of klantgegevens.

De adapter is standaard uit. Deze versie accepteert uitsluitend SIM-bestellingen
en niet-bezorgbare testadressen. `NUVEMIXA_WEBSHOP_SYNC_TEST=1` en het bestaande
gedeelde retour-API-geheim zijn uitsluitend in een geïsoleerde testomgeving
gebruikt. Commerciële activering is een volgende release: niet proberen door
alleen het testvlaggetje om te zetten.

Dashboardopslag hergebruikt `nv_orders`, `nv_order_lines`, `nv_settings` en de
bestaande audit-/webhooktabellen. De cursor bevat alleen oorspronkelijke regels,
korting, hashes en volgnummer. Persoonsgegevens blijven in het orderregister.
Betaalde centen worden exact over maximaal twee prijsregels per SKU verdeeld,
zodat een retour niet meer terugbetaalt dan werkelijk in rekening is gebracht.
Het financiële grootboek toont oorspronkelijke productomzet en korting apart;
verzendkosten worden niet afgeprijsd. Bij toekomstige commerciële activering
moet de expliciete btw-allocatie van de checkout per regel worden meegenomen,
inclusief gemengde btw-tarieven en verifieerbare betaalproviderreferenties.

Het retourformulier gebruikt alleen server-naar-servercommunicatie. De klant
krijgt na verificatie alleen zijn eigen regels, SKU, beschikbare aantallen en
toegestane productafbeeldingen. Reden en foto's blijven optioneel. Afbeeldingen
worden gecontroleerd, verkleind en ontdaan van metadata. Bestaande beveiligde
volgtokens en uploadlimieten blijven werken. De webshop krijgt geen directe
Neon-toegang. De bestaande herroepingsfunctie blijft beschikbaar.

## Installatiepakket voor Alwaysdata (nog niet publiceren)

1. Controleer eerst de actuele live checkout en broncommit. Maak een gecontroleerde
   back-up van code en de SQLite-commerce-/klantdatabase en test een herstelkopie.
2. Installeer de voorbereide webshopbranch in een afzonderlijke omgeving.
3. Stel het gedeelde geheim uitsluitend server-side in; gebruik geen Git,
   queryparameters of client-JavaScript voor credentials.
4. Activeer retourpagina's met `NUVEMIXA_RETURN_PAGES=1` in die testomgeving.
5. Activeer alleen daar de testadapter. Voer `python nv_dashboard_sync.py --limit 20`
   via een bestaande beheerde taak uit; maak geen nieuwe betaalde Render-service.
   Plan de taak later via de bestaande Alwaysdata-planner. Deze taak is nog niet
   in productie ingesteld.
6. Controleer waarschuwingen, retrygedrag, herstartbestendigheid en de volledige
   testketen. Terugbetalingen komen uitsluitend uit bevestigde testrecords terug
   via `reconcile_refund`; periodieke reconciliatie moet bij installatie worden
   ingepland. Er is geen echte Mollie-transactie uitgevoerd.
7. Vraag afzonderlijke goedkeuring voor de concrete Alwaysdata-versie. Publiceer
   daarna gecontroleerd met behoud van hero, logo, teksten, foto's en huisstijl.

## Toekomstige SaaS: ontwerp, geen geactiveerd abonnementensysteem

Huidige omgeving is single-tenant. Configureerbare branding is geen bewijs van
veilige multi-tenancy. Introduceer later organisaties, memberships, rollen,
rechten, subscription_plans, subscriptions, entitlements, usage_events,
integration_credentials en organisation_settings. Pakketten: Starter,
Professional, Business, Enterprise. Geen prijzen, actief abonnement of fake
verloopdatum in de huidige applicatie.

De tenant wordt bepaald vanuit een geverifieerde sessie plus membership; nooit
vanuit een vrij invulbare organisation_id. Alle bedrijfsgegevens krijgen een
organisation_id: producten, klanten, orders, regels, leveranciers, voorraad,
retouren, betalingen, bankregels, boekingen, facturen, bestanden, marketing,
AI-budgetten, integraties en auditlogs. Unieke sleutels en foreign keys moeten
tenant-id bevatten om kruiskoppelingen onmogelijk te maken. Externe referenties,
idempotentiesleutels, cachekeys, bestandslocaties en wachtrijberichten zijn ook
tenantgebonden. Factuurnummering loopt per organisatie en fiscaal jaar.

Gebruik PostgreSQL RLS als extra grens naast applicatierechten. De applicatierol
krijgt geen BYPASSRLS en is niet de eigenaar van klanttabellen. Stel de
geautoriseerde tenant uitsluitend met SET LOCAL in binnen een transactie. Bij
PgBouncer transaction pooling mag geen sessievariabele tussen requests lekken.
Ontbrekende tenantcontext moet gesloten falen. Voeg negatieve tests toe voor
iedere lees-, schrijf-, export-, bestands- en webhookroute tussen twee bedrijven.

API-sleutels per klant worden versleuteld met een beheerde sleutel buiten de
database. Toon alleen gemaskeerde aanwezigheid en rotatiestatus. OAuth callbacks
controleren state, PKCE waar ondersteund, tenantbinding en de vereiste scope.
Providerwebhooks worden geverifieerd en eerst aan een server-side bekende
integratie gekoppeld. Rate limits, AI-budgetten en gebruiksregistratie gelden
per tenant en per gebruiker. Verhoog huidige budgetten niet stilzwijgend.

Entitlements worden server-side afgedwongen, niet alleen in de navigatie.
Maand-/jaarabonnementen, proefperiodes, wijziging/opzegging, limieten en facturen
vereisen een afzonderlijke betaaldienstintegratie. Een betaalwebhook activeert
alleen na providerverificatie; mislukte betalingen en opzegging hebben expliciete
grace-/read-onlyregels. Voor nu uitsluitend architectuur, geen verkoopactivering.

Een toekomstig platformbeheerpaneel krijgt een afzonderlijk domein en
authenticatiegrens. Het beheert klanten, plannen, limieten, ondersteuning en
monitoring. Supporttoegang vereist tijdgebonden delegatie, beperkte rechten en
een volledig auditspoor; geen universele onbeperkte klantlogin.

## Gecontroleerde migratie (apart goedkeuren)

Maak eerst een verifieerbare Neon-back-up/branch en hersteltest. Voeg tabellen en
nullable tenantkolommen additief toe. Koppel de huidige records aan de officiële
NUVEMIXA-organisatie. Controleer aantallen, bedragen, hashes en orphan records.
Pas daarna NOT NULL, samengestelde sleutels, RLS en tenantgebonden authenticatie
toe in een afzonderlijke release. Test exports, workers, uploads, auditlogs en
API's met twee tenants. Schakel gedeelde SaaS-toegang pas in na succesvolle
cross-tenanttests en veiligheidsreview. Rollback mag geen data wissen; houd de
vorige appversie compatibel of gebruik een expliciete read-onlyonderbreking.

Voor AVG: bepaal verwerkingsverantwoordelijke/verwerker per dienst, sluit de
benodigde verwerkersafspraken, documenteer doorgiften/regio's, bewaartermijnen,
inzage-/verwijderprocessen met wettelijke administratie-uitzonderingen,
back-upretentie en incidentrespons. De bestaande Render-regio is niet gewijzigd.

## Retourrecht: gecontroleerde bronnen

De bestaande 14-kalenderdagenlogica en uitzondering voor retourbewijs zijn
behouden. Een leveranciersterugbetaling is geen voorwaarde voor de wettelijke
klantterugbetaling. De uiteindelijke commerciële livegang vereist controle van
de daadwerkelijk aangeboden landen, uitzonderingen, teksten en bedrijfsgegevens.

- ACM: https://www.acm.nl/nl/verkoop-aan-consumenten/klantenservice/bedenktijd
- ACM ConsuWijzer: https://consument.acm.nl/aankoop-dienst-annuleren/bedenktijd
- Richtlijn (EU) 2023/2673, artikel 11a en toepassingsdatum 19 juni 2026:
  https://eur-lex.europa.eu/legal-content/en/TXT/?uri=CELEX%3A32023L2673

## Niet als geverifieerd of geactiveerd presenteren

Geen echte Mollie-, bank-, Resend-, leveranciers- of advertentietransactie is
onderdeel van deze release. Geen betaaldienst is aangezet en geen geheim is
gewijzigd. Zonder providercredentials kan geen echte verbindingstest slagen.
De voorbereide webshopbranch blijft ongepubliceerd tot afzonderlijke toestemming.
Een testsponsor is op verzoek uitgesteld. De screenshotreferentie levert geen
echte omzet, koppelstatussen, abonnementen of providergoedkeuringen op.
