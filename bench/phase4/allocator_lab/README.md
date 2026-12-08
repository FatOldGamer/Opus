# Allocatorproef voor Opus

De launcher gebruikt in alle armen dezelfde CPython-omgeving en dezelfde OCCT-DLL's. Hij legt per proces vast of OCCT werkelijk uit de mimalloc-heap alloceert, met de actieve purgevertraging en arenareservering. De UCRT-controle voert dezelfde launcher uit met uitgeschakelde omleiding. De privécommit is de som van gelijktijdige Windows-metingen over de procesboom. De afzonderlijke pieken per proces staan daarnaast in de ruwe uitvoer. [Windows-omleiding voor mimalloc](https://microsoft.github.io/mimalloc/overrides.html) · [Windows-geheugentellers](https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters_ex)

De onderdeelproef gebruikt vier breedtes per modelgrootte. De kleine plaat heeft drie features. De grote plaat heeft 150 doorgaande gaten en gebruikt de gewone OCCT-gatbatch. De varianten zijn UCRT, standaard-mimalloc 3.6.1, mimalloc met directe purge en directe purge met kleinere arenareservering. De hele geometrie en referenties worden per variant buiten de stopwatch gecontroleerd.

De werkbankproef draait het gewone 150-gatenonderdeel, de eerste exacte jointbewerking bij 50.000 occurrences en 120 tekenaanzichten. De botsingstaak gebruikt een analytisch geverifieerde selectie van unieke paren uit het bestaande grotere model, met contact, overlap en speling. Elke voorgrondactie moet volledig overlap hebben met het scaninterval. Affiniteit begrenst de gebruikte fysieke cores. De werkbank kan taken beurtelings toelaten wanneer de aangevraagde slots samen de grens bereiken. De hoofdprocessen zijn de benchmarkcoördinator en de werkbankprocessen die de rekenworkers starten. Met vier armen meet de proef UCRT overal, standaard-mimalloc alleen bij de workers, directe purge alleen bij de workers en directe purge bij de workers en hoofdprocessen.

Gebruik de meetwaarden per proefproces voor gepaarde verschillen. De afzonderlijk benoemde `pooled_action_p95_ms` is de p95 over de afzonderlijke werkbankacties. De herhalingen gebruiken dezelfde werkbankbron. De conclusies gelden voor deze werkbelasting en deze twee processormaskers.

## Onderdeelmetingen

Per core-instelling zijn vier gebalanceerde, gepaarde blokken uitgevoerd. Ieder proces bouwde twee keer elk van vier onafhankelijke modelvarianten per plaatgrootte. De tabel toont medianen per proefproces. De privécommit betreft de piek van hetzelfde proefproces tijdens beide plaatseries.

| Fysieke cores | Allocator | Kleine plaat p50 | 150 gaten p50 | Piek-privécommit |
| ---: | --- | ---: | ---: | ---: |
| 4 | UCRT | 34,20 ms | 308,61 ms | 152,44 MiB |
| 4 | mimalloc standaard | 32,62 ms | 287,63 ms | 186,96 MiB |
| 4 | mimalloc purge 0 | 33,19 ms | 303,50 ms | 170,69 MiB |
| 4 | mimalloc purge 0, arena 64 MiB | 32,68 ms | 292,54 ms | 169,67 MiB |
| 8 | UCRT | 34,46 ms | 307,32 ms | 154,69 MiB |
| 8 | mimalloc standaard | 32,72 ms | 273,79 ms | 199,28 MiB |
| 8 | mimalloc purge 0 | 33,34 ms | 287,72 ms | 177,69 MiB |
| 8 | mimalloc purge 0, arena 64 MiB | 33,77 ms | 286,05 ms | 179,13 MiB |

Op de grote plaat kostte direct purgen ten opzichte van standaard-mimalloc gepaard 15,93 ms bij vier cores (95%-interval 2,69 tot 30,16 ms) en 11,39 ms bij acht (6,18 tot 17,72 ms). De piekcommit daalde tegelijk met gepaard 16,84 MiB (14,55 tot 19,39 MiB) en 21,92 MiB (19,07 tot 23,73 MiB). De intervallen van de directe vergelijking met een kleinere arena omvatten nul voor tijd en commit op beide core-instellingen. Alle platewitnesses waren gelijk over de allocatorarmen en over beide core-instellingen.

De bijgewerkte audit berekende standaard-mimalloc rechtstreeks tegenover UCRT. De grote plaat won gepaard 23,75 ms [13,90–35,88 ms] op vier cores en 33,48 ms [21,34–35,76 ms] op acht cores. De extra piekcommit in het geïsoleerde proefproces was circa 35–45 MiB. Dit zijn afzonderlijke kosten en baten naast de werkbankmeting.

[Ruwe onderdeelmetingen](../allocator-plate-audit-results.json)  
SHA-256 `bed41b48c36788106a7493d7af22b7198f447815b202b5bb73ba4ea3b90f8e19`

## Werkbankmetingen en allocatorbesluit

