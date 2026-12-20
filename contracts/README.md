# Opus-contracten

Voer `python contracts/run.py --adapter legacy --out resultaat.json` uit vanuit een checkout met de opgegeven Python-afhankelijkheden. Een bestaand resultaat wordt beschermd tegen overschrijven. De standaarduitvoer zonder bestand is één JSON-document. Processtatus 1 betekent dat een of meer criteria afwijken.

## Kernelwerkers en driehoeksnetten

De [proef voor OPW2.1](worker_acceptance.py) zet één werkprogramma naast de ongewijzigde Rust-adapter in een tijdelijke installatie. Gebruik vanuit de werkboom `python -B contracts/worker_acceptance.py UITVOER --worker PAD`. Het [profiel](deviations/worker-2.1.json) borgt de 67 antwoorden, geen nieuwe ontbrekende ondersteuning en een gedetecteerde volumefout. Het [register](deviations/rust.json) verbergt geen fouten. De twaalf bestaande ontbrekende gevallen tellen nooit als geslaagd. De [driehoekscontrole](mesh/contract.md) heeft een aparte invoer en eigen analytische controles. Die veranderen de 67 vergelijkingsgevallen niet.

## Reproduceerbaarheid per platform

Houd de controles op integriteit, berekende gelijkheid en overdraagbaarheid apart. Dit geldt ook voor [de bewaakte werkprocessen](../docs/werkprocessen.md#vergelijking-van-platforms).

| Bewijs | Zelfde platform en vastgelegde bouw | Tussen platforms |
|---|---|---|
| Invoer, bronnen en verzegelde bestanden | SHA-256 per bestand exact | Controleer ieder bestand exact tegen zijn eigen zegel. Gebruik dezelfde bevroren invoer. |
| Identiteit | Exact | Exacte document- en feature-ID, drager, rol, schets-ID’s, afleiding, selectie, patroonpositie, historie en logische topologie. Controleer ook de vereiste keuze of weigering. |
| Meetwaarden | Per veld volgens het orakel | Beide opnamen afzonderlijk tegen hetzelfde orakel en onderling volgens de vastgelegde veldtoleranties. Rapporteer maximale verschillen met eenheid. |
| Gewone B-rep en poortbewijs | Identieke bytes of SHA-256 bij volledige en incrementele opbouw en tussen werkeraantallen, zoals het contract voorschrijft | Tel gelijke en afwijkende digests apart. Vergelijk bij afwijking de inhoud. Een verschil in een binaire vorm of een meetgetal in het poortbewijs bewijst op zichzelf geen verschil in identiteit. |

Een digest over uitsluitend canoniek vastgelegde identiteiten is platformonafhankelijk. Een gecombineerde hash met meetwaarden, lokale indices of representatiegegevens is dat niet. Vergelijk logische verbanden via de blijvende identiteiten, nooit alleen via lokale nummers of aantallen. Bij onvoldoende bewijs is de overeenkomst niet vast te stellen. Acceptatie van meetverschillen binnen tolerantie mag nooit een andere binding of een andere topologie verbergen.

De bestaande uitzondering voor de [STEP-beschermingsproef](../docs/ADR-011.md) betreft uitsluitend de toegestane uitkomst van die proef. Leg het werkelijke onderscheid tussen weigering en procesverlies vast, en toets in beide gevallen behoud van de publicatie, vrijgave en herstel. Verbreed hiermee geen ander contract.

## Adapterprotocol versie 1

`--adapter rust` kiest de releasebinary van de productworkspace. De adapter meldt een nog niet geïmplementeerde job met precies `{"error":{"type":"unsupported"}}` naast ID en tijd. De runner telt deze apart onder `counts.unsupported`. Exitcode 3 betekent dat alleen niet-ondersteunde jobs openstaan. Bij een inhoudelijke fout is de exitcode 1. De registers in `deviations/` beschrijven de vijf bekende legacy-afwijkingen en de drie toegestane sleepafwijkingen voor een toekomstige Rust-solve. Het rapport toont welke daarvan werkelijk optraden.

Een extern programma krijgt twee positionele bestandspaden voor aanvraag en antwoord. De aanvraag bevat `schema`, `seed` en een geordende lijst `jobs`. Elke job krijgt uitsluitend zijn unieke ID in de vorm Cnn/naam en het JSON-object `case`. Het antwoord bevat een lijst `rows` in dezelfde volgorde. Elke rij bevat `id`, gemeten `seconds` en een object `observed` of een `error` met type en bericht. Alleen de runner leest de verwachtingen. Een Rust-programma kan rechtstreeks als waarde van `--adapter` worden meegegeven.

Een sleutel onder `fields` adresseert een veld via door schuine strepen gescheiden sleutels. De vergelijking geldt recursief voor het volledige geadresseerde object of de lijst. Alle waarden zijn exact behalve de afzonderlijk opgegeven absolute toleranties. Voor toleranties op een lijst geldt de grens per numerieke component. Een ontbrekend veld faalt. Tijden zijn diagnostiek. Deze cases bevatten geen prestatiedrempels of Windows-topologiemetingen.

## Bekende prototypeafwijkingen

C02 bewaart bij drie van vijf raakcirkelbewegingen de oorspronkelijk gekozen positieve tak niet. De solver initialiseert op de nieuwe cursorpositie. Bij een raaklijn met lengte nul geeft hij een generieke ValueError voordat een diagnose met constraint-ID kan worden gemaakt. Bij een wijziging in één van twee onafhankelijke eilanden doorloopt de solver beide eilanden opnieuw. De runner rapporteert deze vijf criteria als afwijkend. Voor C06 wordt de teller berekend uit de status en het onafhankelijke geometrische orakel per mutatie.

## Symbolische graafgevallen

Bij het onderdeel blijven de vier datumlezers geldig. Bij de samenstelling wijzigen uitsluitend de bron, de mesh en acht botsingslezers, terwijl 10.000 plaatsingen en honderd groepen dezelfde invoer houden. Bij de tekening veranderen twaalf van 120 projecties, drie bijbehorende maatgetuigen, de bron en de publicatie. Voorwaartse en omgekeerde planning moeten dezelfde waarden geven als volledige evaluatie.

## Zelfstandige invoer vanaf M4.0

Het verzoek aan de adapter bevat alle documenten en lokale relaties. De runner valideert de invoervorm voordat de adapter start. Historische generatoren komen alleen in de eenmalige export onder bench/materialize_m40.py voor. Een STEP-bron is een lokaal bestand waarvan de case de SHA-256 vastlegt.

Voor een symbolische graaf levert source_revisions de bronpoorten bij revisie 0 en 1. Iedere rij in nodes bevat achtereenvolgens de knoop-ID, de geordende lijst invoerpoorten, de sleutel in de lokale rules-tabel en een numerieke constante. Elke regel wijst uitvoerpoortnamen toe aan JSON-uitdrukkingen. Getallen en teksten zijn letterlijke waarden. Een lijst begint met de operator. arg leest het nulgebaseerde invoernummer, parameter leest de knoopconstante, list vormt een reeks en append voegt één element aan een reeks toe. sum en product combineren twee getallen. translate_interval verschuift beide grenzen met dezelfde waarde. interval_hull neemt de kleinste ondergrens en grootste bovengrens van alle invoerintervallen. tail levert alle invoerwaarden vanaf index één. De rijen staan in topologische volgorde. Eerst wordt de oude revisie helemaal geëvalueerd. Daarna worden de grove, poortgevoelige en omgekeerd geordende herberekening met de nieuwe volledige revisie vergeleken.

Voor C07 ligt het rechthoekige profiel in XY vanaf de oorsprong en loopt de extrusie in +Z. De doorboring loopt parallel aan Z. De optionele deling ligt loodrecht op X bij de halve breedte. apply biedt een bewerking aan en laat die voltooien, cancel annuleert na evaluatie vóór publicatie, en supersede biedt vóór de oude voltooiing opnieuw de gepubliceerde parameters aan. In C09–C11 zijn alle afstanden in mm en zijn poses een translatie plus een rijgewijs opgeslagen 3×3-rotatiematrix. Elke lijst onder revisions bevat de bewerkingen die aan het vastpinnen van de volgende tekenrevisie voorafgaan.
