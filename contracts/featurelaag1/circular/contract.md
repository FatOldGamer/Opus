# Cirkelvormig patroon van een lichaam · D4, D5 en ADR-012

De werker registreert `opus.circular-pattern` versie 1 met een punt `(x, y, z)` in mm, de dimensieloze asrichting `(dx, dy, dz)`, de getekende staphoek `angle` in graden en het gehele aantal `count` van 2 tot en met 1.024 inclusief de bron. Het [analytisch orakel](oracle.py) draait de oorspronkelijke punten en richtingen op positie i volgens de formule van Rodrigues over i maal de staphoek met de rechterhandregel om de genormaliseerde as. De [controle](run.py) koppelt alle vlakken en randen aan hun bron, toetst de uitwendige oriëntatie en verifieert de volgorde van de kopieën in de [OPW2-historie](../../../docs/OPW2.md). Een ongeldige invoer of samenvallende kopie mag geen resultaat achterlaten en geen bron wijzigen.

## Bereik

De [criteria](../../../bench/audit/criteria/m55-circular.md) gelden voor de hele invoervorm. De elf vormgevallen bestrijken onder meer positieve en negatieve hoeken, een omgekeerde as, een geschaalde asrichting, een extra omwenteling van 360° per stap, horizontale en scheve assen en een genest patroon om twee verschillende assen. In [z90](cases/z90.json) draait een plaat met één excentrisch gat om de as door (−11; 1,5; −5) mm in de richting +Z. De verwachte XY-middelpunten van de vier gaten liggen op (3; 1,5), (−11; 15,5), (−25; 1,5) en (−11; −12,5) mm, telkens op straal 14 mm. Het zijn vier losse exemplaren van het geboorde lichaam.

De dertien weigeringen omvatten ontbrekende of onbekende bron, verkeerde versie, nulrichting, ongeldige aantallen, nulhoek en een volledige omwenteling. Bij 5 posities en een stap van 90° moet de opdracht op positie 4 mislukken. Bij 4 posities en −120° gebeurt dat op positie 3. Het geneste geval `coincidence` plaatst eerst twee platen op 0° en 180°. Bij de tweede opdracht met stap 90° valt positie 2 samen met een eerder lichaam. De werker moet `CopyFailed(2)` melden en het eerste patroon bereikbaar houden.

Het orakel vergelijkt alle acht hoekpunten van de rechthoekige plaat en de paren eindcirkels van alle doorboringen. Daarmee onderscheidt het bij een draai van 180° een plaat met een centraal gat (`symmetric`, weigering op positie 1) van een plaat met een excentrisch gat (`overlap`, beide volumes tellen mee). Dit is een toets voor deze invoervormen.

## Geometrie en historie

Absolute toleranties bedragen 10⁻⁷ mm, mm² en mm³ en 10⁻¹⁰ per normaalcomponent. Status, aantallen en herkomst zijn exact. De verwachting bevat per positie een rotatiematrix en de eindpunten van de boorassen. In de XY-gatenlijst komen alleen verticale boringen voor. De controle gebruikt bij elke asrichting ook het oppervlak en zwaartepunt van de boorwand en de ligging van beide cirkelranden in drie dimensies. De naad van een boring mag op elke beschrijvende lijn van de cilinder liggen. Na controle van de bron wordt haar feitelijke naadpositie samen met de andere randen analytisch gedraaid.

De tellingen `face_links` en `edge_links` omvatten de behouden en gegenereerde elementen van de elf geaccepteerde eindresultaten. De tussenvormen in `nested` en `coincidence` worden afzonderlijk gecontroleerd. De proef `z90` injecteert zes fouten in afzonderlijke kopieën van een correcte waarneming. Ze verandert achtereenvolgens het teken van de inhoud, de ligging van een gat, de normaal van een vlak, de koppeling van twee vlakken, de volgorde van twee randkopieën en het aantal gegenereerde vlakken. Elke fout moet afzonderlijk worden ontdekt.

## Herhalen

Voer de opdrachten uit vanaf de projectmap met de OCCT-bibliotheken beschikbaar. De werkboom moet schoon zijn voor een nieuwe meting. Gebruik een nieuw uitvoerpad. De laatste opdracht controleert de opgeslagen antwoorden zonder de werker te starten.

```powershell
python -B contracts/featurelaag1/circular/oracle.py
python -B contracts/featurelaag1/circular/run.py product/target/release/opus-kernel-worker.exe --out .cache/circular-r1.json
python -B contracts/featurelaag1/circular/run.py --replay .cache/circular-r1.json
```
