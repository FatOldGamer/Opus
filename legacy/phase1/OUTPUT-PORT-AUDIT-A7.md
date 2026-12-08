# A7. Adaptieve uitvoerpoort per featureketen

De standaardpoort beperkt het aantal uitvoervergelijkingen bij een gewijzigde keten. In de gemeten adaptieve proef bleef de geometrie exact, maar de poort miste 39 afkapmomenten op de kleine plaat bij 50% gelijke uitvoer. De lerende kostenregel is daarom alleen beschikbaar als proefmodus. De standaardpoort vergelijkt de eerste geschikte uitvoer en kan na een verschil opnieuw vergelijken bij een gekwalificeerd cilindrisch gat.

## Werking

Na een verschil rekent Opus de afhankelijke features door. Een ongewijzigd cilindrisch gat op dezelfde referentie kan in aanmerking komen voor één extra vergelijking als het de oude en nieuwe snijvolumes kan omvatten. Hergebruik vereist ook bij die tweede vergelijking de bestaande exacte OCCT-uitvoer- en referentiecontrole.

In de adaptieve proefmodus houdt de planner per feature en wijzigingstype een voortschrijdende schatting bij van de gevonden gelijkheden en de gemeten vergelijkingskosten. De schatting gebruikt een begingewicht van één gedeeld door het aantal waarnemingen tot maximaal acht, daarna een vast gewicht van één achtste. De door de vorige berekening gemeten kosten van volgende features en eindvalidatie schatten de mogelijke besparing. De planner vergelijkt bij twee eerste waarnemingen en vervolgens wanneer trefkans maal besparing de verwachte kosten overschrijdt. Daarbuiten begrenst de gekozen verkenningsfrequentie de proefkosten tot één kandidaat per 32 bezoeken. De planner bewaart nieuwe schattingen bij het accepteren van de evaluatie.

## Proefopzet

De opnieuw berekende ketens bevatten één of zes volgende features. De vier werkelijk gewijzigde gevallen zijn een blindgatdiepte, een schuine snede, een horizontale afronding en een contourwijziging. De grote plaat bevat 150 doorgaande gaten. De gatenloze contourproef gebruikt de maatvoering van de grote plaat zonder bestaande boorgaten. De opgegeven gewijzigde geometrieën hebben dezelfde fysieke omhullende en hetzelfde aantal vlakken binnen een proef. Voor ieder geval controleert een analytisch orakel het materiaalverschil en de werkelijke cilinder of vlakvergelijking.

De synthetische reeksen wijzigen een axiale overmaat buiten het materiaal voor gelijke uitvoer of verplaatsen een werkelijk gat voor gewijzigde uitvoer. Dezelfde vier parametrische eindtoestanden zijn vooraf onafhankelijk volledig berekend. Elke arm doorloopt de identieke chronologische reeks op eigen modelsnapshots. De uitgevoerde reeksen gebruiken 0%, 5%, 25% en 50% gelijke uitkomsten en één volgende blinde snede. Deze verdelingen en de verdeling tussen edittypen zijn gekozen voor de proef. Gebruik door ontwerpers is nog niet bemonsterd.

Alle vier armen en beide ketenlengtes van een geval gebruiken dezelfde fysieke core met één OCCT-thread. Zeven cores voeren onafhankelijke gevallen uit. De gewijzigde gevallen gebruiken twintig blokken met afwisselend ABBA en BAAB. Ieder blok heeft ook een positiecontrole met vier eager wijzigingen. De synthetische reeksen starten na twintig opwarmacties op hetzelfde gelijkheidspercentage en bevatten twintig blokken van vier wijzigingen per arm. De vier armen zijn eager herberekenen, adaptieve poort, een aparte eager A/A-controle en de vaste poort die alle geschikte uitvoer vergelijkt. De volgorde wisselt per blok en balanceert ook de voorafgaande arm.

Elke proef met een echt gewijzigd resultaat vertrekt voor iedere herhaling van dezelfde oude toestand met een opgewarmde exacte uitvoercache en een nieuwe schatting. Zo meet de ketenproef de kosten van de eerste vergelijking. De synthetische armen dragen hun gemeten geschiedenis mee naar de volgende bewerking.

De tijdmeting omvat alleen de normale modelevaluatie. De controle van de formules, de teruggegeven geometrische metingen, letterlijke B-rep, benoemde deelvormen, oorsprong en historie valt buiten de klok. Per wijziging telt de synthetische controle onterechte gelijkheid en gemiste exacte afkapmomenten. Ketens met gewijzigde eindvorm worden ook op letterlijke geometrie en referenties gecontroleerd bij het voorverwarmen en het eerste en laatste blok.

