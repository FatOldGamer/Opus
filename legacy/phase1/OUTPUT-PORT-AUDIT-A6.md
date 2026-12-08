# A6. Poorteconomie na de iteratiecorrectie

## Proefopzet

De proef omvat 42 afzonderlijke gevallen. Drie edits behouden hun exacte uitvoer. Vier edits wijzigen werkelijk materiaal of vorm met dezelfde vormsoort, hetzelfde aantal vlakken en dezelfde fysieke omhullende. Elke edit is uitgevoerd op de kleine plaat en de grote plaat en met één, drie en zes volgende features. De grote plaat bevat 150 doorgaande gaten. De gatenloze contour gebruikt alleen de grote maatvoering, met een reeks afschuiningen als volgende features. Bij de kleine afschuiningsproef verschilt de ruwe maximale Z-coördinaat één binaire representatiestap. De fysieke grens blijft 12 mm.

Acht processen op acht verschillende fysieke cores voerden onafhankelijke gevallen uit. Ieder proces gebruikte één native thread en hield beide armen van een geval op dezelfde core. De vergelijking wisselde tussen ABBA en BAAB. Elk blok bevatte dezelfde posities met vier eager acties voor de A/A-controle. Er waren 12 blokken per geval en één vooraf begrensde verlenging tot 16 wanneer het A/A-interval buiten −3% tot +3% viel. Het A/B-resultaat speelde geen rol in dat besluit. In totaal waren er 652 blokken en 5.216 gewone tijdmetingen, exclusief voorbereiding, profielen en de aparte diagnose.

Bij iedere tijdmeting controleerde de runner het document, de volledige exacte geometrische meting en de uitgevoerde features. Tijdens voorverwarmen en het laatste blok van elke reeks vergeleek het orakel ook letterlijke OCCT-bodybytes, benoemde subvormen, herkomst en historie met een afzonderlijke volledige herberekening. De gewijzigde gevallen controleerden bovendien het analytische materiaalverschil en de werkelijke cilinder of vlakvergelijking. Alle 42 gevallen behielden de verwachte resultaten.

## Netto effect

Slechts acht gevallen hadden een A/A-interval volledig binnen −3% tot +3% met nul binnen het interval. Bij 37 gevallen werd daarom de geplande verlenging gebruikt. Vijf van de 24 gewijzigde gevallen kwamen met de bovengrens onder of op 5%. Twee haalden ook de controle op meetruis en uitschieters. Dat zijn de kleine blindgatdiepte met één volgende feature en de kleine schuine snede met zes volgende features.

Het eerste overzicht geeft gepaarde tijdwinst in milliseconden en een 95%-interval. Een † geeft aan dat de A/A-controle binnen de vereiste band bleef. Alle achttien effecten zijn zichtbaar in deze proef. Vijftien gelijkheidsgevallen missen de strikte ruiscontrole, zodat hun tijdwinst als beschrijvende uitkomst geldt.

| Plaat en gelijk verschijnsel | 1 volgende feature | 3 volgende features | 6 volgende features |
| --- | ---: | ---: | ---: |
| Klein, parameter terug | 6,99 [6,65–7,33] | 20,97 [19,73–23,73] | 46,10 [44,47–49,70] † |
| Klein, opnieuw inschakelen | 6,51 [6,34–7,15] | 20,80 [20,27–23,72] | 46,62 [43,65–57,27] |
| Klein, buiten materiaal | 6,20 [5,89–6,57] | 22,28 [19,92–25,56] | 41,64 [41,06–42,05] † |
| Groot, parameter terug | 204,63 [200,30–234,50] | 473,93 [459,15–534,94] | 895,45 [838,39–943,83] |
| Groot, opnieuw inschakelen | 222,93 [199,96–248,56] | 473,35 [447,99–480,12] | 845,75 [794,79–873,36] |
| Groot, buiten materiaal | 204,31 [199,84–215,91] | 463,99 [451,11–498,47] † | 841,55 [804,18–876,26] |

