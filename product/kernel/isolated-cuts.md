# Seriële sneden op een extrusie

Bij het starten kiest `OPUS_LOCAL_CUT` de route. Zonder instelling of met `1` is de lokale snede beschikbaar. Met `0` of een onbekende waarde blijft de volledige snede actief. `FullOcct` gebruikt altijd de volledige route. Zie [ADR-010](../../docs/ADR-008-010.md).

De graaf blijft alle afzonderlijke features in ontwerpvolgorde uitvoeren. Elke knoop heeft een eigen vorm, invoersleutel en geschiedeniskaart. De optimalisatie zit in het geometrische verschil en in het bewijs van ongelijkheid. Ze voegt geen bewerkingen samen.

## Geometrische voorwaarden

Na de extrusie blijft de onbewerkte prismavorm beschikbaar als ondersteunende geometrie. De eerste boring gebruikt een volledige boolean. Een volgende, enkelvoudige doorboring komt in aanmerking wanneer haar schijf strikt binnen alle naar binnen gerichte halfvlakken van het profiel ligt. De extra marge van 0,0001 mm is een uitsluitingszone voor de optimalisatie. OCCT houdt zijn eigen modeltoleranties. De controle kan bij niet-convexe profielen ook veilige gevallen uitsluiten.

1. OCCT berekent de nieuwe snede op het oorspronkelijke prisma met dezelfde as, straal, diepte en voortgangsindicator. Alleen de buitenste container wordt apart opgebouwd om de veranderlijke Free-vlag van oudere snapshots te beschermen.
2. Vereist zijn één solid, één shell en twee gewijzigde eindvlakken op dezelfde dragende oppervlakken. Iedere bestaande binnenlus en de nieuwe lus moeten ieder uit één rand bestaan. Die rand moet daadwerkelijk tot de bijbehorende wand behoren. Op beide vlakken moet de uitgebreide UV-omhulling van de nieuwe lus uitsluitend zichzelf raken. De BVH van OCCT bepaalt de volgorde, die voor boven- en onderzijde moet overeenkomen.
3. De nieuwe eindvlakken krijgen de bestaande binnenlussen en de nieuwe lus. De bestaande wanden worden ongewijzigd aangehecht. Voor aftrekkingen binnen disjuncte gebieden geldt dat de andere begrenzingen niet veranderen. De oude vorm blijft leesbaar. De gewijzigde referentie op het bovenvlak wordt via de werkelijke OCCT-historie naar het samengestelde vlak vertaald. Nieuwe leden moeten in de topologische index voorkomen en de genoemde randen moeten behouden blijven.
4. Bij twijfel wordt op de volledige actuele invoer gesneden. De steun vervalt dan voor deze tak. Dit geldt onder meer bij rakende en overlappende boringen, blinde gaten, patronen, randafwerkingen en splitsingen. Een annulering kan geen gedeeltelijke snede publiceren.

Er blijft per stap werk evenredig met de omvang van de uitvoer. De behouden tussenresultaten delen topologie maar hebben hun eigen containers en indexen. Nieuwe OCCT-versies moeten de volgorde van de lussen en de serialisatie opnieuw kwalificeren.

## Poortvergelijking

Een andere vormsoort, een ander aantal kinderen of een aantoonbaar ander lokaal hoekpunt in de 15-cijferige tekstcodering van OCCT 8.0.1 bewijst verschil. De vergelijking gebruikt de kindvolgorde van de B-rep en vergelijkt net als TopTools_ShapeSet de hoekpunten zonder locatie. Een gedeelde TShape mag in deze negatieve controle worden overgeslagen. Bij twijfel blijft de bestaande exacte vergelijking van bytes, codering, oorsprong en poortindices met historie verplicht. De snelle toets kan zelf nooit gelijkheid vaststellen.

## Controle

FullOcct is de controle met de volledige boolean en de volledige poortvergelijking. Beide routes beschermen dezelfde buitenste container. De verzegelde, oorspronkelijke M4.6-plaat controleert de eindbytes en de referenties van vóór deze aanpassing. Het voorbeeld opus-serial gebruikt één actieve poolthread. De voorproef met --geometry vergelijkt alle tussenresultaten met een verse volledige opbouw. De tijdproef gebruikt de echte parameterwijziging, de herberekening, eindvalidatie en het verzamelen en hashen van bewijs. Beide routes beginnen iedere edit met een oorspronkelijke plaat waarvan alle poorten al beschikbaar zijn. Met cold wordt vanaf de documentgegevens opgebouwd, in een reeds geladen proces.

Het harnas bench/serial_plate.py gebruikt twaalf gelote blokken per scenario met twee herhalingen per arm. Het rapporteert de mediaan van gepaarde verhoudingen van de twee armgemiddelden, A/A, B/B en 95%-intervallen uit 5.000 herbemonsteringen van hele blokken met seed 1729. Alle blokken tellen mee. De actiegrens is 180 seconden per aanvraag.
