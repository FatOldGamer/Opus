# Lineair patroon van een lichaam · D4, D5 en ADR-012

De werker registreert `opus.linear-pattern` versie 1 met de dimensieloze richting `(dx, dy, dz)`, `step` in mm en een geheel `count` van 2 tot en met 1.024 inclusief de bron. Het [analytisch orakel](oracle.py) berekent voor positie `i` de verplaatsing `i × step × richting / ‖richting‖` en leidt eigenschappen van de geboorde plaat af uit de rechthoek en de volumeafname van de boringen. De [controle](run.py) koppelt alle vlakken en randen aan hun bron, toetst de uitwendige oriëntatie en verifieert de volgorde van de kopieën in de [OPW2-historie](../../../docs/OPW2.md). Een ongeldige invoer of een onuitvoerbare positie mag geen resultaat achterlaten en geen bron wijzigen.

## Bereik

De [criteria](../../../bench/audit/criteria/m55-linear.md) gelden voor de hele invoervorm. De zeven vormgevallen bestrijken vier losse lichamen op 0, 15, 30 en 45 mm, een grote richtingsvector, negatieve X en Y, verplaatsing langs Z en schuine XY- en XYZ-richtingen. Bij gedeeltelijke overlap blijven de volumes van de losse lichamen meetellen. De elf weigeringen omvatten onder meer een verkeerde versie, een ontbrekende bron, ongeldige aantallen, een nulrichting en een stap van ten hoogste 10⁻⁷ mm. Het geneste geval `coincidence` maakt eerst twee platen op 0 en 30 mm. Bij de tweede opdracht met stap 15 komt de kopie op positie 2 samen met de bestaande plaat op 30 mm. De hele tweede opdracht moet daarom `CopyFailed(2)` melden. De uitvoer van de eerste blijft bereikbaar.

De verwachte waarden bevatten het bronvolume, de oppervlakten, zwaartepunten, uitwendige normalen van vlakke zijden, posities, aantallen en foutcodes. Absolute toleranties bedragen 10⁻⁷ mm, mm² en mm³ en 10⁻¹⁰ per normaalcomponent. De overige velden moeten exact kloppen. De controle toetst boorwanden met hun oppervlakte en ligging, de oriëntatie via de binnenwaartse cilindervlakken in de gatenlijst en de randen via lengtes en zwaartepunten. De naad van een boring mag op elke beschrijvende lijn van de cilinder liggen. Na controle van de bron wordt haar feitelijke naadpositie samen met de overige randen analytisch verplaatst. De tellingen `face_links` en `edge_links` omvatten de behouden en gegenereerde elementen van de zeven geaccepteerde eindresultaten. De tussenvorm in `coincidence` wordt afzonderlijk getoetst.

De proef `x15` injecteert zes fouten in afzonderlijke kopieën van een correcte waarneming. Ze verandert achtereenvolgens het teken van de inhoud, de ligging van een gat, de normaal van een vlak, de koppeling van twee vlakken, de volgorde van twee randkopieën en het aantal gegenereerde vlakken. Elke fout moet afzonderlijk worden ontdekt.

## Herhalen

Voer de opdrachten uit vanaf de projectmap met de OCCT-bibliotheken beschikbaar. De werkboom moet schoon zijn voor een nieuwe meting. Gebruik een nieuw uitvoerpad. De laatste opdracht controleert de opgeslagen antwoorden zonder de werker te starten.

```powershell
python -B contracts/featurelaag1/linear/oracle.py
python -B contracts/featurelaag1/linear/run.py product/target/release/opus-kernel-worker.exe --out .cache/linear-r1.json
python -B contracts/featurelaag1/linear/run.py --replay .cache/linear-r1.json
```
