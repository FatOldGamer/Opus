# Opus fase 3

Opus voegt een tekenwerkbank, een lokaal revisieregister en een vrijgavepakket toe aan de bestaande werkbanken. De bron kan een `.opus`-onderdeel, `.opusasm`-samenstelling of een STEP AP242-bestand zijn. De tekenwerkbank rekent vanuit een vastgepinde bronrevisie. Exacte aanzichten, maten, stuklijst, PDF, DXF en optioneel STEP dragen in dezelfde vrijgave dezelfde bronidentiteit.

## Tekenwerkbank

Start vanuit de werkruimte met de bestaande fase-0-omgeving.

```powershell
.\.venv\Scripts\python.exe -m phase3
```

1. Gebruik **Bron toevoegen** en kies een onderdeel, samenstelling of AP242-bestand. Opus legt de bron vast, toont eerst voorlopige omhullingen en berekent daarna de exacte bladen in een apart proces. Een standaardtekenplan toont een vooraanzicht, bovenaanzicht en doorsnede. Bij een samenstelling is de eerste module de standaardscope.
2. Bewerk in **Aanzicht bewerken** de schaal en de zichtbaarheid van verborgen lijnen. Een opgeslagen tekenplan is een JSON-bron met expliciete aanzichtscope, camerastand, projectierelaties, maatgetuigen, snijvlak en ballonnen. Gebruik **Plan openen** om aangepaste plannen toe te passen op de geopende revisie.
3. Leg een gewijzigd bronbestand opnieuw vast onder dezelfde documentnaam. **Revisie openen** kan een oudere vastgelegde versie opnieuw berekenen. Bij een onverenigbare of ontbrekende maatgetuige blijft het laatste exacte blad beschikbaar en meldt Opus wat moet worden opgelost.
4. Kies **Vrijgeven** voor een exact, onveranderlijk pakket. Met **ZIP schrijven** exporteer je de geregistreerde versie naar een lokale ZIP. Het pakket bevat een vector-PDF, één millimeter-DXF per blad, het tekenplan, exacte tekengegevens, de stuklijst en een manifest met SHA-256 per bestand. STEP AP242 en het bijbehorende overdrachtsrapport zijn optioneel.

Dezelfde werkstroom is headless beschikbaar. Dit voorbeeld veronderstelt een nieuwe, lege catalogus en het voorbereide testmodel uit fase 2.

```powershell
.\.venv\Scripts\python.exe -m phase3 --vault phase3/.workspace/demo.sqlite pin Module phase2/.fixtures/small.opusasm
.\.venv\Scripts\python.exe -m phase3 --vault phase3/.workspace/demo.sqlite plan 1 phase3/.workspace/module.json --module m00000
.\.venv\Scripts\python.exe -m phase3 --vault phase3/.workspace/demo.sqlite release Module-A 1 phase3/.workspace/module.json --step
.\.venv\Scripts\python.exe -m phase3 --vault phase3/.workspace/demo.sqlite package Module-A phase3/.workspace/module.zip
```

## Precisie en uitwisseling

