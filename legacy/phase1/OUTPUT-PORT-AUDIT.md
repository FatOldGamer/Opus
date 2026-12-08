# Uitvoerpoortproeven A2 en A3

Deze metingen horen bij de toenmalige verticale cilindervlakcontrole met de hieronder vermelde bronhashes. De productiepoort gebruikt sinds A4 ook andere oppervlaktypen en kan daardoor een deel van de vroegere bijna-gelijke geometrie al vóór serialisatie onderscheiden. Gebruik de zelfstandige A5-proef voor de exacte poortcontrole op de huidige productieversie. [Vervolgaudit A4 en A5](OUTPUT-PORT-AUDIT-A4-A5.md)

## A2. Gelijke omhullende bij gewijzigde geometrie

Opus vergelijkt eerst de vormsoort, oriëntatie, het aantal vlakken en de verticale cilindervlakken bij de laatste vier posities in de OCCT-vlakvolgorde. Als die controle geen verschil vindt, vergelijkt Opus de omhullende en een vingerafdruk van alle verticale cilinderassen en stralen. Een gevonden verschil laat de afhankelijke feature herberekenen. Hergebruik vereist gelijke exacte bodydigest, referentielidmaatschappen, oriëntaties, herkomst en historie. Een wijziging van de begrenzing langs een cilinderas kan daarom nog steeds de exacte controle bereiken.

De proef verplaatste een blinde boring van 2 mm diep 10 mm binnen de plaat. Een afzonderlijke proef vergrootte de diameter van 2 naar 2,5 mm. De kleine plaat en de plaat met 150 doorgaande gaten behielden hun vormsoort, aantal vlakken en omhullende. Een zelfstandige controle las de cilinderpositie, straal en diepte uit OCCT en controleerde het analytische materiaalverlies. Elke gemeten uitkomst kwam in geometrie, letterlijke B-rep-bytes en benoemde referenties overeen met een volledige herberekening.

Elke reeks gebruikte vier fysieke cores. De zes volgordes van drie modi rouleerden per blok. Twee modi deden dezelfde eager evaluatie en vormden de A/A-controle. De derde gebruikte de uitvoerpoort van Opus. Het percentage is de mediaan van de gepaarde verschillen gedeeld door de eager tijd per blok. De intervallen komen uit 5.000 gepaarde trekkingen met seed 1729.

| Geval | Blokken | Eager p50 → poort p50 | Gepaarde verandering en 95%-interval | A/A-mediaan en 95%-interval | A/A-mediaan binnen interval van poort |
| --- | ---: | ---: | ---: | ---: | --- |
| Klein, verplaatsing | 30 | 31,623 → 31,603 ms | −0,06% [−0,48%, +0,65%] | −0,62% [−1,08%, +0,46%] | Nee |
| Klein, diameter | 30 | 31,336 → 31,336 ms | +0,55% [−0,38%, +1,14%] | −0,48% [−0,96%, +0,68%] | Nee |
| 150 gaten, verplaatsing | 30 | 263,953 → 263,915 ms | +0,36% [−0,46%, +0,95%] | +0,49% [−0,46%, +1,61%] | Ja |
| 150 gaten, diameter | 30 | 265,660 → 265,303 ms | −0,45% [−1,21%, +0,41%] | −1,02% [−1,57%, +0,98%] | Ja |
| Klein, verplaatsing, aparte herhaling | 60 | 31,389 → 31,631 ms | +0,751% [+0,142%, +1,186%] | +0,141% [−0,138%, +0,605%] | Nee |
| Klein, diameter, aparte herhaling | 60 | 31,309 → 31,476 ms | +0,594% [+0,250%, +0,838%] | +0,159% [−0,276%, +0,417%] | Nee |

De oorspronkelijke controle kostte +5,69% tot +14,16% p50 en serialiseerde in elk geval twee keer. De eerste aanpassing met een volledige controle van de cilindervlakken sloeg beide serialisaties over. In de grote verplaatsingsproef kwam de bovengrens toen nog uit op +5,16%. De definitieve versie sloeg in alle vier gewijzigde gevallen beide serialisaties over en bleef met de bovengrenzen onder +5%. Bij beide kleine gevallen lag de A/A-mediaan in de 30-blokmeting en de aparte herhaling net buiten het interval voor de poort. De A/A-intervallen bevatten nul en overlappen de intervallen van de poort. De strikte A/A-eis blijft daarmee open voor de kleine plaat. De twee reeksen zijn afzonderlijk opgenomen.

