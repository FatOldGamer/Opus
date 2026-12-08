# E5. Annulering tijdens OCCT-validatie

De Rust-proef gebruikt vier vaste workers. De onderdeeleigenaar houdt de laatst gepubliceerde generatie vast tot een volledig berekend en gevalideerd resultaat arriveert. Een afgebroken generatie loopt uit haar eigen native scope terug. Een afgebroken validatie kan geen geldig-vlag produceren.

De aparte proefshim bouwt een variant van de seriële OCCT 8.0.1-analyzer. De generator controleert de vier bronbestanden tegen vaste SHA-256-hashes. Hij gebruikt de bestaande controles voor solids, shells, vlakken, randen, draden en vertices. Hij voegt controlepunten toe per onderdeel van de topologie en binnen de wire-lussen van een vlak. Dat laatste is nodig op het grote vlak met 150 gatcontouren. Onafgebroken validatie gebruikt geometriecontroles en dezelfde tolerantiemethode als de meegeleverde stockanalyzer. De OCCT-bronvermeldingen blijven aanwezig in de gegenereerde bestanden. Die bestanden worden onder de lokale bouwmap gegenereerd uit OCCT-tag `V8_0_1`.

## Resultaat

| Criterium | Meting | Oordeel |
| --- | --- | --- |
| Annulering, p95 over alle fasen ≤ 50 ms | 15,12 ms over 286 afgeleverde verzoeken, met 95%-interval 13,35–17,12 ms en maximum 26,13 ms | Gehaald |
| Geheugen na 5.000 echte kleine booleans | Helling +0,068 MiB per 500 met 95%-interval +0,026 tot +0,109 MiB. Grootste absolute stap 2,68 MiB | Helling gehaald, grens per stap overschreden |
| Minstens 50 bytegelijke herberekeningen | 52 uit 52, verdeeld over vier workers. Ook de twintig referentiebeschrijvingen en historie bleven gelijk | Gehaald |

Van 384 willekeurige aanbiedingen werden er 286 afgeleverd. De 98 overige opdrachten waren bij aflevering al klaar. Geen afgebroken generatie werd gepubliceerd. De analyzer zelf stopte tijdens de cutvalidatie in 44 gevallen en tijdens de filletvalidatie in 42 gevallen. Voor alle 111 afgeleverde verzoeken in validatiefasen was de p95 tot de eigenaar 19,98 ms. De stockanalyzer en de onderbreekbare variant gaven dezelfde uitkomst op acht geldige en zestien bewust beschadigde bodies.

De geheugenproef bevatte 3.750 voltooide builds en 1.250 native `UserBreak`-afbrekingen. Alle 54 absolute stappen groter dan 2 MiB waren dalingen. Er waren 49 zulke dalingen ook in de ongetrimde samples. De grootste stijging tussen twee getrimde stappen was 1,84 MiB. De scope-tellers waren bij afsluiting in balans. De meting kan de schommelingen niet uitsplitsen naar afzonderlijke Windows- of OCCT-allocaties.

De proef draait buiten de productieplanner. De native trace bevat het moment waarop de validator het annuleringsverzoek las. Bij twee verzoeken liep die kloktijd 200 ns voor op de kloktijd van de eigenaarsthread. Alleen deze twee interne vlaglatenties zijn als 0 gerapporteerd. De 286 metingen tot ontvangst bij de eigenaar zijn intact. [Meetbestand en ruwe meetgegevens](../rust-e5-results.json)

## Meting

- De annuleringsgrens toetst de p95 van verzoek tot ontvangst bij de eigenaar over alle afgeleverde willekeurige verzoeken over de hele 150-gatenevaluatie. Nominale aanbiedmomenten liggen tussen 0 en 700 ms na de eigen start van elke opdracht. Verlopen aanbiedingen houden een aparte teller. Vier gecontroleerde verzoeken per fase helpen ook de korte fasen te controleren. Deze gevallen tellen apart. Het 95%-interval bootstrapt per ronde van vier workers.
- De geheugenproef voert in een vers proces 5.000 echte kleine OCCT-booleans uit. Het onderdeel is 120, 122, 124 of 126 mm breed, 80 mm diep en 12 mm hoog en heeft één doorgaand gat van 16 mm en een achterafronding van 2 mm. Per ronde wordt bij de ingang van één native Boolean een annuleringsverzoek gezet. De proef vereist dat de Boolean dit zelf waarneemt en een `BOPAlgo_AlertUserBreak` teruggeeft.
- Na afhandeling van vier opdrachten meet de proef Windows-`PrivateUsage` vóór en na `HeapCompact` op alle geregistreerde Win32-heaps van het native OCCT-proces. De Windows-commitreeks wordt getoetst op afzonderlijke sprongen en op een OLS-helling en block-bootstrapinterval in de tweede helft. De grens is 2 MiB per 500 evaluaties en 2 MiB per sprong. De proef meldt de procescommit en aantallen vrijgegeven wrappers en scopes. Het is geen uitsplitsing van interne OCCT-allocaties.
- De determinismeproef berekent dezelfde 150-gatenplaat 52 keer, dertien keer per worker. Alle ruwe B-rep-bestanden en metadata van de twintig benoemde verwijzingen en histories gaan door de bytecontrole. De stockanalyzer vergelijkt daarnaast een zelfstandig corpus met geldige bodies, bodies met een ontbrekend vlak en bodies met een beschadigde `SameParameter`-vlag.

## Reproductie

Gebruik x64 MSVC, de lokale Rust 1.89.0 en de bestaande OCCT 8.0.1-wheel-SDK. Geef de overeenkomende officiële OCCT-bronmap mee. [SDK en lokale Rust-toolchain](../rust_spike/README.md)

```powershell
.\phase0\rust_e5\build.ps1 `
  -Rust .cache\rust-1.89.0-x86_64-pc-windows-msvc `
  -WheelSdk .cache\occt-sdk -BuildRoot .cache\rust-e5-repeat `
  -Source .cache\occt-source\OCCT-8_0_1\src\ModelingAlgorithms\TKTopAlgo\BRepCheck

.\.venv\Scripts\python.exe -B -m phase0.rust_e5.verify `
  .cache/rust-e5-repeat/target/release/opus-e5.exe `
  --kernel-dir .cache/rust-e5-repeat/kernel `
  --build-report .cache/rust-e5-repeat/build.json `
  --evidence .cache/rust-e5-repeat-evidence --output .cache/rust-e5-repeat.json
```
