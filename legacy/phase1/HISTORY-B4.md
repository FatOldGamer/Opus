# B4. OCCT-iteratoren en de native historiemodule

De Python-route leest OCCT-vormlijsten nu op bekende lengte. Deze aanpak geldt ook voor `Modified` en `Generated` in het headless fase-0-prototype. De code gebruikt de lijstlengte via `Size()` en roept `next()` precies dat aantal keer aan. [Begrensde iteratie](../phase0/occt_collections.py)

## Telling en opstartcontrole

De proef vervangt tijdelijk `__iter__` op 427 reeds geladen OCP-types. De wrapper telt iedere iterator, geslaagde `next()` en uitputting op de werkelijke aanroepplaats. De positieve controle put bewust een lege lijst uit. Die geeft in elk proces één getelde uitputting. De orakels vergeleken de exacte body, benoemde leden, afstamming en maten buiten de stopwatch.

| Volledige evaluatie | In Python geopende iterators | Uitputtingen in Python | Uitputtingen met native historie |
| --- | ---: | ---: | ---: |
| Standaardplaat, 20 namen | 9 | 0 | 0 |
| 150-gatenplaat, 20 namen | 3 | 0 | 0 |
| Onderdeel met 100 namen | 9 | 0 | 0 |

De telling komt uit één geïnstrumenteerde evaluatie per fixture en arm. De enige aangetroffen aanroepplaats in de Python-route was de begrensde hulp voor referentiehistorie. Op deze drie paden was de gemeten uitputtingstijd 0% van de volledige evaluatie. De dekking betreft Python-iteratie op de OCP-types die in deze processen geladen waren.

De opstartcontrole meet 33 terminale `next()`-aanroepen na een opwarmaanroep en faalt boven 100 µs p50. Op dit systeem was de p50 **544,8 µs** zonder optionele module en **11,5 µs** wanneer die was geladen. De strikte opdracht `python -m phase1 --occt-self-test` geeft in het eerste geval exitcode 1. Bij een gewone desktopstart meldt Opus de mislukte diagnose en opent de editor met het begrensde productiepad. Het gecontroleerde grensgeval en de echte OCP-probe staan in de testreeks. [Opstartcontrole](occt_runtime.py) · [Testreeks](verify_occt_runtime.py)

## Volledige evaluatie met en zonder module

Drie afzonderlijke, warme processen gebruikten dezelfde vier fysieke cores. De zes mogelijke volgordes wisselden af over 66 gekoppelde blokken. Elk onderdeel is één onafhankelijk model met 66 herhalingen per arm. De middelste arm laadt de extensie maar dwingt de gecorrigeerde Python-historie af, zodat het effect van importeren apart zichtbaar wordt.

| Model | Zonder extensie p50 | Alleen import p50 | Native historie p50 | Gepaard verschil door native historie na import en 95%-interval |
| --- | ---: | ---: | ---: | ---: |
| Standaardplaat | 12,54 ms | 12,31 ms | 11,64 ms | 0,48 ms winst [0,39–0,71] |
| 150-gatenplaat | 291,34 ms | 289,08 ms | 288,30 ms | 3,18 ms winst [−1,01–6,01] |
| Onderdeel met 100 namen | 58,25 ms | 58,35 ms | 55,23 ms | 2,57 ms winst [1,83–2,94] |

Het inschakelen van de native route na import bespaarde mediaan ongeveer 4% van de standaard- en referentierijke evaluatie. Voor de 150-gatenplaat blijft die afzonderlijke winst onzeker. De module blijft optioneel omdat de gewone evaluatie en de referentierijke evaluatie het criterium van minstens 64 paren met een positief interval halen. Het Python-pad blijft de basisinstallatie. De startupdiagnose adviseert geen importvolgorde en verandert het pybind11-register zelf niet. [Ruwe metingen](occt-runtime-b4-results.json)

## Reproductie

Gebruik de [gekwalificeerde x64-build van de optionele module](HISTORY-B3.md#reproductie) en start met een leeg `PYTHONPATH`.

```powershell
$env:PYTHONPATH = ''
.\.venv\Scripts\python.exe -B -m unittest phase1.verify_occt_runtime -v
.\.venv\Scripts\python.exe -B -m phase1 --occt-self-test
.\.venv\Scripts\python.exe -B -m phase1.benchmark_occt_runtime run --module-dir .cache/opus-native-history-b3-exceptions --blocks 66 --cores 4 --output .cache/occt-runtime-b4-replay.json
```

SHA-256 van het [resultaatbestand](occt-runtime-b4-results.json) `0978adb1da8b2f2fc4bd89c0684331d0c66b4f30f1aac6f36f63430432edffc3`.
