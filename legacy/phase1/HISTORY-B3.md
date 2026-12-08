# B3. Kosten van OCCT-referentiehistorie

## De trage Python-meting

De oudere microproef is herhaald met de bijbehorende bronversies en acht onafhankelijke plaatbreedtes. De Python-route kostte 659 µs per naam bij de snede en 693 µs bij de afronding. De meting liep in een vers proces zonder de optionele historiemodule. In zes blokken met verse processen veranderden GC-instellingen, CPU-affiniteit, procesprioriteit en plaatsing van de timers weinig aan de hoge kosten. Het importeren van een lege CPython-extensie behield ongeveer 650 µs per naam. Het importeren van een lege pybind11-extensie met dezelfde ABI bracht de kosten terug tot ongeveer 34 µs per naam. De daadwerkelijke Python-historiemethode bleef actief. De historietijd in de echte standaardevaluatie daalde in die controle van circa 27,3 van 40,2 ms naar 1,6 van 14,3 ms. [Originele herhaling](../phase0/reference-history-b3-original-replay.json) · [Procescontroles](history-cost-b3-results.json)

In 24 volgende, gebalanceerde blokken veranderde uitsluitend de positie van de door de diagnostische module toegevoegde pybind11-uitzonderingvertaler. Vooraan kostte een terminale `next()` op een OCCT-lijst circa 13 µs. Achteraan kostte die 672 µs na een succesvol eerste element en 683 µs bij een lege lijst. Een succesvolle eerste `next()` kostte in die twee armen 1,75 en 4,25 µs. Met de vertaler achteraan kostte de historie mediaan 770 µs per naam met een 95%-interval van 730–814 µs. [Pybind11-iterator](https://github.com/pybind/pybind11/blob/v2.13.6/include/pybind11/pybind11.h) · [Pybind11-uitzonderingvertalers](https://github.com/pybind/pybind11/blob/v2.13.6/include/pybind11/detail/internals.h) · [Ruwe controle](history-exceptions-b3-final-results.json)

| Traversal van `Modified` | Standaardevaluatie p50 | Historie p50 | Mediaan aandeel |
| --- | ---: | ---: | ---: |
| Terminale aanroep, vertaler achteraan | 44,30 ms | 30,79 ms | 69,1% |
| Terminale aanroep, vertaler vooraan | 16,09 ms | 1,67 ms | 10,9% |
| Bekende lijstlengte, vertaler achteraan | 15,22 ms | 1,03 ms | 6,7% |

De uitputtingsaanroep liep langs 109 gedeelde pybind11-vertalers. De gewone Python-route leest voortaan precies `Size()` elementen uit de OCCT-lijst. Die correctie vergt geen extra extensie in de gebruikersinstallatie. De ingreep in vertalervolgorde zit uitsluitend in de optionele meetmodule. De oorspronkelijke winst van 2,35 ms blijft een historische steekproefuitkomst. De gepaarde herhaling met gecorrigeerde Python-route en native module gaf mediaan 0,94 ms winst over 25 volledige evaluaties. Het in de audit herberekende interval van −0,92 tot +2,18 ms geeft nog geen bewijs voor winst in die run. [Gepaarde evaluaties](native-resolve-b3-parity-results.json) · [Opvolging met 66 paren](HISTORY-B4.md)

## Native bundel en werkelijke kosten

Het aantal `resolve_many`-aanroepen daalde van 64 naar 3 per standaardevaluatie. Reeds opgeloste namen worden direct uit de cache gelezen. C++ bepaalt kandidaten, geschiedenisrecord en ambiguïteit voor de hele gevraagde set. De drie native overgangen blijven nodig voor het eerst gevraagde afrondingsanker en de twee resterende sets van 19 en 20 namen. De bron laat de tijdelijke OCCT-bouwers los zodra alle namen van de stage zijn afgehandeld. [Uitgebreid profiel vóór de wijziging](native-resolve-b3-before-results.json) · [Uitgebreid profiel na de wijziging](native-resolve-b3-after-results.json)

Een lichter profiel omvat 64 gepaarde herhalingen van de reguliere module op één fysieke core, met een gewone volledige evaluatie als referentie naast elke geïnstrumenteerde evaluatie. De hoogfrequente native profieltimers staan daarbij uit. De stopwatch omvat de historie en de directe vrijgave van OCCT-bouwers. Geometrie, 20 benoemde leden en hun historie zijn per evaluatie gecontroleerd.

| Scope | p50 | p95 |
| --- | ---: | ---: |
| Ongeprofileerde standaardevaluatie | 14,930 ms | 19,242 ms |
| Volledige historiescope | 0,482 ms | 0,714 ms |
| Vrijgave van de native bouwers | 0,166 ms | 0,268 ms |
| Historiewerk exclusief deze vrijgave | 0,315 ms | 0,493 ms |

De volledige scope is mediaan 3,18% van de bijbehorende gewone evaluatie. Het aandeel exclusief vrijgave is 2,05%. Het volledige doel van 0,300 ms blijft open. Een eerdere lichte meting van dezelfde native route gaf respectievelijk 0,398 en 0,262 ms voor de volle en ingeperkte scope. De aantallen van vóór de bundeling en de nieuwe route komen uit afzonderlijke metingen. De tijdvergelijking over die twee reeksen biedt daardoor geen causale schatting van de bundelwinst. [Licht profiel](native-resolve-b3-final-results.json) · [Eerste licht profiel](native-resolve-b3-light-results.json)

Op de standaardplaat en de 150-gatenplaat leverden Python en native identieke B-reps, maten en benoemde referenties. In vier mutatiefamilies gaven 2.000 gevallen per route elk 2.500 gecontroleerde referenties. Het orakel telde nul afwijkingen en nul stille verkeerde bindingen. Eén opzettelijk verkeerde binding werd geregistreerd. De standaard-plannertest met de echte worker slaagde. De modulehash en actuele bronhashes staan in de ruwe uitvoer. [Referenties en planner](history-b3-reference-final-results.json)

## Reproductie

Bouw de module in dezelfde x64-ontwikkelshell met de [OCCT-wheel-SDK en pybind11 2.13.6](README.md#auditstap-b--referentiehistorie). De diagnostische vertaler wordt uitsluitend gebouwd met `-DOPUS_HISTORY_IMPORT_DIAGNOSTIC=ON`.

```powershell
cmake -S phase1/native_history -B .cache/opus-native-history-b3 -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release -DOPUS_HISTORY_IMPORT_DIAGNOSTIC=ON "-DOPUS_OCCT_WHEEL_SDK=$PWD/.cache/occt-sdk" "-DPython_EXECUTABLE=$PWD/.venv/Scripts/python.exe" "-Dpybind11_DIR=$PWD/.cache/pybind11-2.13.6/pybind11/share/cmake/pybind11"
cmake --build .cache/opus-native-history-b3
$env:PYTHONPATH = ''
.\.venv\Scripts\python.exe -B -m phase1.diagnose_history_exceptions --module-dir .cache/opus-native-history-b3 --output .cache/history-exceptions-b3-replay.json
$env:PYTHONPATH = (Resolve-Path .cache/opus-native-history-b3).Path
.\.venv\Scripts\python.exe -B -m phase1.measure_reference_budget --core pinned --trials 64 --output .cache/native-resolve-b3-replay.json
.\.venv\Scripts\python.exe -B -m phase1.verify_native_history --trials 25 --output .cache/native-resolve-b3-parity-replay.json
.\.venv\Scripts\python.exe -B -m phase1.verify_history_audit --mutations 2000 --output .cache/history-reference-b3-replay.json
```

| Ruwe uitvoer | SHA-256 |
| --- | --- |
| [Oorspronkelijke microproef](../phase0/reference-history-b3-original-replay.json) | `acf8521815cd1a7e83b3655070b3c4a454e1d7d4556fdb96f66ee59cdbfe916f` |
| [Procescontroles](history-cost-b3-results.json) | `74327d6f94918266e32954b1269bccc5682e2f2a18c72470fc442c57115879df` |
| [Vertaler en uitputting](history-exceptions-b3-final-results.json) | `7ffc13d5f6b3b92bcc6d87872a8b8b4a3615a03781ff1b217ac00305b830d03f` |
| [Reguliere native scope](native-resolve-b3-final-results.json) | `694e1c285d3f22f93a11510243d813c9ea8649c0e8fa3c72c5738ebaa3c361bf` |
| [Standaardplaat en 150 gaten](native-resolve-b3-parity-results.json) | `0a4912b185019078b15682b744a2425636e76fb29258771ee3ac20c84e088a15` |
| [Referenties en planner](history-b3-reference-final-results.json) | `322c1cf21a0339647dcd603b404862bb14c08fa774d20dfbae0c0e9616ad5be1` |
