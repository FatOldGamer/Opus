# Opus fase 1

Opus is een lokale desktopeditor voor parametrische onderdelen. De editor bewaart maten, schetsconstraints, de featurevolgorde en benoemde geometrische verwijzingen. De exacte geometrie komt uit OCCT 8.0.1. Het rekenproces publiceert de gevalideerde revisie aan de interface terwijl een afzonderlijk proces de 3D-mesh opbouwt.

## Openen en bewerken

Start in de werkruimte met de Python-omgeving uit fase 0. Als die ontbreekt, maak haar aan en installeer de vastgepinde OCCT-binding.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary :all: -r phase0\requirements.txt
.\.venv\Scripts\python.exe -m phase1
```

1. De editor opent met een bemate plaat. Dubbelklik op `breedte`, voer bijvoorbeeld `150 mm` in het parameterpaneel in en klik op **Toepassen**. Een andere maat kan naar `breedte / 3` verwijzen. Opus ondersteunt lengte-eenheden `mm`, `cm`, `m` en `inch` en hoeken in `deg`.
2. Open **Schets** voor de opgeloste XY-schets, punten, lijnen, cirkels en constraints. Geef bij een constraint de namen van de betreffende elementen op. Scheid de twee coördinaten van een expliciete `fix` met `|`. De profielvolgorde bepaalt de gesloten contour van de basefeature. De inspector toont het aantal vrijheidsgraden en het grootste residu.
3. Bewerk bestaande features via de boom of voeg een gat, afronding, afschuining of lineair gatenpatroon toe. Voor een rotatieonderdeel is er een aparte optie onder **Bestand**. Onder **Verwijzingen** staan de benoemde vlakken en randen met hun status. Een ontbrekende of dubbelzinnige vereiste referentie stopt de afhankelijke bewerking.
4. Sleep met de linkerknop om de 3D-weergave te draaien en met de rechterknop om te verschuiven. Gebruik het wiel voor zoom en een klik voor vlakselectie. **Pas in beeld** centreert het onderdeel.
5. Gebruik `Ctrl+Z` voor undo, `Ctrl+Y` voor redo, `Esc` voor annuleren en `Ctrl+S` voor opslaan. Bij opslaan schrijft Opus de actuele exacte bron naar een `.opus`-bestand. Bij heropenen berekent OCCT het onderdeel opnieuw. Undo en redo gelden binnen de bewerksessie.

Een eerder opgeslagen onderdeel kan direct worden geopend met `python -m phase1 pad-naar-onderdeel.opus`, vanuit dezelfde Python-omgeving.

## Werking en reikwijdte

- De 2D-solver verdeelt de schets in onafhankelijke oplossingsgebieden en rapporteert rang, residu, bewezen redundantie, tegenstrijdige maatdoelen en resterende vrijheid. De diagnose kan expliciete constraintnamen tonen en onderscheidt lokale rangafhankelijkheid van een bewezen conflict. Startpunten bepalen bij meerwaardige problemen welke oplossingstak de solver volgt. Conflicterende of niet-geconvergeerde schetsen blokkeren een exacte update.
- Herberekening gebruikt dezelfde OCCT-adapter voor een volledige en een incrementele evaluatie. Na een gewijzigde feature kan de evaluator afhankelijke bewerkingen overslaan als de exacte B-rep, benoemde verwijzingen en herkomst gelijk blijven. Een niet-actuele werkgeneratie kan de laatste geldige versie niet vervangen. Na exacte publicatie blijft een oudere mesh herkenbaar in beeld terwijl de nieuwe mesh wordt opgebouwd. Vlakselectie is beschikbaar zodra de mesh bij de actuele revisie hoort.
- De voortzetting van geometrische verwijzingen gebruikt OCCT-afstamming en profielpunt-ID's. Een unieke selectie in het actuele resultaat kan de bronfeature, rol en bijbehorende schetsentiteiten opslaan. Als een alias op een andere bronrand uitkomt of de afstamming meerdere kandidaten oplevert, blokkeert Opus de afhankelijke bewerking. Selecteer een unieke benoemde vervanging voor expliciet herstel. Oudere bestanden met tekstuele ankernamen blijven leesbaar.
- Het projectbestand is een versiegebonden SQLite-bestand met een checksum. Opslaan bouwt een nieuw bestand in dezelfde map en vervangt na een geslaagde transactie het doelbestand. Opslag bevat de parametrische bron. Heropenen bouwt een nieuwe kernelcache en opent een nieuwe bewerksessie.
- Deze fase werkt op één body uit één gesloten XY-polygonale contour, met extrusie en rotatie om de Y-as, blinde of doorgaande cilindrische gaten, fillets, chamfers en lineaire gatenpatronen. Gaten worden vanaf een horizontaal referentievlak gemeten. Cirkels zijn beschikbaar als schetsentiteiten en constraintinvoer. De 3D-kijker gebruikt CPU-tessellatie en een orthografische Tk-renderer met benaderende diepteordening.

## Rekenplanner

De onderdeelwerkbank plant openen, wijzigen en undo/redo standaard als interactieve rekenopdrachten. Op een Windows-werkstation met acht beschikbare fysieke cores gebruikt de editor een vast slot met vier OCCT-threads. Het tweede slot krijgt zelfstandige onderdeelopdrachten die via `Worker.submit_batch` worden aangeboden. Op kleinere machines past het budget zich aan de beschikbare cores aan. Zonder bruikbare processortopologie draait één serieel slot.

Het interactieve slot bewaart de laatst geaccepteerde kerneltoestand voor incrementele updates. Een snellere gatbatch behoudt de modelvolgorde en de geometrische referenties. Bij een late wijziging achter een lange reeks onafhankelijke doorlopende gaten kan de berekening één exact tussenresultaat van de ongewijzigde reeks bewaren. Een volgende wijziging mag daarop voortbouwen zolang die reeks dezelfde featuretoestand heeft. Alleen de actuele, geaccepteerde opdracht kan een revisie publiceren. De weergave gebruikt na acceptatie een afzonderlijk proces.

De batchcontrole toetst of iedere gatdoorsnede geheel binnen het oorspronkelijke vlakke polygonprofiel ligt en of de gereedschappen elkaar vrijlaten. Daarmee werkt de batch ook op de geteste convexe en concave vijfhoeken. Bij een gat in een uitsparing of twee overlappende gereedschappen volgt de gewone volgorde. Gerichte proeven vergelijken het resultaat met de volledige evaluatie en de opeenvolgende OCCT-sneden. [Herberekening en gatbatch](verify_query.py) · [Referentiemutaties](verify_references.py)

De proef verplaatste een gat van x = 500 mm naar x = 400 mm buiten een plaat van 120 × 72 mm. Die wijziging liet de geometrie gelijk en bouwde één feature opnieuw op tegenover drie bij een volledige evaluatie. Een gat dat materiaal raakte bouwde ook de afhankelijke afronding opnieuw. De proef onderbouwt gelijkheidscontrole in de onderdeelroute. De winst voor assemblages, botsingen en tekeningen heeft een eigen meetcriterium. Bij de 150-gatsplaat kwamen de B-repvingerafdruk, benoemde verwijzingen en metingen overeen bij 1, 2, 4 en 8 OCCT-threads op deze machine.

De referentieproef draaide vier sjablonen met elk 500 varianten. De controles braken af bij de eerste afwijking van de verwachte geometrie of referentiestatus. `silent_wrong_bindings` is in het bewaarde rapport een vaste waarde na geslaagde controles. De 1.250 onopgeloste referenties waren opzettelijke wijzigingen van herkomst, splitsingen of verwijderingen. Het percentage van 62,5% beschrijft de gekozen testmix. [Mutatieresultaten](reference-mutation-results.json)

```powershell
.\.venv\Scripts\python.exe -m phase1.verify_query
foreach ($cores in 1,2,4,8) { .\.venv\Scripts\python.exe -m phase1.verify_query --plate-threads $cores }
.\.venv\Scripts\python.exe -m phase1.verify_references --mutations 2000
```

Actieve planneropdrachten reserveren fysieke cores en geschat tijdelijk geheugen in een gedeeld register. Onderdeel-, samenstellings- en tekenwerkbanken gebruiken hetzelfde register. Voorrangsopdrachten krijgen eerder beschikbare ruimte. Een geannuleerde aanvraag geeft haar plek in de wachtrij vrij. De reservering voor een gestarte opdracht volgt het rekenproces tot afronding of beëindiging.

Het geheugenbudget voor planneropdrachten is standaard de helft van het zichtbare fysieke geheugen en is instelbaar met `OPUS_COMPUTE_RAM_MIB`. De reserveringen schatten de werkruimte per actieve opdracht. De werkelijke private commit omvat daarnaast onder meer de werkbank, opgestarte processen en documentcaches. Voor Windows-machines met meerdere processorgroepen gebruikt de planner Windows CPU Sets. [Budgetverificatie](verify_compute_budget.py) · [Coredetectie](verify_cpu_topology.py)

`phase1.planner.Planner` berekent gewone `Document`- en `PartJob`-objecten met de bestaande onderdeelevaluator. Gebruik de planner als contextmanager en geef `slots`, `threads_per_job` en één toegestane logische processor per fysieke core op. De planner verdeelt die cores over vaste, van elkaar gescheiden OCCT-processen. `submit(document, interactive=True)` zet de aanvraag voor wachtende batchtaken. Een bezet slot rondt zijn lopende opdracht af. Wachtende aanvragen kunnen via hun ticket worden geannuleerd.

`ticket.result()` levert onder meer de exacte geometrische metingen, benoemde referenties en tijdstempels. Met `PartJob(..., include_brep=True)` is ook de geserialiseerde B-rep beschikbaar. Een `previous_document` geeft een expliciete basis voor incrementele evaluatie. De aanroeper beslist welke resultaten hij publiceert.

De benchmark biedt op de testmachine met acht cores één interactieve breedtewijziging aan zodra alle slots bezet zijn. Elk meetblok bevat voor elke threadverdeling dezelfde batch van zestien onafhankelijke 150-gatsplaten. Elk resultaat wordt vergeleken met een seriële berekening van dezelfde variant. [Meetresultaten](../phase4/planner-results.json)

```powershell
.\.venv\Scripts\python.exe -m phase1.verify_planner -v
.\.venv\Scripts\python.exe -m phase1.verify_compute_budget -v
.\.venv\Scripts\python.exe -m phase1.verify_cpu_topology -v
.\.venv\Scripts\python.exe -u -m phase4.planner_benchmark --output phase4/planner-replay.json
```

De desktopproef met de planner haalde 7,69 ms p95 voor zichtbare feedback op de 30-gatsplaat en 392 ms p95 voor exact publiceren na de late wijziging op de 150-gatsplaat. De vroege breedtewijziging gebruikte één OCCT-gatbatch met vier beschikbare threads. De geometrie en twintig benoemde verwijzingen kwamen overeen met de seriële berekening. [Desktopmeetgegevens](ui-planner-results.json)

## Acceptatie uitvoeren

Voer beide opdrachten afzonderlijk uit om invloed van een concurrerende benchmark te vermijden. De desktopproef heeft een zichtbare Windows-sessie nodig. De uitgebreide native proef rekent meerdere malen de volledige plaat met 150 afzonderlijke OCCT-cuts uit.

```powershell
.\.venv\Scripts\python.exe -B -m phase1.verify --trials 60 --json
.\.venv\Scripts\python.exe -B -m phase1.verify --sketch-only --json
.\.venv\Scripts\python.exe -B -m phase1.verify_ui --trials 100 --medium-edits 60
```

De referentie voor het meetprotocol en de fasecriteria staat in het [architectuur- en uitvoeringsplan](../CAD-architectuur-en-uitvoeringsplan.md).

## Native meetresultaten

Gemeten op de lokale Windows 11-machine met AMD Ryzen 7 4800H, 16 logische processors, Python 3.14.10 en OCCT 8.0.1. De warme exacte wijziging van de laatste gatradius op de 150-gats plaat passeerde de norm van 1 seconde met **p95 244,49 ms** en een mediaan van **222,56 ms** over 60 metingen. Elke herhaling rekende één gat opnieuw uit en valideerde de eindbody. [Native meetdata](verification-results.json)

| Geprofileerde wijziging op de 150-gats plaat | Incrementeel | Volledig | Uitgevoerde OCCT-features via incrementeel pad |
| --- | ---: | ---: | ---: |
| Breedte 1.200 → 1.201 mm | 13.872 ms | 11.013 ms | 151 |
| Eerste gatradius 1,50 → 1,65 mm | 11.890 ms | 10.400 ms | 150 |
| Laatste gatradius 1,50 → 1,65 mm | 244 ms | 10.032 ms | 1 |

Dit zijn afzonderlijke profielruns, naast de 60 warme metingen. In de vroege breedte-edit ging van de 13.872 ms ongeveer 0,29 ms naar de schetssolve, 13.714 ms naar featurebewerkingen en 156 ms naar eindvalidatie. De keten van 150 cuts op hetzelfde lichaam blijft serieel. De native benchmark piekte op 373,1 MiB working set en 273,4 MiB private commit voor zijn eigen proces.

Beide platen met 30 en 150 gaten passeerden de geometrische orakels voor basis, vroege breedte, eerste gatradius en laatste gatradius. Volledige en incrementele evaluatie gaven dezelfde schetsoplossing en diagnostiek. Het orakel controleerde onafhankelijk de B-rep, het analytische volume, het aantal gaten, hun hartlijnen, radii en doorlopende diepte en de verwachte benoemde vlakken en randen. Tien kernfeatureproeven, de randproef na het cyclisch herordenen van het profiel, de opslagcontrole en de revisie- en annuleringsproeven slaagden.

De schetsproef uit het plan doorliep alle 60 invoerstappen van 20 naar 22 mm voor zowel 40 als 200 constraints. In de losse variant bleef de breedte van de andere rechthoeken 20 mm. In de gekoppelde variant werd iedere rechthoek 22 mm. De proef vergeleek alle hoekpunten bij elke stap en controleerde rang en residu. De tijdstempels beschrijven het invoerpad. De headless herhaling meet de solver per stap. [Schetsmeetdata](sketch-results.json)

## Desktopresultaten

| Acceptatiecriterium | Meting | Norm |
| --- | ---: | ---: |
| Zichtbare feedback op de 30-gats plaat, 100 herhalingen | p95 **29,28 ms** | ≤100 ms |
| Publicatie van de exacte late wijziging op de 150-gats plaat, 60 herhalingen | p95 **507,57 ms** | ≤1.000 ms |

De feedbacktijd loopt van **Toepassen** in het parameterpaneel tot de eerste waargenomen gewijzigde statuspixel op het Windows-bureaublad. Alle 100 kleurveranderingen werden waargenomen. De exacte-desktopmeting loopt van het wijzigingscommando tot de actuele gevalideerde revisie, bemating en verwijzingen beschikbaar zijn in de editor. Het afzonderlijke weergaveproces bleef actief tijdens de exacte reeks. De langzaamste exacte publicatie duurde 934,22 ms.

In drie aparte vervolgproeven stond de 3D-weergave van de actuele 150-gats revisie na **3,78–3,94 s** op het canvas. De exacte revisie was in die proeven na 292–312 ms beschikbaar. De kijker markeert de oudere mesh tijdens dit interval en koppelt vlakselectie aan de getoonde actuele revisie. De live desktopproeven controleerden ook rotatie, pan, zoom, passend maken, vlakselectie, drie snel opeenvolgende wijzigingen, late annulering vóór publicatie, undo/redo, heropenen en behoud van de exacte toestand bij een ongeldige expressie. [Desktopmeetdata](ui-results.json)

## Auditstap A — uitvoerpoorten

Elke `FeatureResult` houdt een proceslokale cache voor zijn exacte stage bij. De poort vergelijkt eerst vormtype, oriëntatie, het aantal vlakken en zo nodig de omhulling. Een verschil slaat serialisatie en hashing over en laat de volgende feature doorrekenen. Bij gelijke voorcontroles vraagt de poort het exacte bewijs op. Dat bewijs omvat de B-rep-digest met kernelidentiteit en toleranties, de benoemde leden met hun oriëntatie, hun herkomst en historie. De cache bewaart dit bewijs zodra een vergelijking het opvraagt. Onvoldoende bewijs laat de berekening doorlopen.

De eerste herproef is uitgevoerd met de bestaande Python-historie en vooraf opgewarmde uitgangstoestand. Over 25 gepaarde herhalingen per geval was de p50 bij gewijzigde uitvoer 39,77 ms tegen 40,74 ms zonder vergelijking voor de kleine plaat en 280,23 ms tegen 281,58 ms voor de 150-gatenplaat. De gepaarde verschillen waren −0,52 en +0,84 ms. Beide platen haalden de grens van maximaal 5% overhead. Bij gelijke uitvoer daalde de p95 ten opzichte van de vorige poort van 24,99 naar 22,86 ms en van 165,16 naar 132,01 ms. De instrumentatie telde vier serialisaties bij het oude pad voor een materiaalwijziging en nul bij het nieuwe pad. Bij een warme vergelijking van daadwerkelijk gelijke uitvoer daalde het aantal van twee naar één.

Met de native historiemodule uit stap B is het hele experiment herhaald. Elke uitvoer kwam byte voor byte overeen met de volledige herberekening. Ook de poorten voor de benoemde referenties kwamen overeen.

| Plaat en uitvoer | Zonder vergelijking p50 / p95 | Vorige poort p50 / p95 | Nieuwe poort p50 / p95 |
| --- | ---: | ---: | ---: |
| Klein, gelijk | 10,44 / 23,56 ms | 5,67 / 12,30 ms | 4,29 / 10,42 ms |
| Klein, gewijzigd | 49,39 / 212,95 ms | 60,34 / 245,06 ms | 35,08 / 188,09 ms |
| 150 gaten, gelijk | 307,12 / 390,96 ms | 143,95 / 183,59 ms | 126,52 / 157,25 ms |
| 150 gaten, gewijzigd | 284,02 / 334,33 ms | 361,56 / 440,22 ms | 272,46 / 325,87 ms |

De materiaalwijziging op de kleine plaat had in deze run een brede spreiding. De 150-gatenplaat had bij gewijzigde uitvoer een gepaard mediaanverschil van −0,08 ms ten opzichte van de route zonder vergelijking. Met de gepaarde mediaan van besparing en meerkosten ligt het geschatte omslagpunt bij deze run op 0% voor beide platen. Op de 150-gatenplaat liep het 95%-bootstrapinterval tot 1,29%. Met de gepaarde medianen uit de eerste herproef was het omslagpunt op de 150-gatenplaat 0,55%. Dit zijn rekenvoorbeelden voor de twee geteste soorten bewerking.

In het ongewijzigde referentiecorpus hadden twee van de 2.000 modelbewerkingen dezelfde exacte uitvoer. De bestaande invoerherkenning hergebruikte beide resultaten al. Van de 1.998 overige bewerkingen sloeg de poort bij 1.997 de serialisatie over. Eén bewerking vereiste exacte vergelijking. De analytische referentiecontroles behielden hun oorspronkelijke uitkomsten. De afzonderlijke snede bij de gesplitste rand blijft onderdeel van die referentiecontroles. De frequenties gelden voor de vaste corpusmix.

```powershell
.\.venv\Scripts\python.exe -B -m phase1.benchmark_output_ports --trials 25 --profile-trials 5 --holes 150 --threads 4 --output phase1/output-port-gate-replay.json
.\.venv\Scripts\python.exe -B -m phase1.measure_gate_mutations --mutations 2000 --output phase1/output-port-mutation-replay.json
```

[Eerste meetreeks](output-port-gate-results.json)  
SHA-256 `dc65688630016cedb789dc931a7ee1eef6f8c6b0abc2e4bb6bd6c57cefa038d6`

[Herproef met native historie](output-port-gate-native-results.json)  
SHA-256 `80c846bc64aea185961d191422d5a5c8d4dd76579aa440bc437b90c0610decc1`

[Mutatiegegevens](output-port-mutation-results.json)  
SHA-256 `a631e3dd2fd21e0e09a77965865b7cd1697405e1123a6465afd619c77b9fbd6f`

## Auditstap B — referentiehistorie

De eerdere fase-0-proef volgde in beide talen de namen `face` en `edge`. De nieuwe grensmeting gebruikt de fase-1-extrusie met **twintig namen voor tien subvormen**. In 32 gepaarde blokken van acht platen berekenden beide talen dezelfde exacte bodies, benoemde subvormen, OCCT-historie en herkomst. Elke gat- en afrondingsbewerking kreeg twintig namen op invoer. De afronding consumeerde twee namen voor dezelfde fysieke rand.

| Bewerking | Historietijd per naam Python | Historietijd per naam C++ | Hele feature Python / C++ p50 |
| --- | ---: | ---: | ---: |
| Gat | 802,06 µs | 0,765 µs | 21,49 / 5,05 ms |
| Afronding | 802,03 µs | 1,028 µs | 19,71 / 2,93 ms |

De optionele C++-module verwerkt een gevraagde set namen in één aanroep en geeft dezelfde kandidaten, telwaarden en OCCT-historie door. De onderdeelevaluator vraagt de ankers eerst afzonderlijk op. Een volledige uitvoer vraagt de overige namen per feature aan als groep. Na afronding van alle namen laat de module de tijdelijke OCCT-bouwers los. Bij een lange keten begrenst Opus het aantal open historieoverdrachten. Op de fase-1-standaardplaat waren de p50/p95 voor de volledige opbouw **17,96/22,76 ms** via de Python-route en **16,91/20,51 ms** via de native module, over 25 gepaarde herhalingen. De 150-gatenplaat en de 2.000 referentiemutaties zijn ook met de module gecontroleerd. De standaard Python-route blijft beschikbaar wanneer de module buiten het modulepad staat.

Bouw de module in een x64-ontwikkelshell met de [OCCT-wheel-SDK](../phase0/native_threads/README.md#vergelijking-met-de-dlls-van-opus), CPython 3.14 en de uitgepakte `pybind11==2.13.6`-wheel in `.cache/pybind11-2.13.6`. SHA-256 van de wheel `237c41e29157b962835d356b370ededd57594a26d5894a795960f0047cb5caf5`. De build volgt de pybind11-hoofdversie van de OCP-wheel. [OCP-buildrecept](https://github.com/CadQuery/ocp-build-system/blob/main/.github/workflows/build-ocp.yml) · [pybind11-wheel](https://pypi.org/project/pybind11/2.13.6/#files)

```powershell
.\.venv\Scripts\python.exe -B -m phase0.native_threads.reference_probe .cache/opus-native-thread-wheel/opus_native_threads.exe --blocks 32 --output phase0/reference-history-replay.json
cmake -S phase1/native_history -B .cache/opus-native-history -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release "-DOPUS_OCCT_WHEEL_SDK=$PWD/.cache/occt-sdk" "-DPython_EXECUTABLE=$PWD/.venv/Scripts/python.exe" "-Dpybind11_DIR=$PWD/.cache/pybind11-2.13.6/pybind11/share/cmake/pybind11"
cmake --build .cache/opus-native-history
$env:PYTHONPATH = (Resolve-Path .cache/opus-native-history).Path
.\.venv\Scripts\python.exe -B -m phase1.verify_native_history --trials 25 --output phase1/native-history-demand-replay.json
.\.venv\Scripts\python.exe -B -m phase1.benchmark_output_ports --trials 25 --profile-trials 5 --holes 150 --threads 4 --output phase1/output-port-gate-native-replay.json
.\.venv\Scripts\python.exe -B -m phase1.verify_query
.\.venv\Scripts\python.exe -B -m phase1.measure_gate_mutations --mutations 2000 --output phase1/output-port-mutation-native-replay.json
```

[Twintig-referentieproef](../phase0/reference-history-results.json)  
SHA-256 `c7e7f2fd72e280c68c43bc64fedb24978bc5e3ce4fc972edc7198189a77027bb`

[Native overdracht op aanvraag](native-history-demand-results.json)  
SHA-256 `7b05fe972836121376220754817432b8c619f999f342c5a45e7f4e6171170881`

## Auditstap B2 — historie binnen de standaardevaluatie

De profielproef telt de aanroepen binnen `model.evaluate(model.new_document())` zelf. De Python-route meet OCP-aanroepen inclusief hun binding en meet apart het itereren over de teruggegeven OCCT-lijsten. De native route meet de OCCT-aanroepen, de conversie naar Python-objecten en de tijd voor de hele overgang. Het verschil tussen de binnen- en buitentimer bevat ook het maken van het meetrecord. De validatie vergelijkt de B-rep letterlijk en controleert alle benoemde leden en hun historie buiten de stopwatch.

De proef wisselt 32 gepaarde herhalingen af op één standaardmodel. Zij voert dezelfde profilering ook uit op de acht onafhankelijke platen uit de microproef, inclusief een herhaling via de oorspronkelijke meetfunctie. Beide routes geven in de standaardevaluatie 20 namen per feature door. In het native pad zijn dat drie overgangen met respectievelijk 1, 19 en 20 namen.

| CPU-instelling | Totale winst p50, gepaard [95%-interval] | Verklaarde historie-overdracht p50, gepaard | Herhaalde oude microfunctie, historie per naam |
| --- | ---: | ---: | ---: |
| Eén vastgezette fysieke core | 1,38 [0,77–1,52] ms | 1,09 ms | 34,24 µs |
| Standaard Windows-plaatsing | 1,03 [0,90–1,32] ms | 1,07 ms | 32,07 µs |

De Python-route doet voor dezelfde 40 bronnen ieder 40 aanroepen van `Modified`, `Generated` en `IsDeleted`. Het itereren over de 40 `Modified`-lijsten kostte in de standaardevaluatie mediaan 0,69–0,75 ms. De drie native overgangen kostten samen 0,15 ms. Ongeveer 0,067 ms daarvan zat in het maken van de teruggegeven Python-objecten. Daarmee verklaart de geschiedenisbesparing de nieuwe meting met standaard Windows-plaatsing binnen 10%. De nieuw gemeten besparing op één vastgezette core ligt circa 0,30 ms hoger dan de gemeten historiecomponent. De eerdere 2,35 ms winst en 802 µs per naam zijn met deze meting niet gereproduceerd. De oorzaak van die historische waarden blijft open.

[Profiel met één vastgezette core](history-evaluation-audit-pinned-results.json)  
SHA-256 `fdbc570c56457803b3ebe66b0ee6fb8f8d8f2f2c1e32cae654130e27a9915437`

[Profiel met standaard Windows-plaatsing](history-evaluation-audit-default-results.json)  
SHA-256 `3d84f5a8b51d1d0dc91e71366614ca34bea4e8246b399c86123aaea5536c6fc2`

De afzonderlijke referentietest telt elke vergelijking met het geometrische orakel. Hij draait het bestaande corpus zowel met als zonder de native module en voert de gewone plannertest in het native pad uit. Een controle simuleert één onterechte binding. De gemeten teller moet die aanwijzen voordat de proef slaagt.

Per route leverden de vier bestaande mutatiefamilies met samen 2.000 gevallen 2.500 gecontroleerde referenties op. Beide routes telden nul afwijkingen en nul stille verkeerde bindingen. De geïnjecteerde afwijking werd éénmaal als stille verkeerde binding geteld. De drie referentietests en de productieworkertest slaagden met de native module. Het nieuwe meetbestand bevat de bron- en modulehashes. [Ruwe referentie- en plannerproef](history-reference-audit-results.json)

SHA-256 `14bf07f926fc537d8f6c341f7b4d92cdd5c4ee5f00d651e962f9a8444d3b2eec`.

Bouw de module zoals bij stap B. Gebruik desgewenst een aparte buildmap voor de profielvariant. Geef deze map door met `PYTHONPATH`.

```powershell
$env:PYTHONPATH = (Resolve-Path .cache/opus-native-history-profile).Path
.\.venv\Scripts\python.exe -B -m phase1.profile_history_evaluation --core pinned --trials 32 --output phase1/history-evaluation-audit-pinned-replay.json
.\.venv\Scripts\python.exe -B -m phase1.profile_history_evaluation --core default --trials 32 --output phase1/history-evaluation-audit-default-replay.json
.\.venv\Scripts\python.exe -B -m phase1.verify_history_audit --mutations 2000 --output phase1/history-reference-audit-replay.json
```

## Auditstappen A4, A5 en B3

De uitvoerpoort leest nu algemene analytische oppervlakteparameters. Het poortorakel vergelijkt letterlijke B-reps van benoemde subvormen en leest de historie uit OCCT bij volledige herberekening. [Uitvoerpoort en onafhankelijke controles](OUTPUT-PORT-AUDIT-A4-A5.md)

De opvolgmeting van B2 wijst de afhandeling van uitgeputte OCCT-iterators aan als oorzaak van de eerdere circa 802 µs per naam. De Python-route vermijdt de dure terminale aanroep. Het aantal aanvragen op de native route ging van 64 terug naar 3. De nieuwe scope en het referentiecorpus zijn op de actuele bronversie gemeten. [Historiemeting en controles](HISTORY-B3.md)

## Auditstap B4

De opstartcontrole test de terminale OCCT-iteratorgrens van 100 µs. De productieproef vond geen uitgeputte OCP-iterators in de volledige standaard- en 150-gatenevaluatie. De module voor native historie blijft optioneel en gaf over 66 paren een positieve p50-winst op de standaardplaat en op een onderdeel met honderd namen. [Iteratortelling, opstartcontrole en routevergelijking](HISTORY-B4.md)

## Auditstap A6

De poortproef combineert zeven editklassen, twee plaatformaten en één, drie of zes downstreamfeatures. Gebruik de ondergrens van de A/A-precisie en de kosten van de echte afnemers vóór uitbreiding naar andere workflows. [ABBA-matrix, omslagpunten en kwalificatieregel](OUTPUT-PORT-AUDIT-A6.md)

## Auditstap B5

De testreeks telt terminale OCP-aanroepen op de exacte onderdeel-, botsings- en tekenpaden. De editor en Python-workers melden hun eigen opstartmeting en herhalen die na nieuwe native imports. [Testreeks en rotatiecorrectie](OCCT-ITERATIE-B5.md)
