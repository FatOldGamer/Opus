# Meer randen tegelijk afronden en afschuinen

Dit contract toetst [afronden](../../../docs/featurelaag-1.md#afronden) en [afschuinen](../../../docs/featurelaag-1.md#afschuinen) in één opdracht per selectie. Het [orakel](oracle.py) berekent de verwachtingen uit de [invoer](cases.json) zonder productcode of CAD-bibliotheek. De [waarnemer](../../../product/cli/examples/opus-multi-edge.rs) ontvangt alleen de invoer en de reeks aantallen werkers. De [criteria](../../../bench/audit/criteria/m55-multi-edge.md) omvatten ook producttests, de procesgrens en tijdproeven.

## Invoer en telling

Het blok loopt vanaf de oorsprong tot (40, 24, 10) mm. In het XY-vlak ligt A op de oorsprong, B op (40, 0), C op (40, 24) en D op (0, 24). De bron heet `block`, de bewerking `finish`. Beide opdrachten beginnen met maat 2 mm. Het veld `prior` verwijst naar de vorige toestand in een reeks. De waarnemer doorloopt voor iedere eindtoestand de volledige reeks, inclusief opslaan en heropenen. Alleen de eindtoestand telt mee.

Per breedte zijn er 16 publicaties en 7 weigeringen. Voor beide bewerkingen zijn er zeven geldige gevallen. Eén rand, twee evenwijdige randen, de omgekeerde volgorde, een wijziging naar 3 mm, vier evenwijdige randen, twee randen met een gedeeld hoekpunt en een stel waarvan één rand na selectie wordt onderbroken. Twee extra gevallen richten een afschuining van 2 en 3 mm eerst vanaf het bovenvlak en daarna vanaf de zijwanden. De volumeverandering is gelijk, de ligging van de aansluitlijnen verschilt. Per breedte moeten de 34 geselecteerde bronranden 36 overgangsvlakken met 72 aansluitlijnen opleveren.

## Doorsnede en volume

Neem langs iedere rand een coördinaat s van 0 tot L. Meet u naar binnen over het boven- of ondervlak en v over de zijwand. De overgang raakt de dragers op (u, v) = (a, 0) en (0, b). De parameter t beschrijft de overgang vanaf de zijwand.

| Doorsnede | u | v | Boogelement | Weggenomen oppervlakte A |
|---|---|---|---|---|
| Afschuining, 0 ≤ t ≤ 1 | at | b(1 − t) | √(a² + b²) dt | ab/2 |
| Afronding, 0 ≤ t ≤ π/2 | r(1 − cos t) | r(1 − sin t) | r dt | r²(1 − π/4) |

Bij afronden geldt a = b = r. De cirkel met middelpunt (r, r) raakt beide assen. Een vrije rand neemt LA weg. Voor iedere waarde van u is het materiaalverlies de hoogte v maal de beschikbare lengte langs s, geïntegreerd over u. Integreer voor het overgangsvlak diezelfde lengte tegen het boogelement. De eerste momenten van s, u en v gedeeld door dit oppervlak geven het zwaartepunt. Bij de beide contacten geven de lengte en het midden van het s-interval direct de lijnmetingen.

De twee haakse bovenranden komen samen in het punt boven A. Ken aan iedere rand de strook u ≤ s ≤ L toe. Dit verdeelt de overlap langs de bissectrice. Als tweede controle geeft integratie per horizontale laag een totale afname van (40 + 24)A min de integraal van de gekwadrateerde strookbreedte. Die correctie is d³/3 bij een gelijke afschuining d en r³(5/3 − π/2) bij afronding.

### Onderbroken rand

Een doorgaande boring met as door (20, 0) en straal R = 4 mm neemt een halve cilinder van het blok weg. De beide resterende stukken van de voorste bovenrand lopen vanaf hun eigen uiteinde tot s = 20 − √(R² − u²). De achterste rand blijft vrij. De beide stukken hebben dezelfde oppervlakte en liggen gespiegeld rond X = 20. De nieuwe gatrand valt buiten de selectie.

Schrijf x = u/a, y = v/b en q = (a/R)². Voor de wortel in de beschikbare lengte gebruikt het orakel de binomiaalreeks van √(1 − qx²) tot en met macht 20 van qx². Omdat q ≤ 1/4 en de absolute coëfficiënten hoogstens 1 zijn, is de weggelaten staart ten hoogste 4⁻²¹/(1 − 1/4), kleiner dan 3,1·10⁻¹³. De fout in de beschikbare lengte door afkappen is daarmee kleiner dan 1,3·10⁻¹² mm.

Voor de kwartcirkel is Iₙ de integraal van xⁿ over t. Integratie van de afgeleide van xⁿ sin t geeft I₀ = π/2 en Iₙ₊₁ = ((2n + 1)Iₙ − 1)/(n + 1). De momenten met gewicht y dt zijn Iₙ − 1/(n + 1), die met gewicht y dx zijn 1/(n + 1) − 2Iₙ₊₁ + Iₙ₊₂. Voor de rechte afschuining zijn deze drie reeksen respectievelijk 1/(n + 1), 1/((n + 1)(n + 2)) en nogmaals de laatste. Zo levert dezelfde berekening alle momenten, ook voor de gekromde grens van de boring.

## Bewijs en grenzen

| Absolute afwijking per meetwaarde | Intact blok | Met onderbreking |
|---|---:|---:|
| Lengte, straal en zwaartepunt per component (mm) | 10⁻⁷ | 10⁻⁶ |
| Oppervlakte (mm²) en eindvolume (mm³) | 10⁻⁷ | 5·10⁻⁴ |
| Beslissing, identiteit, rol en aantal fragmenten | exact | exact |

De controle leest de vastgelegde bron, rol en entiteiten in iedere rand- en dragerverwijzing. Iedere overgang noemt de bewerking en de oorspronkelijke rand. Een enkel overgangsvlak moet een blijvende verwijzing met de juiste eigenaar en versie hebben. Na splitsing moet de oorspronkelijke verwijzing naar het overgangsvlak meerduidig zijn. Dan blijven beide fragmenten onder hun gezamenlijke bron staan, zonder een uniek gekozen vlak. Pas binnen een vastgestelde bron mag de controle voor het vergelijken op X sorteren, en binnen een fragment de twee contacten op Z.

Elke publicatie vereist een ongewijzigde bron, één geldig lichaam, bewaren en heropenen en gelijke vorm- en poortdigests na volledige en incrementele opbouw. Bij n vrije evenwijdige randen heeft het prisma 6 + n vlakken en 12 + 3n randen. Bij een hoek en een onderbreking kunnen snijcurven extra naden geven. Vergelijk voor alle gevallen de topologie, identiteit, beslissingen en herkomst zonder meetwaarden exact over de pools, varianten en platforms. Vergelijk geometrie ook rechtstreeks binnen de vastgelegde grenzen. Binnen een platform moeten de vorm- en poortdigests overeenkomen. Tussen platforms worden de verschillen per opdracht geteld. Voor hercontrole van de onderliggende vormbytes is een nieuwe uitvoering nodig.

Voor beide bewerkingen moeten nulmaat, 50 mm en vervanging door een geometrisch gelijk blok met andere herkomst mislukken. Een ongeldige tweede drager bij afschuinen moet de tweede rand identificeren. Bij een fout die de gehele opdracht raakt mag een specifieke rand ontbreken. De bron en vorige publicatie blijven intact en er is geen gedeeltelijk resultaat. De [runner](run.py) verandert voor negatieve controles kopieën van de echte waarnemingen. Fouten in onder meer de hoekoverlap, dragerkeuze, aansluitingen, fragmenten, herkomst en weigeringen worden in alle pools tegelijk aangebracht. Alleen voor afwijkingen tussen pools verandert de laatste herhaling.

## Herhalen

Gebruik vanuit de hoofdmap een schone commit en nieuwe uitvoerpaden. Bouw per variant de waarnemer en de bewaakte werker met dezelfde TKernel. De veiligheidsgrens is 180 seconden per proces. Gebruik op Linux de gewone variant zonder `.exe` met `libTKernel.so` bereikbaar via `LD_LIBRARY_PATH` of `OCCT_LIB`.

```powershell
$check = 'contracts/featurelaag1/multi-edge/run.py'
$observer = 'product/target/release/examples/opus-multi-edge.exe'
python -B contracts/featurelaag1/multi-edge/oracle.py
python -B $check .cache/edge-worker-r1.json --observer $observer --require-local
# Bouw voor de volgende opname de gewone variant.
python -B $check .cache/edge-stock-r1.json --observer $observer --compare .cache/edge-worker-r1.json
python -B $check .cache/edge-stock-r1.json --replay --compare .cache/edge-worker-r1.json
python -B $check .cache/edge-stock-r1.json --replay --compare-platform .cache/edge-linux-r1.json
```

De volledige reeks gebruikt 1, 2, 4, 8, 8, 4, 2 en 1 werkers. Met `--ci-smoke` draait externe CI op 1, 2, 2 en 1 werkers. Alleen volledige reeksen tellen voor de vergelijking tussen varianten en platforms.
