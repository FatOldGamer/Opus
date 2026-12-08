# Rust-proef voor referenties en uitvoerpoorten

De proef vervangt de poortbeslissing tijdelijk in de differentiële Python-uitvoering. Rust beslist over hergebruik en leidt de status van benoemde referenties af uit de door OCCT geleverde kandidaatvormen. OCCT bouwt en valideert de B-reps en levert de native historie. De C++-shim geeft poortgegevens door via de C-ABI en leest, valideert en schrijft de B-reps opnieuw met dezelfde OCCT-DLL’s. De proef verandert de productiecode en de geïnstalleerde runtime niet.

Bij verschillend vormtype, oriëntatie, aantal vlakken of exacte begrenzing volstaat het verschilbewijs. Gelijke kenmerken vallen door naar de vergelijking met een gecontroleerde B-rep-digest, benoemde topologieleden, herkomst en historie. Bij ontbrekende of onleesbare gegevens blijft de uitkomst onzeker en gaat de aanroeper door met herberekening. Ordinals behoren bij één B-rep en dienen daar als lidmaatschapsbewijs. Tussen verschillende vormen blijft de native historie bepalend.

## Meting

| Controle | Uitkomst |
| --- | ---: |
| Onderdeelscenario’s | Vier, elk met 20 gevolgde referenties |
| Native historiecontroles | 520, waarvan 498 opgelost en 22 ontbrekend |
| Werkelijke ambiguïteit na splitsing | Twee referenties |
| Werkelijke referentie met vastgelegde herkomst | Eén |
| Mutaties met vooraf vastgelegd verwacht resultaat | 2.816 |
| Eerste lokale releasebuild Rust | 2,98 s |

Bij alle vier de onderdeelscenario’s waren de letterlijke B-rep-bytes en de geometrische en referentiewitnesses gelijk aan de volledige herberekening. De native C++-shim leverde bij het herlezen en uitschrijven dezelfde bytes. Een verplaatste uitsparing met gelijke omhulling en topologie werd als exact verschil behandeld. De afzonderlijke tellers voor afwijkingen van het orakel, stille verkeerde bindingen en onterecht hergebruik bleven alle op nul. [Ruwe meetgegevens](../rust-spike-results.json)

SHA-256 van het meetbestand `b882487f2a2cb7339e859dfa236a30256717b7a7de10a3422cee49d493ddcd0c`.

De onderhoudsomvang is gemeten in niet-lege regels. De veilige kern heeft 204 regels, de FFI-crate 39, de C ABI-header 20 en de C++-shim 26. De differentiële Python-runner heeft 268 regels en de CMake-definitie 15. De kern gebruikt `#![forbid(unsafe_code)]` en heeft alleen de Rust-standaardbibliotheek als afhankelijkheid. De FFI leent bytes voor de duur van iedere aanroep. Het schema onderhoudt vooraf bepaalde wireversies voor poorten, referenties en historie.

## Reproductie

Gebruik x64 Rust 1.89.0 en de x64 MSVC-ontwikkelshell. De meting gebruikte het officiële Rust-archief van 7 augustus 2025 lokaal uitgepakt onder `.cache`. De SHA-256 was `89df4694fa543589b06c33a94b7482292eb8caab31440df184af068a1dce08b4`. De compiler- en standaardbibliotheekbestanden staan samen in één sysroot. De buildtijd omvat compileren en linken met Cargo. [Officiële Rust-release](https://blog.rust-lang.org/2025/08/07/Rust-1.89.0/) · [Het gemeten Rust-archief](https://static.rust-lang.org/dist/2025-08-07/rust-1.89.0-x86_64-pc-windows-msvc.tar.xz)

```powershell
$rust = (Resolve-Path .cache\rust-1.89.0-x86_64-pc-windows-msvc).Path
$env:RUSTC = "$rust\rustc\bin\rustc.exe"
$env:CARGO_HOME = "$PWD\.cache\rust-spike-cargo"
$env:CARGO_TARGET_DIR = "$PWD\.cache\rust-spike-target"
& "$rust\cargo\bin\cargo.exe" build --locked --offline --release --manifest-path phase0/rust_spike/Cargo.toml

$wheelSdk = (Resolve-Path .cache\occt-sdk).Path
$rustImport = (Resolve-Path .cache\rust-spike-target\release\opus_reference_ffi.dll.lib).Path
cmake -S phase0/rust_spike -B .cache/opus-rust-spike-shim -G Ninja `
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release `
  "-DOPUS_OCCT_WHEEL_SDK=$wheelSdk" "-DOPUS_RUST_IMPORT_LIBRARY=$rustImport"
cmake --build .cache/opus-rust-spike-shim

.\.venv\Scripts\python.exe -B -m phase0.rust_spike.differential `
  .cache/rust-spike-target/release/opus_reference_ffi.dll `
  --shim .cache/opus-rust-spike-shim/opus_reference_shim.dll `
  --output .cache/rust-spike-repeat.json
```

De OCCT-wheel-SDK wordt opgebouwd zoals in de native fase-0-proef. De Rust-proef meet geen vergelijking van taalprestaties. Voor een eventuele integratie hebben de werkbank en native jobrunner nog een vaste eigenaar van OCCT-objecten en een contract nodig voor het doorgeven van digests, referenties en verouderde resultaten. [OCCT-wheel-SDK](../native_threads/README.md)
