# E6. Annulering en geheugenkwalificatie voor Rust-validatie

De native proef gebruikt dezelfde kleine plaat met één gat als E5, en dezelfde vier lichaamvarianten van 120, 122, 124 en 126 mm breed. Vier Rust-workers bouwen elk hun eigen OCCT-body. Alleen de eigenaar kan na de geometriecontrole een actuele generatie publiceren. De reeds gepubliceerde body blijft beschikbaar tijdens een afgebroken evaluatie.

## Meetmethode

1. De C4-generator maakt zes gezonde en 42 doelbewust beschadigde B-reps opnieuw. Alle 48 SHA-256-hashes moeten gelijk zijn aan het C4-meetbestand. De oorspronkelijke en de onderbreekbare validatie lezen voor iedere beslissing zelfstandig dezelfde bytes. Een tweede onafhankelijk opgewarmd proces herhaalt de oorspronkelijke validatie als A/A-controle.
2. De opbouw start 512 volledige evaluaties om de wandtijd over elf fasen te verdelen. Daarna start een vers proces 5.500 evaluaties met 25% annuleringen. De fasequota zijn voorafgaand aan de geheugenrun evenredig met de som van de gemeten fasetijden. Gehele aantallen worden afgerond met minstens één waarneming per fase. De annuleringstabel staat met een hash in het meetbestand.
3. Voor de boolean, de cutvalidatie en de filletvalidatie biedt de proef het verzoek tijdens een native controlepunt aan. De controlepunten variëren tussen een kwart en driekwart van het laagste beschikbare aantal in de nulmeting. De afrondingsberekening zelf rondt af tot het eerstvolgende controlepunt. De OCCT 8.0.1-implementatie gebruikt het progressieargument van de filletbouw niet. Ook die route moet nieuwe en tijdelijke data vrijgeven terwijl de eigenaar het vorige resultaat behoudt.
4. Na iedere ronde van vier gestarte evaluaties meet de proef privébytes vóór en na `HeapCompact`. De trend wordt bepaald met OLS en een gepaarde block-bootstrap van acht rondes per blok in de tweede helft. De grootste stijging en daling staan apart in de uitvoer. Een positieve ondergrens start automatisch een verse reeks van 100.000 echte evaluaties met dezelfde faseverdeling. De per-heap gegevens van `HeapSummary` laten toetsen welk deel actieve toewijzing, vastgehouden heapcommit of overige procescommit is. Bij onzekerheid blijft de oorzaak open.

De vaste criteria staan in het afzonderlijke [auditbestand](../../audit/criteria/ronde-a8-e6.json). De formele wrapper voegt de gemeten Git-commit, bronhashes en gastheercanary toe. De volledige reeks en het deel zonder overlappende late canary-blokken worden apart weergegeven. De prototype-annuleringen testen de levensduur van een native bewerking. Ze kwalificeren geen productievertraging van de Python-planner.

## Bouw en reproductie

De gegenereerde analyzer gebruikt een vastgelegde OCCT-versie en vier officiële bronbestanden. Genereren en bouwen toetsen versienummer, bronhash en inhoud van de gegenereerde uitvoer. De kwalificatie controleert ook OCCT-DLL-hashes tegen C4. Een wijziging van versie of bron vraagt een nieuw pinbestand, nieuwe generatie en herhaling van corpus- en geheugenkwalificatie.

Gebruik de x64 MSVC-ontwikkelshell met de lokale [OCCT- en Rust-toolchain](../rust_spike/README.md). De eerder gekwalificeerde C4-runner levert het corpus via `--c4-corpus`.

```powershell
.\phase0\rust_e6\build.ps1 `
  -Rust .cache\rust-1.89.0-x86_64-pc-windows-msvc `
  -WheelSdk .cache\occt-sdk -BuildRoot .cache\rust-e6-build `
  -Source .cache\occt-source\OCCT-8_0_1\src\ModelingAlgorithms\TKTopAlgo\BRepCheck

.\.venv\Scripts\python.exe -B -m phase0.rust_e6.verify `
  --build-root .cache/rust-e6-build `
  --c4-exe .cache/opus-native-thread-c4-cache/opus_native_threads.exe `
  --wheel-dir .venv/Lib/site-packages/cadquery_ocp_novtk.libs `
  --evidence .cache/rust-e6-evidence --output .cache/rust-e6-raw.json
```
