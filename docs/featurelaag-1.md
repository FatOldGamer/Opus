# M5.5 stap 2 · Gedrag van de onderdeelcommando’s

Deze specificatie legt het gedrag voor stap 4 vast. Ze beschrijft wat de ontwerper kiest, wat Opus bewaart en waaraan een resultaat herkenbaar is. De commando’s moeten op dezelfde manier werken vanuit de interface en een script. De voorbeelden zijn ontwerpgevallen voor latere contracten. Ze tellen niet mee als geslaagde producttests.

## Een bewerking uitvoeren

1. Kies het doellichaam en de benodigde schetsen, vlakken, randen of assen. Opus toont de selectie en legt de blijvende identiteit van elk gekozen element vast. Een opdracht met meer lichamen benoemt ieder doel afzonderlijk.
2. Geef maten als getal met eenheid of als parameterexpressie. Opus bewaart de expressie en controleert de dimensie. In de voorbeelden zijn lengten in mm en hoeken in graden. De voorvertoning toont richting, doel en omvang van de voorgenomen wijziging.
3. Bevestig de wijziging. Alleen de actuele, volledig geslaagde aanvraag publiceert een revisie. Bij een fout blijven de invoer en selectie beschikbaar om ze te corrigeren. Annuleren sluit het voorstel. Een laat antwoord kan een recentere revisie nooit vervangen.
4. Bewerk later dezelfde opdracht via haar blijvende ID. Opus lost de verwijzingen opnieuw op en controleert de getroffen vervolgstappen. Een gelijkheidsbesluit gebruikt de gewone B-rep-schrijver en het bewijs van herkomst en namen. Dat geldt ook als herstel via een bouwrecept verliep. Een vormnummer, opname of samenvatting van gewijzigde topologie bewijst op zichzelf geen gelijkheid.

Voor selectie, publicatie en opslag gelden [C06](../contracts/C06/contract.md), [C07](../contracts/C07/contract.md) en [C08](../contracts/C08/contract.md). De geometrie blijft onder de [procesbescherming](werkprocessen.md) van [ADR-011](ADR-011.md).

## Van schets naar lichaam

### Werkvlak

Kies één vlakke drager, een getekende afstand en de positieve richting. Een afstand van nul laat het werkvlak samenvallen met de drager. Leg het lokale nulpunt en de richting van de X-as vast. De normaal en de X-as bepalen de Y-as volgens de rechterhandregel. Schetsen behouden hun lokale maten als de drager beweegt. Bij een verdwenen drager of een onbepaalde as stopt de afhankelijke schets. Op een drager op Z = 20 met normaal +Z geeft −3 een vlak op Z = 17 zonder materiaalwijziging.

