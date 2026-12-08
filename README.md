# Opus

De bevroren Python-bron staat onder `legacy/`. De Rust-workspace in `product/` bevat tien crates. De CLI leest adapterprotocol v1, evalueert parameterexpressies met eenheden en opent en bewaart onderdelen in het SQLite-formaat `opus.part.v1`. De featuregraaf bouwt extrusies, omwentelingen, gaten, lineaire gatenpatronen, afrondingen en afschuiningen via OCCT. Bij een parameterwijziging kan de graaf eerdere feature-resultaten hergebruiken.

## Bouwen en toetsen

Gebruik op Windows x64 PowerShell 7, Python 3.14, Rust 1.89.0 (MSVC), Visual Studio C++ Build Tools, CMake, Ninja en 7-Zip. Vanuit een schone checkout met een actieve Python-omgeving bouw en toets je beide routes met de volgende commando's. Kies voor een herhaling een nieuwe uitvoermap.

```powershell
python -m pip install -r legacy/phase0/requirements.txt
& ./bench/prepare_m41_sdk.ps1 -Destination .cache/occt-m41
cargo build --manifest-path product/Cargo.toml --workspace --release --locked
python -B bench/qualify_m45.py .cache/m45-qualification
```

De GitHub-workflow publiceert de gewone uitkomst én de negatieve controle als JSON. De CI-controle vergelijkt de echte afwijkingen met het gedocumenteerde legacy-register. De individuele contractstatussen blijven zichtbaar in beide rapporten. [Contracten en orakels](contracts/README.md) · [Meetarchief](evidence/README.md) · [Meetharnassen](bench/README.md)
