# Meerdere doel- en gereedschapslichamen

Dit contract toetst D4 (ontwerpintentie) en D5 (aantoonbaar juiste, reproduceerbare uitkomsten) aan de [vooraf vastgelegde criteria](../../../bench/audit/criteria/m55-multi-body.md). De [waarnemer](../../../product/cli/examples/opus-multi-body.rs) leest alleen de [opdrachten](cases.json) en bouwt elk bronlichaam als een apart prisma. Het [onafhankelijke orakel](oracle.py) gebruikt de ingevoerde rechthoekige begrenzingen en rekent met gehele getallen tot de laatste deling. De [runner](run.py) controleert elk resultaat per blijvende lichaams-ID, inclusief gespaarde lichamen, bewaarde gereedschappen en de expliciete keuze na een splitsing.

## Invoer en telwijze

Een doos is vastgelegd als `[xmin,ymin,zmin,xmax,ymax,zmax]` in millimeters. `targets` en `tools` zijn afzonderlijke, niet-lege selecties van bestaande lichamen. Een ID mag maar één keer voorkomen. `keep_tools` bepaalt of de gereedschappen bij publicatie behouden blijven. De opdracht verwerkt ieder doel afzonderlijk met de vereniging van de gereedschappen. Geen enkele tussenuitkomst mag bij weigering zichtbaar worden.

Het veld `previous` wijst naar de vorige geldige ontwerpstand. Iedere proef begint bij de eerste stand van haar eigen keten. Bij een verandering van een bron worden dezelfde overige lichamen opnieuw gebruikt. De waarnemer bewaart en heropent de documenten en herhaalt de berekening zonder voorgeschiedenis. Een eerdere stand krijgt alleen in zijn eigen proef een stem.

Per breedte zijn er 33 opdrachten met 18 publicaties, 15 weigeringen en 56 gepubliceerde lichamen. De 18 geldige opdrachten omvatten vijf verenigingen, drie doorsneden en tien verschillen. De vijf splitsingen in die laatste groep bewaren links, rechts of beide delen, verplaatsen het gereedschap of keren de volgorde van de keuzes om. De doorsneden met twee doelen toetsen ook de verplaatsing van het gereedschap. Bij twee doelen en twee gereedschappen toetsen we behoud, verbruik, omgekeerde selectievolgorde, een verplaatste uitsnede en een maatwijziging aan slechts één doel. Een extra lichaam `spare` staat buiten de bewerking.

## Analytische afleiding

De vlakken van doel en gereedschappen vormen een eindig rooster. Voor iedere open cel is lidmaatschap van elk van de dozen constant. Noem de cel in het doel A en in minstens één gereedschap B. De vereniging neemt A of B, de doorsnede A en B, en het verschil alleen A buiten B. Iedere cel telt hoogstens eenmaal, ook als de gereedschappen elkaar overlappen. Dit is een exacte opdeling op de ingevoerde grenswaarden. Er is geen instelbare resolutie.

We verbinden cellen via een gemeenschappelijk vlak met positieve oppervlakte. Elke verbonden component geeft één massief. Voor een cel met ondergrenzen l en bovengrenzen h is de inhoud het product van de drie verschillen hᵢ − lᵢ. Het dubbele eerste moment langs as i is de inhoud maal (hᵢ + lᵢ). Sommatie per component geeft volume en, na deling door het dubbele totale volume, de coördinaten van het zwaartepunt. De kleinste ondergrens en grootste bovengrens per as geven de omhullende.

| Controle zonder rooster | Verwachting |
|---|---|
| Twee kubussen van 10 mm, overlap 5 mm in X | 1.500 mm³ verenigd, 500 mm³ doorsnede, 500 mm³ verschil |
| Twee overlappende gereedschappen bij vereniging | 1.000 + 4 × 6 × 7 + 6 × 6 × 5 − 4 × 4 × 5 = 1.268 mm³ |
| Twee doorlopende rechthoekige gaten in elk van twee doelen | 12 × (10 × 8 − 2 × 4 − 3 × 3) = 756 mm³ per doel |
| Strook x = 7–9 mm uit 20 × 10 × 8 mm | Links 560 mm³ bij x = 3,5 mm, rechts 880 mm³ bij x = 14,5 mm |
| Dezelfde strook verplaatst naar x = 11–13 mm | Links 880 mm³ bij x = 5,5 mm, rechts 560 mm³ bij x = 16,5 mm |

