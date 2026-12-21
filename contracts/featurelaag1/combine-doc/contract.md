# Samenvoegen als gewone documentopdracht

Dit contract toetst D3 en D4 volgens [controle 28 §5.1](../../../bench/audit/criteria/m55-combine-doc.md). De [waarnemer](../../../product/cli/examples/opus-combine-doc.rs) legt de opdracht in een echt `.opus`-bestand vast. Zowel het aangeboden als het heropende document doorlopen de gewone productlezer `Part`, de stappen van het onderdeel en `build`. Alleen het product maakt bronlichamen aan en voert de geregistreerde bewerkingen uit. De waarnemer publiceert via `Workspace`, observeert de toestand en stuurt uitsluitend waarnemingen terug.

## Bestaande opdrachten

De 33 [invoergevallen](../multi-body/cases.json) behouden hun oorspronkelijke voorgangers, selecties, versies en opgeslagen opdrachtvorm. Het veld `values` ontbreekt bij `opus.combine`. Voor een splitsing wordt de oorspronkelijke wand D→A aan de linkerkant of B→C aan de rechterkant één keer gekozen op de door het product gebouwde bron. Die keuze blijft behouden zolang doel, deelnaam en kant gelijk blijven.

De [ongewijzigde analytische toets](../multi-body/oracle.py) bepaalt per geval de componenten van het materiaal, hun volumes, omhullenden en zwaartepunten via een exacte opdeling op alle grensvlakken. De [eerdere bewijscontroles](../multi-body/run.py) toetsen de 18 verwachte publicaties, 15 weigeringen en 56 gepubliceerde lichamen per pool. Ook een geweigerde opdracht wordt op schijf bewaard en na heropening volledig doorgerekend. De nieuwe toets controleert daarbij de volledige documentinhoud, onveranderde bestandsbytes bij het lezen, de identiteit van hergebruikte bronnen, de werkelijk uitgevoerde stappen en de revisie vóór en na elke aanvraag. De voorlopers van een geval tellen alleen in hun eigen proef mee.

## Maatwijziging en verwijzingen

De [aanvullende invoer](cases.json) beschrijft een plaat van W × 30 × 10 mm. Het gereedschap loopt van (20, 10, −1) naar (20 + S, 20, 11) mm. Het blijft na de bewerking behouden. De extra kubus met ribbe 5 mm valt buiten de bewerkingen. De uitsparing verwijdert 100 S mm³. De eerste stand omvat uitsluitend dit verschil. Daarna komt een blind gat op het voorvlak met een blijvende verwijzing naar A→B van de plaat, afzonderlijk gekozen op het resultaat van de samenvoeging. In de eerste geboorde stand worden wand en bodem gepind. De twee wijzigingen veranderen uitsluitend W van 44 naar 50 mm en vervolgens S van 4 naar 8 mm. De drie oorspronkelijke verwijzingen worden ook apart opgeslagen en na beide wijzigingen op de opnieuw gebouwde vorm opgelost.

Het gat met diameter 4 mm en diepte 4 mm loopt van (8, 0, 5) naar (8, 4, 5) mm. De uitsparing begint bij x = 20 mm. De twee negatieve volumes overlappen dus nergens. Van 300 W mm³ trekken we 100 S en 16π mm³ af. Voor elke coördinaat van het zwaartepunt tellen we de eerste momenten van de plaat, uitsparing en cilinder op met hetzelfde teken als hun volumes en delen door het overblijvende volume.

| Vlak | Oppervlak in mm² | Zwaartepunt in mm |
| --- | --- | --- |
| Voorvlak na boren | 10 W − 4π | ((5 W² − 32π) / (10 W − 4π), 0, 5) |
| Boorwand | 16π | (8, 2, 5) |
| Bodem | 4π | (8, 4, 5) |

De waarnemer leest de ligging en oppervlakte van de werkelijk gevonden vlakken. De [onafhankelijke hertelling](run.py) controleert daarnaast de ingang, richting, het eindpunt en het verwijderde volume van de boring. De herkomst van het voorvlak moet het doellichaam zijn. Beide boorvlakken moeten bij centrum `p` van bewerking `bore` horen. Een wijziging van W of S moet uitsluitend de bijbehorende bron vervangen en beide afhankelijke bewerkingen opnieuw uitvoeren. Het ongewijzigde gereedschap en de kubus blijven waar toepasselijk dezelfde objecten.

Terugdraaien moet de derde publicatie herstellen en opnieuw uitvoeren de vierde. Beide krijgen een nieuw revisienummer. Een daaropvolgende opdracht met een niet-bestaand doel moet weigeren en de laatste revisie behouden. De toets controleert document, momentopname en vorm- en poortdigests van bronnen en uitkomsten. De in het verslag getelde aanvullende reeks omvat per pool vier publicaties met in totaal twaalf lichamen, één weigering, één paar terugdraaien en opnieuw uitvoeren en een heropening van de drie opgeslagen verwijzingen.

## Afbakening en reproductie

Alle numerieke controles hebben een absolute tolerantie van 10⁻⁷ in de aangegeven eenheden. Voor selecties, beslissingen, aantallen, identiteit en herkomst is de vergelijking exact. Incrementele en volledige vorm- en poortdigests moeten binnen een platform gelijk zijn. Tussen platforms vergelijkt de toets ook de topologische tellingen, herkomst zonder numerieke getuigen en geometrische metingen. Eventuele verschillen in vorm- en poortbytes worden apart vermeld. De negatieve controles wijzigen kopieën van de echte gegevens. De proef gaat over de beschreven bronnen en bewerkingsketen en stelt geen tijdseis voor samenvoegen.

Gebruik vanaf de hoofdmap een schone Git-versie, de gebouwde waarnemer, de bijbehorende werker en een nieuw uitvoerpad. De gewone reeks gebruikt 1, 2, 4, 8, 8, 4, 2 en 1 werkers. Op CI kiest `--ci` bij opnemen en hertellen de kortere reeks met 1, 2, 2 en 1 werkers. Op Linux vervalt `.exe` en is `libTKernel.so` bereikbaar via `LD_LIBRARY_PATH` of `OCCT_LIB`.

```powershell
$check = 'contracts/featurelaag1/combine-doc/run.py'
$observer = 'product/target/release/examples/opus-combine-doc.exe'
python -B $check .cache/combine-doc-win.json --observer $observer
python -B $check .cache/combine-doc-win.json --replay
python -B $check .cache/combine-doc-win.json --replay --compare .cache/combine-doc-linux.json
```

Gebruik voor de platformvergelijking dezelfde bibliotheekvariant en voor de bibliotheekvergelijking hetzelfde platform. De rapportage van een vergelijking verschijnt als JSON op de standaarduitvoer.
