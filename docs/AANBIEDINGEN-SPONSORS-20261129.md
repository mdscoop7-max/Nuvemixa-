# Aanbiedingen en sponsorbeheer

Dashboard: bestaande integratiebranch, Extra producten → Aanbiedingen (`view=offers`) en nieuw Vindbaarheid → Sponsor.
De bestaande productaanbiedingen blijven beschikbaar. De webshop heeft een afzonderlijke branch `nuvemixa-webshop-20261123`.

## Opslag en publicatie

Geen nieuwe database, migratie, verbinding of omgevingsvariabele. Twee JSON-documenten in de bestaande
`catalog_edits` (kind `promotion`, categorie `settings`, sleutels `offers` en `sponsors`). Per document een
concept, gepubliceerde kopie en revisie. Opslaan publiceert niets; publiceren vervangt de live kopie;
uitschakelen stopt beide. De bestaande cataloguslock en revisiecontrole voorkomen verloren wijzigingen.
Uploads gebruiken de bestaande verwerkte WebP-opslag. De bestaande eigenaarstoegang, 2FA, CSRF en onderhoudsblokkade gelden.

Publieke read-only feed `/api/public/promotions` geeft alleen gepubliceerde, actieve, expliciet toegestane velden.
Interne notities, samenwerkingsstatus, losse affiliatelinkvelden en commissie worden niet doorgegeven.
De uiteindelijke sponsorbestemming is uiteraard publiek. De webshop leest per aanvraag één actuele kopie;
bij een onbereikbare feed vervallen promoties en sponsors, zonder oude instellingen te hergebruiken.

## Kortingen

Gedeelde module `nv_promotions.py` op beide branches: gehele centen, Amsterdamse begin-/eindtijd, eindtijd exclusief.
Procentueel, vast bedrag, actieprijs, 1+1, 2+1. Gratis artikelen gelden perzelfde product/SKU, niet over verschillende producten.
Geselecteerde producten en categorieën vormen een OF-selectie. De beste actie geldt per product; acties stapelen niet.
Een al lagere productaanbieding blijft behouden. Bij hoeveelheidsacties vergelijkt de server met de normale prijs;
een gratis artikel halveert nooit nogmaals een reeds verlaagde actieprijs. Verzendkosten blijven buiten de korting.
Productprijzen komen server-side uit de catalogus, nooit uit de browser. Checkout en bestaande orders bewaren centbedragen,
regelverdeling en actiesnapshot via het bestaande orderproces. Reeds aangemaakte orders blijven onveranderd na afloop.
De bestaande checkout blijft een simulatie; betaal- of bedrijfsinstellingen worden niet geactiveerd.

## Sponsors

24 voorbereide posities: Algemeen en vijf categorieën, elk vier. Alleen de algemene namen NordVPN, Saily, pCloud
en GetYourGuide zijn vooraf ingevuld. Alle posities staan standaard uit. Twintig categorievakken blijven leeg.
Per categorie: algemeen, eigen groep, of geen sponsors. Een eigen groep krijgt voorrang; een lege eigen groep of
‘Geen sponsors’ valt niet terug op de algemene groep. Eigen sponsors bij bijbehorende productpagina’s zijn apart instelbaar.
Globale en partnergebonden locaties ondersteunen meerdere selecties. Eén balk, maximaal vier partners per pagina.
Interne NUVEMIXA-aankopen blijven intern. Sponsorlinks openen met `sponsored noopener noreferrer` en commerciële vermelding.
Linkcontrole gebruikt uitsluitend HEAD, maximaal vier hops, publieke gepinde IP-adressen, TLS-hostnaamcontrole en time-outs.
Onbevestigde samenwerking, ontbrekend logo/beeld of ontbrekende bestemming blokkeert activering.

## Beeldmateriaal en resterende opdrachttekst

De twee referenties zijn ontwerpen, geen losse bronbestanden. De oorspronkelijke uitgeknipte productfoto’s,
officiële merklogo’s en sponsorachtergronden (bergen, palmen, cloudlandschap, Colosseum) zijn niet meegeleverd.
Er zijn daarom geen vervangende merken, verzonnen links, onbevestigde aanbiedingen of voorbeeldpercentages gepubliceerd.
De HTML/CSS gebruikt losse klikbare elementen, de gevraagde kleuren, diagonale linten/scheidingen en afgeronde hoeken.
Exacte foto-, logo- en typografische overeenkomst is nog niet geverifieerd; de bronassets kunnen via het dashboard worden ingesteld.
De vervolgtekst van de gebruiker eindigt bij punt 19 met ‘Maak een modern’; het restant is opnieuw opgevraagd.

## Verificatie

Nieuwe tests: concept/publicatie/uitschakelen, revisieconflict, CSRF/eigenaar, publieke veldselectie, invoer en interne links,
24 posities, eigen categoriepartner, per-kaart opslaan/preview, interne-IP-blokkade, bedragen/hoeveelheden/afloop,
verzendkosten, ordersnapshot, categorievoorrang en uitschakelen zonder terugval.
Webshop: 85 tests geslaagd op Windows. Dashboard: eerste volledige run 995 geslaagd, 44 overgeslagen,
één ontbrekende onderhoudsclassificatie hersteld; nieuwe volledige run raakte twee bestaande lokale-datum/UTC-tests
na Amsterdamse middernacht. GitHub CI met PostgreSQL/PgBouncer is de vereiste eindcontrole vóór merge/deployment.
Browsercontrole: live tekst/percentage verandert direct mee; mobiele breedte getest op 390 pixels.
