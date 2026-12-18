# Spiegeling van één lichaam · D4, D5 en ADR-012

De geregistreerde bewerking `opus.mirror-body` versie 1 spiegelt een lichaam in een vlak door (x, y, z) met normaal (nx, ny, nz), waarbij keep=1 ook het origineel behoudt als afzonderlijk lichaam. Het [analytisch orakel](oracle.py) bepaalt het verwachte volume, de gaten, de oppervlaktes, zwaartepunten en uitwendige normalen uit de opgegeven rechthoek en cilinders en de formule p′ = p − 2n((p − p₀)·n)/(n·n), voor richtingen met p₀ = 0. Het [OPW2-profiel](../../../docs/OPW2.md) levert per oorspronkelijk vlak en per rand één gewijzigd beeld of, bij behoud, het bestaande element en één gegenereerde kopie. De [controle](run.py) toetst de randlengten en de spiegelrelatie tussen de gemeten randzwaartepunten, inclusief de vrij gekozen ligging van cilindernaden, en vereist exacte aantallen en codes, met absolute toleranties per veld in [de verwachtingen](expected/). Bij ontbrekende of onbekende bron, nulnormaal of een keep-waarde buiten {0, 1} moet de werker `Invalid` melden, het resultaat onbereikbaar houden en de oorspronkelijke B-rep ongewijzigd laten.

## Herhalen

Voer de controle uit op een schone commit met een nieuw uitvoerpad en de bijbehorende OCCT-runtime op PATH. Het afzonderlijke contract verandert de 67 bestaande opdrachten niet.

```powershell
python -B contracts/featurelaag1/mirror/oracle.py
python -B contracts/featurelaag1/mirror/run.py product/target/release/opus-kernel-worker.exe --out .cache/mirror-r1.json
python -B contracts/featurelaag1/mirror/run.py --replay .cache/mirror-r1.json
```

`cases` beschrijft de maten in mm en de gaten als volledige doorboringen. Elke rij van `faces` of `image_faces` bestaat uit oppervlakte in mm², zwaartepunt in mm en een uitwendige eenheidsnormaal bij een plat vlak of null bij een cilinder. De volgorde in beide lijsten koppelt bron en spiegelbeeld. De bewegingsrichting van een cilinder wordt ook getoetst via de randen. Alleen verticale doorboringen komen voor in de XY-gatenlijst.

De hercontrole gebruikt het transcript van de antwoorden, inclusief de topologie en de hashes van de B-reps en van elke aanvraag. De bron-ID en het volgnummer zijn lokaal in de werker. De weigeringen worden onderscheiden door hun invoer. Vier afzonderlijke foutinjecties wijzigen het teken van de inhoud, de X-positie van een gat, de normaal van een vlak en de binding van twee vlakken. Alle vier moeten worden ontdekt.
