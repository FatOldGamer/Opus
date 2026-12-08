# Exacte publicatie via threads en processen

De proef gebruikt de acht onafhankelijke platen uit [stap C](SCALE.md), dezelfde OCCT 8.0.1-DLL’s en dezelfde acht fysieke cores. Per arm zijn 24 gepaarde blokken uitgevoerd. De volgorde van de armen en de verdeling van de platen zijn per blok gevarieerd. De proef laat alle acht resultaten volledig berekenen en controleert de exacte bytes, beide benoemde leden en hun historie tegen de seriële uitgangsreeks.

Bij threads controleert de eigenaar de vorm en de leden binnen het native proces. Bij processen draagt elk rekenslot zijn B-rep via een binaire Windows-pipe over. De Python-ouder leest de bytes, bouwt de OCCT-vorm opnieuw op, valideert de vorm en controleert de inhoudshash, geselecteerde leden en historie. De 192 overgedragen platen bevatten steeds 36.128 B-rep-bytes per blok, verdeeld over acht lichamen van 4.504–4.528 bytes. Aanvullende protocolinformatie staat buiten dit byteaantal.

| Uitvoering met UCRT | Exacte p50 | Exacte p95 | Publicatie p50 | Publicatie p95 |
|---|---:|---:|---:|---:|
| Eén thread | 113,85 ms | 149,41 ms | 123,66 ms | 160,23 ms |
| Acht verse threads | 19,75 ms | 48,90 ms | 31,09 ms | 62,62 ms |
| Acht persistente threads | 19,11 ms | 26,57 ms | 28,76 ms | 40,97 ms |
| Acht warme processen | 17,48 ms | 24,30 ms | 38,61 ms | 58,12 ms |

De exacte tijd van acht persistente threads was 1,093× die van acht processen met een gepaard 95%-interval van [1,038–1,229]. Inclusief publicatie was de p50-verhouding 0,745 [0,714–0,838]. De p95-verhouding was 0,705 [0,617–1,118]. De p95-vergelijking geeft door de spreiding geen uitsluitsel.

Bij de procesroute kostte het traject vanaf het laatste exacte resultaat tot publicatie mediaan 19,97 ms. Het aandeel van dit traject was mediaan 53,1% van de publicatietijd per blok. Na het laatste exacte resultaat duurde het 0,92 ms voordat alle lichamen waren geserialiseerd. Van dat punt tot ontvangst van alle bytes verstreek 0,23 ms. Het inlezen en valideren in de ouder nam opgeteld over de acht platen respectievelijk 3,65 en 15,06 ms in beslag. De publicatietijd omvat ook het aanbieden en gereedmelden van de opdrachten.

## Controles op gedeelde overhead

De niet-allocerende integerlus schaalde op dezelfde acht gepinde cores met 7,34× [6,67–7,64] in de mediaan van het exacte werkvenster. Bij deze controle was de mediaan van het aantal paginafouten nul. Bij de CAD-opdrachten telde het native UCRT-threadproces mediaan 333,5 paginafouten per batch. De som van de acht UCRT-procesworkers was mediaan 1.087, gemeten van gereedmelding tot verzending. De scopes omvatten ook het werk rond publicatie in de betreffende native actor.

| Acht persistente threads | Publicatie p50 | Publicatie p95 | Mediane private commit bij afloop |
|---|---:|---:|---:|
| UCRT | 28,76 ms | 40,97 ms | 14,90 MiB |
| Mimalloc, standaard commitbeleid | 24,91 ms | 35,15 ms | 141,16 MiB |
| Mimalloc, eager commit | 24,95 ms | 36,45 ms | 251,65 MiB |
| Mimalloc, eager commit en vooraf 128 MiB gecommitte arena | 24,90 ms | 40,33 ms | 252,57 MiB |

De drie mimalloc-armen hielden de arena-instelling op 128 MiB. Met `VirtualQuery` is de vooraf gecommitte arena in de laatste arm bevestigd. De proef controleerde ook dat OCCT daadwerkelijk uit de mimalloc-heap alloceerde. De publicatieverhouding UCRT tegenover het standaard commitbeleid van mimalloc was 1,155 [1,087–1,287]. De intervallen van beide wijzigingen in arena- en commitbeleid omvatten 1. Het is open of specifieke getimede allocaties in de vooraf gereserveerde regio vielen.

De ruwe gegevens bevatten per-thread cycli, procesgeheugen en de mimalloc-tellers voor reserveren, committen, purgen en resetten. Tijdens de warme metingen registreerde geen mimalloc-arm een extra reserveringsaanroep. Windows blokkeerde het starten van de WPR-profielen voor de CPU en VirtualAlloc met foutcode `0xc5585011`. De Thread-prestatiemeter gaf `c0000bc8`. Daardoor blijven contextwissels, paginafouten per thread en UCRT-allocatieaanroepen open. De gemeten verschillen wijzen geen afzonderlijk slot, cache of geheugenmechanisme aan. [Windows-processgeheugentellers](https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters_ex) · [WPR-profielen](https://learn.microsoft.com/en-us/windows-hardware/test/wpt/built-in-recording-profiles)

## Reproductie

Bouw de [mimalloc-versie van de native proef](README.md#meting-van-modeladministratie-en-allocator) en voer de volgende opdracht uit vanuit de Opus-map. De eerdere [ruwe meting van stap C](../native-scale-results.json) levert de vastgelegde geometriewitnesses en DLL-hashes.

```powershell
.\.venv\Scripts\python.exe -B -m phase0.native_threads.publication_probe .cache/opus-native-thread-mimalloc/opus_native_threads.exe --blocks 24 --output phase0/native-publication-replay.json
```

[Ruwe publicatiemetingen](../native-publication-results.json) · [Python-meetprogramma](publication_probe.py) · [Native proef](publication_probe.hpp)

SHA-256 `f43eb2ab2beb55d08fc20ab7ff3afeaaffbdb099fcacce64400c02f82f37153f`