De herhaling met de bestaande native referentiemodule bevatte twee onafhankelijke kleine-plaatedits met elk 60 blokken. Bij gelijk resultaat daalde p50 van 6,287 naar 2,955 ms. De gepaarde afname was 52,61% met een 95%-interval van 52,11% tot 54,60%. Bij een echte wijziging ging p50 van 8,407 naar 8,440 ms. De gepaarde verandering was +1,02% [−0,27%, +3,69%] en de A/A-mediaan van +1,15% lag in dat interval. De hoogste gemeten tijd was bij deze herhaling hoogstens 1,30 maal de betreffende mediaan.

## A3. Exacte beslissingen op echte modellen

De eindproef controleerde 432 onafhankelijke Opus-edits vanuit een eigen eerdere evaluatie en een afzonderlijke volledige herberekening. Exacte vergelijking trad op bij 216 echte gelijke gevallen en 214 vrijwel gelijke gevallen. De fouttellers voor valse `EQUAL`, verloren mogelijke cutoffs en verkeerde tussentijdse of uiteindelijke uitvoer waren allemaal nul. De helft van deze bewust gebalanceerde edits leverde gelijke uitvoer op. De verdeling zegt alleen iets over dit corpus.

| Onafhankelijke edit of controle | Gevallen | Uitkomsten |
| --- | ---: | --- |
| Verandering van een parameter voor een boring buiten het materiaal | 72 | 72 keer exact gelijk |
| Onderdrukken van een boring buiten het materiaal | 72 | 72 keer exact gelijk |
| Herordenen van twee boringen buiten het materiaal | 72 | 216 keer exact gelijk bij drie poorten per geval |
| Scheeftrekken van een vlak profiel | 108 | 106 keer exact verschillend en 2 keer vroeg als verschillend herkend |
| Meer of minder diepte van een blinde boring | 108 | 108 keer exact verschillend |
| Selectie van een andere bestaande rand, gewijzigde herkomst, gewijzigde historie | 36, 12 per soort | 36 keer exact verschillend met gelijke B-rep-bytes |

De twee geometrische reeksen varieerden hun wijziging van 0,01 tot 10 maal OCCT's afstandstolerantie van 10⁻⁷ mm aan beide zijden. Twee profielwijzigingen verschilden ook in de gemeten omhullende en tellen daardoor buiten de 214 exacte bijna-gelijke gevallen. De controles van referentie, herkomst en historie gebruiken onafhankelijk opgebouwde native geometrie. De referentie- en historiecontroles wijzigen daarna alleen hun benoemde bewijs. Alle 36 staan apart van de 432 productie-edits.

## Reproductie

Voer de opdrachten uit vanuit de hoofdmap van Opus met de bestaande `.venv`. De native herhaling gebruikt de bestaande gebouwde referentiemodule. De scripts leggen de effectieve threadinstellingen, het kernelpakket, de gevalsresultaten en de SHA-256 van gebruikte bronnen vast.

```powershell
.\.venv\Scripts\python.exe -u -m phase1.benchmark_output_ports_audit --trials 30 --holes 150 --threads 4 --output phase1/output-port-a2-replay.json

$opusPreviousPythonPath = $env:PYTHONPATH
$env:PYTHONPATH = (Resolve-Path .cache/opus-native-history).Path
.\.venv\Scripts\python.exe -u -m phase1.benchmark_output_ports_audit --suite native-small --trials 60 --threads 4 --output phase1/output-port-a2-native-replay.json
$env:PYTHONPATH = $opusPreviousPythonPath

.\.venv\Scripts\python.exe -u -m phase1.verify_output_port_corpus --output phase1/output-port-a3-corpus-replay.json
```

Voor de aparte kleine herhaling blijven dezelfde functies, modi en uitkomstcontroles actief. Alleen de fixtureselectie wordt beperkt.

