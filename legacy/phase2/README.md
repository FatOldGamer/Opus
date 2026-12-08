# Opus fase 2

De samenstellingseditor opent een voorbereid project vanuit het manifest, houdt componentdefinities gedeeld en laadt exacte OCCT-bodies zodra een bewerking die nodig heeft. Een apart rekenproces verwerkt geometrie, joints, bestandsbewerkingen en botsingen terwijl het hoofdvenster de samenstelling toont.

## De editor openen

Gebruik vanuit de werkruimte de Python-omgeving van fase 0. Een voorbereid model met 50.000 occurrences en 5.000 unieke definities staat lokaal in de fixturemap.

```powershell
.\.venv\Scripts\python.exe -m phase2 phase2/.fixtures/large.opusasm
```

- Maak via **Bestand** een lege `.opusasm`-samenstelling of open een voorbereid model. Selecteer een occurrence in beeld of via het naamfilter. De lijst toont de eerste 100 treffers. **Exact meten** laadt alleen de gekozen componentdefinitie. **Detailmesh** voegt de tessellatie aan alle exemplaren van die definitie toe.
- Importeer een bestand uit de onderdeelwerkbank met **Opus-onderdeel**. Met **Exemplaar delen** plaats je een nieuwe occurrence van een bestaande definitie. Geef een module of een steunoccurrence binnen die module op, een positie en een vaste, lineaire of scharnierende joint. Kies zo nodig de X-, Y- of Z-as. Bewerk via **Joint** de maat. Lineaire joints gebruiken millimeters en scharnieren graden.
- **Vervang definitie** bevestigt een nieuwe exacte partvorm voor alle occurrences die de definitie gebruiken. **Botsingen** onderzoekt de gekozen scope met een expliciet paarbudget en meldt of de scan volledig was. **Alles exact laden** is een afzonderlijke bewerking.
- Sla een gevalideerde revisie op met `Ctrl+S`. `Esc` vraagt annulering aan. De bewerking geeft een eindstatus zodra ze haar volgende controlepunt bereikt. Een mislukte of afgebroken kandidaat verandert de actuele plaatsingen en opgeslagen revisie niet.

## Gegevens en uitvoering

Een `.opusasm`-bestand bevat afzonderlijke tabellen voor weergavegegevens, occurrences, joints, koppelingen en B-reps met een controlehash. Openen leest de stabiele IDs, moduleplaatsingen, omhullingen en voorbereide primitiefinformatie. De weergave kan daarmee al selecteren zonder exacte bodies te lezen. Exacte vormen worden één keer per definitie gedecodeerd en tijdelijk in een LRU-cache met een boekhoudkundig budget van 512 MiB gehouden. Een volledige belading blijft tijdelijk totdat elke vereiste body succesvol is gecontroleerd. De opslag kan een nieuw werkresultaat in één SQLite-transactie vastleggen en meldt conflicten met gewijzigde bestandsrevisies.