Hieronder staat de gepaarde verandering in procenten ten opzichte van eager met een 95%-interval. Een † geeft aan dat de volledige tijdtoets is gehaald.

| Plaat en gewijzigd geval | 1 volgende feature | 3 volgende features | 6 volgende features |
| --- | ---: | ---: | ---: |
| Klein, blindgatdiepte | +0,75 [−0,65, +1,94] † | −0,26 [−3,11, +10,60] | +3,06 [−2,33, +6,76] |
| Klein, schuine snede | +2,89 [+0,49, +4,18] | +3,41 [−2,06, +13,69] | +2,73 [+1,86, +4,90] † |
| Klein, horizontale afronding | +7,04 [+4,61, +9,35] | +7,87 [+5,10, +11,12] | +6,84 [+4,69, +8,16] |
| Klein, gatenloze contour | +4,02 [+1,85, +7,15] | +2,41 [−10,93, +8,73] | +1,50 [−0,63, +4,48] |
| Groot, blindgatdiepte | +2,87 [−1,15, +7,70] | +1,17 [−3,29, +5,76] | −1,08 [−4,57, +1,47] |
| Groot, schuine snede | +1,98 [−0,98, +5,20] | +2,18 [−2,43, +6,65] | +3,09 [+0,53, +8,04] |
| Groot, horizontale afronding | +3,92 [−4,79, +16,51] | +4,64 [−2,84, +7,65] | +4,51 [−2,04, +8,60] |
| Groot, gatenloze contour | +8,94 [+5,90, +16,77] | +3,53 [−0,18, +8,00] | +8,63 [−0,38, +11,64] |

## Verklaring van de schuine snede

De afzonderlijke diagnose nam dezelfde fysieke snede als A4 op de plaat met 150 gaten, met een afschuining van 2 naar 2,5 mm en zonder volgende features. Twintig gepaarde blokken draaiden op één fysieke core en gebruikten de nieuwere Python-bronversie. A4 gebruikte vier beschikbare fysieke cores en vier native threads voor de voorbereidingsbatch. De echte poort, de arm die de echte poort uitvoerde en haar beslissing negeerde, en de eager arm deden dezelfde features en leverden dezelfde exacte geometrie en referenties op. Een lege waarnemer op de eager route corrigeerde de extra klokmetingen binnen de poort.

| Vergelijking | Mediaan en 95%-interval |
| --- | ---: |
| Waargenomen poorttijd na aftrek van de lege waarnemer | 3,966 ms [3,903–4,206] |
| Hele edit met genegeerde poortbeslissing minus eager | 3,769 ms [2,486–4,763] |
| Hele edit met echte beslissing minus genegeerde beslissing | −0,457 ms [−1,074–1,005] |
| Resterend verschil nadat de waargenomen poorttijd is afgetrokken | −0,259 ms [−1,493–0,684] |

De gemeten poorttijd is 2,51% van de gehele edit met dezelfde poortuitvoering. Het gecontroleerde experiment vindt geen restkosten van ongeveer 5 ms op deze bronversie en instelling. De oorzaak van het eerdere verschil blijft onbepaald. De ruwe metingen bewaren de waargenomen en lege waarnemer afzonderlijk.

De aanvullende proef gebruikte de oorspronkelijke A4-fixture, vier fysieke cores en vier native threads bij de voorbereiding. Over twaalf gepaarde blokken kostte de gemeten poort mediaan 4,04 ms [3,90–8,59], of 2,48% van de volledige edit. De hele edit met genegeerde poortbeslissing kostte gepaard 2,93 ms extra [−10,33–8,64]. Het restant na aftrek van de poort was −0,89 ms [−16,29–4,60]. Alle armen voerden dezelfde features uit en behielden de exacte uitvoer. De spreiding in deze controle is te groot om een structurele extra kostenpost van circa 5 ms te onderbouwen. [Ruwe viercorecontrole](output-port-a6-oblique-a4-control-results.json)

## Omslagpunt en gebruiksregel

