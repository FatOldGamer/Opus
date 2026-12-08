# Vaste legacy-bestanden voor M4.2

De C08-cases delen dezelfde documentinhoud. Het prototype maakte de SQLite-bestanden tijdens de proef aan in een tijdelijke map. Deze twee exemplaren zijn vóór de Rust-implementatie vastgelegd met `legacy/phase1/storage.py` uit `068b5cd9`. De invoer is `cases/roundtrip.json`. Voor de eerste versie schrijft `storage.save` het document uit de case. Voor de tweede schrijft dezelfde functie het resultaat van `update_parameter(document, 'breedte', case['save_width'])`. De onafhankelijke vergelijking gebruikt het volledige document uit de case, met uitsluitend de aangeboden breedtewijziging voor versie twee.

| Bestand | Breedte | SHA-256 |
| --- | --- | --- |
| plate-120.opus | 120 mm | `52392eee4b935a005212349bebd79e6040e967082fd6f91387d884c96badc19b` |
| plate-121.opus | 121 mm | `e889523a4702350f7fa53a014ad2c59308083003865ca2044e42b77c97b69435` |
