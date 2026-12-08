# Opus-contracten

Voer `python contracts/run.py --adapter legacy --out resultaat.json` uit vanuit een checkout met de opgegeven Python-afhankelijkheden. Een bestaand resultaat wordt beschermd tegen overschrijven. De standaarduitvoer zonder bestand is één JSON-document. Processtatus 1 betekent dat een of meer criteria afwijken.

## Adapterprotocol versie 1

Een extern programma krijgt twee positionele bestandspaden voor aanvraag en antwoord. De aanvraag bevat `schema`, `seed` en een geordende lijst `jobs`. Elke job krijgt uitsluitend zijn unieke ID in de vorm Cnn/naam en het JSON-object `case`. Het antwoord bevat een lijst `rows` in dezelfde volgorde. Elke rij bevat `id`, gemeten `seconds` en een object `observed` of een `error` met type en bericht. Alleen de runner leest de verwachtingen. Een Rust-programma kan rechtstreeks als waarde van `--adapter` worden meegegeven.

Een sleutel onder `fields` adresseert een veld via door schuine strepen gescheiden sleutels. De vergelijking geldt recursief voor het volledige geadresseerde object of de lijst. Alle waarden zijn exact behalve de afzonderlijk opgegeven absolute toleranties. Voor toleranties op een lijst geldt de grens per numerieke component. Een ontbrekend veld faalt. Tijden zijn diagnostiek. Deze cases bevatten geen prestatiedrempels of Windows-topologiemetingen.

## Bekende prototypeafwijkingen

C02 bewaart bij drie van vijf raakcirkelbewegingen de oorspronkelijk gekozen positieve tak niet. De solver initialiseert op de nieuwe cursorpositie. Bij een raaklijn met lengte nul geeft hij een generieke ValueError voordat een diagnose met constraint-ID kan worden gemaakt. Bij een wijziging in één van twee onafhankelijke eilanden doorloopt de solver beide eilanden opnieuw. De runner rapporteert deze vijf criteria als afwijkend. Voor C06 wordt de teller berekend uit de status en het onafhankelijke geometrische orakel per mutatie.

## Symbolische graafgevallen

Bij het onderdeel blijven de vier datumlezers geldig. Bij de samenstelling wijzigen uitsluitend de bron, de mesh en acht botsingslezers, terwijl 10.000 plaatsingen en honderd groepen dezelfde invoer houden. Bij de tekening veranderen twaalf van 120 projecties, drie bijbehorende maatgetuigen, de bron en de publicatie. Voorwaartse en omgekeerde planning moeten dezelfde waarden geven als volledige evaluatie.