Het 95%-interval bootstrapt 5.000 keer over complete gepaarde blokken. De A/A-controle vereist dat het interval nul bevat en volledig binnen −3% en +3% ligt. De grens van 2% voor de synthetische reeksen geldt ten opzichte van beide baselines. De ketentoets rapporteert ook het verschil tussen de extra wandkloktijd bij zes volgende features en anderhalf maal de extra tijd bij één. Dat vermijdt delen door een overhead die binnen de meetruis van nul ligt.

## Synthetische reeksen

De tabel geeft het gepaarde procentuele verschil in tijd per blok. Een negatief verschil betekent tijdwinst voor adaptief. De laatste kolom telt door de adaptieve poort gemiste afkapmomenten ten opzichte van alle onafhankelijk vastgestelde exacte gelijkheden.

| Plaat, gelijke uitvoer | Adaptief tegenover eager, % [95%] | Adaptief tegenover vaste poort, % [95%] | A/A, % [95%] | Gemist / mogelijk | Tijdtoets |
| --- | ---: | ---: | ---: | ---: | --- |
| Klein, 0% | +1,74 [+0,33, +6,09] | +1,50 [−2,14, +3,97] | −0,85 [−1,55, +1,24] | 0 / 0 | Buiten 2%-grens |
| Klein, 5% | −1,24 [−10,13, +0,68] | −3,24 [−5,32, −1,72] | +0,02 [−1,17, +1,87] | 0 / 4 | Gehaald |
| Klein, 25% | −11,47 [−13,19, −9,18] | −2,32 [−3,31, +0,03] | +0,24 [−2,11, +3,00] | 0 / 20 | Gehaald |
| Klein, 50% | +0,88 [−0,69, +3,38] | +31,61 [+23,21, +45,02] | −0,40 [−2,12, +2,63] | 39 / 40 | Buiten 2%-grens |
| Groot, 0% | −0,47 [−2,93, +0,77] | −2,16 [−5,99, +0,07] | −1,71 [−3,89, +1,03] | 0 / 0 | A/A buiten band |
| Groot, 5% | −2,46 [−10,00, +2,36] | −3,88 [−5,21, −1,07] | +0,11 [−1,19, +3,74] | 0 / 4 | A/A buiten band, 2%-grens onbevestigd |
| Groot, 25% | −10,97 [−15,64, −7,18] | +0,10 [−3,78, +1,85] | −0,35 [−4,97, +0,60] | 0 / 20 | A/A buiten band |
| Groot, 50% | −25,34 [−28,30, −21,23] | −1,81 [−3,31, −0,70] | +1,85 [−0,57, +3,21] | 0 / 40 | A/A buiten band |

Alle 640 adaptieve wijzigingen voldeden aan de letterlijke OCCT-controle van de gewijzigde feature en de eindvorm, inclusief benoemde deelvormen en herkomst. Het orakel telde nul onterechte gelijkheden en 39 gemiste herberekeningsafkappingen op 128 mogelijke. De tijdtoets gebruikt steeds alle twintig volledige blokken. De aantallen bij 5% gelijkheid zijn beschrijvend.

In de kleine 50%-reeks kostten de eerste twee gelijke vergelijkingen 30,80 ms en 1,38 ms bij een voorspelde besparing van telkens 8,90 ms. Het startgemiddelde van 16,09 ms bracht de poort ertoe volgende treffers over te slaan. De gemeten verkenning van 2,07 ms bracht de schatting terug naar 11,42 ms. Ook dat lag boven voorspelde besparingen van 6,24–9,52 ms. Deze eerste hoge waarneming bleef zo de beslissing bepalen ondanks de twee latere, veel kortere gelijke vergelijkingen. De vaste poort kapte alle veertig gelijke gevallen af.

## Ketens met gewijzigde uitvoer

De verhouding van gemeten vergelijkingskosten bij zes tegenover één volgende feature bleef in alle acht gevallen onder 1,5, ook aan de bovengrens van het 95%-interval. De extra wandkloktijd als geheel haalde die toets in geen van de acht gevallen. Dertien van de zestien lengtecohorten hadden een verschil tussen extra wandkloktijd en poortgebeurtenissen binnen de gemeten A/A-ruismarge. Zes daarvan haalden ook de A/A-band van ±3%.