De volledige strook laat de twee oorspronkelijke eindvlakken van het doel intact. `left` noemt het vlak bij xmin en `right` dat bij xmax. In het product zijn dit de gepinde profielwanden D→A en B→C. Het orakel identificeert de delen via incidentie met deze oorspronkelijke vlakken. Volgorde, grootte en toevallige vormnummers bepalen de keuze niet. Bij een gewijzigde strook wisselen van beide delen zowel volume als zwaartepunt. De ID's `partA` en `partB` blijven aan hun eigen kant gekoppeld en verwijzen beide naar het oorspronkelijke doel.

| Weigering | Gevallen per breedte |
|---|---:|
| `invalid_selection` voor lege, dubbele, onbekende of overlappende selecties of een bezette uitvoer-ID | 8 |
| `ambiguous` voor splitsing zonder keuze | 1 |
| `selection_lost` voor een vervallen splitsing of twee keuzes van hetzelfde deel | 2 |
| `refused` voor een lege doorsnede, volledig materiaalverlies of geen materiaaloverlap bij aftrekken | 4 |

In `reject-last-target` zou het eerste doel een geldige doorsnede opleveren. De doorsnede van het tweede doel is leeg. Ook het eerste resultaat moet wegblijven en de vorige gepubliceerde revisie moet intact zijn.

## Bewijs en grenzen

- Volumes in mm³, alle zes begrenzingen en alle drie zwaartepuntcoördinaten in mm hebben ieder een absolute tolerantie van 10⁻⁷. De set van ID's, herkomst, beslissingen, codes en aantallen massieven moeten exact kloppen. Elk resultaat moet één geldig massief zijn. Een ongewijzigde bron heeft zes vlakken en twaalf randen.
- Incrementele berekening en volledige herbouw moeten gelijke B-rep- en poortdigests geven. Voor een ongewijzigd lichaam in de editproeven vergelijken we de digests ook met de vorige stand. De waarnemer vergelijkt de oorspronkelijke en bewaarde bronobjecten op identiteit en toetst de ongewijzigde toestand van de eerdere revisie.
- Binnen een platform moeten ook tussen aantallen werkers en tussen TKernel-varianten vorm, poorten, herkomst en topologie overeenkomen. Tussen platforms blijven beslissingen, lichaamstoewijzing, historie zonder numerieke getuigen en topologische tellingen exact. De meetwaarden worden tevens direct tussen platforms getoetst. Verschillen van vorm- en poortdigests staan apart per geval en lichaam. De ruwe JSON bevat de metingen en digests. Onderliggende B-rep-bytes vereisen een nieuwe productuitvoering.
- De negatieve controles wijzigen kopieën van de echte antwoorden. Ze verwisselen doellichamen of reststukken, wijzigen geometrie, geldigheid of herkomst, laten een lichaam weg, behouden ten onrechte een gereedschap of simuleren een gedeeltelijke publicatie. Voor semantische fouten wordt iedere pool tegelijk veranderd. Voor de vergelijking tussen pools wordt alleen de laatste herhaling gewijzigd.
- Deze proef geldt voor de rechthoekige bronnen en opdelingen in de invoer. Ze kwalificeert geen vrije vormen, onzekere raakgevallen, algemene selectie van willekeurige fragmenten of snelheid.

## Herhalen

Kies nieuwe uitvoerpaden in een schone checkout. Bouw per variant de waarnemer en de bewaakte werker met dezelfde TKernel. De veiligheidsgrens is 180 seconden per aanroep. Op Linux gebruikt de gewone variant de programmanaam zonder `.exe` met `libTKernel.so` bereikbaar via `LD_LIBRARY_PATH` of `OCCT_LIB`.

```powershell
$check = 'contracts/featurelaag1/multi-body/run.py'
$observer = 'product/target/release/examples/opus-multi-body.exe'
python -B contracts/featurelaag1/multi-body/oracle.py --selftest
python -B $check .cache/body-worker-r1.json --observer $observer --require-local
# Bouw voor de volgende opname de gewone variant.
python -B $check .cache/body-stock-r1.json --observer $observer --compare .cache/body-worker-r1.json
python -B $check .cache/body-stock-r1.json --replay --compare .cache/body-worker-r1.json
python -B $check .cache/body-stock-r1.json --replay --compare-platform .cache/body-linux-r1.json
```

De volledige reeks gebruikt 1, 2, 4, 8, 8, 4, 2 en 1 werkers. Met `--ci-smoke` draait externe CI op 1, 2, 2 en 1 werkers. Alleen de volledige reeks komt in aanmerking voor de vergelijking tussen varianten en platforms.
