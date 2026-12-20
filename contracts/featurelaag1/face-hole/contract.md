# Gaten op een gekozen vlak

Dit contract toetst de [booropdracht](../../../docs/featurelaag-1.md#gat-op-een-gekozen-vlak) op een vlakke wand en op een cilindermantel, met een gekozen insteekpunt en lokale binnenwaartse normaal. Een blijvende verwijzing naar de wand of de vlakke bodem volgt de combinatie van bewerking, middelpunt en rol, ook bij het omwisselen en verplaatsen van punten. De orakels werken onafhankelijk van productcode en OCCT. De [criteria](../../../bench/audit/criteria/m55-face-hole.md) omvatten ook afzonderlijke producttests, de procesgrens en de prestatieproef.

## Gegevens en werkwijze

Gebruik de vooraf vastgelegde [invoer](../../../bench/audit/proposals/m55-face-hole/cases.json) en [verwachtingen](../../../bench/audit/proposals/m55-face-hole/expected.json). De [afleiding](../../../bench/audit/proposals/m55-face-hole/README.md) beschrijft de binomiaalreeks en de afzonderlijke kwadratuur. De [runner](run.py) controleert de verzegelde bestandsbytes en herleidt de verwachtingen opnieuw. De [waarnemer](../../../product/cli/examples/opus-face-hole.rs) ontvangt alleen de invoer, aangevuld met `widths`, de reeks aantallen werkers.

Het blok van 40 × 24 × 20 mm heeft zes mogelijke intreevlakken. De as van Ø20 × 40 mm is gericht langs +Z. De booropdracht bevat per punt een identiteit en wereldcoördinaten. Bij doorboren ligt het eindpunt op de overzijde langs de booras. Een blinde diepte geldt vanaf het intreepunt op de as. De radiale boring snijdt aan weerszijden van het intreepunt minder materiaal dan een boring met dezelfde maten op een vlakke wand. Zo is de afname bij Ø4 en 5 mm diep ongeveer 62,20035 mm³ op de as en 62,83185 mm³ op het blok.

Iedere proef omvat 27 opdrachten. Daarvan behoren er 21 te publiceren, samen 26 gaten. Behandel `two-front`, `two-front-reordered` en `two-front-moved` als één reeks met blijvende verwijzingen. Het tweede punt b gaat van (28, 0, 14) naar (29, 0, 11) mm. De twee wanden en twee bodems moeten hun eigen identiteit behouden, ook al zijn hun oppervlakten per rol gelijk. De zes weigeringen omvatten een verdwenen drager en een ongeldige tweede intrede die de gehele opdracht moet blokkeren.

## Meetvelden

De uitvoer bevat per breedte het werkelijke aantal werkers, de allocatorvariant en een tabel met één waarneming per opdracht. Eis een ongewijzigde bron. Bij weigering zijn een foutcode, behoud van de vorige publicatie en een lege resultatentabel voor de gaten vereist. Vergelijk codes per overeenkomstige opdracht. De verwachte status volgt uit het orakel.

Bij publicatie zijn geldigheid, heropenen en overeenstemming tussen volledige en incrementele opbouw vereist. Controleer de materiaalafname per gat en het eindvolume. Meet van ieder opgelost vlak het oppervlak en het zwaartepunt. Bij een vlakke intrede ligt het wandzwaartepunt halverwege op de booras. Bij een radiale boring volgt uit de symmetrie dat het zwaartepunt op de as ligt, tussen intrede en einde. Een blinde bodem ligt met zijn zwaartepunt op het eindpunt. Een doorgaand gat heeft geen bodem. Ieder vlak heeft een eigen opgeloste verwijzing en de voorgeschreven identiteit. De concrete serialisatie van de verwijzing blijft vrij.

| Veld | Vlak | Cilindermantel |
|---|---:|---:|
| Intrede, einde, zwaartepunten per component (mm) | 10⁻⁷ | 10⁻⁶ |
| Richtingscomponent | 10⁻¹⁰ | 10⁻¹⁰ |
| Oppervlak (mm²) en volume (mm³) | 10⁻⁷ | 5·10⁻⁴ |
| Status, identiteit, rol en behoud van bron en revisie | exact | exact |

De grenzen zijn absoluut. Volledige en incrementele vorm- en poortdigests moeten onderling gelijk zijn. Controleer per overeenkomstige opdracht de digests, verwijzingen en aantallen vlakken en randen bij iedere breedte en op Windows bij beide TKernel-varianten. Tussen Windows en Linux gelden dezelfde numerieke grenzen met gelijke beslissingen, verwijzingen en topologie inclusief de digest van de herkomst zonder meetwaarden. Noteer afwijkende B-rep- en poortdigests afzonderlijk. De ruwe bestandshashes en de controles op de digests kunnen achteraf opnieuw worden gecontroleerd. De onderliggende vormbytes zijn alleen tijdens uitvoering beschikbaar.

De negatieve controles wijzigen per proef een kopie van de werkelijke waarnemingen. Fouten in de geometrie of de identiteit worden op alle breedtes tegelijk aangebracht zodat de vergelijking tussen werkers ze niet kan verraden. De afzonderlijke controles op de pool veranderen alleen de laatste herhaling. Voorbeelden zijn de vlakke formule toegepast op een radiale boring, verwisselde wanden met gelijke oppervlakte, een onterechte bodem bij doorboren en een gedeeltelijke publicatie na weigering.

## Herhalen

Werk vanuit de hoofdmap met een schone commit en nieuwe uitvoerpaden. Bouw per variant de waarnemer en de bewaakte werker met dezelfde TKernel. De veiligheidsgrens is 180 seconden per proces. Gebruik op Linux de gewone variant zonder `.exe` met `libTKernel.so` bereikbaar via `LD_LIBRARY_PATH` of `OCCT_LIB`.

```powershell
$check = 'contracts/featurelaag1/face-hole/run.py'
$observer = 'product/target/release/examples/opus-face-hole.exe'
python -B $check .cache/bore-worker-r1.json --observer $observer --require-local
# Bouw vóór de volgende opname de gewone variant.
python -B $check .cache/bore-stock-r1.json --observer $observer --compare .cache/bore-worker-r1.json
python -B $check .cache/bore-stock-r1.json --replay --compare .cache/bore-worker-r1.json
python -B $check .cache/bore-stock-r1.json --replay --compare-platform .cache/bore-linux-r1.json
```

De volledige reeks gebruikt 1, 2, 4, 8, 8, 4, 2 en 1 werkers. De optie `--ci-smoke` beperkt de externe CI tot 1, 2, 2 en 1 werkers. Alleen volledige reeksen komen in aanmerking voor de vergelijkingen tussen varianten en platforms.
