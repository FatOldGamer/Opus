# B5. Bewaking van OCCT-iteratoren

De verificatie omwikkelt de geladen OCP-collectietypes met dezelfde teller als de B4-proef. Een uitputting meldt de aanroepplaats, het aantal en de gemeten totale eindaanroeptijd. De positieve controle put bewust een lege OCP-lijst uit en verwacht dat de toets daarop faalt.

De uitgebreide onderdeelproef vond acht eindaanroepen in `revolve`. Bij het maken van een rotatiefeature las de code de via `Generated` verkregen vlakken tot het einde van hun gebonden lijst. De acht eindaanroepen kostten samen 8,50 ms in de geïnstrumenteerde proef. De rotatiefeature gebruikt nu de bestaande `Size()`-helper. Daarmee worden dezelfde kandidaten in dezelfde volgorde gelezen. De gecorrigeerde onderdeel-, botsings- en analytische tekenpaden kwamen op nul uitputtingen. De suite van zeven tests slaagde, inclusief de opzettelijke uitputting als positieve controle.

Iedere Python-rekenworker, weergaveworker, samenstellingsworker en tekenworker controleert de OCCT-runtime na het laden van zijn eigen afhankelijkheden. De worker herhaalt de controle bij het laden van een nieuwe native extensie. De diagnose rapporteert de eigen PID, rol en tijd. De strikte opdracht blijft de 100 µs-grens hanteren. Een gewone werkbankstart gebruikt het begrensde productiepad ook als de diagnose boven de grens uitkomt. De C++-historiemodule blijft optioneel volgens B4.

In een aparte controle werd de echte optionele module pas na de editorimports geladen. De monitor rapporteerde in hetzelfde proces automatisch opnieuw. De mediaan van de terminale aanroep ging in deze controle van 908,2 naar 17,2 µs. De D4-profieltest registreerde ook een eigen meetwaarde in iedere gestarte rekenworker. [Late-importproef en bronhashes](occt-runtime-b5-results.json) · [Profieltest met worker-PID’s](../phase4/allocator-d4-profile-final-results.json)

```powershell
.\.venv\Scripts\python.exe -B -m unittest phase1.verify_occt_runtime -v
.\.venv\Scripts\python.exe -B -m phase1 --occt-self-test
```
