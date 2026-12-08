# E3. Native OCCT-werk onder Rust-eigenaarschap

De proef draait in een afzonderlijk proces. Vier vaste Rust-workerthreads bouwen elk een eigen OCCT-body met een extrusie, één gekwalificeerde cut van 150 doorgaande gaten en een achterafronding van 2 mm. De cut en fillet volgen twintig benoemde vlakken en randen via OCCT-historie. Iedere native bewerking heeft geïsoleerde invoer. De Rust-eigenaar neemt een afgerond native resultaat over via een kanaal en publiceert uitsluitend de actuele generatie. Bij afwijzing geeft de eigenaar de native wrapper van de kandidaat vrij.

## Gelijktijdigheid en geometrie

Er liepen 24 voltooide native evaluaties met zestien verschillende combinaties van breedte en gatstralen. Vijf eigenaarspublicaties vielen aantoonbaar binnen de gemeenschappelijke intervallen van vier lopende native booleans. De intervallen besloegen 333 tot 400 ms. Rond elk publicatiemoment liepen de cyclustellers van alle vier verschillende Windows-workerthreads op. Achttien resultaten publiceerden een generatie. De zes verouderde resultaten vielen weg. De gemeten orakelteller en de teller voor stille acceptatie van verouderd werk stonden beide op nul. [Ruwe meetgegevens](../rust-e3-results.json)

Het analytische orakel controleerde de maten, het volume, de topologie en de positie, straal en doordringing van alle 150 gaten in iedere voltooide body. Voor vier breedtes controleerde de onafhankelijke Python-productie-evaluatie bovendien alle twintig verwijzingen per body, de cut- en fillethistorie en de geometrie van de gevolgde subvormen. Vier seriële C++-uitvoeren leverden letterlijk dezelfde B-rep-bytes als de parallelle route. De Python-productieroute leverde voor alle vier dezelfde doorgemeten geometrie, historiesets en referenties op. Eén van de vier Python/C++-vergelijkingen was ook byte-identiek. [Vier vergelijkingsgevallen](../rust-e3-results.json)

## Annulering en paniek

Het annuleren ging via `Message_ProgressRange` van `BRepAlgoAPI_Cut::Build`. Vier workers kregen per ronde elk een opdracht. Over 24 onafhankelijke gevallen, met zes verschillende aanbiedmomenten terwijl de boolean actief was, zag het voortgangsmechanisme iedere annulering. Het native resultaat bevatte telkens `BOPAlgo_AlertUserBreak` en de gepubliceerde generatie bleef gelijk. De acht opzettelijke Rust-panics uit de testfeature kwamen als status `Panic` terug over de C-ABI. De eigenaar behield zijn gepubliceerde model en de proef liep daarna door.

| Eindpunt vanaf het annuleringsverzoek | Gevallen | p50 ms | p95 ms | Maximum ms |
| --- | ---: | ---: | ---: | ---: |
| OCCT leest de afbreekvlag | 24 | 0,089 | 0,206 | 0,237 |
| Worker keert terug | 24 | 1,377 | 2,120 | 2,136 |
| Eigenaar ontvangt het antwoord | 24 | 1,758 | 2,368 | 2,481 |

De p95 voor ontvangst bij de eigenaar blijft binnen de gevraagde 50 ms voor deze boolean. De proef laat invoerkopie, validatie en fillet elk doorlopen tot terugkeer van de aanroep. [Annuleringssporen per opdracht](../rust-e3-results.json)

De 24 voltooide native evaluaties kostten 636,914 ms p50 en 651,221 ms p95. Voor de achttien geslaagde publicaties was de publicatie inclusief vrijgave van het vorige resultaat 0,614 ms p50 en 1,087 ms maximaal. Het mediane aandeel in de gepaarde native evaluatie plus publicatie was 0,100%. De eigenaarmetingen laten wachttijd en de afzonderlijke testuitvoer buiten beschouwing.

## Eigendom en privébytes

De procesproef volgde 100.000 levenscycli van echte OCCT-resultaten. De eigenaar publiceerde 50.000 kandidaten en verwierp 25.000 verouderde en 25.000 geannuleerde kandidaten. Daarin zaten 99.000 kopieën van een wrapper die een reeds gebouwde `TShape` deelt, en 1.000 diepe B-rep-kopieën met een eigen `TShape`. De volledige evaluaties zijn apart uitgevoerd. Er startten 52 volledige evaluaties, waarvan 24 normale workerresultaten, vier seriële controles en 24 afgebroken booleans.

Op alle 51 bemonsterde stappen in de tweede helft gaf Windows voor het proefproces 24.854.528 privébytes. De vooraf ingestelde bandbreedte was 2 MiB. Bij afsluiten waren alle 100.029 getelde native bodywrappers en alle 52 voortgangsobjecten vrijgegeven. De gebruiksteller betreft expliciete wrappers en controls. De privémeter betreft de Windows-private commit van het hele proefproces. Na de laatste diepe kopie kwam de doorgemeten geometrie overeen met de begintoestand. De letterlijke B-rep verschilde, met onder meer een andere volgorde van de pcurve-tabellen en hun indexverwijzingen. [Geheugensamples en eigendomstellers](../rust-e3-results.json)

## Reproductie

De schone build gebruikte x64 MSVC, OCCT 8.0.1 uit dezelfde bestaande wheel-SDK en lokaal uitgepakte Rust 1.89.0. Eén meting gaf 3,331 s voor configuratie, 6,652 s voor compileren en linken van de C++-shim en 7,435 s voor de releasebuild van Rust. De uitvoer bevat checksums voor de gebruikte DLL’s, bronbestanden en native trace. [SDK en lokale Rust-toolchain](../rust_spike/README.md)

De bewaarde native trace en B-reps zijn opnieuw beoordeeld met de definitieve Python-historiemethode uit B3. Alle orakeloordelen bleven exact gelijk, inclusief de vier productiecontroles met samen 80 referenties. De oorspronkelijke E3-timing staat in het meetbestand met SHA-256 `8972e9072de4e039e25cda3bc577ebf1364c3843b0413534f7e44521b57b30d5`. [B3](../../phase1/HISTORY-B3.md) · [Meetbestand](../rust-e3-results.json)

```powershell
.\phase0\rust_e3\build.ps1 `
  -Rust .cache\rust-1.89.0-x86_64-pc-windows-msvc `
  -WheelSdk .cache\occt-sdk -BuildRoot .cache\rust-e3-repeat

.\.venv\Scripts\python.exe -B -m phase0.rust_e3.verify `
  .cache/rust-e3-repeat/target/release/opus-e3.exe `
  --kernel-dir .cache/rust-e3-repeat/kernel `
  --build-report .cache/rust-e3-repeat/build.json `
  --evidence .cache/rust-e3-repeat-evidence --output .cache/rust-e3-repeat.json
```
