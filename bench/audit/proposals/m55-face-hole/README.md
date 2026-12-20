# Gaten op gekozen vlakken · analytische voorbeelden

Voorbereiding van [het gat op een gekozen vlak](../../../../docs/featurelaag-1.md#gat-op-een-gekozen-vlak). De [invoer](cases.json) en [verwachtingen](expected.json) zijn onafhankelijk van de productkern. Dit is een controle van de meetkunde en de ontwerpintentie, zonder productuitslag of nieuwe prestatienorm. De 27 opdrachten gebruiken millimeters.

## Wat de ontwerper kiest

Een blok van 40 × 24 × 20 mm heeft de extrusierichting +Z en de contour A, B, C, D tegen de klok in. De zijkanten voor, rechts, achter en links horen bij AB, BC, CD en DA. Naast het blok is er een massieve as van Ø20 × 40 mm langs +Z met de basis op Z = 0. De gekozen intrede op de as ligt op de mantel. De plaats van elk middelpunt is in wereldcoördinaten gegeven.

| Opdrachten | Aantal | Afleiding |
|---|---:|---|
| Zes vlakke intreevlakken | 12 | Op iedere zijde Ø4 blind 5 en Ø4 door het lichaam. De normaal wijst naar binnen. De afstand bij doorboren volgt uit de gekozen zijde. |
| Twee middelpunten op de voorzijde | 3 | Eerst a en b, dan de omgekeerde volgorde, daarna een verplaatsing van b. De identiteit van elke wand en bodem volgt de booropdracht en het middelpunt. |
| Radiaal vanaf de mantel | 6 | Blind en doorlopend met elk één middelpunt, twee punten met verschillende normalen en een brede boring van Ø10. |
| Ongeldige intrede of diepte | 6 | Verkeerde zijde, buiten de begrenzing, naast de mantel, nul diepte, één fout punt in een opdracht met twee punten en een verdwenen drager. De vorige publicatie blijft intact, zonder gedeeltelijke wijziging. |

Er zijn 21 geldige opdrachten met in totaal 26 gaten. `end_mm` is de positie van het uiteinde **op de booras**. Bij doorboren is dat de uittrede op de andere zijde. Een doorgaand gat heeft geen bodem. De drie velden van een identiteit zijn de bewerking, het blijvende punt en de rol. Dit legt de betekenis vast, zonder een tekenreeks in het productformaat voor te schrijven.

## Waarom een gebogen vlak een eigen controle vereist

Voor een vlakke wand is de weggenomen inhoud πr²d. Bij een radiale boring is de as van de boor lokaal de X-richting, de straal van het werkstuk R en de dwarspositie in de boorschijf y. De intrede ligt bij x = √(R² − y²). De lengte materiaal langs elk lijntje in de boorschijf is dan

- blind tot een vlakke bodem op x = R − d, dus L(y) = √(R² − y²) − R + d
- doorgaand van buitenwand tot buitenwand, dus L(y) = 2√(R² − y²).

De inhoud is de integraal van L over de boorschijf. Het nieuwe wandoppervlak is de integraal van L over de cirkelrand. Bij een volledig omsloten bodem is de bodemoppervlakte πr². De gekozen gevallen voldoen aan r/R ≤ ½ en de blinddiepte ligt voorbij de volledige intredeboog.

Het [orakel](orakel.py) bepaalt het gemiddelde van de wortel met de binomiaalreeks. Het vermenigvuldigt iedere term met het overeenkomstige even moment op de schijf of de omtrek. Voor de dimensieloze variabele y/r is het quotiënt van twee opeenvolgende momenten (2n − 1)/(2n + 2) op de schijf en (2n − 1)/(2n) op de omtrek. Na 32 termen wordt de rest van de dimensieloze reeks begrensd door een meetkundige staart met factor (r/R)². Een tweede berekening integreert de lengtes met y = r sin(t) op 256 en 1.024 middelpunten per kwadrant. Beide uitkomsten voor inhoud en wandoppervlak moeten bij deze voorbeelden binnen 10⁻¹⁰ in hun eigen eenheid overeenstemmen. Dit is uitsluitend de kruiscontrole tussen de twee berekeningen.

| Intrede | Diameter | Einde | Weggenomen volume in mm³ |
|---|---:|---|---:|
| Vlak voor | 4 | 5 diep | 62,83185307 |
| Cilindermantel | 4 | 5 diep | 62,20035298 |
| Cilindermantel | 4 | Doorlopend | 250,06441210 |
| Cilindermantel | 10 | 5 diep | 367,32091239 |

## Herhaling en beperkingen

Voer vanaf de hoofdmap `python -B bench/audit/proposals/m55-face-hole/orakel.py` uit. Het programma leest de bewaarde verwachtingen en controleert ze opnieuw. Alleen met de expliciete optie `--create` kan het een ontbrekend bestand aanmaken, nooit een bestaand bestand vervangen. Bij de eerste opbouw blokkeerde een voorwaarde de verplaatsing op een vlakke zijde, omdat alleen de afstand in Z werd gebruikt. Voor parallelle gaten telt de afstand in het vlak. Voor de twee kruisende richtingen op de as zijn de hoogte-intervallen disjunct gekozen. De invoer is behouden. Er bestonden toen nog geen verwachte waarden.

De voorbeelden dekken afzonderlijke, niet-snijdende gaten met een volledige intrede en, waar van toepassing, een vlakke bodem. Een afgebroken intrede, een onderbroken boring door een hol lichaam, schroefdraad, boorpunt en willekeurige vrije oppervlakken zijn niet afgeleid. Voor de latere verificatie van de productcode blijven een unieke actuele drager, werkelijk gemeten materiaalafname, behoud van de referentie bij herordening, heropenen, volledige en incrementele opbouw en veilig weigeren afzonderlijk nodig.

| Bestand | SHA-256 |
|---|---|
| [cases.json](cases.json) | `6823f7106c645f866f68149d90dd12c755f4136caf45d2d2e0b4726c79c828db` |
| [expected.json](expected.json) | `1e2d1af0d377f2aa901f190a6d37c0bba14501c91a4fbea6fabe25fbae9fd4b5` |
| [orakel.py](orakel.py) | `25e5086a9ea5414a86c24cf7ac8ea5de0c34c73c8f5447a672b79380de44f2ba` |