De hardwareweergave gebruikt Windows WGL en OpenGL-instancing. Zij deelt geometrie en stuurt per occurrence een transformrecord met selecteerbare ID. Op grote afstand gebruikt zij puntweergave en dichterbij eenvoudige omhullingen of cilindrische weergaveprimitieven. Een ingeladen detailmesh kan op dichter zoomniveau worden hergebruikt. De editor houdt maximaal 32 detailmeshes binnen een geschat ruimtebudget van 64 MiB. De desktopproef meet de voorbereide weergavekwaliteit. De opgevraagde OCCT-bodies vormen de bron voor maten en botsingen. Bij ontbrekende hardwareondersteuning valt het venster terug op een beperkte CPU-weergave. [OpenGL-specificatie voor instanced drawing](https://registry.khronos.org/OpenGL/specs/gl/glspec43.core.pdf)

Onafhankelijke modules hebben een lokale jointsolve. De solver ondersteunt vaste relaties, lineaire en scharnierende joints, affine koppelingen tussen jointwaarden en een gesloten pad met één vrije component dat via een al bepaalde route wordt gesloten. Complexere mechanismen met meerdere gekoppelde niet-lineaire vrijheden vallen buiten deze solver. Een conflict blokkeert publicatie. Alleen de gewijzigde transforms gaan naar de weergave en werken de bestaande ruimtelijke index bij.

Botsingsdetectie gebruikt een BVH om kandidaatparen te vinden. Bij vlakcontact kan de exacte stap bewijzen dat twee geldige, gesloten OCCT-lichamen aan weerszijden van hetzelfde steunvlak liggen en dat beide begrensde vlakken een inwendig punt delen. Dat bewijst een afstand en overlapvolume van nul. De omhullende dozen wijzen alleen een mogelijk steunvlak aan. Bij onvoldoende bewijs berekent OCCT het overlapvolume en de afstand via de volledige route. Het rapport onderscheidt speling, contact, overlap en onbesliste gevallen. Een ontbrekende body of onvoldoende duidelijke numerieke uitkomst wordt onbeslist. De volledige analyse en een lokale query gebruiken dezelfde exacte classificatie. [OCCT-vlakclassificatie](https://occt3d.com/dev/doc/refman/html/class_b_rep_class___face_classifier.html)

De planner houdt een lokale jointbewerking bij de samenstellingseigenaar. Die laadt de geselecteerde exacte body en houdt de opgeloste moduultoestand bij voor volgende bewerkingen. Grote batches onafhankelijke botsingskandidaten kunnen over maximaal vier rekenprocessen lopen. Die krijgen alleen de benodigde opgeslagen B-reps en plaatsingen. Binnen één opdracht hergebruikt een proces de geldigheidscontrole en exacte begrenzing van een herhaald lichaam op dezelfde plaats. De uitvoer volgt de opgegeven kandidaatvolgorde. Bij een kleine kandidaatgroep voert dezelfde eigenaar de exacte controles lokaal uit.

Een parallelle botsingsopdracht verwerkt maximaal zestien kandidaatparen per corereservering. Na elke groep geeft de worker de core vrij, zodat een wachtende interactieve opdracht voorrang kan krijgen. De bovengrens en uitvoervolgorde zijn ook getoetst met een onvolledige scan op paarbudget. [Gemengde herproef](../phase4/mixed-workbench-results-4cores-optimized.json)

De parallelle scan bewaart maximaal 16.384 bewezen vlakcontacten zolang die scan loopt. Hergebruik vereist dezelfde opgeslagen B-reps en exact dezelfde relatieve gehele verplaatsing zonder rotatie, binnen het toegestane coördinatenbereik. Een nieuwe scan begint met een lege cache. Voor speling, mogelijke overlap en gevallen zonder afdoende bewijs volgt de volledige OCCT-test.

## Reproduceren

De fixturebestanden zijn gegenereerde lokale benchmarkgegevens. Bouw ze zo nodig opnieuw met onderstaande opdrachten. De test gebruikt de modulematen, occurrence-aantallen en variantboringen uit het uitvoeringsplan.

```powershell
.\.venv\Scripts\python.exe -B -m phase2 --build small phase2/.fixtures/small.opusasm
.\.venv\Scripts\python.exe -B -m phase2 --build medium phase2/.fixtures/medium.opusasm
.\.venv\Scripts\python.exe -B -m phase2 --build large phase2/.fixtures/large.opusasm
.\.venv\Scripts\python.exe -B -m phase2.verify_view phase2/.fixtures/large.opusasm --opens 60 --edits 60 --seconds 20 --output phase2/ui-results.json
.\.venv\Scripts\python.exe -B -m phase2.verify --trials 60 --large-exact --fixtures phase2/.fixtures --output phase2/verification-results.json
```

Draai de benchmarks na elkaar. De Windows-desktopmeting gebruikt de actuele OpenGL-adapter, echte GPU-ID-selectie en `SwapBuffers`. De vaste camerabaan draait in 20 seconden 360° met een elevatie van 30°. Windows DXGI rapporteert de residentie van het rendererproces binnen het lokale videogeheugenbudget. Het CPU-benchmarkrapport onderscheidt openen uit een nieuw werkobject met lege exacte cache van de warme werkbewerkingen. De oorspronkelijk voorbereide bestanden blijven bij de metingen intact. [Uitvoeringsplan](../CAD-architectuur-en-uitvoeringsplan.md) · [Microsoft over lokale WDDM-videobudgetten](https://learn.microsoft.com/en-us/windows/win32/api/dxgi1_4/ns-dxgi1_4-dxgi_query_video_memory_info)

## Gemeten desktopresultaten

Windows 11 build 26300, AMD Ryzen 7 4800H, NVIDIA GeForce RTX 2060, driver 616.64, OpenGL 4.6 en een viewport van 940 × 631 pixels. De unieke-definitievariant telde 50.000 occurrences en 5.000 exacte definities. [Ruwe desktopmeetdata](ui-results.json)

| Acceptatiecriterium | Gemeten | Norm |
| --- | ---: | ---: |
| Warm openen via het werkvenster, 60 runs | **1,053 s p95** | ≤3 s |
| Exacte lokale edit van de geladen slede, 60 runs | **31,43 ms p95** | ≤3 s |
| Framecadans op de vaste route met achtergrondwerk | **17,34 ms p95** | ≤33 ms |
| Private commit van hoofdproces plus rekenproces | **0,665 GiB conservatieve bovengrens** | ≤32 GiB |
| Lokale DXGI-residentie van het rendererproces | **20,64 MiB / 5,07 GiB (0,398%)** | ≤80% |

De opentijd omvat manifest, start van het rekenproces, instanced scene en eerste `SwapBuffers`. GPU-selectie is apart bevestigd met de identiteit van een zichtbare bout. Die representatieve klik leverde na 109 ms de juiste occurrence op. De edit wijzigde de exacte sledepositie van x = 45 naar 47 mm en terug. Na de eerste solve in de module ging elke volgende oplossing alleen over de veranderde occurrence. De positie in de GPU-instantie werd mee gecontroleerd.

De cameraproef produceerde 1.201 frames. Een native taak stond gedurende het hele traject uit en het rekenproces verbruikte 19,83 CPU-seconden. Het laadde alle 5.000 exacte definities in 8,78 s naast de weergave en ging daarna verder met botsingsanalyse. De grootste gemeten frameafstand was 31,54 ms. De proxy-scène gebruikte drie instanced draw calls en circa 8,0 MB aan scene-buffers. De geheugengrens hierboven telt de individuele private pieken op. De grootste gelijktijdig bemonsterde private commit was 0,655 GiB.

## Gemeten exacte berekeningen en herstel

De native proeven bevestigden de geometrie, joints, gedeelde definities en opgeslagen revisies van de kleine, middelgrote en grote modellen. De koude proeven gebruiken een nieuw werkobject met een lege exacte cache. De OS-cache was daarbij onbeheerst en mogelijk warm. [Ruwe native meetdata](verification-results.json)

| Native bewerking op het grote model | Gemeten |
| --- | ---: |
| Eerste exacte maatmeting na het openen van het manifest, 3 runs | **1,93–2,70 ms** |
| Eerste exacte edit van de nog onbeladen slede na manifest, 3 runs | **2,87–4,84 ms** |
| Warme lokale edit met voorbereide BVH, 60 runs | **0,98 ms p95** |
| Manifest openen en alle 5.000 exacte definities valideren en laden, 2 runs | **8,78–9,53 s** |
| BVH opbouwen en alle 50.000 kandidaten inventariseren | **633 + 523 ms** |
| Alle 50.000 paren exact classificeren met OCCT | **430,65 s** |
| Exacte botsingen van de verplaatste slede na indexupdate | **21,16 ms**, twee railcontacten |

De eerste exacte edit duurde inclusief headless manifest 298–372 ms. In de aparte proef met 500 gekoppelde modules verplaatste één jointedit alle 500 sledes exact 2 mm. De overige occurrences behielden hun positie. Een volledige solve met omgekeerde invoervolgorde bevestigde de uitkomst. Ook een geometrisch gesloten slider, een 90°-scharnier, een gesloten affine koppeling en een onverenigbare lus zijn getoetst.

De onafhankelijke contactorakels voorspelden 100, 5.000 en 50.000 contactparen voor de drie schaalniveaus. De BVH en de volledige exacte scan leverden telkens dezelfde paren op. Aanvullende tests vonden 0,1 mm speling, vlakcontact, 10 mm³ overlap en een onbesliste uitkomst bij een ontbrekende body. Een dichte proef vergeleek met brute force en toetste het paarbudget.

Een ontbrekende en een corrupte body blokkeerden een exacte meting, edit en volledige belading. De werkruimte heropende in beide gevallen met de vorige revisie en plaatsingen intact. De controles omvatten ook expliciete annulering, een concurrerende bestandsrevisie, opslaan en heropenen, en vervanging van één gedeelde definitie zonder de occurrence-posities te wijzigen. De voorbereide basisbestanden behielden hun controlehash gedurende de proef.

Een extra desktopproef importeerde een fase 1-onderdeel, liet het 90° scharnieren ten opzichte van de slede, plaatste nog een exemplaar van dezelfde definitie en vroeg de detailmesh op. Opslaan en opnieuw openen herstelden de scharnierpositie en de gedeelde definitie met een lege exacte cache.
