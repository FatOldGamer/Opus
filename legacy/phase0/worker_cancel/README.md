# E8. Annulering van exacte opdrachten

De normale editor kan een achterhaalde generatie afbreken. De planner stuurt voor die generatie een Windows-event naar de exacte worker. Het event brengt een native afbreekvlag over zonder de Python-GIL te gebruiken. OCCT leest die vlag tijdens de snede en op controlepunten in de validatie. Een resultaat blijft in de worker voorbereid totdat de planner de generatie bevestigt. De editor controleert daarna opnieuw welke generatie gepubliceerd mag worden.

Zodra de eigenaar een annulering doorgeeft, wacht de planner hooguit 50 ms op een bevestiging van de worker. Zonder bevestiging vraagt de planner Windows om het Job Object van die worker te stoppen. De planner bewaart zijn reservering tot het proces is geëindigd en gebruikt vervolgens het al beschikbare reserveproces van dat slot. De voorbereiding van een volgende reserve loopt daarna verder. Een ingestelde gezamenlijke commitgrens blijft voor actieve en reserveprocessen gelden. Als de reserve door die grens ontbreekt, registreert de planner dat bij het herstel.

De editor ontvangt de weergavegegevens via zijn eigen rekenverbinding. De editor schrijft vervolgens zelf de nieuwste versie naar de aparte weergaveworker. Daardoor kan een stop van het exacte proces de gedeelde weergavewachtrij niet onderbreken. De bestaande oudere route blijft beschikbaar wanneer de native helper ontbreekt. Een normale E8-kwalificatie gebruikt het geïnstalleerde uitvoerbare bestand en de helper uit dezelfde map.

## Meting

- De hoofdmeter start bij het echte verzoek van de eigenaar en eindigt na ontvangst van het terminale antwoord. De trace bewaart de actieve native fase, de ontvangst door de worker, de tijd van de harde stop, procesexit, promotie en herstel van de reserve. Een opzettelijk niet-onderbreekbare native wachttijd controleert de noodroute en telt niet mee in de meting van de modellen.
- De proef gebruikt vier breedtes van het kleine model en vier van de plaat met 150 gaten. De NIST-selectie gebruikt de som van de beschikbare bouwwandtijden uit Fase 5.0 per unieke bronhash. De grootste vastgelegde bewerking per ontwerp wordt herhaald. Afgebroken historische metingen blijven herkenbaar als ondergrens. De diameter, eenheid of geometrie van de STEP-bron wordt tijdens de proef niet aangepast.
- Op de grootste twintig geselecteerde geometrieën en de parametrische platen wordt de langste gemeten ononderbroken kernstap naast de annuleringstijd gezet. Op echte proefresultaten wordt tevens gecontroleerd of de letterlijke B-rep en de referentiehistorie gelijk blijven zonder annuleringsverzoek. De 48 exacte C4-bodies uit het E7-archief gaan afzonderlijk door de oorspronkelijke en de nieuwe validator.
- De verse geheugenproef voltooit 100.000 werkelijke Opus-onderdeelevaluaties via de planner. De annuleringen lopen in een afzonderlijke reeks. Iedere twintig evaluaties bewaart de proef privécommit voor de ouder, actieve processen en warme reserves, naast de toegewezen heap en segmentcommits van de ouder en actieve processen. Geheugenstappen boven 2 MiB worden per meetgrens verklaard of met hun restbedrag vermeld. De tweede helft krijgt een helling en 95%-interval, in bytes per evaluatie.

## Reproductie

Gebruik de x64 MSVC-toolchain, dezelfde OCCT 8.0.1-wheel-SDK en dezelfde pybind11 2.13.6 als de vaste iteratorhelper. Voor de formele uitvoering is een schone Git-werkboom nodig. De NIST-bronmap, corpusmanifesten en bijbehorende hashes komen uit de formele Fase 5.0-ontvangst.

```powershell
.\phase0\worker_cancel\build.ps1
.\.venv\Scripts\python.exe -B -m phase4.e8_bench `
  --nist .cache/phase50-nist --evidence .cache/rust-e8-evidence --output .cache/round-e8-inner.json
```