Voor elk formaat en elke ketenlengte berekent de proef eerst de gepaarde mediaan per editklasse. Iedere klasse krijgt daarna hetzelfde gewicht. Het omslagpunt is de gemiddelde extra tijd bij gewijzigde uitvoer gedeeld door diezelfde extra tijd plus de gemiddelde tijdwinst bij gelijke uitvoer. In de bootstrap worden negatieve extra kosten op nul begrensd. De verhouding is een verkennend omslagpunt voor deze gekozen klassen. Geen formaat en ketenlengte doorstaat de A/A-eis voor alle zeven klassen. De praktijkfrequentie van gelijke uitvoer is hier onbekend.

| Plaat | Volgende features | Geschat aandeel gelijke uitvoer voor omslag en 95%-interval |
| --- | ---: | ---: |
| Klein | 1 | 5,13% [3,36%, 6,05%] |
| Klein | 3 | 3,87% [0,40%, 7,54%] |
| Klein | 6 | 3,53% [1,87%, 4,77%] |
| Groot | 1 | 3,37% [0,00%, 9,36%] |
| Groot | 3 | 2,53% [0,00%, 4,80%] |
| Groot | 6 | 1,71% [0,00%, 3,72%] |

**Regel voor inschakelen.** Schakel de poort voor een werkbelasting pas in wanneer de verwachte kosten van de afhankelijke herberekening strikt groter zijn dan vier maal de verwachte poortkosten. Gebruik bij een onbekende schatting eager. De kosten van vergelijkbare geregistreerde evaluaties kunnen die schatting leveren. Houd een koude en warme eerdere body apart, omdat het bewaren van exact bewijs één serialisatie kan schelen. Dit is een kwalificatieregel voor uitrol. De evaluator gebruikt deze regel nog niet automatisch.

In de gelijkheidsgevallen lag de gemeten verhouding tussen eerdere downstreamkosten en poorttijd bij één volgende feature tussen 2,99 en 3,95. Bij drie en zes volgende features lag ze tussen 10,32 en 29,03. De regel geeft dus op deze modellen voor de korte keten een conservatief eager uitgangspunt. De gemeten ruis en onbekende praktijkmix beperken een bredere keuze.

## Reproductie

Voer de opdracht uit vanuit de hoofdmap met de bestaande `.venv` en acht beschikbare fysieke cores. De geregistreerde hoofdproef gebruikt de Python-historyroute met begrensde collectie-iteratie en schrijft bronhashes, effectieve kerninstellingen, ruwe blokken en geometriehashes weg.

```powershell
.\.venv\Scripts\python.exe -u -m phase1.benchmark_output_ports_a6 --blocks 12 --max-blocks 16 --slots 8 --holes 150 --diagnostic-blocks 20 --output phase1/output-port-a6-replay.json
```

De aanvullende viercorecontrole gebruikt de oorspronkelijke A4-fixture. De opdracht staat los van de hierboven gerapporteerde ééncoremeting.

```powershell
.\.venv\Scripts\python.exe -u -m phase1.benchmark_output_oblique_a4_control --blocks 12 --output phase1/output-port-a6-oblique-a4-replay.json
```

| Bestand | SHA-256 |
| --- | --- |
| [A6 meetresultaten](output-port-a6-results.json) | `d1d7019cc3744057fe98d6aa1d3c7856596802235df8d5aa2f99c855abb99208` |
| [Viercorecontrole schuine snede](output-port-a6-oblique-a4-control-results.json) | `2264541c87b0a34ccc4d8228edf0e68a86964be496958043ef0e464852851c98` |
| `benchmark_output_ports_a6.py` | `89e7199d01a3673528f244f506e5b6b0a8a0b2c7d9d8d90cf91e87a8bdc807f0` |
| `query.py` | `c4602ea6447624f6d4f671f12c2130345ceb70a1512d2d7fe68e82a8341ec759` |
| `model.py` | `518f030f996033fe9c62a447de5d6ae3b78a80c0d10e58657f9800d86c71db3a` |
| `references.py` | `d7491eaaa1b4a5463675f1d4e8804aa719e4205e738e9e95be43abf96ea5f70a` |
