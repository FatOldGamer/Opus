# Opus

De bevroren Python-bron staat onder `legacy/`. De nieuwe productdomeinen staan onder `product/`. De Rust-werkruimte heeft in deze stap nog geen crates.

## Bouwen en toetsen

Gebruik in een schone checkout een Python 3.14-omgeving op Windows. Installeer de vastgezette kernelbinding met `python -m pip install -r legacy/phase0/requirements.txt` of installeer de checkout bewerkbaar met `python -m pip install -e .` in een omgeving buiten de repository. Voer de suite uit met `python -B contracts/run.py`. JSON gaat naar stdout. De contractsuite ondersteunt lokale adapters via een bestandsprotocol. Het meetharnas en zijn Python-imports veronderstellen een broncheckout. De Cargo-werkruimte is controleerbaar met `cargo metadata --no-deps --format-version 1`.

De GitHub-workflow publiceert de gewone uitkomst én de negatieve controle als JSON. De CI-controle vergelijkt de echte afwijkingen met het gedocumenteerde legacy-register. De individuele contractstatussen blijven zichtbaar in beide rapporten. [Contracten en orakels](contracts/README.md) · [Meetarchief](evidence/README.md) · [Meetharnassen](bench/README.md)
