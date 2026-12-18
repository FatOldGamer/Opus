# Sweep over een ruimtelijk geplaatst vlak pad

Dit contract toetst de [specificatie van stap 2](../../../docs/featurelaag-1.md#sweep) en de [criteria voor stap 4](../../../bench/audit/criteria/m55-sweep.md). De werker biedt `opus.sweep` versie 1 aan met het profielbeleid van [ADR-012](../../../docs/OPW2.md). Een opdracht begint met het profiel en de baan, zonder ouderlichaam. De oriëntatie van het profiel volgt de raaklijn zonder extra draaiing.

## Invoer en gevallen

De geordende punten van het tegen de klok in getekende profiel vormen een gesloten veelhoek. Het eerste padpunt is de oorsprong van de schets. De genormaliseerde start-X staat loodrecht op de raaklijn en de lokale Y is het kruisproduct van raaklijn en X. Een lijnstuk bestaat uit begin en einde, een cirkelboog uit begin, tussenpunt en einde. Alle aansluitingen zijn raaklijncontinu. Het pad is open en ligt in één vlak.

De 13 vormgevallen bevatten onder meer rechte en omgekeerde banen, twee draairichtingen, een halve cirkel, een S-bocht, een lijn met aansluitende boog en uitloop, een scheef geplaatst vlak, een gedraaid startprofiel en een driehoek. De tabel toont vier onafhankelijk berekende verwachtingen.

| Geval | Verwachting |
|---|---|
| [Recht](cases/straight.json) | Een profiel van 12 mm² over 30 mm geeft 360 mm³. De profielen liggen bij Z = 0, 15 en 30 mm. |
| [Kwartbocht](cases/quarter.json) | Straal 10 mm en profielzwaartepunt op de baan geven 60π mm³. Halverwege ligt het zwaartepunt op (10 − 5√2, 0, 5√2) mm met normaal (√½, 0, √½). |
| [Excentrisch](cases/offset.json) | Het profielzwaartepunt ligt 1,5 mm naar binnen. De effectieve straal is 8,5 mm en het volume 51π mm³. |
| [Lijn en boog](cases/compound.json) | De lijn voegt 120 mm³ toe aan de kwartbocht. Het gemeenschappelijke tussenprofiel levert vier randen, zonder intern sluitvlak. |

De 24 weigeringen omvatten onder meer een verkeerde eigenaar, versie of eenheid, een onverwachte ouder, profiel- en padfouten, een vouw op de bochtas, een kruisende baan en een onbepaalde oriëntatie. Een weigering moet `Invalid` teruggeven zonder vorm of topologie. Het opgegeven resultaatnummer mag ook daarna geen vorm opleveren. Een afzonderlijk controlelichaam moet bij iedere opdracht bereikbaar blijven met ongewijzigde B-rep.

## Analytische toets

Het [orakel](oracle.py) gebruikt de veelhoekformule voor de oppervlakte en het eerste moment. Langs een lijn is de inhoud oppervlakte maal afstand. Langs een boog is dit de oppervlakte maal de booglengte van de baan van het zwaartepunt. Het middelpunt van de boog volgt uit de halve koorde en het tussenpunt van de boog.

Bij m padstukken en n profielzijden heeft het getoetste lichaam 2 + mn vlakken, (2m + 1)n randen en (m + 1)n hoekpunten. Iedere profielzijde heeft twee eindranden en m mantelvlakken. Per hoekpunt zijn er m baanranden. De toets verbindt begin- en eindranden, de gegenereerde mantelvlakken en de bronhistorie aan hun geometrische kenmerken. Zij controleert ook alle interne tussenranden en beide uitwendige eindnormalen.

Voor een boog volgen de zwaartepunten van de baanranden uit het gemiddelde van de draaiende straalvector. Voor een mantel met lineair variërende straal r en axiale hoogte h integreert het orakel de oppervlakte met weging r. Het zwaartepunt volgt uit de momenten van r² en r·h. Zo wordt de baan ook op het volledige lichaam getoetst. Een tweede uitvoering stopt op de helft van de totale booglengte om daar de positie en oriëntatie rechtstreeks aan het eindvlak en de eindranden te toetsen. Deze extra lichamen tellen niet mee in `face_links` en `edge_links`.

De absolute toleranties zijn 10⁻⁷ mm, mm² en mm³ en 10⁻¹⁰ per normaalcomponent. Codes, aantallen en identiteit moeten exact kloppen. De kwartbocht krijgt zes afzonderlijke foutinjecties na controle van de oorspronkelijke waarneming. Ze wijzigen de inhoud, eindpositie, startnormaal, koppeling tussen profiel en eindrand, een gegenereerd mantelvlak of de positie van het halve eindprofiel. Iedere fout moet ontdekt worden. De weigeringen zijn afgeleid voor deze concrete geometrieën. Het orakel is geen algemene zelfdoorsnijdingsdetector.

## Herhalen

Voer deze opdrachten uit vanaf de projectmap met de vereiste OCCT-bibliotheken beschikbaar. Een nieuwe opname verlangt een schone werkboom en een nieuw uitvoerpad. De laatste opdracht controleert de opgeslagen antwoorden zonder een werker te starten.

```powershell
python -B contracts/featurelaag1/sweep/oracle.py
python -B contracts/featurelaag1/sweep/run.py product/target/release/opus-kernel-worker.exe --out .cache/sweep-r1.json
python -B contracts/featurelaag1/sweep/run.py --replay .cache/sweep-r1.json
```
