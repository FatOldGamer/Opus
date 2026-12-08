# Opus fase 4 · vergelijkingsrapport

## Geldigheid na de audit

De gepaarde resultaten voor de vroege 150-gatsupdate en de eerste exacte jointbewerking gelden voor de lokale ontwikkelmachine, Inventor Professional 2026.2 en de beschreven synthetische fixtures. De tekenkwalificatie binnen 180 s leverde nul geldige paren op. Eén voltooiing met een verruimde actiegrens levert geometrisch bewijs en blijft buiten de gepaarde timingtoets. De formele toets vraagt de referentieopstelling en Inventor Professional 2027.2, gelijkwaardige eindpunten en voldoende geldige paren voor alle primaire taken. [Meetcontract en referentieopstelling](../CAD-architectuur-en-uitvoeringsplan.md)

De plaatsnelheid betreft onafhankelijke doorgaande gaten. De tekenproef telt 120 aanzichten en 24 unieke exacte projecties. De botsingsmetingen met herhaalde contacten en met unieke paren hebben elk hun eigen werklast. Houd voorbereiding, laadwijze, cachetoestand, time-outs en sessieherstarts bij de meting zichtbaar. Gesynchroniseerde CPU-, GPU- en I/O-traces en praktijkmodellen staan nog op het kwalificatiepad. [Auditverwerking](../CAD-architectuur-en-uitvoeringsplan.md#7-uitvoering-na-de-audit)

De gemengde herproef na de audit gebruikte dezelfde machine, bronnen en 60 geplande meetblokken als de unieke-parenproef. De late onderdeelbewerking haalde 688 ms p95. Eén bewerking kwam boven 1 s uit, met een maximum van 1.046 ms. De volledige scan duurde 148,54 s en controleerde 50.000 unieke paren met dezelfde exacte uitkomsten en nul contactcachetreffers. De werkbanken doorliepen 0,535 onderdeel- en jointacties per seconde per stroom en 64,16 tekenaanzichten per seconde. De maximale jointtijd was 6,29 ms bij een actiegrens van 120 s. De maximale tekentijd was 1,586 s bij een actiegrens van 180 s. Het bemonsterde geheugengebruik piekte op 2,29 GiB en er zijn geen overschrijdingen van het gedeelde budget waargenomen. [Ruwe herproef](mixed-workbench-results-4cores-collision-audit.json)

## Gemengde proef met 50.000 unieke botsingsparen

De proef draaide op dezelfde Ryzen 7 4800H met vier onderdeelkernen, dezelfde late bewerking van de 150-gatsplaat, dezelfde eerste exacte jointbewerking en dezelfde update van 120 aanzichten. Voor de botsingsscan is een nieuw model gebruikt met 100.000 occurrences en zes exacte OCCT-doosvormen. De combinaties van exacte bodies en relatieve plaatsingen zijn alle 50.000 uniek. De zoekafstand voor speling was 4 mm. Eén volledige scan bevatte alle 60 geldige gemengde blokken. [Ruwe meetgegevens](mixed-workbench-results-4cores-collision-unique.json)

| Maatstaf | Meting |
|---|---:|
| Volledige scan na indexvoorbereiding | 157,87 s |
| Doorvoer over de volledige scan | 316,72 paren/s |
| Botsingsdoorvoer in het gemengde meetvenster, geschat per 1.000 paren | 249,86 paren/s |
| Onderdeel- en jointdoorvoer, per stroom | 0,500 acties/s |
| Tekendoorvoer | 59,97 aanzichten/s |
| Late onderdeelbewerking p50 / p95 / max | 514 / **776** / 974 ms |
| Eerste exacte jointbewerking p95 / max | 4,86 / 5,40 ms |
| Exacte update van 120 aanzichten p95 / max | 1,372 / 1,421 s |
| Gelijktijdig bemonsterde private commit van de hele procesboom | 2,258 GiB |

De exacte classificatie draaide voor elk paar en bevestigde 16.667 contacten, 16.667 overlappingen en 16.666 gevallen van speling. De contactcache had nul treffers. Het onafhankelijke orakel controleerde kandidaat-ID's, classificatie, afstand en overlapvolume per paar. De grootste afstandsafwijking was 0 mm en de grootste volumeafwijking 5,82 × 10⁻¹¹ mm³. De maatvoering en benoemde referenties van de plaat, de jointuitkomst en de tekenuitvoer kwamen overeen met de vastgelegde referenties.

De late onderdeelbewerking haalde het doel van 1 s p95. De joint en tekenupdate bleven binnen respectievelijk 120 s en 180 s. De bemonstering zag maximaal acht gebruikte coreslots en registreerde nul conflicten om dezelfde core en nul overschrijdingen van het gedeelde budget.

```powershell
.\.venv\Scripts\python.exe -c "from phase4.unique_collision_fixture import build; build('phase2/.fixtures/collision-unique-50k.opusasm')"
.\.venv\Scripts\python.exe -u -m phase4.mixed_workbench_bench --blocks 60 --part-cores 4 --continuous-scans --unique-collisions phase2/.fixtures/collision-unique-50k.opusasm --output phase4/mixed-unique-replay.json
```

## Volledige botsingsscan met hergebruik van exacte contacten

Op dezelfde Ryzen 7 4800H duurde de eerste volledige scan van 50.000 kandidaatparen 46,01 s, tegen 180,49 s in de vorige gemengde proef met vier onderdeelkernen. De scan klokt de kandidaattraversal, exacte classificatie en validatie na voorbereiding van de index. Opus hergebruikte per scan 39.920 analytisch bewezen contacten en stuurde 10.080 paren naar de exacte classificatie. Het aantal opdrachten daalde van 3.121 naar 654, met maximaal zestien kandidaatparen per parallelle reservering. Interactieve aanvragen hertoetsen hun toelating sneller. Bij late plaatbewerkingen kan Opus één exact tussenresultaat van de ongewijzigde reeks gaten hergebruiken. [Vorige gemengde proef](mixed-workbench-results-4cores-optimized.json) · [Ruwe herproef](mixed-workbench-results-4cores-collision-reuse.json)

| Maatstaf | Vorige gemengde proef | Met hergebruik |
|---|---:|---:|
| Eerste volledige scan | 180,49 s | **46,01 s** |
| Doorvoer eerste volledige scan | 277 contacten/s | **1.087 contacten/s** |
| Doorvoer botsingen tijdens gemengde meetblokken, geschat per 1.000 contacten | 194 contacten/s | 970 contacten/s |
| Late onderdeelwijziging p95, doel ≤ 1 s | 832 ms | **703 ms** |
| Eerste exacte joint p95 | 4,78 ms | 4,55 ms |
| Exacte update van 120 aanzichten p95 | 1,211 s | 1,350 s |
| Onderdeel- en jointdoorvoer, per stroom | 0,583 acties/s | 0,582 acties/s |
| Tekendoorvoer | 69,91 aanzichten/s | 69,81 aanzichten/s |
| Gelijktijdige private commit van de hele procesboom | 2,191 GiB | 2,198 GiB |

Drie verse scans van 46,01 s, 47,14 s en 31,33 s waren nodig om 60 volledige overlapblokken te meten. Ze bevatten respectievelijk 27, 29 en 4 van die blokken. Eén grensblok liep over het einde van een scan heen. Als dat blok meetelt, blijft de onderdeel-p95 703 ms. De hoogste gemeten tijden inclusief dat blok waren 931 ms voor de onderdeelwijziging, 5,37 ms voor de joint bij een actiegrens van 120 s en 1,432 s voor de tekenupdate bij een actiegrens van 180 s.

Elke scan valideerde alle 50.000 contacten tegen de analytische fixture en gaf dezelfde hash voor de kandidaat-ID's. De onderdeelmaten en benoemde referenties, de jointuitkomst en de tekenuitvoer kwamen overeen met de vastgelegde referenties. Er zijn geen overschrijdingen van het gedeelde CPU- of geheugenbudget waargenomen. De versnelling is gemeten op een samenstelling met veel herhaalde vlakcontacten. Afwijkende plaatsingen en gevallen zonder afdoende bewijs blijven beschikbaar via de gewone exacte OCCT-controle.

```powershell
.\.venv\Scripts\python.exe -u -m phase4.mixed_workbench_bench --blocks 60 --part-cores 4 --continuous-scans --output phase4/mixed-collision-replay.json
```

## Kortere botsingsopdrachten onder gemengde belasting

De planner geeft de cores nu na ten hoogste zestien exacte kandidaatparen per parallelle botsingsopdracht vrij. Voorheen konden in deze proef maximaal 64 paren in één opdracht zitten. Een tussenproef met 24 paren kwam uit op 982 ms p95 voor de late onderdeelwijziging. Zestien paren leverden meer marge op dezelfde Ryzen 7 4800H met de standaard vier onderdeelkernen. [Tussenproef met 24 paren](mixed-workbench-results-4cores-24pairs.json)

| Maatstaf | Eerdere proef | Met maximaal 16 paren |
|---|---:|---:|
| Late onderdeelwijziging p50 / p95 | 824 / 1.261 ms | **600 / 832 ms** |
| Wachttijd op budget voor de onderdeelwijziging p95 | 839 ms | 456 ms |
| Doorvoer per stroom voor onderdelen en joints | 0,53 acties/s | 0,58 acties/s |
| Tekendoorvoer | 63,5 aanzichten/s | 69,9 aanzichten/s |
| Gemengde botsingsdoorvoer, geschat per 1.000 contacten | 176 contacten/s | 194 contacten/s |
| Volledige botsingsscan, 50.000 contacten | 183,44 s | 180,49 s |
| Bemonsterde private commit van de hele procesboom | 2,19 GiB | 2,19 GiB |

In alle zestig gemengde blokken kwam de exacte late onderdeelwijziging binnen 1 s terug. Het maximum was 909 ms. De hoogste jointtijd was 5,14 ms bij een actiegrens van 120 s. De hoogste tekentijd was 1,484 s bij een actiegrens van 180 s. Alle drie de werkstromen behielden de gevalideerde uitvoer. De volledige scan gaf dezelfde 50.000 exacte contacten. Een afzonderlijke test bevestigde de volgorde en het paarbudget. De gemeten doorvoer omvat de cadans van de proef, inclusief voorbereiding tussen blokken. [Geoptimaliseerde meetgegevens](mixed-workbench-results-4cores-optimized.json) · [Eerdere standaardmeting](mixed-workbench-results-4cores.json)

## Gedeeld budget onder gemengde belasting

Op de Ryzen 7 4800H liep per configuratie één volledige exacte botsingsscan tegelijk met zestig gemengde blokken. Elk blok bood een late edit van de 150-gatsplaat, de eerste exacte jointedit en een update van 120 tekenaanzichten samen aan. De klok begon bij het gezamenlijke indienen, na voorbereiding van de bronnen. Wachtrij en budgetwachttijd vielen binnen de klok. De twee-coreproef beperkte de affiniteit van de onderdeelwerkbank. Vier cores bleven de standaard. Elke update leverde dezelfde geometrie en referenties op als de eerder gevalideerde berekening.

| Maatstaf | Onderdeel met 4 cores | Onderdeel met 2 cores |
|---|---:|---:|
| Late onderdeel-edit p50 / p95 | 824 / 1.261 ms | 1.065 / 1.421 ms |
| Onderdeel tot start worker p95 | 890 ms | 971 ms |
| Eerste exacte joint p95 | 5,07 ms | 4,89 ms |
| Exacte update van 120 aanzichten p95 | 1,293 s | 1,196 s |
| Gemengde doorvoer per stroom voor onderdelen en joints | 0,53 acties/s | 0,57 acties/s |
| Gemengde tekendoorvoer | 63,5 aanzichten/s | 68,2 aanzichten/s |
| Gemengde botsingsdoorvoer, geschat per 1.000 contacten | 176 contacten/s | 152 contacten/s |
| Volledige botsingsscan, 50.000 contacten | 183,44 s | 186,50 s |
| Gelijktijdig bemonsterde private commit, hele procesboom | 2,19 GiB | 2,08 GiB |

De gemengde doorvoer omvat de werkelijke cadans inclusief voorbereiding tussen blokken. De werkelijke geheugenbemonstering had een mediaan interval van circa 64 respectievelijk 63 ms. Beide proeven benutten alle acht budgetslots, reserveerden maximaal circa 1,00 GiB geschatte werkruimte en hielden de gezamenlijke grenzen aan. In de twee-coreproef waren er 265 monsters met actieve reserveringen voor de drie werkbanken, waaronder 249 tijdens de exacte onderdeel- en tekenacties. In de vier-coreproef gebruikten de onderdeelbewerking en botsingsworkers dezelfde eerste vier cores om beurten. De geregistreerde grenzen van 120 s voor de joint en 180 s voor de tekenupdate zijn gehaald. Het interactieve doel van 1 s p95 voor de late onderdeel-edit is in beide reeksen overschreden. [Standaardmeting](mixed-workbench-results-4cores.json) · [Twee-coreproef](mixed-workbench-results-2cores.json)

```powershell
.\.venv\Scripts\python.exe -u -m phase4.mixed_workbench_bench --blocks 60 --part-cores 4 --output phase4/mixed-replay-4cores.json
.\.venv\Scripts\python.exe -u -m phase4.mixed_workbench_bench --blocks 60 --part-cores 2 --output phase4/mixed-replay-2cores.json
```

## Volledige botsingsscan en koude tekenvrijgave

De volledige botsingsscan controleerde 50.000 kandidaatparen met vier actieve OCCT-processen. Alle 50.000 exacte contacten kwamen overeen met het analytische orakel. De exacte scan duurde 119,04 s. De eerdere seriële scan op dezelfde fixture duurde 430,65 s. Dat geeft een beschrijvende verhouding van 3,62× tussen twee meetseries. Vanaf processtart tot einde scan duurde de nieuwe proef 121,42 s. De hoogste gelijktijdig bemonsterde private commit van de procesboom was 708,2 MiB. [Botsingsmeetgegevens](collision-planner-results.json)

Vijf tekenproeven begonnen met een vers proces en een leeg revisieregister. De OS-cache was onbeheerst. De mediaan van processtart tot geschreven ZIP was 6,01 s. Vanaf de vastgelegde gewijzigde bron was die mediaan 3,46 s. Elke vrijgave bevatte twintig bladen met 120 exacte aanzichten, PDF, DXF en stuklijst. Alle 971 geometriecontroles slaagden per proef. De gezamenlijke bemonsterde geheugentop was 746,8 MiB. [Koude meetreeks](cold-drawing-results.json)

Een nieuwe lokale kwalificatie met Inventor Professional 2026.2 en de automatische updateroute eindigde op 180,136 s. De laatste native controle meldde 114 onafgewerkte aanzichten. De actiegrens bleef 180 s en het opruimen werd afzonderlijk bevestigd. Alle negen gecontroleerde bronhashes bleven gelijk. De kwalificatie leverde nul geldige paren op. [Kwalificatie](open-points-native-drawing/qualification.json) · [Opgeloste deadline-melding](open-points-native-drawing/native-action-deadline-000000-resolution.json)

```powershell
.\.venv\Scripts\python.exe -u -m phase4.release_collision_bench --task collision --output phase4/replay/collision.json
.\.venv\Scripts\python.exe -u -m phase4.release_collision_bench --task cold-drawing --trials 5 --output phase4/replay/cold-drawing.json
```

## Hermeting met de rekenplanner

Op dezelfde Ryzen 7 4800H zijn per bewerking 60 paren in gelote volgorde gemeten met de seriële Opus-route en de productieroute met planner. De jointklok loopt vanaf de wijziging van 5 naar 7 mm tot exacte plaatsing, inclusief het eerste laden van de doelbody. De tekenklok loopt vanaf de update tegen de voorbereide gewijzigde bron tot de exacte aanzichten en hun annotaties gereed zijn. De eenmalige start van het tekenprocesbudget kostte 1,79 s en viel vóór de actieklok. Dezelfde gewijzigde bronrevisie per arm werd vooraf vastgelegd en voor iedere actie opnieuw geopend en geladen.

| Bewerking | Serieel p50 / p95 | Planner p50 / p95 | Actiegrens |
|---|---:|---:|---:|
| Eerste exacte jointbewerking, 50.000 occurrences | 2,24 / 3,54 ms | 2,34 / 3,52 ms | 120 s |
| Exacte update van 120 aanzichten | 1,084 / 1,227 s | 0,433 / 0,522 s | 180 s |

De joint laadde telkens één exacte body en verplaatste alleen de geselecteerde slede. Het gepaarde 95%-interval voor de p95-verhouding was 0,908–1,181. Voor de tekenupdate verdeelden vier processen 24 unieke exacte projecties. De p95-verhouding was 0,426 met een interval van 0,392–0,445. Alle 120 paren leverden identieke resultaten binnen elk paar en bleven binnen de actiegrens. De nieuwe tekenuitvoer is ook vergeleken met de eerder opgeslagen Inventor-geometrie. De 360 lijnlagen, maten, stuklijsthoeveelheden en ballonverwijzingen kwamen vóór en na de wijziging overeen. Het historische Inventor-bestand levert hierbij uitsluitend geometriebewijs. [Jointmetingen](planned-workflow-results/assembly-50k-first-exact-edit/summary.json) · [Tekenmetingen](planned-workflow-results/drawing-120-exact-batch/summary.json) · [Historische Inventor-pariteit](planned-workflow-results/drawing-120-exact-batch/historical-native-parity.json)

```powershell
.\.venv\Scripts\python.exe -u -m phase4.planned_workflows --trials 60 --output phase4/replay/planned-workflows
```

## Optimalisatie van de vroege plaatupdate

Opus voert gescheiden doorlopende gaten op een geschikt vierhoekig extrusieprofiel samen uit in één niet-destructieve OCCT-snijbewerking. Vooraf controleert de evaluator de ligging binnen het profiel, de onderlinge afstand en het gebruikte steunvlak. Na de bewerking controleert hij de geldigheid van de solid, het aantal snijvlakken, het berekende volume en de kandidaten van de benoemde referenties. Bij overlap, een blind gat, een gat aan de rand, een ander steunvlak of een ongeldige batch gebruikt Opus het bestaande pad per feature.

Parameters, featurevolgorde, onderdrukking en opslagformaat blijven behouden. Iedere tussenstand blijft opvraagbaar en wordt dan exact opgebouwd. Een beschikbare exacte tussenstand kan de startvorm zijn voor latere wijzigingen. De regressieproef vergelijkt de nieuwe route met de oude seriële route op platen met 9, 30 en 150 gaten, inclusief vroege breedte- en radiuswijzigingen, late updates, benoemde vlak- en randreferenties, fillets, annulering en heropening. [Implementatie en referenties](../phase1/model.py) · [OCCT-snijbewerking](https://occt3d.com/dev/doc/refman/html/class_b_rep_algo_a_p_i___cut.html) · [Correctheidsrapport](plate-optimization-correctness.json)

### Herhaalde gepaarde plaatproeven

Beide reeksen gebruikten dezelfde Windows-machine, de oorspronkelijke native fixtures en Inventor Professional 2026.2, build `302298000`. Iedere proef veranderde de vroegste plaatmaat van 1200 naar 1201 mm. Per scenario zijn 60 volledige paren in gelote volgorde gemeten. De timer omvat de maatwijziging en de exacte herberekening, met het Inventor-document verborgen en Opus headless. De onafhankelijke geometriecontrole na de timer slaagde voor alle resultaten. Er waren geen fouten of time-outs.

| Plaat | Opus p95 vóór | Opus p95 na | Inventor p95 na | Verhouding Opus/Inventor (95%-interval) | Lokaal doel |
|---|---:|---:|---:|---:|---|
| 30 gaten | 1,123 s | 0,154 s | 0,358 s | 0,429 (0,237–0,455) | Gehaald, ≤ 1,10 |
| 150 gaten | 19,482 s | 0,703 s | 1,677 s | 0,419 (0,382–0,486) | Gehaald, ≤ 0,75 en bovengrens < 1,0 |

De p95 van Opus daalde ten opzichte van de eerdere reeksen met 86,3% voor 30 gaten en 96,4% voor 150 gaten. Alle gemeten Opus-updates gebruikten één batch voor respectievelijk 30 en 150 gaten. De volledige gezamenlijke snijtijd staat in het detailprofiel bij de materialisatie van de laatste feature.

De hoogste bemonsterde private commit was voor de 30-gatsplaat 122,5 MiB in Opus en 1.375,5 MiB in Inventor. Voor de 150-gatsplaat was dat 148,6 en 1.328,9 MiB. De samplers leverden verschillende aantallen meetpunten per actie. Kortdurende geheugentoppen kunnen daardoor buiten de steekproef vallen. De samenvatting bevat bronhashes van de meetbuild. Het afvangen van een directe kernfout bij de steunvlakcontrole is na het starten van de metingen toegevoegd en is afzonderlijk door de regressietest gecontroleerd. De succesvolle meetroute is daarbij gelijk gebleven.

De twee prestatiedoelen zijn getoetst op het lokale werkstation met de aanwezige Inventor-build. De formele referentieconfiguratie en de twee andere primaire scenario’s uit fase 4 staan in het uitvoeringsplan. [Toetsresultaten en meetcondities](optimized-series/summary.json) · [Ruwe 30-gatsreeks](optimized-series/plate-30/results.jsonl) · [Ruwe 150-gatsreeks](optimized-series/plate-150/results.jsonl) · [Uitvoeringsplan](../CAD-architectuur-en-uitvoeringsplan.md)

## Gepaard gemeten vóór de optimalisatie

Inventor Professional 2026.2, build `302298000`, kon na herstel via de bestaande desktopverbinding native modellen aanmaken en bijwerken. Er waren bij aanvang geen andere Inventor-documenten geladen. De plaatproeven zijn per blok in willekeurige volgorde uitgevoerd met twee native modellen uit hetzelfde manifest. De Inventor-documenten waren verborgen en de Opus-bewerking draaide headless. De klok omvat de maatwijziging en de exacte update. Openen, onafhankelijke geometriecontroles, opslag en presentatie hebben afzonderlijke grenzen. De oorspronkelijke IPT-bestanden kregen na de proeven dezelfde SHA-256. [Native platen en bouwbewijzen](live-fixtures) · [Autodesk-editiecodes](https://help.autodesk.com/cloudhelp/2020/ENU/Inventor-API/files/ProductEditionEnum.htm)

| Plaatproef | Geldige paren | Opus p50 / p95 | Inventor p50 / p95 | p95-ratio met 95%-interval | Time-outs |
|---|---:|---:|---:|---:|---:|
| 30 gaten, vroegste maat | 60 | 797,0 / 1.123,3 ms | 215,6 / 343,6 ms | 3,27 [2,03–8,07] | 0 |
| 150 gaten, vroegste maat | 60 | 11,32 / 19,48 s | 1,11 / 1,61 s | 12,11 [geen toetsinterval] | 0 |

De 30-gatsreeks haalt op deze host de maximumverhouding van 1,10 voor een eenvoudige taak niet. Beide apps leverden in alle 60 paren de vereiste volumes, posities en doorsnijdingen op. Tijdens het gemeten tijdvenster was de hoogste gemonsterde private commit 124,6 MiB voor het Opus-proces en 1.082,1 MiB voor Inventor. De sampling vindt nominaal om de 5 ms en aan beide randen van het venster plaats. [Ruwe gepaarde 30-gatsreeks](live-series/plate-30-r1/results.jsonl) · [Statistiek](live-series/plate-30-r1/summary.json) · [Meetprotocol](live-series/plate-30-r1/protocol.json)

De Inventor-sessie verdween tijdens blok 42 van de 150-gatsreeks met RPC-fout `0x800706BA`. De precieze oorzaak bleef onbekend. Na een normale herstart en nieuwe opwarmproeven zijn in een apart gelogde sessie nog 19 geldige paren gemeten. De tabel bevat 60 geldige paren uit 61 pogingen. De verhouding van 12,11 beschrijft de voltooide paren en ligt ruim boven de beoogde 0,75. De onderbreking blijft in de analyse staan. Voor deze aangevulde reeks is geen toetsingsinterval gerapporteerd. Per proces was de hoogste bemonsterde private commit 223,4 MiB voor Opus en 1.151,3 MiB voor Inventor. Iedere Opus-update berekende alle 150 uitsnijdingen opnieuw. De eerste, middelste en laatste 50 uitsnijdingen kostten per groep mediaan 1,77 s, 3,56 s en 5,69 s. [Eerste meetlog](live-series/plate-150/results.jsonl) · [Meetlog na herstart](live-series/plate-150-resume/results.jsonl) · [Geaggregeerde statistiek](live-series/summary.json)

De vergelijking gebruikt Inventor 2026.2 en het lokale ontwikkelwerkstation. Voor het formele criterium uit het plan zijn Inventor Professional 2027.2, de gespecificeerde referentiemachine en alle drie primaire scenario’s nodig. [Uitvoeringsplan](../CAD-architectuur-en-uitvoeringsplan.md)

### Native samenstellingspilot

De pilot bevat 100 occurrences met 20 verschillende native definities en tien begrensde lineaire joints. De wijziging van 5 naar 7 mm verschoof in beide systemen alleen de geselecteerde slede van `(45, 20, 22)` naar `(47, 20, 22)` mm. De exacte omhullende en het volume kwamen overeen. De gecombineerde Inventor-proef toonde dat de doel-IPT vóór de handeling alleen geïnitialiseerd was. `Document.Open` gaf `false` en na de statusquery was nog steeds één document geladen. Na de bewerking gaf dezelfde status `true`. De enkele Inventor-kalibratie duurde 584,2 ms vanaf de bewerking. [Gecombineerde jointproef](live-fixtures/assembly-small-v2-first-exact.json) · [Express-audit](live-fixtures/assembly-small-v2-express.json) · [Autodesk over Document.Open](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/Document_Open.htm)

Een tweede kalibratie voerde de native bewerking uit terwijl de hoofdsamenstelling in Express bleef. De geselecteerde definitie ging van alleen geïnitialiseerd naar geopend. De eindcontrole vond vier geladen documenten en bevestigde de exacte plaatsing, massa en overige 99 occurrences. De meetrunner selecteert deze route voor de grote fixture. [Selectieve Express-proef](live-fixtures/assembly-small-v2-selective.json) · [Autodesk over Express-bewerkingen](https://help.autodesk.com/cloudhelp/2022/ENU/Inventor-Help/files/GUID-34C9AE4C-EDA7-4E46-AD51-3383A67FF1B9.htm)

### Native tekenpilot

Inventor sloeg een A3-blad met vijf exacte aanzichten op en heropende het met dezelfde geometriegetuigen. De associatieve sledemaat was 45 mm, de stuklijst telde tien regels met aantal één en de doorsnede lag op `y = 60 mm`. De oorspronkelijke Opus-projectie bevatte alle native verborgen lijnen, plus stukken die samenvielen met zichtbare lijnen en doorsnedelijnen. Exacte ontdubbeling per polyline miste die overlap zodra de twee lijnen anders waren opgesplitst.

Opus trekt nu samenvallende intervallen in een hogere lijnlaag af van de verborgen lijn in modelruimte. De geometrische proef gebruikt een interne samenvallendheidsgrens van 0,0000001 mm. De afgesproken vergelijkingsgrens van 0,05 mm blijft gelijk. Alle vijf verborgen lagen slagen na de correctie met wederzijdse dekking. Ook de overige tien laagcontroles slagen. De regressieproef controleert doorkruisende en nabijgelegen lijnen afzonderlijk. Voor de 120-aanzichtenproef vergelijkt de runner de lijnlagen, maten, stuklijsthoeveelheden en koppelingen van ballonnen aan onderdelen vóór en na de bronwijziging. [Heropend Inventor-blad](live-fixtures/drawing-small-inspect.json) · [Eerdere verschillen](live-fixtures/drawing-small-projections.json) · [Hercontrole van de 15 lijnlagen](live-fixtures/drawing-small-projections-recheck.json) · [Gepaarde runner](paired_native.py)

### Opbouw van de grote native fixture

Het eerste bouwproces verloor zijn COM-verbinding na 110 geverifieerde onderdelen. Een hervatting in korte stappen met controles van bronhash, native identiteit, geometrie en procesgeheugen maakte verdere opbouw mogelijk. Alle 5.000 native onderdelen en 5.000 modules zijn opgeslagen. De hoofdsamenstelling met 50.000 onderdeel-occurrences en 5.000 begrensde lineaire joints is gepubliceerd. Native groepsplaatsing beperkte de bouwtijd. Na elke groep controleerde de adapter de directe links, verankering en transformaties. [Bouwbewijs](live-fixtures/assembly-large/fixture.json) · [Bouwlog](live-fixtures/assembly-large-progress.log) · [Vervolgstatus](large-final/stages.jsonl)

De gepaarde jointreeks heeft de native samenstelling gekwalificeerd. De controles binden alle native bouwbestanden aan hun opgeslagen hashes. In het opwarmblok controleert Inventor de directe modulekoppelingen en de afwezigheid van koppelingen tussen de bewegende modules. Per meetblok controleert de adapter de tien exacte plaatsingen van de doelmodule, de onveranderde verankering en de werkelijk geopende bestanden. De vergelijking start in een nieuw geopend lichtgewicht model en bevat toegang tot de exacte doelbody. [Kwalificatie van de 50.000-occurrenceproef](large-final/assembly/qualification.json)

### Gepaard gemeten op het lokale werkstation

De gezamenlijke Windows-host gebruikte Inventor Professional 2026.2, build `302298000`. De primaire grens is een p95-verhouding van maximaal 0,75 en een bovengrens van het gepaarde 95%-interval onder 1,0.

| Bewerking | Geldige paren | Opus p50 / p95 | Inventor p50 / p95 | p95-verhouding (95%-interval) | Lokaal doel |
|---|---:|---:|---:|---:|---|
| Eerste exacte jointbewerking, 50.000 occurrences | 60/60 | 2,44 / 3,14 ms | 399,68 / 616,15 ms | 0,0051 (0,0039–0,0063) | Gehaald |
| Exacte update van 120 aanzichten | 0/60 | — | — | — | Kwalificatie afgebroken op tijdslimiet |

Alle jointmetingen slaagden zonder fouten of time-outs. De exacte uitgestelde doelbody werd tijdens de handeling geopend. De slede verschoof van `(45, 20, 22)` naar `(47, 20, 22)` mm en bereikte dezelfde exacte omhullende en hetzelfde volume in beide systemen. De verzegeling van alle native bronbestanden was vóór en na de vergelijking identiek. Het openen van het lichtgewicht Inventor-model nam mediaan 33,53 s in beslag en viel buiten de meting. [Jointstatistiek](large-final/assembly/summary.json) · [Ruwe gepaarde meetgegevens](large-final/assembly/results.jsonl) · [Eindcontrole bronbestanden](large-final/assembly/assembly-closure-final.json)

Het opgeslagen en heropende proefblad met een klein top-IAM slaagt voor alle 18 lijnlagen van zes actuele, exacte aanzichten. Diezelfde 18 laagcontroles slagen na de wijziging van de boring van 0,50 naar 0,58 mm. De controle gebruikt werkelijke native ontwerpweergaven, zes scopes van tien occurrences, een associatieve maat van 45 mm, tien regels met aantal één en een native ballon die naar de slededefinitie verwijst. De stuklijstcontrole leest de instelling voor uitsluitend zichtbare aantallen terug en vergelijkt ook de werkelijke celwaarden en referenties. [Native proefblad](large-series/pilot-000002/pilot-inspect.json) · [Geometrie vóór en na de wijziging](large-series/pilot-000002/pilot-edited-parity.json)

Voor de gepaarde tekenproef maakt Opus de gewijzigde revisie en de exacte bodies binnen de aanzichtscopes vóór de klok beschikbaar. Inventor krijgt eveneens de gewijzigde native bron vóór de klok. De klok loopt door tot de views en hun annotaties klaar zijn. Bronvoorbereiding en de vector- en associativiteitsaudits hebben aparte diagnostiek. De eenmalige Opus-controle op het grote model gaf 1,36 s voor 120 aanzichten via 24 exacte projecties en slaagde voor 971 controles. [Opus-controle](live-fixtures/drawing-120-ready-source-smoke.json) · [Gepaarde runner](paired_native.py)

De volledig opgebouwde native uitgangstekening slaagt voor wederzijdse dekking van alle 360 lijnlagen binnen 0,05 mm modeltolerantie. Ook de exacte aanzichtskaders, scopes, maten, hoeveelheden en ballonverwijzingen komen overeen. Het bijwerken van deze tekening heeft een actiegrens van 180 s. De afzonderlijke inactiviteitsbewaking kan tot twee uur wachten op bewijs zodra Inventor voortgang meldt. Die bewaking verandert het gemeten actievenster niet. [Native uitgangsbewijs](large-final/drawing/build-000001/drawing-build.json) · [Vergelijking van alle 120 uitgangsaanzichten](large-final/drawing/build-000001/baseline-cross-engine-proof.json)

In de gepaarde kwalificatie voltooide Opus de update in 1,065 s en slaagde voor 971 controles. Inventor verwerkte de bronwijziging in 12,409 s vóór de actieklok. De actieklok liep vervolgens 477,538 s tot de eerste toets na de native aanroep. Op dat moment waren 46 van de 120 aanzichten nog onaf en was de grens van 180 s overschreden. De runner stopte bij dit tijdgecensureerde resultaat. De 60 geplande meetblokken zijn daardoor niet toegelaten en er is geen numerieke p95-verhouding. [Kwalificatiestatistiek](large-final/drawing/pairs-000002/qualification.json) · [Native time-outbewijs](large-final/drawing/pairs-000002/native-rejection-0.json)

In een afzonderlijke diagnose met een actiegrens van 30 minuten bereikte Inventor hetzelfde exacte eindpunt in 513,105 s. De wijziging aan de gedeelde bout van 0,4004 naar 0,4804 mm liet alle 120 aanzichten gereed achter. Bij vergelijking met Opus slagen alle 360 lijnlagen in zowel de uitgangstoestand als de gewijzigde toestand. Ook de maatvoering, stuklijsten en ballonverwijzingen komen overeen. Deze ene voltooiing valt buiten de geregistreerde grens en draagt geen paar bij aan de p95-toets. [Diagnostisch Inventor-resultaat](large-final/drawing/diagnostic-long-update.json) · [Vergelijking vóór en na de wijziging](large-final/drawing/diagnostic-long-update-cross-engine.json)

### Tekenkwalificatie met herbruikbaar uitgangsbewijs

Een kwalificatie kan de eerdere native uitgangsgeometrie en stuklijsten hergebruiken als de drie bewijsbestanden, het tekenplan, de native documenten, de fixtureverzegeling en de Inventor-build overeenkomen. Daarbij heropent de adapter de echte IDW en controleert hij de actuele status, kaders, scopes en annotaties, plus de twintig geselecteerde native modulekoppelingen. De bijgewerkte geometrie en annotaties worden na een tijdige update opnieuw volledig uitgelezen en met Opus vergeleken. [Uitgangsmanifest](large-final/drawing/qualification-baseline.json) · [Broncontrole](drawing_qualification_baseline.ps1)

De actiegrens blijft 180 s. De native stopwatch begint vóór het opheffen van tekenuitstel en stopt na gereedheid van alle 120 exacte aanzichten en hun annotaties. De runner bewaakt de actie apart van het openen, de uitgebreide bewijscontrole en het opruimen. Zodra de runner de actietijd ziet verstrijken, legt hij dit vast. De native stopwatch beslist uiteindelijk over de grens. Een lopende COM-aanroep kan nog terugkeren voor de veilige afsluiting van de proefdocumenten. De actiediagnostiek meet onder meer het opheffen van uitstel en de duur per update-aanroep. [Actieadapter](drawing_update_action.ps1) · [Gepaarde runner](paired_native.py)

Gebruik `--qualify-only` om één kwalificatie uit te voeren. Deze optie maakt geen verdere meetblokken en berekent geen p95. De gewone documentupdate blijft de standaard. De alternatieve routes zijn automatisch bijwerken (`automatic`) en het bijwerken van de nog wachtende bladen (`sheets`).

Op hetzelfde Windows-werkstation met Inventor Professional 2026.2 kostte het koppelen van de drie bewijsbestanden aan de actuele bronnen 0,85 s. Bij verborgen heropening maakte het uitlezen van het bovenaanzicht op negentien bladen de opgeslagen sledemaat toegankelijk. Een korte update van de ongewijzigde uitgangstekening maakte de native documentstatus daarna stabiel. Die voorbereiding kostte bij de twee voltooide pogingen circa 19 s en viel buiten de actieklok. De vorige volledige verificatie van de uitgangstoestand en alle 5.000 directe koppelingen wordt hergebruikt. De twintig geselecteerde koppelingen worden live opnieuw gecontroleerd. [Live voorbereiding en native stapmetingen](large-final/drawing/qualification-optimization/sheets-03/native-rejection-0.json)

| Native route | Opheffen van uitstel | Actie bij afwijzing | Waarneming |
|---|---:|---:|---|
| Gerichte bladupdates | 62,48 s | 193,19 s | De vijfde native bladaanroep kruiste de grens. |
| Automatische update | 64,77 s | 180,22 s | Bij de laatste gereedheidscontrole waren 114 aanzichten nog onaf. |

In beide pogingen werd de actiedeadline aan de hostzijde bij 180 s vastgelegd. Inventor bevestigde daarna de werkelijke timeout. Het opruimen van de fixture duurde respectievelijk 77,37 en 78,49 s en viel buiten de actieklok. Opus voltooide de twee kwalificatiemetingen in 1,047 en 1,065 s. Beide Inventor-pogingen leverden nul toegelaten meetblokken op. [Deadlinebewijs bladroute](large-final/drawing/qualification-optimization/sheets-03/native-action-deadline-000000-resolution.json) · [Automatische route](large-final/drawing/qualification-optimization/automatic-01/native-rejection-0.json)

```powershell
.\.venv\Scripts\python.exe -m phase4.verify_drawing_deadline
.\.venv\Scripts\python.exe -m phase4.paired_native --task drawing-120-exact-batch --fixture phase4/live-fixtures/assembly-large --drawing phase4/large-final/drawing/build-000001/assembly-drawing.idw --pinned-baseline-manifest phase4/large-final/drawing/qualification-baseline.json --update-route sheets --qualify-only --output phase4/replay/drawing-qualification
```

## Eerdere Opus-nulmeting

De eerdere meting van Opus is uitgevoerd op 29 november 2026. In die reeks waren er nul geldige Inventor-metingen en nul gepaarde blokken. De lokale Inventor-installatie stopte op dat moment bij licentiecontrole met `Network License Not Available [-8.544.0]`. [Autodesk over fout −8.544.0](https://www.autodesk.com/support/technical/article/caas/sfdcarticles/sfdcarticles/Network-License-Not-Available-Error-8-544-0-when-launching-Autodesk-software.html)

De Windows 11-host heeft een Ryzen 7 4800H met 8 fysieke cores en 16 logische processors, 31,42 GiB zichtbaar RAM en een RTX 2060 met 6 GiB. Het meetplan vraagt 16 fysieke cores, 64 GiB RAM en minstens 12 GiB GPU-geheugen. D: is een lokaal vast NTFS-volume. Het daadwerkelijke bustype is tijdens deze meting niet vastgesteld. De gemeten Opus-reeksen zijn een lokale nulmeting. [Machinegegevens](machine.json)

## Meetopzet

- **Plaat.** Vanuit een voorbereide native plaat loopt de klok vanaf de maatwijziging 1200 → 1201 mm tot het exacte resultaat. De referentiecontrole verifieert de volledige omhullende, elk doorgaand gat, de native featuretelling en de volumetoename van 960 mm³.
- **Samenstelling.** Start met een nieuw geopend manifest van 50.000 occurrences en 5.000 definities. De exacte doelbody is uitgesteld. De klok loopt vanaf de jointwijziging 5 → 7 mm tot de vastgelegde plaatsing. De verificatie controleert de doelbody en dat uitsluitend de slede verandert. Het openen en presenteren van de samenstelling vallen buiten de klok.
- **Tekeningen.** De gewijzigde bron bevat de native verandering van 0,4004 → 0,4804 mm aan de boring van een gedeelde bout. De klok loopt vanaf de update tegen die voorbereide bron tot alle 20 bladen, 120 exacte aanzichten, maten, stuklijsten en ballonankers zijn berekend. In de eerdere Opus-nulmeting omvatte de klok ook het materialiseren en lezen van de gewijzigde bron. In de gepaarde proef staat de gewijzigde exacte bron vóór de klok gereed in beide systemen. De voorafgaande bronbewerking en de daaropvolgende PDF/DXF-serialisatie en vrijgave hebben afzonderlijke meetgrenzen. De geometrische controle gebruikt de afzonderlijke laagindeling, zichtscopes en analytische projectie-extensies. De referentiematen voor de slede blijven 45 mm. Voor een productvergelijking moeten ook de projecties van beide systemen binnen 0,05 mm in modelequivalenten overeenkomen.

Per scenario draait één afzonderlijk Opus-proces met een voorbereide toestand en een warme bestandscache. Elke handeling vertrekt vanuit dezelfde oorspronkelijke toestand. De controle achter de stopwatch registreert geometrie en een hash van de resultaatgetuigen. De RAM-kolom is de hoogste gerapporteerde private commit van het Python/OCCT-proces sinds de start, inclusief voorbereiding en verificatie. De klok en deze geheugenmeting omvatten het rekenpad zonder desktopweergave. Er zijn geen met de handeling gesynchroniseerde CPU- of GPU-traces verzameld.

## Resultaten

De afzonderlijke reeks met één gat dient als kalibratie. Voor het 150-gatsmodel en de tekenbatch zijn per scenario 12 Opus-herhalingen gepland. Bij die steekproefgrootte geeft de nearest-rank p95 de hoogste waarneming. De getallen dienen om het rekenpad en het eindpunt te controleren.

| Opus-scenario | Gevalideerd | p50 | p95 | Piek-RAM | Time-outs |
|---|---:|---:|---:|---:|---:|
| [Kalibratie: plaat, 1 gat](data/simple/results.jsonl) | 60/60 | 31,3 ms | 43,1 ms | 116,7 MiB | 0 |
| [Eenvoudig: plaat, 30 gaten](data/small/results.jsonl) | 60/60 | 1,19 s | 1,63 s | 123,4 MiB | 0 |
| [Primair: vroege update, 150 gaten](data/plate/results.jsonl) | 12/12 | 11,50 s | 16,08 s | 217,9 MiB | 0 |
| [Primair: eerste exacte jointedit, 50.000 occurrences](data/assembly/results.jsonl) | 60/60 | 3,31 ms | 5,15 ms | 163,0 MiB | 0 |
| [Primair: alle 120 exacte tekenaanzichten](data/drawing/results.jsonl) | 12/12 | 1,77 s | 2,37 s | 298,3 MiB | 0 |

De vroege maatwijziging herberekent de extrusie en alle 150 seriële uitsnijdingen. Van de tekenupdate ging per fase mediaan 703,2 ms naar de bron, 1,03 s naar de exacte projecties en 28,1 ms naar de bladopmaak. Alle 120 aanzichten zijn bijgewerkt met 24 afzonderlijke HLR-berekeningen. De voorbereidende bronbewerking met vastleggen in de catalogus duurde los nog mediaan 3,66 s. [Geaggregeerde meetdata](summary.json)

De primaire prestatietoets vraagt per taak `p95(Opus) / p95(Inventor) ≤ 0,75` en een gepaard 95%-interval waarvan de bovengrens onder 1,0 valt. Voor de eenvoudige workflow geldt maximaal 1,10. De minimumomvang is 60 geldige paren per exacte taak. Validatie in één engine levert geen productequivalentie op. [Volledige statistische methode](statistics.py)

## Herhalen

Gebruik de omgeving uit fase 0 en de voorbereide grote samenstelling uit fase 2. Kies voor iedere reeks een nieuwe uitvoermap.

```powershell
.\.venv\Scripts\python.exe -m phase4.benchmark opus --task plate-30-early-width --trials 60 --output phase4/replay/opus-small
.\.venv\Scripts\python.exe -m phase4.benchmark opus --task plate-150-early-width --trials 12 --output phase4/replay/opus-plate
.\.venv\Scripts\python.exe -m phase4.benchmark opus --task assembly-50k-first-exact-edit --trials 60 --output phase4/replay/opus-assembly
.\.venv\Scripts\python.exe -m phase4.benchmark opus --task drawing-120-exact-batch --trials 12 --output phase4/replay/opus-drawing
```

De Inventor-plaatadapter gebruikt native features en `Update2(false)`. De native plaatgeneratie, analytische orakels en Windows-geheugensampler zijn op de geactiveerde Inventor-desktop beproefd.

```powershell
powershell.exe -NoProfile -Sta -File .\phase4\inventor_adapter.ps1 -Action probe -AttachOnly
powershell.exe -NoProfile -Sta -File .\phase4\inventor_adapter.ps1 -Action build-plate -Fixture .\phase4\plate150.ipt -Holes 150 -AttachOnly
.\.venv\Scripts\python.exe -m phase4.benchmark paired-plate --task plate-150-early-width --fixture phase4/plate150.ipt --trials 60 --persistent-inventor --output phase4/replay/paired-plate
.\.venv\Scripts\python.exe -m phase4.paired_native --task assembly-50k-first-exact-edit --fixture phase4/live-fixtures/assembly-large --trials 60 --output phase4/replay/paired-assembly
.\.venv\Scripts\python.exe -m phase4.paired_native --task drawing-120-exact-batch --fixture phase4/live-fixtures/assembly-large --drawing phase4/large-final/drawing/build-000001/assembly-drawing.idw --trials 60 --output phase4/replay/paired-drawing
```

De launcher varieert de volgorde van de applicaties per blok met een vaste seed. De plaatlauncher produceert beschrijvende resultaten. De Inventor-adapters voor samenstellingen en tekeningen zijn voorbereid. De native fixtures met 50.000 occurrences en 120 associatieve aanzichten moeten op de referentiemachine worden opgebouwd en gekwalificeerd. Het lichte startpunt voor de joint moet aantoonbaar zonder exacte doelbody zijn geopend. Voor tekeningen moet de adapter voor alle views `IsUpdateComplete`, `UpToDate` en afwezigheid van rastermodus toetsen en de genormaliseerde vectorlagen vergelijken. Een extern aangeleverde JSONL kan via `summarize` worden beschreven. De importer kan zelfstandig geen gedeelde host of daadwerkelijke blokvolgorde bewijzen. De Opus-deadline wordt bij controlepunten in de rekenroute getoetst. Een geblokkeerde native aanroep vereist een afzonderlijke proceswatchdog. [Autodesk over OpenWithOptions](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/Documents_OpenWithOptions.htm) · [Autodesk over DrawingView](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/DrawingView.htm)

## Overstap

Een officiële proefinstallatie is geschikt als tijdelijke referentie of voor export uit native Inventor-bestanden. Autodesk biedt doorgaans 30 dagen voor de actuele versie. Opus kan STEP AP242 openen. In die overdracht zijn de B-rep, ondersteunde productstructuur en ondersteunde PMI bruikbaar. De oorspronkelijke Inventor-featurehistorie, constraints en associatieve tekeningrelaties worden via STEP niet naar Opus overgezet. [Autodesk-proefversie](https://www.autodesk.com/products/inventor/free-trial) · [Opus STEP AP242](../phase3/README.md)
