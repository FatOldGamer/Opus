# C08 · D4, D6, D8 · Versies en migratie

De oude SQLite-bron uit `legacy/phase1/storage.py` blijft leesbaar en wordt alleen op uitdrukkelijk verzoek atomair naar versie 2 omgezet, met behoud van de exacte documentbytes, de ontwerpidentiteit en alle onbekende JSON-velden. Een v1-lezer moet een v2-bestand met `storage.format` weigeren en beschadigde, afgebroken of mislukte migraties laten de bron intact. De gevallen gebruiken de oorspronkelijke bestanden van C08, de inkeping `notch/000` uit M5.2, een op een vastgelegde zijde geplaatste schets uit de M5.3-API en het document van de 150-gatenplaat. De tabel en controlesom worden onafhankelijk met SQLite en SHA-256 getoetst, de meetkundige afleidingen staan per geval in `expected/` en de 906 B-rep- en poortdigests dienen daarnaast als regressiecontrole.

## Protocol

De naam verbindt geval en verwachting. Alle velden zijn exact, behalve de per pad aangegeven absolute toleranties in mm en mm³. De volgorde van de referenties is die in het document. Een ontbrekend veld is een fout. Alle proeven gebruiken geïsoleerde kopieën.

- `migrate`, `inspect` en `rebuild` beginnen met een v1-bestand. Beide lezers moeten de volledige inhoud kunnen lezen. De nieuwe lezer werkt vóór en na de migratie zonder schrijfactie. De eerste migratie meldt een wijziging, de tweede laat de v2-bytes ongemoeid. Een normale nieuwe opslag resulteert in v2. Voor expliciete v1-export blijft de eerdere omgekeerde compatibiliteitsproef gelden.
- `inspect` bouwt de opgeslagen vormen voor en na migratie. De namen in `pinned` gaan samen met bewerking, rol en bron-ID's naar de referentielaag. De proef herselecteert geen vlak of rand. De projectie bij `placed` gebruikt een eigen gekoppelde schets met een vaste oorsprong en X-richting.
- `rebuild` gebruikt het eerste document onder `plate150`. Alle tussenresultaten van de zes oorspronkelijke bewerkingen moeten de eerder bevroren analytische tests doorstaan en gelijk blijven vóór en na migratie.
- `reject` past de benoemde fout toe op een proefkopie. Bij `disk-full` en `interrupt` ligt de fout na aanvang van de migratie. Een mislukking mag de gepubliceerde bron noch de overige bestanden in de map veranderen.
