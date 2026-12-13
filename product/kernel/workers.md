# OCCT-object per worker

De Windows-release van Opus koppelt dynamisch met OCCT 8.0.1. Gebruik na de SDK-voorbereiding het bouwcommando in [de hoofdhandleiding](../../README.md). De applicatiemap, de map met examples en de map met testprogramma’s krijgen elk een lokale TKernel. De overige OCCT-DLL’s komen uit de bestaande installatie. De map van de geïnstalleerde wheel en de OCCT-bronmap blijven ongewijzigd.

De standaardbouw kopieert de originele DLL. Alleen `& ./product/build.ps1 -WorkerAllocator` bouwt de aangepaste bibliotheek. Vóór distributie volgt een licentietoets volgens [ADR-009](../../docs/ADR-008-010.md).

## Eigendom

De planner maakt op elke eigen OS-thread een `WorkerContext` vóór de lokale modeltoestand. De context en de vormen kunnen niet tussen Rust-threads worden verplaatst. De planner meldt gereedheid na initialisatie van alle toestanden. Bij mislukte initialisatie sluit hij de kanalen en wacht hij de gestarte threads af. Bij taakpaniek blijft de worker beschikbaar. Bij stopzetting wordt eerst de lokale toestand afgebroken en daarna de context.

De lokale TKernel laat `NCollection_BaseAllocator::CommonBaseAllocator()` binnen die context een eigen, op 64 bytes uitgelijnd object van de worker teruggeven. De functies voor allocatie en vrijgave blijven die van OCCT. De optimalisatie scheidt de referentietellers. Het is geen nieuwe heap. De eenvoudige threadlokale aanwijzer heeft geen destructor. De Rust-guard geeft de houder expliciet vrij, ook bij het afwikkelen van een paniek. Een gekopieerde OCCT-handle heeft een eigen referentie. Die houdt het object zo lang nodig in leven, ook als het later op een andere thread wordt vrijgegeven. Een geleende verwijzing naar de houder mag de context niet overleven. Buiten een worker blijft de oorspronkelijke singleton beschikbaar.

De aantallen workers en pools liggen niet vast. De planner wijzigt geen affiniteit, leest geen threadnamen en gebruikt geen opwarmdrempel. Een tweede registratie op dezelfde thread is een fout. De optionele ABI heet `opus_occt_worker_api_v1`. De shim zoekt de functie uitsluitend in de gekoppelde DLL. Als de functie ontbreekt, gebruikt de gewone OCCT-bibliotheek de standaardroute. Andere initialisatiefouten breken de poolopbouw af. Alleen de bouw met `-WorkerAllocator` toetst de actieve uitbreiding met twee overlappende pools, zodat een onbedoelde terugval de build laat falen.

## Diagnose en distributie

`WorkerContext::stats()` geeft zonder de uitbreiding `None`. Bij de productbuild rapporteert de functie een unieke ID op de actieve worker en drie procestellers. `created` telt aangemaakte objecten, `released` telt losgelaten workerreferenties en `destroyed` telt werkelijk vernietigde objecten. Lees de verschillen na het samenvoegen van de threads. Tijdens het opstarten en afsluiten zijn de drie afzonderlijke atomische waarden geen gelijktijdige momentopname. Ook OCCT-collecties met statische levensduur kunnen een referentie vasthouden.

Het bouwscript weigert een afwijkende versie van het te wijzigen bronbestand. Het maakt in de bouwmap een afgeleide compilatie-eenheid met het oorspronkelijke OCCT-licentiehoofd en de invoeging uit `occt-shim/worker_allocator.inc`. Bij distributie van de gewijzigde TKernel horen de bijbehorende OCCT-broncode, wijziging, bouwinstructies en toepasselijke licentiebestanden. De Git-bronboom bevat geen binaire kopie van OCCT.

Voer de controle met foutinjectie uit vanuit dezelfde ontwikkelshell. De gecontroleerde panieken van de worker en van de initialisatie worden op stderr gemeld. De laatste regel op stdout bevat de tellerstanden, en bij een mislukte controle eindigt het proces met een foutcode.

```powershell
'[4,9,true]' | ./product/target/release/examples/opus-worker-check.exe --require-local
```
