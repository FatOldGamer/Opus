# C11 — Native schaal- en concurrentieproef

De werkverdeling volgt de topologiegenerator en de kleine OCCT-geometrieproef uit C8. De criteria staan in de audit bij alinea’s 1029 en 1199. De fysieke canary-core blijft buiten alle werkers.

## Reproductie

Voer vanuit de schone Opus-meetcommit de volgende opdracht uit met een nieuwe uitvoermap en een vrij run-ID. De Python-omgeving hoort de OCCT 8.0.1-wheel van de C3-proef te bevatten. Het programma leest de C10-canary uit het verzegelde C10-r5-archief. De rusttoets en alle geselecteerde cellen draaien in dezelfde sessie. Na een mislukte rusttoets geeft het programma exitcode 3 en schrijft het de getelde stille en geïnjecteerde vensters met de controlesommen weg. De standaardreeks begint met de vier- en zevenlane-allocatorvergelijkingen.

```powershell
& 'D:/Codex/Opus/.venv/Scripts/python.exe' -B audit/c11/measure.py --run-id r1 --out .cache/c11-formal-r1 --stage D:/Codex/Opus/.cache/c11-next --suite all
```

Voor een nieuwe native build hoort de basis in `phase0/native_threads` bij commit `ee9517e3cc91504798907c682344c5c6175eda05`. Kopieer `stage-source.py`, `build.cmd` en `c11_probe.hpp` naar `.cache/c11-next` in die checkout. De opdrachten hieronder vereisen die werkmap en de lokaal geïnstalleerde OCCT-wheel-SDK en mimalloc-bronnen. De preflight vergelijkt de resulterende bron met Git, controleert het bouwmanifest en registreert de hashes van de uitvoerbare bestanden, de twee SDK-bronarchieven en de CMake-configuratie. Bij een meting worden ook de geladen OCCT-DLL’s tegen hun C3-referentie gecontroleerd. De optie `--preflight` verifieert bronnen en topologie zonder een rusttoets of meetarm te starten.

## Native opbouw

Voer deze opdrachten pas in het eigen meetvenster uit. `stage-source.py` kopieert de vastgelegde C8-bronnen naar een nieuwe map en voegt uitsluitend in die kopie het C11-commando toe. Het schrijft de SHA-256 van iedere bron. `build.cmd` gebruikt dezelfde OCCT 8.0.1-wheel-SDK en mimalloc 3.6.1 als de native C3-proef. De oorspronkelijke bronnen en eerdere meetbinaries blijven beschikbaar.

```powershell
& .\.venv\Scripts\python.exe -B .cache/c11-next/stage-source.py
& .\.cache\c11-next\build.cmd
```

De native uitvoer heet `.cache/c11-next/build/opus_native_threads.exe`. Start twee persistente processen via `phase0.native_threads.c3_probe._native` met dezelfde binary, wheel-DLL’s en verse B-rep-referenties. Gebruik `--c11-measure <fixture-map> 64` als argumenten en respectievelijk `ucrt` en `mimalloc` voor de C3-keuze. `_native` controleert zowel de echte omleiding als de herkomst van de OCCT-allocatie. Laat `_check_startups` de geladen OCCT-DLL’s en QPC vergelijken en laat `_baseline` voor beide processen de handleerbare referenties controleren. Schrijf de binary- en DLL-hashes weg in het meetbewijs.

De procespipe krijgt één regel per arm. Het formaat is `actieve_ms rotatie aantal_lanes`, gevolgd door vier velden per lane. Die velden zijn `rol processorgroep logische_CPU doel_per_seconde`. Een vast OCCT- of rekenkalibratiepakket begint met `actieve_ms=0`. Een ongehinderde concurrentkalibratie heeft een positieve actieve tijd en lege snelheidsdoelen. De volgende regels illustreren het formaat. De meetcode gebruikt de CPU’s uit de generator.

```text
0 2 3 occt 0 8 0 memory 0 10 3500000000 occt 0 2 0
350 2 2 memory 0 10 0 memory 0 12 0
stop
```

Gebruik `c11_protocol.native_action` om rollen, groepsnummers, CPU’s en aantallen gecontroleerde lichamen terug te toetsen. Elke OCCT-lane krijgt acht C8-modellen. Binnen hetzelfde blok krijgt dezelfde CPU dezelfde modelvolgorde bij solo, schaal en in een gemengde arm. OCCT-resultaten worden buiten de gemeten kernperiode vergeleken op B-rep-bytes, meting, featurehistorie en benoemde referenties. De Windows-cyclusteller blijft een OS-boekhoudteller. De primaire lane-meting gebruikt QPC per geverifieerd model.

## Plaatsing, tijdvensters en belasting

