# Lossing vanaf een vaste rand of een vast vlak

Dit contract toetst het [gedrag van stap 2](../../../docs/featurelaag-1.md#lossing) en de [acceptatiecriteria](../../../bench/audit/criteria/m55-draft.md) van `opus.draft` versie 1 in [OPW2](../../../docs/OPW2.md). Eén bewaakt werkproces maakt de bronextrusie en voert de geregistreerde bewerking uit. De documentproeven toetsen apart de voorvertoning, vaste verwijzingen, opslag, Nederlandstalige weigering en publicatie.

## Geometrie en ontwerpintentie

De profielpunten volgen elkaar tegen de klok in op het XY-vlak. Het eerste segment A→B hoort bij de wand `side0`, de onderrand `bottom-edge0` en de bovenrand `top-edge0`. De [proef](run.py) koppelt die namen aan de extrusie via haar topologie en controleert ze bovendien op geometrische identiteit. Alleen de vormlokale indices en oriëntaties gaan in de selectie naar het werkproces.

| Invoer | Onafhankelijke verwachting |
|---|---|
| [Voorkant, vaste onderrand](cases/inside.json) | Een hoek van +2° op 40 × 24 × 10 mm verschuift de bovenrand over 10 tan(2°) ≈ 0,349207695 mm naar binnen. Het wigvolume is 40 × 10 × 10 tan(2°) / 2. Het lichaam houdt circa 9.530,158461 mm³ materiaal over. |
| [Neutraal ondervlak](cases/plane.json) en [geschaalde trekrichting](cases/scaled.json) | Dezelfde vorm en dezelfde neutrale doorsnede als bij de vaste onderrand. |
| [Negatieve hoek](cases/outside.json) en [omgekeerde trekrichting](cases/reverse-pull.json) | De beweging keert om, zodat hetzelfde wigvolume wordt toegevoegd. |
| [Neutraal bovenvlak](cases/reverse.json) en [vaste bovenrand](cases/reverse-edge.json) | Bij trekken langs −Z blijft de bovenkant op zijn plaats en kantelt de onderkant naar binnen. |
| [Twee aangrenzende wanden](cases/adjacent.json) | Ook bij [omgekeerde selectie](cases/adjacent-reversed.json) moeten topologie met historie en B-rep-hash identiek zijn. |
| [Horizontale as](cases/horizontal.json), [driehoek](cases/triangle.json) en [parallellogram](cases/oblique.json) | De verplaatsing volgt de oorspronkelijke normaal aan de hand van de getekende afstand langs de trekrichting. |

Het [analytische orakel](oracle.py) werkt met de begrenzende halfruimten van het prisma. Een geselecteerde wand met eenheidsnormaal n en vlakvergelijking n·x = c krijgt bij afstand h langs de eenheidstrekrichting vanaf de neutrale doorsnede de vergelijking n·x = c − h tan(α). De overige steunvlakken blijven liggen. Per hoekpunt lost het orakel drie vlakvergelijkingen op. Een controle tegen alle halfruimten sluit doorgeschoten hoekpunten uit. Oppervlakten en zwaartepunten komen uit een driehoeksverdeling van de vlakomtrekken. De som van de getekende piramidevolumes geeft het materiaalvolume. Deze afleiding gebruikt geen CAD-bibliotheek.

De proef toetst geldigheid en volume van het ene lichaam, aantallen, alle vlakoppervlakten, zwaartepunten, vlakliggingen, uitwendige normaalrichtingen en alle randlengten en randmiddelpunten. Elk bronvlak en elke bronrand moet in de historie precies bij het analytisch bepaalde resultaat uitkomen. Voor alle randen in de neutrale doorsnede moet de ligging behouden blijven. Per gekozen wand meet de proef de verplaatsing van de vaste en de verste evenwijdige rand langs de oorspronkelijke normaal. Dezelfde afstanden moeten ook volgen uit het snijpunt met het gekantelde vlak. De absolute toleranties zijn 10⁻⁷ voor mm, mm² en mm³ en 10⁻¹⁰ voor normaalcomponenten. Identiteit, aantallen en codes zijn exact.

## Weigeringen en beperkingen

De set omvat 18 vormgevallen en 27 weigeringen. Voorbeelden zijn lege, herhaalde of ongeldige selecties, een onbruikbare neutrale drager, een onbepaalde as, een verkeerd schema of eigenaar, ontbrekende bron en instortende wanden. De versie weigert hoeken van hoogstens 10⁻⁴ rad in absolute waarde en hoeken vanaf 90° in absolute waarde. De [kleine hoek van 0,1°](cases/small.json) moet wel een aantoonbare kanteling opleveren. De werker meldt bij weigering `Invalid` en laat geen bruikbaar resultaat achter. De geometrie en B-rep-hash van de bron moeten bij succes én weigering behouden blijven.

De proef brengt zeven geïsoleerde fouten aan in het geval met de vaste onderrand. Ze treffen volume, vlakpositie, normaal, neutrale rand, vlakhistorie, bronbinding en randhistorie. Deze reeks is gericht op convexe prisma’s, vlakke wanden en behoud van de topologie. Hieruit volgt geen slagingspercentage voor willekeurige STEP-onderdelen of gekromde vlakken.

## Herhalen

Gebruik de projectmap met de vereiste OCCT-bibliotheken beschikbaar. Een nieuwe opname verlangt een schone werkboom en een nieuw uitvoerpad. De laatste opdracht controleert de opgeslagen antwoorden zonder het werkproces.

```powershell
python -B contracts/featurelaag1/draft/oracle.py
python -B contracts/featurelaag1/draft/run.py product/target/release/opus-kernel-worker.exe --out .cache/draft-contract-r1.json
python -B contracts/featurelaag1/draft/run.py --replay .cache/draft-contract-r1.json
```