| Plaat, edit | Poortkosten 6 / 1 [95%] | Extra wandtijd 6 − 1,5 × 1, ms [95%] | A/A één, % [95%] | A/A zes, % [95%] |
| --- | ---: | ---: | ---: | ---: |
| Klein, blindgatdiepte | 1,03 [0,96, 1,12] | −0,03 [−1,18, +0,56] | +0,68 [−0,48, +2,89] | −0,52 [−1,11, +2,22] |
| Klein, schuine snede | 1,09 [0,99, 1,18] | +0,39 [−1,44, +1,69] | −2,09 [−6,26, +1,22] | +0,31 [−2,09, +1,81] |
| Klein, horizontale afronding | 1,03 [0,95, 1,12] | −1,04 [−1,72, +0,35] | +0,27 [−2,43, +2,90] | −0,15 [−0,75, +1,91] |
| Klein, gatenloze contour | 0,98 [0,91, 1,05] | −0,26 [−0,83, −0,03] | −1,18 [−3,86, +3,02] | +1,34 [+0,41, +2,00] |
| Groot, blindgatdiepte | 0,96 [0,87, 1,04] | +23,50 [−29,90, +83,46] | +0,07 [−3,55, +2,77] | −0,90 [−3,44, +3,37] |
| Groot, schuine snede | 1,02 [0,95, 1,09] | −29,29 [−58,65, −4,75] | +0,05 [−1,03, +4,74] | −0,81 [−1,99, +1,84] |
| Groot, horizontale afronding | 1,02 [0,94, 1,06] | +9,84 [+2,34, +48,41] | +0,28 [−0,55, +1,30] | −1,49 [−2,34, +0,65] |
| Groot, gatenloze contour | 0,98 [0,90, 1,17] | +0,76 [−0,06, +1,38] | +2,58 [−1,92, +5,39] | −2,18 [−3,96, +0,70] |

Bij de grote blindgatproef met zes volgende features trad in het negentiende blok een gedeelde piek op. De eerste eager en adaptieve actie duurden elk ongeveer 1,1 s. De direct daaropvolgende adaptieve actie duurde 7,27 s en de aangrenzende eager actie 3,84 s voor dezelfde parametrische wijziging. De geregistreerde vergelijking binnen die adaptieve actie kostte 0,0924 ms. Daarmee is het extra wachten gelokaliseerd buiten de uitvoervergelijking. De meting omvat alleen wandklok en vergelijkingstijd, zodat het verdere onderscheid tussen host en modelwerk open blijft. Het blok telt mee in de intervallen.

## Controle van de standaardpoort

De gewone querycontrole slaagde voor gelijkheid, werkelijke wijziging, referenties en annulering. In tien afzonderlijke configuraties nam een ongewijzigd ruimer gat het verschil tussen twee posities daadwerkelijk weg. De standaardpoort constateerde eerst verschil en hergebruikte de resterende feature pas na de tweede exacte vergelijking. In tien controleconfiguraties bleef het materiaalverschil bestaan, rekende Opus de resterende feature door en bleef het bij één vergelijking. Bij alle twintig configuraties kwamen geometrie, benoemde deelvormen, oorsprong en historie overeen met een onafhankelijke volledige herberekening. Deze controle meet de werking van de nieuwe standaardpoort. De tijden hierboven meten de expliciet geselecteerde adaptieve proefmodus.

## Reproductie

```powershell
& .\.venv\Scripts\python.exe -m phase1.benchmark_output_ports_a7 --blocks 20 --slots 7 --holes 150 --output phase1\output-port-a7-repeat.json
```

De runner gebruikt de Python-geschiedenisroute bij alle armen en neemt aan dat zeven fysieke cores beschikbaar zijn. De meetreeks gebruikte Windows 11 met zestien logische CPU’s, Python 3.14.10 en OCCT 8.0.1. Het JSON-bestand bevat machine, affiniteit, alle bronhashes en ruwe uitvoer per blok.

| Bestand | SHA-256 |
| --- | --- |
| `output-port-a7-results.json` | `96840ee3ba216ac9662c3282b2c71c4efac00f20cf3db5a17bdf3f2bbe5c359c` |
| `benchmark_output_ports_a7.py` | `55620208c77b13dfed4aec8a89779d4604ed99b4286f50ad67c437b4557a0a37` |
| `audit_receipts/a7/gate_policy.py` (gemeten versie) | `22ad87c3f2bd336d4a68c8cbc7ddc92f9be0d76749cfc4c177119d0b2abf4820` |
| `model.py` | `c95c392315130a6015d2bd669906c7493049a9b5398439cd274e7df99c635fdb` |
