# Schetsen

Een schets gebruikt lokale millimeters en hoeken in graden. De JSON-grens leest entiteiten met een blijvend ID en relaties als `[id, soort, verwijzingen, doel]`. In een sessie zet de solver deze om in een getypeerde `Constraint` met gebonden punten, segmenten, stralen en doelwaarden. Een boog heeft een middelpunt, begin- en eindpunt en draairichting. De eindpunten delen één straal. Een raakpunt of punt op een boog moet binnen de gerichte boog liggen.

## Uitvoering

De componenten worden per sessie vastgelegd. Een topologiewijziging maakt een nieuwe sessie. Een maatwijziging verhoogt alleen de versie van het lezende eiland. De graaf bewaart geaccepteerde oplossingen en publiceert een gewijzigde golf in haar geheel. Een mislukte sleepstap laat de vorige oplossing staan. Een losse sessie gebruikt het aanroepende slot. De onderdeelevaluator verdeelt onafhankelijke schetseilanden via dezelfde graaf op de gedeelde pool.

De Jacobiaan bevat alleen lokale kolommen. De solver schaalt de rijen, elimineert met kolompivot, voert terugsubstitutie uit en projecteert via de impliciete nulruimte. Een gedempte Newtonstap bewaart de gekozen raaklijnzijde. Bij bewegingsvrijheid kiest de solver de kleinste correctie en bij slepen een dalende cursorafstand. De projectie heeft een limiet van 256 iteraties. Er is geen garantie op geringe opvulling van de matrix voor alle grafen.

Conflicten krijgen identifiers per constraint. Een niet-lineaire tegenspraak kan worden aangetoond als lineaire vergelijkingen de betrokken variabelen al vastleggen. Zonder afdoende bewijs meldt een mislukte iteratie `not_converged`. De verzameling conflicten in de tests is geen representatieve steekproef van alle ontwerpfouten.

## Ruimtelijke plaatsing

`opus_features::placement::Support` beschrijft een vrij vlak of een via `Body::pin` vastgelegde vlakke zijde. De projectie van het gekozen wereldnulpunt en de opgegeven X-richting bepalen het lokale stelsel. Bij een onopgeloste verwijzing stopt de plaatsing vóór het oplossen. `Frame::project` projecteert de cursor naar het werkvlak, `Frame::world` brengt een oplossing terug naar 3D. `Support::solve` en `Profile::extrude` gebruiken de profielpunt-ID's in de opgegeven volgorde. De contour voor de extrusie blijft polygonaal. De bestaande XY-gatenroute is niet beschikbaar op deze vrij geplaatste extrusie.