Lees de plaatsingen uit de bestaande `c11_layout.py`. Bewaar de rookproeven voor synthetische topologieën 1×8, 2×4 en 4×16 en vergelijk de gegenereerde C10-cellen met de eerdere CPU-lijsten. De native backend gebruikt groepsaffiniteit. De eerste hostproef hergebruikt de C10-canarybeperking tot processorgroep 0, inclusief de uitsluiting van beide logische siblings van de fysieke canary-core. Uitkomst van de synthetische generator neemt de kwalificatie van een grote fysieke machine niet over.

Hergebruik `topology`, `window`, `sampler`, `mark` en de injectietoets uit `sources/c10-calibration.py` in de C10-r5-bundel. Gebruik de C11-generator voor alle rollen. De C10-topologiefunctie dient als controle op bekende C10-plaatsingen. Voer de rusttoets uit in dezelfde sessie met tien rustige en tien geïnjecteerde vensters. De rustgrens is hoogstens één gevlagd rustig venster en alle injecties moeten herkenbaar zijn. Iedere vergelijkingsblok begint met een apart neutraal venster van 500 ms. Iedere arm heeft vervolgens een vast venster van 500 ms. Rapporteer klokoverschrijdingen, alle blokken en de blokken met een schoon neutraal venster afzonderlijk. Houd interferentie binnen een behandeling als diagnostiek bij. Log ook voeding, Windows-energieschema, bereik van het procesoverzicht en CPU-cachegroepen zoals C10.

Warm alle gekozen rollen, pools en geheugenbuffers vóór de meetvensters op. De eerste bewuste schrijftoegang voor de geheugentest gebeurt op de toegewezen CPU. Per geheugenlane zijn er afzonderlijke bron- en doelbuffers van elk 64 MiB in de eerste lokale proef. Bevestig dat deze werkset de relevante cachecapaciteit ruim dekt. Voer per daadwerkelijke concurrentplaatsing vijf zelfstandige saturatievensters uit met 350 ms native werk binnen het 500 ms-venster. Rapporteer mediaan en spreiding in decimale GB/s voor de verzamelde nuttige bytes. Iedere kopie telt één payloadlezing en één payloadschrijfbeweging. Geheugenbusverkeer valt buiten deze teller. Kopie-inhoud en rekenchecksums worden na het gemeten werk nagezien.

De voorgestelde vooraf vast te leggen belasting voor gemengde armen is 80% van de laagste gemeten verzadigingsmediaan van de te vergelijken plaatsingen, gelijk verdeeld over de concurrentlanes. Daardoor krijgen lokaal en over het domein dezelfde absolute opdracht voor eenzelfde concurrentrol. Rekenconcurrenten gebruiken hun eigen gemeten plafond in rekenblokken per seconde bij dezelfde nominale fractie. Leg de daadwerkelijk geleverde GB/s, rekenblokken per seconde en CPU-tijd per lane vast. Een vergelijking waarin de gemeten concurrentbelasting afwijkt van de opdracht krijgt die afwijking zichtbaar in het bewijs. Gebruik geen ETW.

## Vergelijkingen en stopregel

- Meet alle werkcores solo, gevolgd door 1–7 OCCT-lanes met de solo op dezelfde CPU als referentie. Gebruik de identieke solo voor de overeenkomstige schaalcel van één lane. Bewaar bij iedere cel de aantallen per cachegroep. Voeg de onveranderde C10-plaatsingen toe als controle waar de generator ze kan aanbieden.
- Vergelijk twee OCCT-lanes met twee rekenconcurrenten en twee OCCT-lanes met twee geheugenconcurrenten, steeds lokaal en over het andere domein. Meet op zeven werkcores ook vier OCCT-lanes met drie rekenconcurrenten en met drie geheugenconcurrenten. Ontbrekende fysieke plaatsingen krijgen de reden uit de generator.
- Draai native UCRT en de daadwerkelijk omgeleide mimalloc-route op dezelfde vier lokale lanes en op zeven lanes. Gebruik een A/A-herhaling van beide allocatorarmen.
- Balanceer fysieke armposities met `balanced_orders` en bewaar de positie en werkrotatie. De verhouding gebruikt per blok de mediaan van de fysiek overeenkomende OCCT-lanes. Bootstrap de blokken zoals in `paired_interval`. Rapporteer naast de ongecorrigeerde verhouding een model op log-lanetijd met blok, behandeling en armpositie, met over blokken geclusterde onzekerheid en de geschatte verandering per positie.
- Stop per cel zodra alle relevante A/A-intervallen een halve breedte van hoogstens 5% halen, of na 120 pogingen. De draft gebruikt voor een interval ten minste tien technisch geldige neutraal-schone blokken, zoals C10. Behoud de volledige planning als vastgelegde invoer en meld de daadwerkelijke armverdeling bij een afgebroken Latin-cyclus. Rapporteer bij onvoldoende precisie `niet vast te stellen` met de bereikte A/A-intervallen. De vooraf bepaalde relevante effectgrootte is 10%. Een effectkwalificatie vraagt ook dat de A/A-halve breedte kleiner is dan de helft van het waargenomen effect.
