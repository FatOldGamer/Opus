# Uitvoerpoortproeven A4 en A5

## A4. Algemene controle van gewijzigde geometrie

Opus leest de oppervlakteparameters rechtstreeks uit de echte OCCT-vlakken. De snelle controle ondersteunt vlakken, cilinders in willekeurige richting, kegels, bollen en torussen. Opus inspecteert enkele vlakken aan het begin en einde van de OCCT-vlakvolgorde en stopt bij een gevonden verschil. Als dat nodig is volgen de omhullende, de parameters van alle beschikbare vlakken en de exacte poortcontrole. Bij vrije vormen kan de snelle controle alleen de beschikbare gegevens gebruiken. Het bewijs voor hergebruik blijft de gelijke exacte bodydigest samen met lidmaatschap, oriëntatie, herkomst en historie van benoemde verwijzingen.

De proef bevat vier onafhankelijke edits. De diepte van een blinde boring en de afschuining werden op de plaat met 150 doorgaande gaten gewijzigd. De afronding heeft een horizontale cilinderas. De plaat zonder gaten verandert een schuin buitenvlak. Elke edit behoudt de oorspronkelijke vormsoort, het aantal vlakken en de omhullende. Afzonderlijke orakels controleren de analytische volumeverschillen en de werkelijke cilinder of vlakvergelijking. De volledige herberekening bevestigt alle letterlijke B-rep-bytes, benoemde subvormen en geometrische maten. De eerste reeks staat hieronder. De [herproef met de actuele Python-route](#herproef-na-b3) geeft het actuele kwalificatieoordeel.

Per edit zijn 20 blokken uitgevoerd. Binnen elk blok wisselt de volgorde tussen ABBA en BAAB. Een apart subblok gebruikt dezelfde posities met uitsluitend eager evaluatie. Dat geeft 40 tijdmetingen per modus per edit. Het interval betreft de mediaan van gepaarde verschillen per blok uit 5.000 bootstrapsteekproeven.

| Edit | Eager p50 → poort p50 | Gepaarde verandering en 95%-interval | A/A-mediaan en 95%-interval | Toets |
| --- | ---: | ---: | ---: | --- |
| Blindgatdiepte | 209,18 → 203,94 ms | −0,87% [−2,39%, +2,39%] | +0,70% [−2,29%, +5,47%] | Geslaagd |
| Schuine afschuining | 230,91 → 232,99 ms | −0,04% [−4,48%, +4,14%] | −1,64% [−4,18%, +2,54%] | Open door tijdsuitschieters |
| Horizontale afronding | 18,06 → 18,55 ms | +0,16% [−2,37%, +3,45%] | −1,52% [−4,38%, +4,14%] | Geslaagd |
| Contour zonder gaten | 7,01 → 7,36 ms | −3,58% [−11,18%, +6,63%] | −5,55% [−9,06%, +0,85%] | Bovengrens boven 5% |

Alle A/A-intervallen bevatten nul en elke A/A-mediaan ligt binnen het bijbehorende verschilinterval. Bij de afschuining traden uitschieters op in beide modi. De gemeten p95 was 494 ms met eager en 834 ms met de poort. De maxima waren 1.376 en 1.095 ms. De oorzaak is open, en de gunstige bovengrens is daarom geen aanvaarde latentietoets. Er zijn geen blokken verwijderd.

De vijf afzonderlijk geïnstrumenteerde echte edits per klasse registreerden steeds één vroeg verschil en nul serialisaties door de poort. De mediane poorttijd was 0,19 ms voor blindgatdiepte, 6,94 ms voor afschuining, 0,51 ms voor afronding en 0,26 ms voor de contour. Binnen dezelfde gemeten edits waren de mediane aandelen in de totale evaluatie respectievelijk 0,07%, 2,57%, 2,17% en 3,53%. Deze profielmetingen staan los van de ABBA-kwalificatie.

## A5. Onafhankelijk exact orakel

Het orakel bouwt ieder document opnieuw op vanuit de bron en serialiseert de body en elke werkelijk benoemde kandidaat afzonderlijk via OCCT. Bij het opbouwen van een feature leest het per oorspronkelijk benoemd lid `Modified`, `Generated`, `IsDeleted` en de overlevende topologie rechtstreeks uit de nog levende OCCT-bewerking. Daarmee vergelijkt het opgenomen herkomst, oriëntatie en historie zonder de productiefunctie `output_ports` te gebruiken als waarheid.

De drie verschijnselen gebruiken elk 24 onafhankelijke modelreeksen. Bij het eerste verandert de diepte van een boring die aan beide kanten van de wijziging al door het hele materiaal gaat en daarna naar zijn oude parameter terugkeert. Bij het tweede verdwijnen en verschijnen opnieuw de onderdrukte feature en zijn afhankelijkheid. De volgende echte boring behoudt daarbij zijn resultaat. Bij het derde verschuift een gereedschap dat buiten het materiaal blijft. Alle 120 overgangen bereikten de exacte poort en bevestigden de volledig herbouwde body en verwijzingen. De tellers voor een valse `EQUAL`, een verloren cutoff en een verkeerde tussen- of einduitkomst zijn nul.

| Verschijnsel | Exacte paden | Hele edit p50 / p95 | Exacte poort p50 / p95 | Mediaan aandeel in hele edit |
| --- | ---: | ---: | ---: | ---: |
| Parameter terug na wijziging van overloop | 48 | 26,59 / 51,28 ms | 2,11 / 5,72 ms | 8,12% |
| Onderdrukken en opnieuw inschakelen | 48 | 30,95 / 49,02 ms | 1,98 / 3,50 ms | 6,97% |
| Bewerking buiten het materiaal | 24 | 22,58 / 34,78 ms | 2,42 / 4,48 ms | 11,08% |

De poorttijd komt uit echte incrementele evaluaties. Een afzonderlijke uitschieter van 57,22 ms in het eerste exacte pad blijft onverklaard. De gerapporteerde p95 gebruikt de volledige steekproef.

Daarnaast bereikten 210 controles met letterlijke gelijke bodies de exacte vergelijking en kwamen alle uit op `DIFFERENT_EXACT`. Er zijn 70 gevallen met een andere benoemde rand, 70 met gewijzigde herkomst door onafhankelijk opnieuw opbouwen, en 70 met een opzettelijk afwijkend opgeslagen historierecord naast dezelfde direct gelezen native geschiedenis. Deze gevallen staan apart van de 120 productieovergangen.

## Herproef na B3

Dezelfde A4- en A5-protocollen zijn opnieuw uitgevoerd na de wijziging van de Python-historie in B3, zonder optionele historiemodule. In A4 sloegen alle vier profielen opnieuw serialisatie over. Geometrie, verwijzingen en historie bleven gelijk aan volledige herberekening. Iedere timingarm bevat 40 volledige edits per klasse en iedere profielklasse heeft vijf afzonderlijke metingen.

| Edit | Eager p50 → poort p50 | Gepaarde verandering en 95%-interval | A/A-mediaan en 95%-interval | Toets |
| --- | ---: | ---: | ---: | --- |
| Blindgatdiepte | 218,64 → 216,99 ms | −0,92% [−5,24%, +2,13%] | +0,61% [−3,63%, +1,83%] | Open door maxima van 819 en 844 ms |
| Schuine afschuining | 198,12 → 208,79 ms | +4,97% [+0,72%, +7,91%] | −0,14% [−3,78%, +1,92%] | Bovengrens boven 5% |
| Horizontale afronding | 5,38 → 5,49 ms | +3,62% [−0,98%, +5,85%] | +5,32% [+0,87%, +6,82%] | Bovengrens boven 5% en verschoven A/A |
| Contour zonder gaten | 4,60 → 4,51 ms | −1,14% [−4,21%, +1,80%] | +1,74% [−4,29%, +7,56%] | A/A te breed voor de grens van 5% |

De poort gebruikte in de vier geïnstrumenteerde editklassen mediaan 0,11, 4,18, 0,30 en 0,22 ms. De overeenkomstige aandelen in hele edits waren 0,06%, 2,39%, 5,84% en 3,27%. Deze vijf profielmetingen per klasse staan los van de tijdtoets. De A4-run markeerde de contour op basis van zijn oude A/A-regel als geslaagd. Het ruimere A/A-interval houdt de kwalificatie bij 5% open. Bij de horizontale afronding bevat het A/A-interval zelfs geen nul.

A5 bevestigde opnieuw de drie gelijkheidsverschijnselen, 120 volledige overgangen en 210 gelijke-bodycontroles. De tellers bleven nul voor valse `EQUAL`, verloren cutoffs en verkeerde resultaten. Met de kortere Python-evaluaties neemt het exacte poortpad een groter deel van de hele edit in.

| Verschijnsel | Exacte paden | Hele edit p50 / p95 | Exacte poort p50 / p95 | Mediaan aandeel |
| --- | ---: | ---: | ---: | ---: |
| Parameter terug na wijziging van overloop | 48 | 6,72 / 8,40 ms | 1,74 / 3,16 ms | 24,85% |
| Onderdrukken en opnieuw inschakelen | 48 | 8,02 / 10,88 ms | 1,90 / 3,01 ms | 21,59% |
| Bewerking buiten het materiaal | 24 | 4,06 / 5,74 ms | 1,84 / 2,78 ms | 44,94% |

De herproef houdt de 39,75 ms-uitschieter uit het eerste exacte pad in de ruwe meetreeks. [Ruwe A4-herproef](output-port-a4-final-results.json) · [Ruwe A5-herproef](output-port-a5-final-results.json)

## Reproductie en versies

Voer de proeven uit vanuit de hoofdmap met de bestaande `.venv` en vier beschikbare fysieke cores. De resultaten leggen de machine, threadinstellingen, het kernelpakket, elke ruwe meting en de bronhashes vast.

```powershell
.\.venv\Scripts\python.exe -u -m phase1.benchmark_output_ports_a4 --blocks 20 --profiles 5 --holes 150 --threads 4 --output phase1/output-port-a4-replay.json
.\.venv\Scripts\python.exe -u -m phase1.verify_output_ports_a5 --sequences 24 --metadata 70 --threads 4 --output phase1/output-port-a5-replay.json
```

| Bestand | SHA-256 |
| --- | --- |
| [A4 meetresultaat](output-port-a4-results.json) | `fe233ef22df8dcf0972d032822a85af08be444a03aadebad7b69b14a1015b458` |
| [A5 meetresultaat](output-port-a5-results.json) | `a9453d2ee68fd9036b7496a0b4569a40ae814b5010a7e4f2bf28cbd4f895d486` |
| [A4 met B3](output-port-a4-final-results.json) | `e891b4b16e8612197ad2f457c1c1cb62933aa8253ffb1619b52f953ea9a2c0d8` |
| [A5 met B3](output-port-a5-final-results.json) | `ec21cb8099eca007e6375ff020e11393a2cafb6480cef21c9c1dd242959b59e7` |
| `query.py` | `c4602ea6447624f6d4f671f12c2130345ceb70a1512d2d7fe68e82a8341ec759` |
| `benchmark_output_ports_a4.py` | `ebadff6969ebb85b747f8d1bedd2e4433fc1ced78beca565567e076e2f504dc3` |
| `verify_output_ports_a5.py` | `a7cca24e58090dd4818d044e74bbc3b154b0bc35857120fa5a5ecfd0ce50f4e7` |
| `output_port_oracle.py` | `cc7397a65272c4fe44f4d741821f6ba8ec76682d78a3b7c02953502807a19d79` |