Per core-instelling draaiden vier gebalanceerde blokken met vier allocatorarmen. Elk proefproces bood twee volledige voorgrondacties aan. Over beide core-instellingen waren alle 64 aanbiedingen volledig overlapt met hun scan. De scan bevatte steeds dezelfde 2.100 unieke paren uit het grotere model, met 700 contacten, 700 overlaps en 700 gevallen met speling. De geometrische getuigenissen, bronhashes en budgetcontroles slaagden. Op vier cores zijn per boom 15 processen geverifieerd en op acht cores 16. De late edit omvat acht afzonderlijke aanbiedingen per cel. De tabel toont het maximum. In de historische JSON heet hetzelfde veld `pooled_action_p95_ms`.

| Fysieke cores | Hoofdprocessen / rekenworkers | Late edit maximum | Scan p50 | Piek-privécommit p50 |
| ---: | --- | ---: | ---: | ---: |
| 4 | UCRT / UCRT | 1.870 ms | 8,36 s | 2.307 MiB |
| 4 | UCRT / standaard-mimalloc | 890 ms | 8,04 s | 2.617 MiB |
| 4 | UCRT / purge 0 | 1.410 ms | 8,11 s | 2.423 MiB |
| 4 | purge 0 / purge 0 | 1.323 ms | 8,25 s | 2.551 MiB |
| 8 | UCRT / UCRT | 938 ms | 6,79 s | 2.432 MiB |
| 8 | UCRT / standaard-mimalloc | 1.009 ms | 6,56 s | 2.753 MiB |
| 8 | UCRT / purge 0 | 876 ms | 6,79 s | 2.562 MiB |
| 8 | purge 0 / purge 0 | 936 ms | 6,78 s | 2.683 MiB |

Op acht cores kost standaard-mimalloc voor rekenworkers gepaard 316 MiB extra privécommit [307–346 MiB] ten opzichte van UCRT. De scan werd 236 ms korter [192–324 ms]. Direct purgen won daarvan 191 MiB terug [184–210 MiB] en kostte 208 ms extra scantijd [165–288 ms] ten opzichte van standaard-mimalloc. Op vier cores was de extra commit van standaard-mimalloc 310 MiB [279–322 MiB]. De scan werd 477 ms korter [13–546 ms]. De ruwe tabellen geven ook de gepaarde intervallen voor onderdeel, joint en tekeningen.

UCRT blijft in alle procesrollen de standaard. Direct purgen bij de hoofdprocessen naast de workers verhoogde de piekcommit nog eens met 119–130 MiB. Het verschil in gepaarde mediaan voor de late bewerking op vier cores was −100 ms met een 95%-interval van −562 tot +19 ms voor standaard-mimalloc bij de workers. De maxima vormen geen bewijs voor een verschil in de gebruikerslatentie. De aangetoonde scanwinst van circa 3,5–5,7% in dit ene werkbankmodel weegt binnen de huidige bouwvolgorde niet op tegen 310–316 MiB extra piekcommit. De allocatorwissel en daarmee de kwalificatie over vijf werkbankmodellen uit D2 zijn uitgesteld.

[Ruwe werkbankmetingen](../allocator-workbench-audit-results.json)  
SHA-256 `ba304d018972ec78b618c0d68a1540a4062e554e9129ad8d6fc920ed6825353d`

De D3-opvolging kwalificeert de onderdeelrol en echte native workerthreads elk tegen hun eigen commitbudget. [Onderdeelevaluatie, workerthreads en besluit](D3.md)

D4 vervangt de tijdtoets per variant door gekoppelde blokken en voegt instelbare allocatorprofielen toe aan Opus. [Resultaten per rol, GC-herhaling en geheugengrens](D4.md)

## Reproductie

Gebruik een x64-ontwikkelshell met de [OCCT-wheel-SDK en mimalloc-build](../../phase0/native_threads/README.md#meting-van-modeladministratie-en-allocator).

```powershell
cmake -S phase4/allocator_lab -B .cache/opus-allocator-lab -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release "-DOPUS_OCCT_WHEEL_SDK=$PWD/.cache/occt-sdk" "-DOPUS_MIMALLOC_SOURCE=$PWD/.cache/mimalloc-source/mimalloc-3.6.1" "-DOPUS_MIMALLOC_BUILD=$PWD/.cache/opus-native-thread-mimalloc" -DPython_ROOT_DIR=C:\Python314
cmake --build .cache/opus-allocator-lab
.\.venv\Scripts\python.exe -B -u -m phase4.allocator_lab.run measure .cache/opus-allocator-lab/opus_allocator_python.exe --mode plate --cores 4 8 --trials 4 --repeat 8 --output phase4/allocator-plate-audit-replay.json
.\.venv\Scripts\python.exe -B -u -m phase4.allocator_lab.run measure .cache/opus-allocator-lab/opus_allocator_python.exe --mode mixed --cores 4 8 --mixed-trials 4 --pairs 2100 --blocks 2 --output phase4/allocator-workbench-audit-replay.json
```
