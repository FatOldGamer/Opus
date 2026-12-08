# Acht native threads tegenover acht processen

De proef rekent dezelfde acht platen van 41–48 mm op dezelfde acht fysieke cores. De vier uitvoeringen gebruiken één C++-evaluator, dezelfde OCCT 8.0.1-DLL's en UCRT. Elke plaat doorloopt extrusie, gat, afronding en geometrische meting. Elk resultaat is buiten de timer vergeleken met de seriële B-rep, de twee benoemde referenties en hun historie.

De 32 gepaarde blokken gebruiken dezelfde plaatvolgorde per uitvoering. Per blok lopen vier gewone en vier afzonderlijk geïnstrumenteerde proeven in wisselende volgorde. Dat geeft 2.048 berekende platen. Een Windows-gebeurtenis geeft de acht warme processen gezamenlijk vrij. De hoofdmeting loopt van de eerste workerstart tot het laatste exacte resultaat, op één gedeelde Windows-wandklok. De ruwe gegevens bevatten ook de tijd vanaf indienen en de tijd tot ontvangst.

| Uitvoering | Exacte p50 | Exacte p95 | Versnelling t.o.v. één thread met gepaard 95%-interval |
|---|---:|---:|---:|
| Eén thread | 78,37 ms | 80,00 ms | 1,00× |
| Acht verse threads | 15,01 ms | 17,79 ms | 5,22× [5,11–5,32] |
| Acht persistente threads | 14,59 ms | 18,11 ms | 5,37× [5,30–5,40] |
| Acht warme processen | 11,60 ms | 14,41 ms | 6,76× [6,65–6,97] |

De exacte tijd van de persistente threads was 1,258× die van de processen [1,239–1,301]. Hun mediane werk bedroeg respectievelijk 326,2 en 251,5 miljoen workercycli per batch. De gepaarde verhouding was 1,297× [1,284–1,322]. De startspreiding was 0,024 ms bij persistente threads en 0,028 ms bij processen.

| Fase | Aanroepen per batch | Miljoen cycli, persistente threads | Miljoen cycli, processen | Verhouding met gepaard 95%-interval |
|---|---:|---:|---:|---:|
| Gat, invoer kopiëren | 8 | 24,58 | 17,10 | 1,44× [1,34–1,48] |
| Gat, OCCT Build | 8 | 79,82 | 60,20 | 1,33× [1,31–1,37] |
| Gat, resultaat valideren | 8 | 27,84 | 19,47 | 1,43× [1,38–1,48] |
| Gat, referentiehistorie | 8 | 0,081 | 0,070 | 1,15× [1,07–1,19] |
| Afronding, invoer kopiëren | 8 | 30,62 | 21,64 | 1,42× [1,37–1,49] |
| Afronding, OCCT Build | 8 | 27,62 | 19,90 | 1,39× [1,33–1,44] |
| Afronding, resultaat valideren | 8 | 31,60 | 23,63 | 1,34× [1,27–1,38] |
| Afronding, referentiehistorie | 8 | 0,098 | 0,100 | 0,98× [0,92–1,05] |

Het extra werk van de threads is vooral zichtbaar bij kopiëren, Build en valideren. De fasetabel gebruikt per-thread cyclustellers en exclusieve fasetijden. Fasewandtijden zijn over de workers opgeteld en staan los van de gewerkte wandkloktijd van een hele batch. De proef bepaalt niet welke interne resource de extra cycli veroorzaakt.

## Reproductie

Bouw de normale native executable tegen de Opus-wheel zoals beschreven bij de [vergelijking met de DLL's van Opus](README.md#vergelijking-met-de-dlls-van-opus). Start de proef vanuit de Opus-map op een Windows-machine met acht vrije fysieke cores. Gebruik voor de nieuwe uitvoer een bestandsnaam die nog niet bestaat.

```powershell
.\.venv\Scripts\python.exe -B -m phase0.native_threads.scale_probe .cache/opus-native-thread-wheel/opus_native_threads.exe --blocks 32 --output phase0/native-scale-replay.json
```

De opgenomen serie staat in [native-scale-results.json](../native-scale-results.json), met SHA-256 `300eea77fecb670314b6f1ba080b84a98c68ec5657e8ac192677c872d12f0f31`. De JSON bevat de bron- en DLL-hashes, de CPU-toewijzing, de afzonderlijke lane- en procescycli en alle meetblokken.
