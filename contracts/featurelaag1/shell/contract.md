# Uithollen met scherpe aansluitingen

Dit contract toetst het [gedrag van stap 2](../../../docs/featurelaag-1.md#uithollen) en de [criteria voor stap 4](../../../bench/audit/criteria/m55-shell.md). Het gebruikt de [geregistreerde werker](../../../docs/OPW2.md) met `opus.shell` versie 1. De documenteigenaar bewaart de blijvende selectie. Deze proef begint op de werkprocesgrens met het werkelijk geëxtrudeerde lichaam. De controles van de documentrevisie, de bronidentiteit en de Nederlandstalige weigering lopen afzonderlijk.

## Geometrie

Elke invoer bevat het profiel en de hoogte van de extrusie, de openingsvlakken, de wanddikte in mm en de richting. De waarde van `outward` is 0 voor een wand aan de binnenkant en 1 voor een wand aan de buitenkant. De zijvlakken volgen de segmenten van de gegeven omloop vanaf `side0`. De [proef](run.py) controleert de uitgekozen leden van de extrusie op hun geometrische identiteit. Alleen het lokale nummer en de oriëntatie van ieder geselecteerd vlak gaan in de opdracht naar de werker.

| Geval | Verwachting |
|---|---|
| [40 × 24 × 10 mm, bovenvlak open](cases/inside.json) | Dikte 2 mm naar binnen geeft een holte van 36 × 20 × 8 mm. Er blijft 9.600 − 5.760 = 3.840 mm³ over. |
| [Hetzelfde blok naar buiten](cases/outside.json) | De buitenmaten zijn 44 × 28 × 12 mm. De materiaalinhoud is 5.184 mm³. |
| [Boven en vóór open](cases/adjacent.json) | De uitsparing is 36 × 22 × 8 mm, het materiaal 3.264 mm³. Twee gedeelten van de oorspronkelijke gemeenschappelijke rand blijven als begrenzing van de twee randen rond de openingen. |
| [Boven en onder open](cases/tube.json) | Bij dikte 3 mm is de uitsparing doorlopend. De [omgekeerde selectie](cases/tube-reversed.json) moet dezelfde B-rep-hash en identieke topologie met historie opleveren. |
| [Driehoek](cases/triangle.json) en [parallellogram](cases/oblique.json) | Ook de schuine wanden hebben de gevraagde loodrechte dikte. |

Het [onafhankelijke orakel](oracle.py) verschuift de steunlijnen van de behouden zijden in het profielvlak en snijdt telkens twee aangrenzende lijnen. Het verschuift de twee eindvlakken volgens dezelfde getekende afstand. Een opening houdt haar oorspronkelijke steunvlak. Het volume volgt uit het verschil tussen de twee prismavolumes. De oppervlakten en zwaartepunten van de randen rond de openingen volgen uit het verschil van oppervlakten en eerste momenten van de twee doorsneden. Voor gedeelde openingen vervalt het gemeenschappelijke deel van de overlappende rand.

De proef toetst één geldig lichaam, volume, aantallen, alle vlakoppervlakten, zwaartepunten, vlakliggingen, uitwendige normaalrichtingen en alle randlengten en randzwaartepunten. De dikte wordt afzonderlijk gemeten als loodrechte afstand tussen de vlakken van elk wandpaar. Bij een rechthoekige holte meet de proef ook de drie afstanden tussen tegenoverliggende binnenvlakken of de steunvlakken van de openingen. Geopende vlakken moeten verwijderd zijn. Een behouden vlak moet zijn eigen identiteit behouden en naar het juiste gegenereerde offsetvlak wijzen. De absolute toleranties zijn 10⁻⁷ mm, mm² en mm³ en 10⁻¹⁰ voor normaalcomponenten. Aantallen, identiteit en codes zijn exact.

## Fouten en grenzen

De 17 vormgevallen en 19 weigeringen toetsen onder meer lege en dubbele selecties, een rand als opening, foutieve eigenaar, versie, schema en richting, een ontbrekende ouder, niet-positieve dikte, instorting en overmaat. Bij weigering verwacht de proef `Invalid` zonder bruikbaar resultaat. Het oorspronkelijke lichaam moet dezelfde B-rep-hash en maten houden bij succes en weigering. De proef brengt zeven geïsoleerde fouten aan in het gemeten voorbeeld met open bovenvlak. Ze betreffen volume, vlakpositie, oriëntatie, een opnieuw gebonden opening, verkeerde historie, verkeerde bronselectie en een randlengte.

De analytische afleiding is bedoeld voor de opgenomen convexe prisma’s met vlakke zijden. Het contract geeft geen slagingspercentage voor willekeurige STEP-onderdelen of gekromde vlakken.

## Herhalen

Gebruik de projectmap met de vereiste OCCT-bibliotheken beschikbaar. Een nieuwe opname verlangt een schone werkboom en een nieuw uitvoerpad. De laatste opdracht controleert de opgeslagen antwoorden zonder de werker.

```powershell
python -B contracts/featurelaag1/shell/oracle.py
python -B contracts/featurelaag1/shell/run.py product/target/release/opus-kernel-worker.exe --out .cache/shell-contract-r1.json
python -B contracts/featurelaag1/shell/run.py --replay .cache/shell-contract-r1.json
```