```powershell
@'
import json
from pathlib import Path
from unittest.mock import patch
from phase1 import benchmark_output_ports_audit as audit
factory = audit._same_topology_cases
with patch.object(audit, '_same_topology_cases', lambda holes: {} if holes else factory(0)):
    report = audit.run('same-topology', 60, 150, 4)
report['protocol']['plate_through_holes'] = None
report['protocol']['replication_scope'] = 'two original same-topology edits of the small part only'
with Path('phase1/output-port-a2-small-repeat-replay.json').open('x', encoding='utf-8') as stream:
    json.dump(report, stream, indent=2, allow_nan=False)
    stream.write('\n')
'@ | .\.venv\Scripts\python.exe -u -
```

## Resultaatbestanden en bronversies

| Resultaatbestand | SHA-256 | Versie van `query.py` |
| --- | --- | --- |
| [Oorspronkelijke poort, A2](output-port-a2-baseline-results.json) | `4a40600ab3e36a27f4838697758dc35dfe6f07044599aaacd765775ac3ad6572` | Oorspronkelijk |
| [Oorspronkelijke poort, native klein](output-port-a2-native-small-results.json) | `13991544c9abb67bb0b671a68d43dac63f581dac450cd28ae4e5332b721cbf35` | Oorspronkelijk |
| [Volledige cilindervlakcontrole, A2](output-port-a2-optimized-results.json) | `85ee689058b68794f266775841e2daa7e64742fa61689c270fd3202bf78b62eb` | Volledige controle |
| [Volledige cilindervlakcontrole, native klein](output-port-a2-native-small-optimized-results.json) | `f8fba2189f3f7df05b961af7695b8f8c76ca77edd23f29c1b6ab315d595ad669` | Volledige controle |
| [Volledige cilindervlakcontrole, A3](output-port-a3-corpus-results.json) | `b6439b0f9ca5be8968aff3ba77f553d4b2c08a8b8252ee1a15c78a7463b9a475` | Volledige controle |
| [Definitieve poort, A2](output-port-a2-final-results.json) | `959ef1a7d8f1ec19a42c9c0dc18fb4bd322ca6e6d76959759d8ea87a95d82b49` | Definitief |
| [Definitieve poort, native klein](output-port-a2-native-small-final-results.json) | `199149724b47943de0eb7b8ca00be3bf10687106293bd9fd04d1b2c93c2d894d` | Definitief |
| [Definitieve poort, aparte kleine herhaling](output-port-a2-small-repeat-results.json) | `ef27114104bd0ae39c88b5213260437346b82fdfe03590722ff529860c57e15e` | Definitief |
| [Definitieve poort, A3](output-port-a3-corpus-final-results.json) | `16b4f919fa9f9206dae20e530d5f7dae0c2d00c6e80dac71406c32a50eeed55a` | Definitief |

| Bron | SHA-256 | Bereik |
| --- | --- | --- |
| `query.py` | `94cec2a4f202e9514aab260052293dfc5f2d32dd56dbf4c074836500d45251c3` | Oorspronkelijk |
| `query.py` | `2c8754db0781d0e931b2d299ad49529dfed900a1299112287f0b676edf3832c9` | Volledige controle |
| `query.py` | `6a9408c06300b788a54b5585c4ebd242511f3cf193ec40081be0b828dcd8ab8d` | Definitief |
| `benchmark_output_ports_audit.py` | `621046ef3c32d2ea37e8dd87ed80a5bcb14f505c9cf2e70ca0a0cfa634d01f50` | A2 |
| `benchmark_output_ports.py` | `b54aba22bc1048baa4b93c2aa6080cb0280d87ede12e456e0135d66b92f6066a` | A2 en A3 |
| `model.py` | `518f030f996033fe9c62a447de5d6ae3b78a80c0d10e58657f9800d86c71db3a` | A2 en A3 |
| `features.py` | `db76d213ddd0817b166cb2c19cd7f3d0c44dcac75860c81592111ffbf35f5ac9` | A2 en A3 |
| `references.py` | `044a62ffccde030f2aaa8a0daa6cccb54de409c7d668d6b7734611be80d47bac` | A2 en A3 |
| `_opus_reference_history.cp314-win_amd64.pyd` | `d4cb549cdb93168b031ea0f1fe7bf080e0e614c6e153afe6a0f4955e623934c9` | Native A2 |
| `verify_output_port_corpus.py` | `b175bf0f0acc223d75a4afabb18c13c3a57e353f141ddce22f9bbb458dbc2208` | A3 |
| `sketch.py` | `5bb6c970e032e0b04686998d3287d80fbe5a0eed3e110edbde6626f239274281` | A3 |
