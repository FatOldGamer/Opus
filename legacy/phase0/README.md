# Opus fase 0

Het headless prototype laat een bemaat rechthoekprofiel extruderen, snijdt een cilindrisch gat, rondt één lange buitenrand af en volgt een benoemd vlak en een benoemde rand door de OCCT-bewerkingen. Een extra commando splitst de plaat op halve breedte. Alle lengtes zijn in millimeters. De bemating van het profiel bestaat uit de parameters voor de rechthoek. De proef heeft geen algemene schetssolver nodig.

## Uitvoeren

Voer vanuit de werkruimte in PowerShell uit met 64-bits Python 3.14. Als de lokale `.venv` al bestaat, begin bij het eerste `-m phase0`-commando.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary :all: -r phase0\requirements.txt
.\.venv\Scripts\python.exe -m phase0 --width 40 --hole-x 10
.\.venv\Scripts\python.exe -m phase0 --width 40 --hole-x -8 --split
.\.venv\Scripts\python.exe -m phase0.verify --runs 1000 --seed 1729 --timing-trials 9 --json
.\.venv\Scripts\python.exe -m phase0.scaling --pin-physical --samples 7 --evaluations 4
```

De eerste opdracht toont welk werk de herberekening doet, welke versie publiceert, hoe de kernel de verwijzingen doorgeeft en of volledige en incrementele evaluatie hetzelfde resultaat geven. De tweede opdracht toont de geblokkeerde update met beide kandidaten per verwijzing. De verifier gebruikt dezelfde OCCT-kern en rekent de volumes, plaatmaten, vlakoppervlakken, randlengtes en de posities van de gesplitste referenties afzonderlijk analytisch na.

## Model en referenties

- De basisplaat is 40 × 24 × 10 mm. De boor staat in de basis buiten de plaat op x = −8. De gatanalyse verplaatst de boor naar x = 10, bij y = 8 en radius 2. De referenties zijn het topvlak en de lange voorste onderrand.
- De extrusie bouwt de rand opnieuw op vanuit de vaste profielrol. Binnen een OCCT-bewerking accepteert de adapter een geldige `Modified`-afstammeling of hetzelfde subobject dat aantoonbaar in de uitvoer zit via `IsSame`. De adapter registreert `Generated` voor diagnose. De code kiest bij twee kandidaten geen opvolger. Kandidaten worden geometrisch beschreven en canoniek gerangschikt voor vergelijking en rapportage.
- Bij het gat verandert de afgeronde plaat van 7 naar 8 vlakken en van 15 naar 18 randen. Voor het topvlak rapporteert de cut één `Modified`-afstammeling. De voorste onderrand blijft dezelfde topologie binnen die cut. De topologische controle bij de split vindt voor elk van beide referenties twee `Modified`-afstammelingen.
- `BRepCheck_Analyzer` valideert de gevormde B-rep. De verificatie vergelijkt per route de semantische diagnostiek en analytische invarianten binnen de ingestelde tolerantie. De diagnostiek beschrijft het beperkte testcorpus en is geen algemene equivalentietest voor willekeurige CAD-modellen.
- De booleans draaien met `SetNonDestructive(True)` en met kernelintern parallelisme uit. Een cut zonder overlap bleek een interne `Free`-vlag van het invoerlichaam te wijzigen. Daarom maakt de adapter vóór iedere opnieuw berekende cut, fillet en split één invoerkopie, inclusief geometrie en zonder mesh. De adapter zet de referenties via `ModifiedShape` over naar de kopie. Hergebruikte stages blijven gedeeld. Bij deze OCP-build is `HasErrors` niet beschikbaar op de gebruikte booleanbinding. De adapter controleert `IsDone`, een niet-lege shape en B-rep-geldigheid.
- De werkruimte bewaart de laatst gepubliceerde exacte versie in het geheugen. Een kandidaat bewaart zijn parameters en basisversie. Een lock beschermt de korte publicatiestap, die uitsluitend de actuele aanvraag op haar oorspronkelijke basis accepteert. Annulering en fouten vóór publicatie behouden de vorige exacte versie. De afzonderlijke procesproef beëindigt een rekenproces op een gecontroleerd punt vóór publicatie. Duurzame opslag valt onder de volgende bouwfase.

## Uitgevoerde rekenstappen per bewerking

| Edit vanuit de basis | Incrementeel | Volledig | Publicatie |
| --- | --- | --- | --- |
| Breedte 40 → 44 mm | Extrusie, cut, fillet | Extrusie, cut, fillet | Revisie 1 |
| Boor x = −8 → 10 mm | Cut, fillet | Extrusie, cut, fillet | Revisie 1 |
| Filletstraal 2 → 1,5 mm | Fillet | Extrusie, cut, fillet | Revisie 1 |
| Split op halve breedte | Split | Extrusie, cut, fillet, split | Revisie 0 blijft actueel |

Een aparte controle serialiseerde de native B-reps. Bij acht vergelijkingen vanaf twee afzonderlijke basisversies kwamen de incrementele en volledige resultaten per stage byte voor byte overeen op deze build. Dezelfde controle hield de drie gepubliceerde stages ongewijzigd na 256 cuts op gedeelde invoer, verdeeld over twee ThreadPools met elk maximaal zestien workers. Dit test het bekende regressiegeval waarbij de boor buiten de plaat staat.

De verifier voert per herhaling acht onafhankelijke bodies uit en varieert de volgorde waarin ze worden ingediend met seed 1729. Bij een limiet van zestien workers zijn er nog steeds acht bodytaken. De aparte schaalmeting gebruikt acht onafhankelijke bodies met elk vier volledige evaluaties inclusief split. Op Windows kan `--pin-physical` elke worker aan één logische processor van een andere fysieke core binden. De batchtijd omvat het verzenden van het werk en het terugsturen van de geometrische diagnostiek. Opstarten en voorverwarmen staan apart. Overdracht van complete B-reps maakt geen deel uit van de tijdmeting tussen processen.

## Gemeten resultaten

Gemeten op een AMD Ryzen 7 4800H met acht fysieke cores en zestien logische processors, Windows 11 build 26300, CPython 3.14.10 en OCCT 8.0.1. De definitieve verifier draaide na de isolatiefix. [Ruwe verificatieresultaten](verification-results.json)

- **Validiteit en verwijzingen.** Alle 1.000 herhalingen slaagden. De verdeling over de workerlimieten 1, 8 en 16 was 334, 333 en 333. De proef controleerde per herhaling ook acht onafhankelijke bodies. Er waren nul stille verkeerde bindingen of gedeeltelijke publicaties. Alle vier volledig en incrementeel geëvalueerde eindvormen in de native audit waren byte-identiek.
- **Ambiguïteit en herstel.** Elk van de 167 splitcases meldde twee kandidaten voor zowel het vlak als de rand en behield revisie 0. Vroege en late annulering, een afgevangen native OCCT-fout en een later aangeleverd verouderd resultaat lieten de gezaghebbende versie intact. Het geïsoleerde proces eindigde vóór publicatie met exitcode −15. Een nieuw proces leverde dezelfde geometrische diagnostiek en eindigde met code 0. De werkruimte kon daarna een geldige update publiceren.
- **Geheugen en kopieën.** De hoofdharness inclusief zijn threads piekte op 222,1 MiB working set en 121,1 MiB private commit. De afzonderlijke herstelprocessen vallen buiten deze waarden. De volledig berekende standaardketen maakt twee invoerkopieën, de volledig berekende splitketen drie. Voor de incrementele gat-, fillet- en splitwijziging zijn het er respectievelijk twee, één en één.

| Herberekening vanuit dezelfde basis | Incrementeel | Volledig |
| --- | ---: | ---: |
| Vroege breedtemaat | 15,45 ms | 15,66 ms |
| Gat toevoegen | 16,17 ms | 17,66 ms |
| Late filletstraal | 7,76 ms | 14,31 ms |

Tijden zijn medianen van negen warme metingen op deze fixture. De batch met acht onafhankelijke bodies had een mediaan van 141,59 ms met één worker, 149,81 ms met een limiet van acht en 149,80 ms met een limiet van zestien threads. De threaduitvoering via deze binding leverde ongeveer 0,95× de doorvoer van één worker. Deze proef bepaalt de oorzaak van die schaalgrens niet.

De afzonderlijke schaalproef met één proces per fysieke core kwam uit op **5,60×** versnelling. Eén voorverwarmd proces had voor dezelfde batch een mediaan van 1.001,84 ms en acht voorverwarmde processen 178,94 ms, telkens over zeven metingen. De geometrische diagnostiek was gelijk in alle uitvoermodi. De proef passeert het fase-0-streefdoel van 3× voor deze onafhankelijke batch. Opstarten en voorverwarmen duurde 1,21 s voor één en 2,51 s voor acht processen. De keten binnen één onderdeel houdt haar vaste volgorde. [Ruwe schaalmetingen](scaling-results.json)

## Diagnose van de Python-threadproef

De audit herhaalde de acht platen van 41–48 mm met een gat op x = 10 mm en een fillet met straal 2 mm. Over negen warme metingen bedroeg de mediaan 136,50 ms met één worker en 137,93 ms met acht workers, een verhouding van 0,990×. Beide uitvoeringen gebruikten gemiddeld over de batch circa één effectieve CPU-core. De exacte B-rep-digests, geometrische metingen en referentieafstamming waren voor elk werkstuk in alle metingen gelijk. [Ruwe diagnose](thread-diagnosis-results.json)

Een wachtende Python-thread kwam tijdens acht van acht opzettelijk GIL-vrijgevende native aanroepen aan de beurt en tijdens nul van acht controles die de GIL vasthielden. Voor de werkelijke OCCT-aanroepen zag de thread nul van acht observatiemomenten binnen `Cut.Build` en nul van acht binnen `Fillet.Build`. De aanroepen duurden 2,52–3,73 ms voor de cut en 0,91–1,47 ms voor de fillet. Samen met het gemeten CPU-gebruik wijst dit op serialisatie via de binding. De kortere OCCT-aanroepen maken een incidentele vrijgave moeilijker waarneembaar. [Diagnosecode](thread_diagnosis.py)

```powershell
.\.venv\Scripts\python.exe -B -m phase0.thread_diagnosis --trials 9
```

### Zelfstandige C++-proef met dezelfde OCCT-bibliotheken

De proef draaide op de Ryzen 7 4800H met één logische processor per fysieke core, in beide runs met Windows-masker `0x5555`. Beide uitvoeringen laadden dezelfde dertien OCCT-DLL's van de bestaande OCP-wheel. De C++-proef compileerde met headers uit de officiële OCCT 8.0.1-bronrelease en importbibliotheken uit die DLL's. Per uitvoermodus zijn 21 voorverwarmde batches van acht onafhankelijke platen gemeten, met de interne booleanparallelisatie uit. [C++-proef en reproductie](native_threads/README.md) · [OCCT 8.0.1-bronrelease](https://github.com/Open-Cascade-SAS/OCCT/releases/tag/V8_0_1)

| Workers | C++ p50 | C++ versnelling | Python p50 | Python versnelling |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 87,14 ms | 1,00× | 153,64 ms | 1,00× |
| 2 | 49,50 ms | 1,76× | 162,42 ms | 0,95× |
| 4 | 28,53 ms | 3,05× | 162,31 ms | 0,95× |
| 8 | 17,39 ms | **5,01×** | 156,73 ms | **0,98×** |

Met acht workers was de mediane verhouding tussen processortijd en wandkloktijd 7,16 bij C++ en 1,00 bij Python. De acht geserialiseerde eind-B-reps, geometrische metingen binnen 10⁻⁸ en referentieafstamming kwamen per plaat overeen. De aparte GIL-controles herhaalden het eerdere patroon met nul observaties binnen de gemeten `Cut.Build`- en `Fillet.Build`-aanroepen. Dezelfde DLL's kunnen dit onafhankelijke werk dus gelijktijdig uitvoeren buiten de Python-route. De meting omvat de volledige adapters en hun verschillende executors. Voor de bijdrage van de afzonderlijke bindingcalls ondersteunt de proef een verklaring op bindingsniveau, zonder die bijdrage afzonderlijk te kwantificeren. [Ruwe vergelijking](native-thread-comparison-results.json)

### Vervolgproef met modeladministratie

De vervolgproef gebruikt dezelfde acht platen, CPU-affiniteit en OCCT-DLL's. De compacte C++-route voert al de geometrische metingen en referentieafstamming uit. De uitgebreide route voegt de invoervalidatie, featurekeys, herberekeningsvolgorde en het vasthouden van de tussenstadia uit `model.evaluate` toe. De proef controleert ook dat een ongewijzigde kandidaat zijn opgeslagen tussenstadia hergebruikt. [Reproductie](native_threads/README.md#meting-van-modeladministratie-en-allocator)

| Route | Eén worker p50 | Acht workers p50 | Versnelling |
| --- | ---: | ---: | ---: |
| C++ met compacte kandidaat | 89,74 ms | 17,66 ms | 5,08× |
| C++ met uitgebreide kandidaat | 93,74 ms | 18,42 ms | 5,09× |
| Python direct via de geometriefuncties | 142,75 ms | | |
| Python via `model.evaluate` | 143,94 ms | | |

Over 32 gepaarde één-workerbatches was het mediane verschil +1,09 ms voor de uitgebreide C++-kandidaat en −0,67 ms voor `model.evaluate` ten opzichte van de directe Python-route. C++ was bij 17 van de 32 paren trager met uitgebreide administratie. De kleine verschilmetingen laten variatie tussen de paren zien. De afzonderlijke Python-profielreeks vond mediaan 0,34 ms buiten de feature- en meetaanroepen. Binnen die aanroepen vallen Python-geometriecode, binding en kernelwerk samen. De circa 66 ms uit de eerste vergelijking kan daarom niet als gemeten seriële modeladministratie worden gebruikt. [Ruwe administratieproef](adapter-bookkeeping-results.json)

Gebruik voor de schaalcurve de wandklok. De verhouding van 7,16 effectieve cores uit de eerste proef is de mediaan van momentopnamen op korte batches. Het rekenkundig gemiddelde was 6,79. In de vervolgproef zijn ruwe processcycli per batch opgenomen. Die beschrijven de hoeveelheid processorklokcycli en hebben geen vaste omzetting naar seconden. [Microsoft over QueryProcessCycleTime](https://learn.microsoft.com/en-us/windows/win32/api/realtimeapiset/nf-realtimeapiset-queryprocesscycletime)

### Vervolgproef met mimalloc

De proef wisselde de gewone Windows-allocator UCRT en mimalloc 3.6.1 af in zes paren van verse processen. Elke conditie bevatte 24 warme batches per workerinstelling. Beide condities gebruikten hetzelfde uitvoerbare bestand, dezelfde OCCT-DLL's en dezelfde kandidaatadministratie. De probe controleerde dat OCCT daadwerkelijk uit de gekozen heap alloceerde. De exacte B-reps, geometrische metingen en referentieafstamming kwamen in beide condities overeen. [Ruwe allocatorproef](allocator-results.json)

| Workers | UCRT p50 | mimalloc p50 | Kortere wandtijd |
| ---: | ---: | ---: | ---: |
| 1 | 94,66 ms | 79,09 ms | 16,5% |
| 2 | 50,09 ms | 42,38 ms | 15,4% |
| 4 | 29,38 ms | 23,30 ms | 20,7% |
| 8 | 18,76 ms | 15,86 ms | 15,5% |

Bij acht workers was mimalloc sneller in alle zes procesparen. De mediane gepaarde snelheidsverhouding was 1,18×. De mediane processcycli daalden daar van 365,5 naar 307,1 miljoen. De opschaling ten opzichte van de eigen één-workertijd bleef rond 5×, met 5,04× voor UCRT en 4,99× voor mimalloc. Het mediane piekcommit steeg van 14,03 naar 163,88 MiB. De mediane piek van het werkgeheugen steeg van 22,80 naar 43,35 MiB. Beoordeel dit tijd-geheugenverschil bij de kandidaatselectie voor een native werkbank. [Opzet en reproduceeropdracht](native_threads/README.md#meting-van-modeladministratie-en-allocator)

## Kernel en licentie

Deze proef gebruikt native Open CASCADE Technology 8.0.1 via OCP 8.0.1.1, verpakt als `cadquery-ocp-novtk==8.0.1.1.0`. Python houdt de proef klein. De OCCT-bewerkingen zelf draaien in de native kern. OCP gebruikt Apache 2.0 voor de bindingscode. OCCT gebruikt LGPL 2.1 met de OCCT-uitzondering. De afhankelijkheid wordt lokaal geïnstalleerd en is geen meegeleverd distributiepakket van Opus. [OCP 8.0.1.1](https://github.com/CadQuery/OCP/releases) · [OCP-licentiegegevens](https://github.com/CadQuery/OCP/blob/master/README.md) · [OCCT-licentie](https://occt3d.com/dev/doc/overview/html/occt_public_license.html)
