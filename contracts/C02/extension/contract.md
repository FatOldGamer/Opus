# C02 · D4/D5 · uitbreiding M5.3

De oorspronkelijke 24 C02-gevallen blijven staan. Deze uitbreiding van `phase1/sketch.py` en `phase5/sketch_solver` legt 27 extra gevallen vast voor lijnen, spiegelen, cirkels, gerichte bogen, slepen en conflictdiagnose.
De verwachte coördinaten volgen uit elementaire meetkunde en worden onafhankelijk getoetst door [Z3 4.15.4](https://github.com/Z3Prover/z3/blob/z3-4.15.4/LICENSE.txt) met de MIT-licentie, uitsluitend als testafhankelijkheid via `z3-solver==4.15.4.0`.
Een oplossing is uniek op de gekozen tak als geen andere oplossing minstens zo dicht bij de opgegeven beginpunten ligt, bij slepen telt alleen de afstand van het gesleepte punt tot de cursor.
De conflictset wordt gemeten tegen een minimaal strijdige verzameling waarvan elk lid in het hele stelsel onmisbaar is.

## Geometrische afleiding

- De schuine basislijn heeft richting (4, 3). Evenwijdig behoudt de helling, loodrecht draait die richting een kwartslag. Het midden van (1, −2) en (5, 1) is (3, −½). De lijn is onbegrensd.
- Spiegeling in y = x + 1 geeft (y − 1, x + 1), spiegeling in x = 2 geeft (4 − x, y).
- Een straal van 5 met horizontale afstand 3 geeft verticale afstand ±4. Het beginpunt kiest de cirkeltak. De boog van (5, 0) naar (0, 5) rond de oorsprong bestrijkt linksom een kwartslag en rechtsom de andere drie kwarten. Op de raaklijn 3x + 4y = 25 ligt het raakpunt (3, 4). Het middelpunt blijft bij het oplossen aan dezelfde zijde van de gerichte lijn. Een punt of raakpunt buiten de boog blokkeert publicatie.
- De cursor (9, 12) projecteert radiaal naar (3, 4). De loodrechte projectie van (6, 8) op de schuine basislijn is (9, 4).
- De reguliere oplossingen leggen beide coördinaten van elk punt en de straal van iedere cirkel of boog lokaal vast. De gebruikte snijpunten zijn regulier en de richtingen hebben positieve lengte. De verwachte rang telt twee variabelen per punt en één per straal. De drie sleepgevallen toetsen alleen het doelpunt en het behoud van de constraints. Alle geometrische toleranties zijn absoluut, 10⁻⁶ mm.
- `minimal_conflict` bevat de constraint-ID's van de strijdige kern. De zes lineaire en drie niet-lineaire gevallen worden apart gerapporteerd. Recall op ID-niveau deelt de som van de juiste treffers door het totale aantal verwachte ID's. Per geval en op de complete set worden ook onterechte ID's en exacte overeenkomsten geteld. De status en de publicatie zijn contractvelden, voor recall geldt geen drempel.

`python -B bench/m53_oracle.py OUTPUT.json` voert het aanvullende contract uit. Het oude prototype krijgt dezelfde opdrachten ter informatie. Deze uitbreiding verandert de historische 67 opdrachten en het bestaande afwijkingenregister niet.