- OCCT bepaalt zichtbare en verborgen lijnen op de B-rep. Doorsneden gebruiken een half-space cut en de exacte doorsnedecurven. De export geeft de curves als vectorlijnen met polylijnbemonstering, standaard met een ingestelde afwijking van 0,01 mm op het blad. Automatische arcering en een algemene lay-outsolver vallen buiten deze versie. Een voorlopig aanzicht uit omhullingen kan niet in een vrijgave terechtkomen. [OCCT over exacte en polygonale HLR](https://occt3d.com/dev/doc/refman/html/class_h_l_r_b_rep___poly_algo.html)
- Een aanzicht hangt af van z'n expliciete zichtscope, definitieversies, plaatsingen en aanzichtinstellingen. Legale identieke lokale geometrie kan hetzelfde exacte projectieresultaat gebruiken. Associatieve maten behouden gekozen wereld- of occurrence-datums, lokale extrema of benoemde partgetuigen. Een bladtitelwijziging gebruikt de geometrie opnieuw. De PDF en DXF dragen de resulterende maatgrafiek. Het Opus-tekenplan bevat de bewerkbare associaties.
- Vanaf acht verschillende nog te berekenen projecties verdeelt de planner het exacte verborgen-lijnwerk over maximaal vier geïsoleerde OCCT-processen. De oorspronkelijke aanzichtscope en geometriesleutel bepalen de taakindeling. Maatvoering, stuklijsten en bladen worden op dezelfde bronrevisie samengesteld. De desktop houdt deze workers warm en geeft alleen de actuele volledige tekenopdracht vrij.
- PDF ondersteunt de gebruikte Latijnse tekens en technische symbolen, waaronder Ø, ± en °. DXF gebruikt UTF-8 en benoemde lagen voor onder meer zichtbare lijnen, verborgen lijnen, doorsnede en maten. De DXF-maten bestaan uit lijn- en tekstentiteiten. De PDF schrijft meerdere bladen in één bestand.
- STEP AP242 gebruikt echte OCCT/XDE-import en -export voor B-reps, productstructuur en hergebruikte definities, lokale transforms, product- en occurrence-ID's, namen en kleuren, normale lengte-eenheden en een beproefde subset van semantische diameter-PMI. Het overdrachtsrapport vermeldt ontdekte verliezen. De STEP-bron blijft als ontvangen bytes in de revisiecatalogus beschikbaar. [OCCT XDE](https://github.com/Open-Cascade-SAS/OCCT/wiki/xde) · [NIST STEP File Analyzer](https://www.nist.gov/services-resources/software/step-file-analyzer-and-viewer)

## Revisie en opslag

De lokale SQLite-catalogus bewaart bronbestanden als blokken met een inhoudshash. Eenzelfde blok kan door meerdere revisies worden gebruikt. Opnieuw vastleggen vereist de verwachte head van het document. Een gepinde revisie kan worden gebruikt nadat het werkbestand is gewijzigd of verwijderd. De vrijgave valideert de bronblokken en schrijft artefacten en manifest in één transactie. ZIP-export schrijft eerst een tijdelijk bestand in dezelfde map en vervangt het doel na een volledige, gecontroleerde export.

## Proeven herhalen

De tekenbenchmark leest de drie voorbereide fase-2-fixtures en maakt gewijzigde versies in een tijdelijke map. Draai de proeven na elkaar.

```powershell
.\.venv\Scripts\python.exe -B -m phase3.verify --trials 60 --fixtures phase2/.fixtures --output phase3/verification-results.json
.\.venv\Scripts\python.exe -m phase3.verify_planner -v
.\.venv\Scripts\python.exe -B -m phase3.verify_faults --history-fixture phase2/.fixtures/medium.opusasm --output phase3/fault-results.json
.\.venv\Scripts\python.exe -B -m phase3.verify_step --nist path-naar-NIST-PMI-STEP-Files.zip --output phase3/step-results.json
```

Het medium eindpunt is één geraakt voorgrondblad met zes aanzichten, inclusief uitwerking naar vectorbestanden. Het grote eindpunt is een exportgereed en geregistreerd tekenpakket met twintig bladen, 120 aanzichten, PDF, DXF, stuklijst en ZIP. De stap naar STEP heeft afzonderlijke precisie- en uitwisselingsproeven. De grootmetingen bestrijken expliciete modulescopes van het voorbereide 50.000-occurrence-model. [Uitvoeringsplan](../CAD-architectuur-en-uitvoeringsplan.md)

## Meetresultaten tekeningen

Gemeten op de lokale Windows-machine met AMD Ryzen 7 4800H, Python 3.14.10 en OCCT 8.0.1. Per tijdreeks kwam elke herhaling uit dezelfde geldige gewijzigde revisie en een warme beginsnapshot met de voorafgaande geometrie. De uitvoer van de warme route is getoetst aan volledige, verse berekening. [Ruwe tekenmeetdata](verification-results.json)

| Acceptatiecriterium | Gemeten | Norm |
| --- | ---: | ---: |
| Eén middelgroot voorgrondblad met zes geraakte aanzichten, 60 runs | **0,879 s p95** | ≤2 s |
| Groot pakket met 120 geraakte aanzichten, atomaire registratie en ZIP, 60 runs | **7,437 s p95** | ≤60 s |
| Private commit van de native benchmark | **0,357 GiB** | ≤32 GiB |

De mediaan was 0,635 s voor het voorgrondblad en 4,577 s voor het grote pakket. Het voorlopige voorgrondbeeld was in een afzonderlijke proef beschikbaar na 150 ms. Alle 120 aanzichten op twintig bladen werden opnieuw afgeleid bij wijziging van de gedeelde bout. De gelijkwaardige lokale projecties verlaagden het aantal exacte HLR-aanroepen tot 24. De proef beschrijft twintig expliciete modulescopes op de bron met 50.000 occurrences. STEP is apart getoetst.

De analytische 1:1-tekening bevestigde dat de maat na de slede-edit van 45 naar 47 mm ging en dat de werkelijke snijcontour 2 mm verschoof. De stuklijstaantallen bleven gelijk. Bij een wijziging buiten de zichtscope en bij uitsluitend een gewijzigde bladtitel werden alle dertig mediumaanzichten hergebruikt, zonder HLR-aanroep of nieuwe exacte body. De definitieve ZIP-inventaris en SHA-256-bestandshashes kwamen overeen met één bronrevisie.

In een aparte desktopproef was de vrijgave van het 120-aanzichtenpakket na 4,19 s geregistreerd, geschreven en in het werkvenster zichtbaar. De hoogste gelijktijdig bemonsterde private commit was 0,431 GiB. De conservatieve som van de afzonderlijke procespieken was **0,449 GiB**, binnen het budget van 32 GiB. [Desktopmeetdata](ui-memory-results.json)

## STEP AP242 meetresultaten

- De analytische geneste roundtrip behield de product- en occurrence-ID's, Unicode-namen, product- en occurrence-kleuren, hergebruikte definities, 90°-plaatsing, inches omgerekend naar millimeters, volumes en de ondersteunde semantische diameter van 8 mm. Een afzonderlijke Phase 2-bron met 100 bladoccurrences kwam terug uit 31 producten en 110 occurrence-relaties inclusief moduleniveau. De gewijzigde slede stond weer op `(47, 20, 22)` mm.
- Het openbare NIST-bestand `nist_ftc_08_asme1_ap242-e2.stp` behield de solid-geometrie bij import en herexport. Het verliesrapport vermeldt grafische PMI en opgeslagen aanzichten, 17 maten buiten de beproefde diametersubset, 23 geometrische toleranties, 49 datums en een hulpvorm. De diameterproef gebruikt de afzonderlijke analytische fixture. De runner controleert de SHA-256 van het gepinde archief en het geselecteerde lid. [Openbaar NIST-testarchief](https://github.com/usnistgov/SFA/blob/master/Release/NIST-PMI-STEP-Files.zip)
- Een herziening van de extern gekoppelde STEP-bron veranderde een associatieve maat van 40 naar 42 mm. De vorige bronbytes en het oude blad bleven reproduceerbaar op de gekoppelde oude revisie. Een update met een verouderde head werd geweigerd. [Ruwe STEP-meetdata](step-results.json)

## Revisieproef en foutafhandeling

De historieproef legde **100 revisies** vast van de samenstelling met 5.000 occurrences en 500 definities. Bij heropenen maten de eerste en laatste revisie de sledepositie op respectievelijk 45 en 47 mm. De geometrie van de slede kwam overeen. De 99 combinaties van wijzigen, opslaan en vastleggen hadden p95 **100,07 ms**. De 272,8 MB aan logische bronmomentopnamen gebruikte 80,8 MB aan unieke blokken. De volledige catalogus besloeg 81,2 MB. [Ruwe revisie- en foutdata](fault-results.json)

De foutproef reproduceerde echt SQLite `SQLITE_FULL` (code 13) met een begrensd aantal pagina's. Een geïnjecteerde ENOSPC tijdens bestandsuitvoer, bronverlies, ongeldige controlehash en annulering tijdens voorbereiding of staging zijn afzonderlijk getoetst. Nieuwe, onvolledige vrijgaven werden niet geregistreerd en een bestaande ZIP bleef bytegelijk. Het werkbestand is in een proef verwijderd waarna de vrijgegeven oude bron en tekenartefacten uit de catalogus terugkwamen. PDF is aanvullend gerenderd met Poppler en een onafhankelijke DXF-audit met ezdxf 1.4.5 gaf nul fouten en nul reparaties.
