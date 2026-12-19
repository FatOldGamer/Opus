# Offset van een gesloten lichaam

De proef voert [offset volgens stap 2](../../../docs/featurelaag-1.md#offset) uit via de registratie van `opus.offset` versie 1 in [OPW2](../../../docs/OPW2.md). Eén bewaakt werkproces maakt de bronextrusie en ontvangt een getekende afstand in millimeters en een keuze voor de overgang. Het [analytische orakel](oracle.py) leidt alle verwachte geometrie af uit de bronpunten en de invoer. De [acceptatiecriteria](../../../bench/audit/criteria/m55-offset.md) omvatten daarnaast afzonderlijke proeven met documenten, publicatie en procesverlies.

## Vorm en afstand

| Geval | Verwachting |
|---|---|
| [Rond, +1 mm](cases/round.json) | Een blok van 40 × 24 × 10 mm groeit naar 42 × 26 × 12 mm. Het volume wordt 13.036,66664657 mm³. Alle zes vlakke zijden schuiven 1 mm naar buiten. Twaalf kwartcilinders en acht bolachtsten hebben straal 1 mm. |
| [Scherp, +1 mm](cases/sharp.json) | De omhulling is gelijk aan die met ronde overgangen. Het volume wordt 13.104 mm³. |
| [Scherp, −1 mm](cases/inside.json) en [rond, −1 mm](cases/inside-round.json) | In beide gevallen begrenzen zes ingeschoven vlakken het resterende convexe blok van 38 × 22 × 8 mm en 6.688 mm³. |
| [Gedraaid blok](cases/round-rotated.json), [verplaatst blok](cases/round-translated.json), [kubus](cases/round-cube.json) en [dunne plaat](cases/round-thin.json) | Controle van plaats, straal, cilinderrichting en herkomst bij andere maten, posities, symmetrie en assen. |
| [Driehoekig prisma naar buiten](cases/sharp-triangle.json) en [naar binnen](cases/inside-triangle.json) | De schuine zijde verschuift langs haar eenheidsnormaal, met snijpunten op beide andere begrenzingen. |

Voor het vlak n·x = c met uitwendige eenheidsnormaal n wordt de nieuwe vergelijking n·x = c + d. Bij scherpe overgangen snijdt het orakel telkens drie vlakken en controleert het alle begrenzingen. Een driehoeksverdeling levert de vlakoppervlakten en zwaartepunten. De som van getekende piramidevolumes geeft het volume. Bij blokken meet de proef de drie afstanden tussen tegenoverliggende vlakken in de lokale assen van het blok. Per vlak meet ze de getekende afstand langs de oorspronkelijke normaal.

Bij een positieve ronde offset van een rechthoekig blok bestaat het extra materiaal uit zes lagen, twaalf kwartcilinders en acht bolachtsten. Met bronoppervlak A en totale bronrandlengte L is de toename A·d + π·L·d²/4 + 4π·d³/3. Het zwaartepunt van een kwartcilindermantel ligt vanaf het randmidden 2d/π in beide normaalrichtingen. Bij een bolachtste ligt het oppervlaktezwaartepunt vanaf het hoekpunt d/2 langs elk van de drie normalen. De proef toetst alle 26 vlakken, 24 rechte raaklijnen en 24 kwartcirkels op maat en plaats. Nulranden op bolpolen tellen afzonderlijk als parametrisatie. Een cilindras mag beide richtingen hebben. De uitwendige oriëntatie blijkt uit het teken van de straal.

## Herkomst en foutdetectie

De [toets](run.py) koppelt bronvlakken, randen en hoekpunten via hun gemeten geometrie aan het orakel. Elk vlak en iedere scherp gebleven rand heeft precies één gewijzigde opvolger. Elke afgeronde rand verdwijnt en genereert het bijbehorende cilindervlak. Elk vervangen hoekpunt genereert het bijbehorende bolvlak. De proef controleert daarbij dat een verdwenen rand geen verwijzing naar een raakrand krijgt. De absolute toleranties zijn 10⁻⁷ voor mm, mm² en mm³ en 10⁻¹⁰ voor richtingscomponenten. Identiteit, aantallen en status zijn exact.

De set bevat twaalf vormgevallen en zestien weigeringen. De weigeringen omvatten nulafstand, een afstand onder de meetresolutie, instorting, ongeldige overgang, ontbrekende of extra argumenten, verkeerde schema-eenheid, eigenaar, versie en ontbrekende ouder. Bij weigering meldt het werkproces `Invalid` en is het resultaat ontoegankelijk. Bij alle gevallen moeten de meetgegevens en B-rep-hash van de bron gelijk blijven. De proef wijzigt twaalf keer afzonderlijk een waarneming van het ronde blok en eist dat elke fout wordt ontdekt. De dekking betreft convexe prisma’s en ronde buitenovergangen op rechthoekige blokken.

## Herhalen

Kies voor iedere nieuwe opname een vrij uitvoerpad. De opname vereist een schone werkboom en een beschikbaar werkproces met de juiste OCCT-bibliotheken. De laatste opdracht controleert de opgeslagen antwoorden zonder het werkproces.

```powershell
python -B contracts/featurelaag1/offset/oracle.py
python -B contracts/featurelaag1/offset/run.py product/target/release/opus-kernel-worker.exe --out .cache/offset-contract-r1.json
python -B contracts/featurelaag1/offset/run.py --replay .cache/offset-contract-r1.json
```
