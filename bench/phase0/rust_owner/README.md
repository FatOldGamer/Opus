# E2. Eigenaarschap van OCCT-objecten in Rust

De geïsoleerde proef laat de Rust-handletabel echte `TopoDS_Shape`-objecten bezitten. De C++-shim maakt en valideert een doos met OCCT, meet de begrenzing, het volume en de topologie en verwijdert het object wanneer de Rust-eigenaar vervalt. Python geeft invoer en controleert de antwoorden. De veilige kern gebruikt `#![forbid(unsafe_code)]`. De FFI-crate koppelt de native eigenaar aan een Rust-destructor en schermt paniek af bij de ABI.

Een handle bevat een eigenaar, een getypeerde slotindex en een generatie. Hergebruik van een slot verhoogt de generatie. Bij `u32::MAX` wordt de slotpositie buiten gebruik gesteld. Een achtergrondtaak kan een eigen exact werkstuk bezitten. Publicatie vereist een actuele opdracht en een levend, ongewijzigd doelmodel. Annulering werkt op de grenzen van de opdracht en publicatie. Iedere afzonderlijke OCCT-aanroep loopt door tot terugkeer. De tabel gebruikt één eigenaarsthread. [C-ABI](owner.h)

## Onafhankelijke controle

Op dezelfde Windows-machine zijn 10.000 reeksen met afzonderlijke seeds uitgevoerd. Acht klassen kregen elk 1.250 reeksen met een willekeurig vervolg. De klassen toetsen laatste resultaat, annulering vóór en na geometrieopbouw, vervanging, verwijdering van het doelmodel, hergebruik van een jobslot, een verkeerd handletype en expliciet opruimen. Het Python-model berekent de verwachte statussen, revisie en afmetingen zelfstandig. OCCT geeft begrenzing, volume en topologie terug. De C++-tellers leverden 29.920 gecreëerde en 29.920 vernietigde native objecten op. De eindsituatie had nul levende objecten, nul orakelafwijkingen, nul onterecht geaccepteerde verouderde resultaten en nul afgevangen Rust-panics. Er zijn 38.179 slotgeneratieverhogingen gecontroleerd. De aparte threadproef wees twee handles van een andere eigenaar af en ruimde een nog bestaand object op bij het beëindigen van de eigenaarsthread. [Ruwe meetgegevens](../rust-owner-results.json)

De wireproef bevatte 408 afzonderlijke invoeren, elk eenmaal uitgevoerd. Ze doorliep alle afkapoffsets van elf representatieve geldige opdrachten en toetste grenswaarden voor lengtes en `u32`-velden, ongeldige UTF-8 en ontbrekende invoer- en uitvoerbuffers. Iedere aanwezige buffer had werkelijk leesbare of schrijfbare opslag van begrensde lengte. Na deze proeven kwamen de bestaande vormen en de eigendomstellers overeen met het model. De ruwe gegevens bevatten aantallen per invoerklasse. [Wireproef](verify.py)

## Aanroepkosten

Onderstaande tijden lopen van direct vóór tot direct na de C-ABI-aanroep vanuit Python, inclusief de `ctypes`-kosten. De klok omvat dus ook OCCT-werk bij acties die geometrie bouwen of opvragen. De bytes tellen het aangeboden request en het geschreven reply, exclusief pointer- en lengteargumenten. De volledige meting bevat 191.545 aanroepen.

| Antwoord | Onafhankelijke gevallen | Aanroepen | p50 ns | p95 ns | Request / reply in bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| Model aanmaken | 10.003 | 20.718 | 556.900 | 634.100 | 22–53 / 13 |
| Taak aanmelden | 10.000 | 17.377 | 3.000 | 7.400 | 29 / 13 |
| Vorm voor taak bouwen | 7.597 | 9.103 | 554.300 | 622.100 | 17 / 1 |
| Geometrie lezen | 6.904 | 8.623 | 90.000 | 102.800 | 17 / 78–109 |
| Geldig resultaat publiceren | 3.758 | 3.769 | 8.600 | 17.500 | 17 / 1 |
| Verouderde modelhandle afwijzen bij lezen | 6.921 | 10.965 | 1.400 | 2.600 | 17 / 1 |
| Verouderd resultaat afwijzen en vrijgeven | 2.508 | 2.509 | 9.500 | 16.800 | 17 / 1 |

De A/A-controle draaide op 96 verschillende dozen met vier metingen per arm en per doos. De gepaarde mediaan B min A was +75 ns met een bootstrapinterval van −25 tot +175 ns. De gebruikstijden beschrijven verschillende bewerkingen. De uitschieter van 3,64 ms bij opruimen, tegenover 20,2 µs p95, heeft geen gecontroleerde oorzaakanalyse. [Alle aanroepsamples en payloadgroottes](../rust-owner-results.json)

## Build en herhaling

Eén schone build met dezelfde OCCT 8.0.1-wheel-DLL’s en x64 Rust 1.89.0 duurde 2,569 s voor de CMake-configuratie, 2,356 s voor het compileren en linken van de C++-shim en 2,981 s voor de Rust-releasebuild. De build registreert de SHA-256 van de uiteindelijke DLL’s. De verifier controleert die en neemt bronbestanden en runtime-DLL-hashes op in de meetgegevens. De Rust-unittest controleert apart dat de laatste u32-generatie een slot definitief buiten gebruik stelt. [Lokale toolchain en OCCT-wheel-SDK](../rust_spike/README.md)

Voer vanuit een x64 MSVC-ontwikkelshell in de projectmap uit. Kies een nieuwe map en een nieuw uitvoerbestand voor een meetreeks.

```powershell
.\phase0\rust_owner\build.ps1 `
  -Rust .cache\rust-1.89.0-x86_64-pc-windows-msvc `
  -WheelSdk .cache\occt-sdk -BuildRoot .cache\rust-owner-repeat

.\.venv\Scripts\python.exe -B -m phase0.rust_owner.verify `
  .cache/rust-owner-repeat/target/release/opus_owner_ffi.dll `
  --kernel-dir .cache/rust-owner-repeat/kernel `
  --build-report .cache/rust-owner-repeat/build.json --sequences 10000 `
  --output .cache/rust-owner-repeat.json
```
