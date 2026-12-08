# E4. Volledige levensduur van een native OCCT-evaluatie onder Rust-eigenaarschap

De proef gebruikt hetzelfde 150-gatenmodel als E3, met een extrusie, een cut en een afronding van 2 mm. Vier vaste Rust-workers gebruiken private native invoer. Ze geven een body pas na validatie vrij aan de eigenaar. De eigenaar publiceert alleen de actuele generatie. De proef draait in een apart proces.

## Resultaat

De 512 gemeten opdrachten namen samen 68,31 s in beslag. Daarvan voltooiden 218 opdrachten de geometrie en stopten 294 na een annuleringsverzoek. Van de 384 geplande verzoeken vervielen er 90 doordat de native evaluatie bij aflevering al klaar was. Zes gerichte verzoeken per fase dekten ook de korte bewerkingen af. Er werd geen enkele afgebroken generatie gepubliceerd. [Meetbestand met onbewerkte trace](../rust-e4-results.json)

| Fase | Willekeurige annuleringen | p95 tot eigenaar | Hoogste gemeten tijd tot eigenaar |
|---|---:|---:|---:|
| Extrusie | 0 | — | 1,86 ms |
| Kopie voor cut of fillet | 4 | — | 10,65 ms |
| Cut, voorbereiding en historie | 173 | 11,98 ms | 15,38 ms |
| Fillet, berekening en historie | 14 | — | 15,26 ms |
| Validatie | 103 | 81,73 ms | 130,29 ms |

De kolom met de hoogste tijd omvat ook de afzonderlijke verzoeken bij fase-ingang. De cut zelf gaf bij 165 van de 171 willekeurige verzoeken een OCCT-onderbrekingsmelding. De overige zes stopten bij het eerstvolgende controlepunt. De p95 van de hele willekeurige cohort was 62,47 ms. De cut- en filletvalidaties laten OCCT-aanroepen tot hun terugkeer doorlopen. Hun maximale gemeten native fasewandtijden waren 120,36 en 96,95 ms. De p95 van willekeurige annuleringsverzoeken in die twee validatiefasen was respectievelijk 86,52 en 67,46 ms.

De privébyteshelling **voldeed niet** aan het criterium. De schatting was +4,57 MiB per 500 evaluaties met een 95%-interval van −3,51 tot +12,39 MiB. Over 129 werkgrenzen varieerde de procescommit tussen 17,96 en 83,15 MiB. Alle 295 bodywrappers, 652 controlobjecten, 652 root-scopes, 1.039 kopiescopes, 640 booleanscopes en 383 filletscopes werden vrijgegeven. De variatie in het procesgeheugen blijft onvoldoende bepaald om de kleine acceptatieband te bevestigen.

Vier workers gaven ieder een eigen native body vrij tijdens de opzettelijke paniek. De gepubliceerde generatie bleef telkens behouden. Elke worker publiceerde daarna weer een geldige nieuwe generatie. Alle elf cacheproeven gaven de verwachte uitkomst. Bij dezelfde geometrie kon de letterlijke B-rep voor Python, C++ en een diepe kopie verschillen. Een tweede model had identieke C++- en Python-bytes en hield de routes toch gescheiden.

## Meetmethode

- Na zestien opwarmrondes draaien 128 rondes met vier echte OCCT-evaluaties. Drie opdrachten per ronde krijgen een willekeurige aanbiedtijd tussen 0 en 700 ms na hun eigen native start. De openblijvende positie rouleert. De trace bewaart elk aanbod, de werkelijke aflever- en ontvangsttijden en de fase waarin annulering werd ontvangen. Een evaluatie die al klaar is bij het aanbod telt apart. Elke voltooide body krijgt een onafhankelijke analytische controle van begrenzing, volume, topologie, de 150 gaten en de referentiehistorie.
- Aanvullend wordt in elke fase zes keer een annulering bij fase-ingang aangeboden. Het antwoord gaat pas na vrijgave van native tijdelijke objecten terug naar de eigenaar. Alleen de boolean kan tijdens een native aanroep stoppen. De test bewaart zowel de waarneming door `Message_ProgressIndicator::UserBreak` als de afzonderlijke OCCT-melding `BOPAlgo_AlertUserBreak`.
- De geheugensample wordt genomen aan een lege werkgrens nadat alle vier workers van die ronde klaar zijn. Het meetpunt gebruikt `PrivateUsage` van het Windows-proces en vier gepubliceerde resultaten blijven in leven. De helling geldt per 500 gestarte evaluaties, afgebroken evaluaties inbegrepen. Het 95%-interval volgt uit 10.000 circulaire block-bootstrap-steekproeven van de regressieresiduen met blokken van acht aaneengesloten rondes. De acceptatieband is ±2 MiB en vereist dat het interval nul bevat. De tijdreeks en de lifecycle-tellers voor wrappers, controlobjecten, TopoDS-root- en kopiehouders en native boolean- en filletbuilders staan in het meetbestand. De interne OCCT-`TShape`-allocaties vallen binnen de procesmeting. De afzonderlijke tellers volgen publieke root-handles en hun levensduur.
- Op elk van de vier workers veroorzaakt een C-ABI-testaanroep een Rust-paniek terwijl een geldige native body er exclusief eigendom van is. De Rust-ontvlechting geeft de body vrij. De C-ABI geeft status `Panic` terug en een volgende normale opdracht op diezelfde worker kan publiceren. Daarbij worden de oude en nieuwe generaties en de afzonderlijke create- en drop-tellers gecontroleerd.

## Exacte cache-identiteit

Een cache gebruikt één serialisatieroute en één onveranderlijke scope. Hergebruik vereist dezelfde route en scope en dezelfde SHA-256 over de letterlijke B-rep, benoemde verwijzingen en ancestrie. Een ongewijzigde alleen-lezen alias behoudt de oorspronkelijke scope. Een onafhankelijke diepe kopie krijgt een eigen scope. Een routewisseling vraagt om afzonderlijke evaluatie. Bouwidentiteit, kernelversie en dezelfde fixturetoleranties zijn in de proef vastgelegd. De Rust-cache is getoetst met werkelijke C++- en Python-B-reps, ondiepe en diepe kopieën, en gewijzigde of ontbrekende metadata.

De cache gebruikt de productie-evaluatie uit Python als onafhankelijke meetroute voor de geometrie en de historie. Het orakel vergelijkt alle twintig verwijzingen en de daadwerkelijke vlakken met hun begrenzingen en maten. Die gelijkheid is ongeschikt als bytebewijs voor cachehergebruik. Bij productie-integratie moet de cache-identiteit bovendien de gekozen tolerantie- en serialisatie-instellingen opnemen en aantoonbaar uit de immutabele eigenaar komen.

## Reproductie

Start x64 MSVC en gebruik de bestaande lokale OCCT 8.0.1-wheel-SDK en Rust 1.89.0. De uitvoer bevat checksums van bronbestanden, executable, DLL’s en onbewerkte trace. [SDK en lokale Rust-toolchain](../rust_spike/README.md)

```powershell
.\phase0\rust_e4\build.ps1 `
  -Rust .cache\rust-1.89.0-x86_64-pc-windows-msvc `
  -WheelSdk .cache\occt-sdk -BuildRoot .cache\rust-e4-repeat

.\.venv\Scripts\python.exe -B -m phase0.rust_e4.verify `
  .cache/rust-e4-repeat/target/release/opus-e4.exe `
  --kernel-dir .cache/rust-e4-repeat/kernel `
  --build-report .cache/rust-e4-repeat/build.json `
  --evidence .cache/rust-e4-repeat-evidence --output .cache/rust-e4-repeat.json
```
