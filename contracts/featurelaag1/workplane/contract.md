# Werkvlak op een vlakke drager

Dit ontwerpcontract borgt het [werkvlak uit stap 2](../../../docs/featurelaag-1.md#werkvlak) en de lokale maten van een afhankelijke schets (D4, D5 en D7). De ontwerper kiest een vlak, een nulpunt, de richting van X, een getekende afstand en de positieve richting van de normaal. Bewaar de oorspronkelijke expressie en de identiteit van het gekozen vlak zoals bij [C06](../../C06/contract.md). Het [analytische orakel](oracle.py) leidt de verwachtingen uitsluitend uit de zes vlakvergelijkingen van een blok en een lokale rechthoek af.

## Invoer en handelingen

Maak van A = (0, 0), B = (breedte, 0), C = (breedte, diepte) en D = (0, diepte) door extrusie langs +Z een blok met de opgegeven `source.id`. De beginmaten zijn 40 × 24 × 20 mm. Leg één keer de identiteit van het vlak `plane.face` op de oorspronkelijke extrusie vast. Gebruik diezelfde verwijzing bij elke volgende toestand, ook na heropenen. Zoek de drager nooit opnieuw op naam of positie.

Projecteer `datum_mm` loodrecht op de drager. De positieve richting is de uitwendige normaal, omgekeerd bij `reverse`. Verplaats het geprojecteerde punt over de getekende afstand `distance` langs die positieve richting. De projectie van `x_direction` op de drager bepaalt de lokale +X-as. Draai die as in het vlak 90° om de gekozen positieve normaal voor de lokale +Y-as. Omkeren behoudt de X-as en keert de Y-as en normaal om. Een negatieve maat heeft het omgekeerde effect van een positieve.

Maak de schets in lokale mm met vaste punten p = (0, 0), q = (6, 0), r = (6, 4), s = (0, 4). Controleer de wereldpunten volgens deze volgorde en projecteer die terug naar het werkvlak. Maak voor de maatcontrole een **afzonderlijk** proefprisma van 2 mm in de positieve normaalrichting. Controleer het volume van 48 mm³ en het zwaartepunt van het eindvlak, lokaal (3, 2, 2). Het werkvlak zelf voegt geen materiaal toe. De bron moet per toestand vóór en na plaatsing dezelfde vorm en verwijzingen houden.

Iedere reeks begint met het opgegeven blok en doorloopt de wijzigingen in `edits` op volgorde. De acht gewone reeksen wijzigen eerst het blok naar 46 × 28 × 26 mm en vervolgens parameter D naar 4 mm. De X-, Y- en Z-coördinaten van de drie positieve steunvlakken verschuiven dan. De drie vlakken op coördinaat nul blijven liggen. Het oorspronkelijke volume bedraagt 19.200 mm³ en na de maatwijziging 33.488 mm³.

## Analytische verwachtingen

Het orakel gebruikt exacte breuken voor de lengte en de richtingcosinussen. Bij een vlak loodrecht op X blijven alleen de Y- en Z-component van de voorgestelde richting over. Voor de overige vlakken wisselen de coördinaten cyclisch. De afstanden volgen uit de ingevoerde getallen met eenheden en de drie expliciete formules `D`, `D/2` en `-D/2`. Het orakel gebruikt geen productcode, gemeten coördinaten of OCCT.

| Reeks | Oorsprong bij aanvang (mm) | Positieve normaal | Zwaartepunt van het proefprisma-eindvlak (mm) |
|---|---|---|---|
| [Boven, −3 mm](cases/top-minus.json) | (2, 3, 17) | +Z | (5, 5, 19) |
| [Boven, omgekeerd en schuin](cases/top-reverse.json) | (2, 3, 17) | −Z | (5,4 · 4,2 · 15) |
| [Boven, 0 mm](cases/top-zero.json) | (2, 3, 20) | +Z | (0, 6, 22) |
| [Onder, 0,5 cm](cases/bottom.json) | (2, 3, −5) | −Z | (5, 1, −7) |
| [Voor](cases/front.json) | (2, −3, 7) | −Y | (3,2 · −5 · 10,4) |
| [Rechts](cases/right.json) | (43, 3, 7) | +X | (45, 6, 9) |
| [Achter, omgekeerd](cases/back.json) | (2, 27, 7) | −Y | (0, 25, 10) |
| [Links](cases/left.json) | (3, 3, 7) | −X | (1, 5, 10) |

Bij [boven, −3 mm](expected/top-minus.json) ligt het werkvlak achtereenvolgens op Z = 17, 23 en 24 mm. De reeks met omgekeerde normaal begint op dezelfde plek met een andere lokale oriëntatie. Een controle van alleen het nulpunt zou die twee gevallen niet onderscheiden.

## Weigeringen en vergelijking

| Geval | Vereiste status |
|---|---|
| [Richting langs de normaal](cases/axis-parallel.json) | `InvalidFrame` |
| [Nulvector](cases/axis-zero.json) | `InvalidFrame` |
| [Hoek als lengte](cases/wrong-unit.json) | `InvalidDimension` |
| [Oorspronkelijk blok verwijderd](cases/removed.json) | Eerst `ok`, daarna `Missing` |
| [Zelfde vorm en andere bron-ID](cases/replaced.json) | Eerst `ok`, daarna `ProvenanceChanged` |

Na een weigering is er geen nieuw werkvlak, geen nieuwe afhankelijke schets en geen nieuw proefprisma. De laatst gepubliceerde revisie blijft intact. De dertien gevallen hebben samen 31 verwachte toestanden, waarvan 26 met geometrie en vijf weigeringen. Deze aantallen beschrijven de invoer. Ze zijn geen meetresultaten.

Vergelijk per veld met de absolute tolerantie in elk verwachtingsbestand. Gebruik 10⁻⁷ mm voor punten, 10⁻⁷ mm³ voor volumes en 10⁻¹⁰ voor richtingscomponenten. Status, vorm van de gegevens, volgorde en identiteit zijn exact. Vergelijk bij 1, 2, 4 en 8 werkers ook de werkelijke B-rep- en poortdigests per overeenkomstige toestand. Controleer de weigeringen afzonderlijk en rapporteer iedere afwijking.

## Herleiden

Voer `python -B oracle.py` in deze map uit om alle vastgelegde invoer en verwachtingen opnieuw af te leiden en te vergelijken. Alleen in een lege mapstructuur maakt `python -B oracle.py --write` beide sets aan. Leg eventuele wijzigingen van de uitgangspunten afzonderlijk vast.

De [runner](run.py) voert de waarnemer eenmaal per bibliotheek uit met de reeks 1, 2, 4, 8, 8, 4, 2, 1. De veiligheidsgrens is 180 seconden per proces. Hij vergelijkt op iedere breedte alle gevallen met het orakel en de digests van de eerste reeks op één werker. Hij verandert tien keer één waarneming in een kopie en controleert of de fout wordt herkend. Bij vergelijking met de andere bibliotheek controleert hij eerst de volledige eerdere opname opnieuw. Een hercontrole gebruikt de opgeslagen digests van de B-rep en de poorten. Voor de bytes zelf blijft de waarnemer verantwoordelijk.

Gebruik in de hoofdmap een schone commit en twee nieuwe uitvoerpaden. Bouw vóór de eerste opdracht de versie met een eigen allocatorobject per werker. Bouw vóór de tweede de gewone versie. Onder Linux vervalt de extensie `.exe` en moet de gebruikte `libTKernel.so` vindbaar zijn via `LD_LIBRARY_PATH` of `OCCT_LIB`. De laatste opdracht controleert de beide opnamen zonder de waarnemer te starten.

```powershell
python -B contracts/featurelaag1/workplane/run.py .cache/plane-worker-r1.json --observer product/target/release/examples/opus-workplane.exe --require-local
python -B contracts/featurelaag1/workplane/run.py .cache/plane-stock-r1.json --observer product/target/release/examples/opus-workplane.exe --compare .cache/plane-worker-r1.json
python -B contracts/featurelaag1/workplane/run.py .cache/plane-stock-r1.json --replay --compare .cache/plane-worker-r1.json
```

De afzonderlijke CI-controle op gedeelde machines draait met `--ci-smoke` op 1, 2, 2 en 1 werkers. Alle gevallen en foutinjecties blijven aanwezig. De opname bewaart deze breedtes en kan alleen onder hetzelfde profiel worden herlezen. De acht lokale poolconfiguraties op Windows en Linux en de vergelijking van beide Windows-bibliotheken blijven de volledige toets.