[Werkvlak en lokale schetscoördinaten](OPW2.md#werkvlak) beschrijft de plaatsing en opslag. Het [analytische contract](../contracts/featurelaag1/workplane/contract.md) controleert de zes zijden van een blok.

### Extrusie en omwenteling

Kies één gesloten profiel. Bij extrusie bepaal je de richting en hoogte. Bij omwenteling kies je één as en de draaihoek. Bewaar ook de segmenten van de schets als bronnen voor de zijvlakken. Voor een rechthoek van 40 × 24 met hoogte 10 is de inhoud 9.600 mm³. Bij het sluiten van een omwenteling tot 360° vervalt een eerder eindvlak. Een maat op dat eindvlak vraagt herstel.

### Sweep

De eerste uitvoering gebruikt een [geregistreerd profiel en pad](OPW2.md#sweep-langs-een-vlak-pad). Het [analytische contract](../contracts/featurelaag1/sweep/contract.md) toetst de doorsneden en baanranden op rechte stukken en cirkelbogen.

Kies een gesloten profiel en een aaneengesloten pad. Leg het beginpunt, de looprichting en de oriëntatie van het profiel vast. Bij een vlakke bocht draait het profiel met de raaklijn mee zonder extra verdraaiing. Controleer in de voorvertoning beide uiteinden. Een onderbroken pad, een onbepaalde oriëntatie of een zichzelf snijdend lichaam blokkeert bevestiging. Een profiel met oppervlakte 12 mm² langs een rechte baan van 30 mm geeft 360 mm³. Controleer ook positie en oriëntatie halverwege.

### Loft

De eerste uitvoering gebruikt [geregistreerde doorsneden](OPW2.md#loft-met-rechte-verbindingslijnen). Het [onafhankelijke contract](../contracts/featurelaag1/loft/contract.md) toetst de verbindingsranden, tussenprofielen en de herkomst van de mantelvlakken.

Selecteer minstens twee gesloten doorsneden in de gewenste volgorde. Leg per doorsnede de startpositie en de overeenkomstige segmenten vast. De voorvertoning toont de verbindingslijnen. Ontbreekt een eenduidige koppeling, laat de ontwerper die herstellen vóór de opbouw. Bij twee evenwijdige, overeenkomstige doorsneden met rechte verbindingslijnen, beginoppervlakte 12 mm², eindschaal 2 en hoogte 9 mm bedraagt de inhoud 252 mm³. Een verplaatsing van het eindprofiel verschuift de middendoorsnede met de helft van die verplaatsing.

## Materiaal wijzigen

### Gat op een gekozen vlak

Selecteer het intreevlak met één `RefId` en kies één of meer middelpunten. Geef de diameter en het einde op, door het doellichaam of blind tot de opgegeven diepte vanaf het intreepunt. De as volgt de lokale normaal naar binnen. Op een gebogen vlak moet op elk gekozen punt één normaal bepaald zijn. Toon de as en de eindpositie per gat. Een ongeldige intrede of een snede zonder materiaalafname wijst de opdracht af. Een volledig omsloten blind gat van Ø4 en 5 diep neemt 20π mm³ weg, ook in een zijvlak. Bewaar wand en eventuele bodem per middelpunt.

### Afronden

Kies een of meer willekeurige randen via `RefId` en geef één positieve straal. Volg bij splitsing de hieronder vastgelegde fragmentkeuze. Alle gekozen randen moeten de gevraagde afronding krijgen. Op een rechte rand tussen haakse vlakken moet de normale doorsnede een kwartcirkel van de gevraagde straal tonen die beide dragers raakt. Een onuitvoerbare rand blokkeert de hele opdracht en blijft herkenbaar in de diagnose.

### Afschuinen

Kies een of meer willekeurige randen via `RefId` en geef de positieve afstand op beide aangrenzende vlakken op. Voor een gelijke afschuining volstaat één maat. De voorvertoning toont de twee aansluitlijnen per rand. Bij een haakse rechte rand met afstand 2 mm moet de afschuining beide dragers op 2 mm van de oorspronkelijke rand raken. Bij mislukking blijven ook de andere gekozen randen ongewijzigd.

### Uithollen

Kies één lichaam, de te openen vlakken, de wandzijde en de positieve wanddikte. De voorvertoning toont de openingen en de behouden huid. Naar binnen uithollen van een blok van 40 × 24 × 10 met open bovenvlak en wand 2 geeft een holte van 36 × 20 × 8 en 3.840 mm³ resterend materiaal.

Bij weigering verschijnt `feature.shell.refused` met de gevraagde dikte en de gekozen openingen. “Uithollen met een wand van 2 mm is niet gelukt. Controleer de openingen en de wanddikte. Het model is ongewijzigd.”

De [registratie en voorvertoning](OPW2.md#uithollen) bewaren de gekozen bronvlakken. Het [contract](../contracts/featurelaag1/shell/contract.md) toetst de wandmaten, beide richtingen, de herkomst en weigeringen.

### Lossing

Kies de te kantelen vlakken, één neutrale lijn of één neutraal vlak, de trekrichting en de getekende hoek. De voorvertoning laat zien aan welke zijde materiaal verdwijnt. De neutrale doorsnede blijft liggen. Een verticale wand die vanaf de onderrand 2° naar binnen kantelt, verschuift op 10 mm hoogte naar binnen over 10 × tan(2°) mm.

Bij weigering verschijnt `feature.draft.refused` met de hoek, betrokken vlakken, neutrale drager en richting. “De gekozen wand kon niet 2° naar binnen kantelen. Controleer de vaste rand en de trekrichting. Het model is ongewijzigd.”

De [registratie en voorvertoning](OPW2.md#lossing) bewaren de gekozen wanden en hun neutrale drager. Het [contract](../contracts/featurelaag1/draft/contract.md) toetst de materiaalzijde, de verplaatsing, de vaste doorsnede en de herkomst.

### Offset

Kies één gesloten lichaam en de getekende afstand tot de huid. Positief vergroot het materiaal langs de uitwendige normaal, negatief verkleint het. Toon ook de overgang bij scherpe randen. Bewaar de gekozen overgangsvorm. Bij een buitenwaartse offset van 1 mm met ronde overgangen groeit de omhulling van een blok van 40 × 24 × 10 naar 42 × 26 × 12. Controleer de afstand op de vlakken en de afronding op de randen.

Bij weigering verschijnt `feature.offset.refused` met afstand, zijde en overgang. “De buitenkant kon niet 1 mm worden verplaatst. Controleer de afstand en de overgangen. Het model is ongewijzigd.”

Zie [registratie en voorvertoning van offset](OPW2.md#offset) en de [onafhankelijke maatproef](../contracts/featurelaag1/offset/contract.md).

**Voor alle drie de weigeringen** blijft de gepubliceerde revisie met haar geometrie, expressies, verwijzingen en historie intact. Opus probeert geen kleinere maat, andere selectie, andere werker of tweede methode. De ontwerper kan de invoer zelf wijzigen en opnieuw bevestigen. De [drie JSON-voorbeelden](featurelaag-1-weigeringen.json) onderscheiden de foutcode en de oorspronkelijke parameters van de vertaalde tekst. Het zijn bewust opgelegde weigeringen van geldige aanvragen. Ze zeggen niets over de maakbaarheid van de voorbeeldvormen.

Ongeldige invoer, een geblokkeerde verwijzing, een ontbrekende bewerking, een ongeldig resultaat, procesverlies, tijdslimiet en annulering blijven afzonderlijke foutsoorten. Een weigering van een bewerking bewijst op zichzelf niet dat het ontwerp onmogelijk is.

## Hergebruik en meerdere lichamen

### Spiegel

De eerste uitvoering voor volledige lichamen staat in [OPW2 met documentvoorbeeld](OPW2.md#spiegeling-van-het-volledige-invoerlichaam). De [onafhankelijke contractgevallen](../contracts/featurelaag1/mirror/contract.md) bevatten ook spiegelingen om scheve vlakken en geweigerde invoer.

Kies de bronbewerkingen of lichamen en één spiegelvlak. Leg vast of het origineel blijft bestaan. De voorvertoning onderscheidt bron en spiegelbeeld. Een punt op X = 3 komt bij spiegeling om X = 10 op X = 17. Een los gespiegeld lichaam behoudt inhoud en uitwendige oriëntatie. De nieuwe elementen verwijzen naar hun bron en spiegelbewerking. Bij een ontbrekende bron blijft het vorige resultaat staan.

### Lineair en cirkelvormig patroon

Het lineaire patroon voor volledige lichamen heeft een [registratie en documentvoorbeeld](OPW2.md#lineair-patroon-van-het-volledige-invoerlichaam) en een [analytisch contract](../contracts/featurelaag1/linear/contract.md). Voor het cirkelpatroon van volledige lichamen zijn het [documentvoorbeeld](OPW2.md#cirkelvormig-patroon-van-het-volledige-invoerlichaam) en het [contract voor rotaties](../contracts/featurelaag1/circular/contract.md) beschikbaar.

Kies de bron en één richting met stapafstand, of één as met draaihoek per stap. Het aantal omvat het origineel. Toon alle posities vóór bevestiging. Vier losse lichamen met stap 15 liggen op verplaatsingen 0, 15, 30 en 45 mm. Vier rondgaande gaten met stap 90° bezetten vier afzonderlijke plaatsen. Elke kopie behoudt de bron en haar eigen positie in het patroon. Een samenvallende kopie of een onuitvoerbare herhaling leidt tot een diagnose met de betreffende positie. Opus laat geen kopie stilzwijgend weg.

### Meerdere lichamen

Kies bij het opbouwen of het resultaat een nieuw lichaam vormt of een bestaand doel wijzigt. Bij combineren wijs je doel en gereedschapslichamen afzonderlijk aan en kies je verenigen, aftrekken of doorsnijden. Leg vast of de gereedschapslichamen behouden blijven. Onaangeraakte lichamen behouden hun identiteit en geometrie. Twee kubussen van 10 mm met een overlap van 5 mm langs één as geven bij gelijke overige coördinaten 1.500 mm³ voor de vereniging en 500 mm³ voor zowel de doorsnede als het verschil. Valt een doel uiteen, laat de ontwerper expliciet kiezen welke lichamen blijven en welk lichaam elke vervolgselectie bedoelt.

## Verwijzingen en herstel

Een `RefId` bewaart de verwachte herkomst. Selecties voor een schetsvlak, maat, koppeling, as of drager vereisen elk één kandidaat. Bij expliciet gekozen lijsten geldt dat per lijstlid. Afronden en afschuinen volgen standaard alle aantoonbare fragmenten van een gekozen rand op hetzelfde lichaam. Ontstaat door een extra gat een onderbreking in die rand, dan volgen beide stukken mee. De nieuwe gatrand behoort daar niet toe. Een splitsing over meerdere lichamen vraagt altijd een keuze.

| Toestand | Wat Opus doet |
|---|---|
| `Resolved` | Gebruik de vastgelegde selectie als doelsoort en herkomst nog kloppen. |
| `Missing` | Toon de ontbrekende bron. Vraag een nieuwe selectie of herstel van de bron. |
| `Ambiguous` | Volg alleen de hierboven toegestane verzameling. Toon in alle andere gevallen de kandidaten en blokkeer de afhankelijke bewerking. |
| `ProvenanceChanged` | Toon oude en nieuwe bron naast elkaar. Vereis uitdrukkelijke bevestiging, ook als het nieuwe element op dezelfde plaats ligt. |

De herstelstap toont per kandidaat het lichaam, de bronbewerking, de rol en de geometrische ligging. Kies één fragment, alle passende fragmenten waar dat mag, of bevestig de gewijzigde herkomst. Bewaar de keuze en de betrokken herkomst in de verwijzing. Terugdraaien herstelt de vorige keuze. Opnieuw uitvoeren, opslaan, heropenen en volledig herberekenen moeten dezelfde selectie opleveren. Blijft er twijfel, dan blijft de bewerking geblokkeerd.

Ook nieuw gemaakte elementen krijgen een blijvende identiteit. Voor een gatwand volgen bronbewerking, rol en middelpunt uit de boring. Een afrondingsvlak verwijst naar de afronding en de betrokken bronrand. Een kopie bewaart ook haar patroonpositie. De lokale volgorde van vlakken of randen in een werkproces is nooit een blijvende selectie.

## Te toetsen vóór vrijgave

Elke bewerking krijgt bij de bouw een onafhankelijk orakel voor geometrie, plaats, herkomst en foutgedrag. De getallen hierboven zijn analytische controlegevallen. Vergelijk ook volledige en incrementele opbouw en de digests bij 1, 2, 4 en 8 werkers. Houd de [open eisen](featurelaag-1-open.md) bij. Leg vóór de latere meting van blokkades de reeks van maatwijzigingen, extra gaten en verplaatste schetsen vast en leg de voorgestelde grens vooraf aan Willie voor. De mutatieproef uit M5.2 geeft geen schatting van het blokkadeaandeel in gebruik.
