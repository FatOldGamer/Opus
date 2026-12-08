# Native schaalproef voor acht onafhankelijke platen

De C++-proef voert de keten uit de historische fase-0-threadmeting uit. Iedere batch rekent de acht platen van 41 tot en met 48 mm met hetzelfde gat en dezelfde fillet. De seriële proef loopt direct en de parallelle proef start twee, vier of acht `std::jthread`-workers. Binnen de cut staat intern parallelisme uit. Het opzetten van threads valt binnen de gemeten batchtijd. Voorverwarmen, vergelijken en eventueel schrijven van B-reps vallen erbuiten.

Gebruik een x64-ontwikkelshell met CMake en het OCCT 8.0.1 C++-pakket. Voor de nauwste vergelijking is het SDK-artefact zonder VTK van de `v8.0.1.1.0` OCP-build geschikt. Leg daarvan de herkomst en SHA-256 vast. Een zelfstandig gebouwd 8.0.1-pakket meet de native route met zijn eigen buildconfiguratie. [OCP-buildrecept](https://github.com/CadQuery/ocp-build-system/tree/v8.0.1.1.0#development) · [OCCT-bronrelease](https://github.com/Open-Cascade-SAS/OCCT/releases/tag/V8_0_1)

```powershell
$occtSdkCmake = (Resolve-Path .cache\occt-sdk\cmake).Path
$occtSdkBin = (Resolve-Path .cache\occt-sdk\bin).Path
$env:Path = "$occtSdkBin;$env:Path"
cmake -S phase0/native_threads -B .cache/opus-native-thread-build -DOpenCASCADE_DIR="$occtSdkCmake"
cmake --build .cache/opus-native-thread-build --config Release
.\.cache\opus-native-thread-build\Release\opus_native_threads.exe 9 .cache/native-thread-breps
```

Bij een generator met één buildconfiguratie staat het programma in de hoofdmap van de build. Gebruik daarbij `-DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release` bij het configureren. De JSON bevat wandkloktijd, processortijd en de verhouding tussen de medianen. Het programma controleert elke B-rep byte voor byte en vergelijkt de referenties en hun gemeten eigenschappen met de seriële uitgangsreeks. Het stopt bij een afwijking.

Vergelijk de B-rep-bestanden uit de tweede parameter met de Python-digests om gelijkheid tussen C++ en OCP op dezelfde kernelbuild te toetsen.

```powershell
$python = Get-Content -Raw phase0/thread-diagnosis-results.json | ConvertFrom-Json
foreach ($witness in $python.witnesses) {
    $name = [int]$witness.width_mm
    $digest = (Get-FileHash ".cache/native-thread-breps/$name.brep").Hash.ToLowerInvariant()
    if ($digest -ne $witness.brep_sha256) { throw "B-rep verschilt voor breedte $name mm" }
}
```

## Vergelijking met de DLL's van Opus

Voor de Windows-wheel `cadquery-ocp-novtk` 8.0.1.1.0 kan de proef rechtstreeks linken met de geladen OCCT-DLL's van Opus. Gebruik de uitgepakte officiële bronrelease `V8_0_1` voor de headers. CMake genereert die bij het configureren. Het bouwt de OCCT-DLL's in deze stap niet opnieuw. Gebruik een x64-ontwikkelshell met CMake, Ninja en MSVC. [OCCT-bronrelease](https://github.com/Open-Cascade-SAS/OCCT/releases/tag/V8_0_1) · [OCP-buildrecept](https://github.com/CadQuery/ocp-build-system/blob/main/.github/actions/build-occt-sdk/action.yml)

```powershell
cmake -S .cache/occt-source/OCCT-8_0_1 -B .cache/occt-sdk -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release -DCMAKE_EXPORT_NO_PACKAGE_REGISTRY=ON -DINSTALL_DIR_INCLUDE=include -DBUILD_MODULE_FoundationClasses=ON -DBUILD_MODULE_ModelingData=ON -DBUILD_MODULE_ModelingAlgorithms=ON -DBUILD_MODULE_Visualization=OFF -DBUILD_MODULE_ApplicationFramework=OFF -DBUILD_MODULE_DataExchange=OFF -DBUILD_MODULE_Draw=OFF -DUSE_FREETYPE=OFF -DUSE_TBB=OFF -DUSE_OPENGL=OFF -DUSE_VTK=OFF
$opusLib = (Get-Command lib.exe).Source
.\.venv\Scripts\python.exe -m phase0.native_threads.wheel_imports .venv/Lib/site-packages/cadquery_ocp_novtk.libs .cache/occt-sdk/lib --lib-exe $opusLib
$opusSdk = (Resolve-Path .cache/occt-sdk).Path
cmake -S phase0/native_threads -B .cache/opus-native-thread-wheel -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release "-DOPUS_OCCT_WHEEL_SDK=$opusSdk"
cmake --build .cache/opus-native-thread-wheel
.\.venv\Scripts\python.exe -m phase0.native_threads.compare .cache/opus-native-thread-wheel/opus_native_threads.exe --trials 21 --header-archive .cache/occt-v8.0.1-source.zip --output phase0/native-thread-comparison-replay.json
```

Het vergelijkingsscript gebruikt dezelfde acht fysieke cores voor beide uitvoeringen en controleert het CPU-masker van het C++-proces. Het legt de SHA-256 van de werkelijk gedeelde DLL's en de B-reps vast. Per plaat vergelijkt het ook maten, topologie, de benoemde referenties en hun afstamming. De stopwatch meet de volledige batch inclusief de executor en controles die onderdeel zijn van de adapter. Sorteren en vergelijken van de opgeslagen uitkomsten vallen buiten het meetinterval.

## Meting van modeladministratie en allocator

De optie `--bookkeeping` voert per trial dezelfde plaatvolgorde uit met de compacte en uitgebreide C++-kandidaat. De uitgebreide route valideert invoer en bewaart de featurekeys, tussenresultaten, herberekeningsvolgorde en meetuitvoer. Ze gebruikt dezelfde OCCT-bewerkingen en referentieafstamming. De meting omvat de volledige batch en de aanmaak en het samenvoegen van workerthreads. Een afzonderlijke profielronde verdeelt de één-workertijd. De Python-controle gebruikt `model.evaluate` en een directe route via dezelfde Python-geometriefuncties en houdt in beide routes de tussenstadia vast. Beide controles vergelijken geometrie en referenties buiten de timer.

```powershell
.\.venv\Scripts\python.exe -m phase0.native_threads.followup bookkeeping .cache/opus-native-thread-wheel/opus_native_threads.exe --trials 32 --output phase0/adapter-bookkeeping-replay.json
```

De allocatorproef gebruikt één C++-executable met de officiële mimalloc-omleiding voor de dynamische Windows C-runtime. Bouw die met het uitgepakte mimalloc 3.6.1-archief. Elke conditie begint in een vers proces en de volgorde wisselt per paar. In elke conditie controleert de proef vóór het modelwerk of een standaard OCCT-allocatie echt in de gevraagde heap terechtkomt. De gewone UCRT en mimalloc worden met dezelfde kandidaatadministratie, DLL's en CPU-affiniteit vergeleken. [mimalloc 3.6.1](https://github.com/microsoft/mimalloc/tree/v3.6.1) · [Windows-omleiding](https://microsoft.github.io/mimalloc/overrides.html)

```powershell
$opusSdk = (Resolve-Path .cache/occt-sdk).Path
$opusAllocator = (Resolve-Path .cache/mimalloc-source/mimalloc-3.6.1).Path
cmake -S phase0/native_threads -B .cache/opus-native-thread-mimalloc -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release "-DOPUS_OCCT_WHEEL_SDK=$opusSdk" "-DOPUS_MIMALLOC_SOURCE=$opusAllocator"
cmake --build .cache/opus-native-thread-mimalloc
.\.venv\Scripts\python.exe -m phase0.native_threads.followup allocator .cache/opus-native-thread-mimalloc/opus_native_threads.exe --allocator-dir .cache/opus-native-thread-mimalloc --allocator-archive .cache/mimalloc-v3.6.1.zip --rounds 6 --trials 4 --output phase0/allocator-replay.json
```

Versnellingen komen uit de wandkloktijden. De JSON bevat tevens ruwe processcycli via `QueryProcessCycleTime` en de oude CPU-tijd ter vergelijking. De cycli worden niet omgerekend naar seconden of effectieve cores. [Microsoft over de cyclusteller](https://learn.microsoft.com/en-us/windows/win32/api/realtimeapiset/nf-realtimeapiset-queryprocesscycletime)

## Meetcorrecties uit de audit

De proeven draaiden op dezelfde Ryzen 7 4800H met OCCT 8.0.1. De waarden hieronder zijn gemeten op testmodellen. [Audit Opus – parametrische CAD-basis](../../input/Audit%20Opus%20%E2%80%93%20parametrische%20CAD-basis.docx)

### Uitvoerpoorten bij herberekening

De uitgangstoestand was steeds een eerder exact opgebouwd model. De referentiemeting schakelde alleen de poortvergelijking uit en hergebruikte dezelfde ongewijzigde prefix. Met gelijke uitvoer bleef een gewijzigde blinde boring buiten de plaat. Met gewijzigde uitvoer verplaatste de boring zich naar binnen en verwijderde analytisch 2π mm³. De 150 doorgaande gaten waren al aanwezig. De extra blinde boring en de volgende afronding doorliepen de normale poortvergelijking.

| Plaat en wijziging | Zonder poort p50 / p95 | Met poort p50 / p95 | Gepaarde Δ p50 | Eén losse poort p50 / p95 |
| --- | ---: | ---: | ---: | ---: |
| Drie features, gelijke uitvoer | 35,24 / 46,01 ms | 16,87 / 20,70 ms | −18,62 ms | 1,20 / 2,28 ms |
| Drie features, gewijzigde uitvoer | 40,79 / 49,16 ms | 48,15 / 58,63 ms | +6,51 ms | 1,60 / 3,18 ms |
| 150 gaten, gelijke uitvoer | 285,22 / 334,08 ms | 138,75 / 161,58 ms | −147,93 ms | 42,93 / 51,81 ms |
| 150 gaten, gewijzigde uitvoer | 312,67 / 362,68 ms | 398,57 / 433,35 ms | +77,59 ms | 39,49 / 51,97 ms |

Per geval zijn 25 paren en vijf afzonderlijke profielmetingen vastgelegd. De nametingen vergeleken elke uitkomst met volledige herberekening, inclusief benoemde referenties. Bij de 150-gatenplaat met gewijzigde uitvoer serialiseerden de twee herberekende features samen vier B-reps (498.372 bytes). De mediaan van de vier serialisaties samen was 78,29 ms. De vier SHA-256-berekeningen kostten samen 0,33 ms. De proef is beperkt tot onderdeelherberekening.

```powershell
.\.venv\Scripts\python.exe -B -m phase1.benchmark_output_ports --trials 25 --profile-trials 5 --holes 150 --threads 4 --output phase1/output-port-replay.json
```

[Script](../../phase1/benchmark_output_ports.py) · [Meetbestand](../../phase1/output-port-results.json)  
SHA-256 `4eebc2b7e00c93c360dc8757e08f70a0416cc99dc53e2c94192a8d51774a36c9`

### Aanroepen binnen een feature

Per taal zijn 32 paren van acht platen gemeten, telkens met één worker en afwisselende volgorde. Elk paar vergelijkt een proef zonder en met meetpunten. De C++- en Python-blokken wisselden ook van volgorde. Zonder meetpunten waren de p50/p95 148,01/176,38 ms voor Python en 96,42/131,32 ms voor C++. Het gepaarde verschil door instrumenteren had een mediaan van +6,94 ms in Python en +4,58 ms in C++, met spreiding in beide richtingen. Alle B-reps en referenties voldeden aan de pariteitscontrole.

| Route en feature | Totaal | Kopie | Build | Validatie | Historie | Topologie | Overig |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Python extrusie | 1,587 | | 0,081 | 1,127 | 0,010 | 0,046 | 0,306 |
| C++ extrusie | 1,401 | | 0,071 | 1,156 | 0,002 | 0,001 | 0,163 |
| Python cut | 7,656 | 0,833 | 2,803 | 0,911 | 2,633 | 0,098 | 0,199 |
| C++ cut | 5,055 | 0,830 | 3,057 | 0,948 | 0,003 | 0,002 | 0,133 |
| Python afronding | 7,007 | 1,092 | 0,991 | 1,073 | 2,624 | 0,576 | 0,505 |
| C++ afronding | 3,778 | 1,049 | 1,022 | 1,168 | 0,005 | 0,021 | 0,427 |
| Python geometrische meting | 2,324 | | | 1,041 | | 0,468 | 0,794 |
| C++ geometrische meting | 1,789 | | | 1,111 | | 0,037 | 0,616 |

De tabel bevat medianen in milliseconden per plaat en per meetpunt. De medianen hoeven niet op te tellen. De kopie omvat het valideren van de kopie en overzetten van referenties. De validatiekolom betreft de uitvoer. De historiesectie omvat OCCT-historieaanroepen en het verwerken van de uitkomst. Topologie omvat het doorlopen van subvormen en het opvragen van grenzen. In de Python-proef ging 37,6% van de cut-tijd en 14,5% van de afrondingstijd naar `Build`, op basis van de opgetelde tijden. De geschiedenissecties van cut en afronding samen namen per acht platen mediaan 43,45 ms in Python en 0,067 ms in C++ in beslag. Dit lokaliseert het meeste tijdsverschil in de historiesectie. De bijdrage van binding, conversie en verwerking binnen die sectie is nog onbekend.

```powershell
.\.venv\Scripts\python.exe -B -m phase0.native_threads.feature_calls --exe .cache/opus-native-thread-wheel/opus_native_threads.exe --dll-dir .venv/Lib/site-packages/cadquery_ocp_novtk.libs --rounds 4 --trials 8 --output phase0/feature-call-replay.json
```

[Script](feature_calls.py) · [Meetbestand](../feature-call-results.json)  
SHA-256 `a61dc1bc2cc0a51d04eb8586b5066b8fa4cfa6093747ebb605810199264970d1`

### Persistente native workerpool

De proef wisselde nieuwe en persistente C++-threads af in 20 paren per conditie. Beide varianten gebruikten dezelfde UCRT, OCCT-DLL's, CPU-affiniteit, taakvolgorde en vaste verdeling van platen over de threads. Voor de persistente pool viel het starten van de threads buiten de batchtijd. Per batch zijn de B-rep van elke plaat, de B-reps van het benoemde vlak en de benoemde rand, de geometrische metingen en de referentieafstamming gecontroleerd. De eerste acht eindlichamen kwamen ook byte voor byte overeen met de eerdere native proef.

| Batch | Workers | Nieuwe threads p50 / p95 | Persistente pool p50 / p95 |
| ---: | ---: | ---: | ---: |
| 8 | 1 | 93,33 / 112,09 ms | 94,05 / 117,15 ms |
| 8 | 8 | 19,60 / 23,61 ms | 18,19 / 24,21 ms |
| 32 | 1 | 373,91 / 427,18 ms | 373,50 / 393,77 ms |
| 32 | 8 | 74,86 / 93,22 ms | 74,76 / 89,48 ms |
| 128 | 1 | 1.529,39 / 1.681,67 ms | 1.526,02 / 1.654,89 ms |
| 128 | 8 | 295,49 / 320,91 ms | 294,39 / 333,12 ms |

Met behoud van de pool was de opschaling ten opzichte van één worker 5,17×, 5,00× en 5,18× voor respectievelijk 8, 32 en 128 platen. Voor elke vergelijking van nieuwe met persistente threads omvatte het gepaarde 95%-bootstrapinterval een tijdsverhouding van 1,00×. De mediane som van de per-thread gemeten rekenintervallen gebruikte bij acht persistente workers respectievelijk 31,9%, 43,6% en 39,8% meer cycli dan bij één. De extra cycli blijven dus ook wanneer de threads blijven bestaan en vallen binnen de intervallen waarin de workers hun jobs uitvoeren. De proef identificeert de oorzaak van die extra cycli niet. [Microsoft over de per-thread cyclusteller](https://learn.microsoft.com/en-us/windows/win32/api/realtimeapiset/nf-realtimeapiset-querythreadcycletime)

```powershell
.\.venv\Scripts\python.exe -B -m phase0.native_threads.pool_probe .cache/opus-native-thread-wheel/opus_native_threads.exe --trials 20 --output phase0/worker-pool-replay.json
```

[Script](pool_probe.py) · [Meetbestand](../worker-pool-results.json)  
SHA-256 `6bf82ef679d3ff46e7dc982dfaaeb36ea0b3cf2b2d6140b757f96794ad34a08e`

### Geheugen van mimalloc per proces

De meetproef vergelijkt UCRT, de standaardinstelling van mimalloc 3.6.1 en mimalloc met `MIMALLOC_PURGE_DELAY=0`. De losse processen rekenen acht batches van acht platen met acht threads. Per instelling zijn vijf verse processen gemeten. In de gelijktijdige proef rekenen zestien identieke processen elk twee batches van acht platen, met één worker per proces. Alle condities controleren de geometrie en referenties. De gezamenlijke commit telt het door Windows gecommitteerde privégeheugen op. De gesommeerde working sets kunnen gedeelde DLL-pagina's meermaals tellen. [Microsoft over de Windows-geheugentellers](https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters_ex)

| Meting in MiB | UCRT | mimalloc standaard | mimalloc purge 0 |
| --- | ---: | ---: | ---: |
| Eén proces, privécommit bij binnenkomst in `main`, mediaan | 2,46 | 5,11 | 5,11 |
| Eén proces, piekcommit, mediaan | 15,57 | 165,65 | 127,41 |
| Eén proces, privécommit direct na vrijgave van bodies, mediaan | 11,62 | 163,08 | 8,64 |
| Eén proces, piek-working-set, mediaan | 23,93 | 43,88 | 22,81 |
| Zestien processen, gezamenlijk privécommit vóór modelwerk | 52,62 | 81,68 | 81,62 |
| Zestien processen, hoogste bemonsterde gezamenlijke privécommit | 72,68 | 411,69 | 262,69 |
| Zestien processen, hoogste bemonsterde som van working sets | 257,15 | 262,72 | 261,92 |

De grote commitstijging kwam op gang tijdens de geometriewerklast. Direct purgen verlaagde vooral de commit na vrijgave. Beide observaties gelden voor deze native platenproef. Het besluit per procesrol vereist de 150-gatenplaat en de gemengde werkbank, inclusief timing met de getunede instelling.

```powershell
.\.venv\Scripts\python.exe -B -m phase0.native_threads.memory .cache/opus-native-thread-mimalloc/opus_native_threads.exe --output phase0/allocator-memory-replay.json
```

[Script](memory.py) · [Meetbestand](../allocator-memory-results.json)  
SHA-256 `53c26dd1b2f568d6858439800015be4f9b9eddebdb63430f51b6a69b1f25a3d7`
