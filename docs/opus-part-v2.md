# Onderdeelbestand `opus.part.v2`

Een `.opus`-bestand bevat één parametrisch onderdeel in één SQLite-database.
De gegevens van het ontwerp blijven in een UTF-8-JSON-document staan.
De formaatversie geeft aan hoe het bestand wordt gelezen. Zij is onafhankelijk
van de revisie van het ontwerp en de gebruikte geometriekern.

## Tabellen en grenzen

De standaardwriter van M5.4 maakt dit schema in één transactie.

```sql
CREATE TABLE schema_version(
    component TEXT PRIMARY KEY NOT NULL,
    version INTEGER NOT NULL
);
INSERT INTO schema_version VALUES ('opus.part', 2);
CREATE TABLE part(
    format TEXT NOT NULL,
    payload BLOB NOT NULL,
    sha256 TEXT NOT NULL
);
```

Beide tabellen bevatten exact één rij. De volgorde van de kolommen is
onderdeel van het formaat. De enige ondersteunde component is `opus.part`.
De versie is het gehele getal `2`. Het veld `part.format` bevat de tekst
`opus.part.v2`. Een bestaande v1-lezer kan daardoor dezelfde kolommen
opvragen en het bestand herkennen als een onbekende versie. De Rust-lezer uit
M5.3 geeft daarbij `storage.format`.

Het veld `payload` bevat de JSON-bytes. `sha256` bevat de SHA-256 daarvan in
64 kleine hexadecimale tekens. De lezer berekent deze waarde over de opgeslagen
bytes vóór het decoderen. Een wijziging in witruimte of getalnotatie telt
dus mee voor deze controle. De hash dekt uitsluitend de payload. Hij garandeert
geen authenticiteit.

De lezer controleert het formaatkenmerk, de versie, de kolommen, de
opgeslagen waardetypen en het aantal rijen binnen één leestransactie.
Een onbekende tabel, extra kolom of ander zelf toegevoegd schemaobject
blokkeert de migratie. Interne SQLite-objecten zijn hiervan uitgezonderd.

## Documentinhoud

| JSON-veld | Betekenis |
|---|---|
| `title` | Titel als tekenreeks |
| `parameters` | Geordende lijst van paren met naam en waarde of expressie |
| `sketch` | Object met de lijsten `points`, `lines`, `circles` en `constraints` en eventuele uitbreidingen zoals `arcs` |
| `profile` | Geordende lijst van blijvende schetspunt-ID's |
| `features` | Geordende lijst van bewerkingen met de bijbehorende parameters en verwijzingen |

De lezer bewaart aanvullende velden van het document en de schets.
Punten, lijnen, cirkels, constraints en bewerkingen blijven JSON-objecten.
Hierdoor behouden vastgelegde verwijzingen hun naam en verwachte herkomst,
inclusief de schets-ID's. Het oplossen van een `RefId` en de beoordeling van
de geometrie gebeuren bij het modelleren. Het opslagdomein berekent daarbij
geen nieuwe identificaties. Bij opnieuw opslaan kunnen veldvolgorde en
getalnotatie veranderen. De expliciete migratie bewaart de oorspronkelijke
payload byte voor byte.

## Van v1 naar v2

Een v1-bestand bevat alleen `part(format TEXT, payload BLOB, sha256 TEXT)`
met één rij en kenmerk `opus.part.v1`. Alleen het formaatkenmerk veranderen
levert geen geldig v2-bestand op.

| Rust-aanroep | Effect |
|---|---|
| `opus_storage::load` | Opent een v1- of v2-bestand alleen-lezen, zonder conversie |
| `opus_storage::save` | Publiceert de opgegeven documentinhoud als v2 |
| `opus_storage::migrate` | Zet gevalideerde v1 op hetzelfde pad om naar v2 en geeft `true`. Bij geldige v2 blijft het bestand onaangeraakt en volgt `false` |
| `opus_storage::load_v1` | Controleert de oorspronkelijke v1-leesroute |
| `opus_storage::save_v1` | Expliciete export in het oude containerformaat. Oudere software kan nieuwe bewerkingen of uitbreidingen missen |

De migratie verifieert de bron en schrijft de oorspronkelijke payload in een
nieuw bestand in dezelfde map. De writer stelt SQLite in op
`synchronous=FULL`, commit beide tabellen en sluit de database. Na het laatste
annuleringspunt leest de migratie de bron opnieuw en vergelijkt versie en
payload. Pas daarna vervangt de writer het doel atomair. Een fout vóór de
vervanging laat het oorspronkelijke bestand staan. Een tussenliggende
geldige wijziging wordt behouden.

De toepassing moet schrijvers op hetzelfde pad coördineren. Een andere
schrijver kan tussen de laatste controle en de bestandsvervanging komen.
De test voor onderbreking simuleert een afgebroken publicatie na de
SQLite-commit. Hij doet geen uitspraak over stroomuitval of synchronisatie
van de mapvermelding. De test voor een volle schijf begrenst de ruimte
voor de tijdelijke database met `max_page_count`.

## Foutcodes

| Code | Betekenis |
|---|---|
| `storage.format` | Onbekend, onvolledig of tegenstrijdig schema, foutieve marker of verkeerd aantal rijen |
| `storage.checksum` | SHA-256 komt niet overeen met de opgeslagen payload |
| `storage.document` | De JSON kan niet als onderdeeldocument worden gedecodeerd |
| `storage.changed` | Een andere geldige versie of payload is tussen lezen en publiceren aangetroffen |
| `storage.full` | Onvoldoende opslagruimte of SQLite-paginalimiet bereikt |
| `storage.interrupted` | Onderbreking vóór publicatie |
| `storage.io` | Overige bestandssysteemfout |
| `storage.database` | Overige SQLite-fout, bijvoorbeeld een onleesbare database |

De [migratietests](../product/storage/tests/migration.rs) maken hun eigen
v1-bestand met SQL. De [opslagimplementatie](../product/storage/src/lib.rs)
heeft geen afhankelijkheid van OCCT of de modelleerlaag.

## Lichamen en samenvoegen

De normale leesroute gaat via `opus_storage::load`, `Part::steps` of `Part::fresh_steps`, `build` en de publicatie van de hele `History` in `Workspace`. De extra documentvelden gebruiken de bestaande opslag van v2. Een document zonder expliciete lichamen of lichaamskeuzes volgt de bestaande enkelvoudige route.

Dit is een volledig voorbeeld met een benoemde plaat en een gereedschap. De uitsparing loopt door de plaat. De maat van de plaat en de breedte van het gereedschap zijn onafhankelijk instelbaar.

```json
{
  "title": "Plaat met uitsparing",
  "parameters": [["W", "44 mm"], ["S", "4 mm"]],
  "profile": [],
  "sketch": {"points": [], "lines": [], "circles": [], "constraints": []},
  "bodies": [
    {"id": "plaat", "box": [0, 0, 0, "W", 30, 10]},
    {"id": "stempel", "box": [20, 10, -1, "20 mm + S", 20, 11]}
  ],
  "features": [
    {
      "kind": "opus.combine", "id": "uitsparing", "operation_version": 1,
      "command": {
        "id": "uitsparing", "targets": ["plaat"], "tools": ["stempel"],
        "mode": "cut", "keep_tools": true, "split": []
      }
    }
  ]
}
```

`box` bevat de kleinste en grootste XYZ-coördinaten in mm of als lengte-expressies. Ook een profielbewerking die zelf een lichaam maakt, zoals een extrusie, kan via `body_id` een nieuw lichaam benoemen. Een ID mag binnen dezelfde opbouw slechts eenmaal ontstaan. Een vervolgbewerking bij meerdere lichamen moet met `body_id` één levend doel kiezen. Een steunvlak of rand wordt op dat lichaam tegen de bewaarde herkomst getoetst.

Bij de binaire opdracht is `command.id` gelijk aan de feature-ID. Alleen `command.mode` bepaalt de keuze uit `union`, `cut` en `common`. Het veld `values` kan hier ontbreken of leeg zijn. De opdracht gebruikt de vereniging van de gereedschappen voor elk doel. Bij `keep_tools: false` vervallen de gereedschappen pas als de opdracht als geheel slaagt. Bij splitsing beschrijft ieder element van `split` het bronlichaam `target`, een nieuwe `id` en een eerder vastgelegd uniek bronvlak `face`. Bij twijfel blijft de laatste publicatie intact.

`History::body_set()` geeft de volledige verzameling na de laatste stap. Met `body_at(feature, body)` is een afzonderlijk tussenresultaat bereikbaar. `output()` geeft bij meer dan één lichaam geen impliciet gekozen resultaat. Het afzonderlijke proefmodel met losse parallelle zijtakken accepteert uitsluitend een enkelvoudige stam.

## Bestandsrechten en restbestanden

Opslaan en migreren schrijven eerst een afzonderlijke SQLite-database naast het doel. Een nieuw bestand krijgt de systeemstandaard van die map, op Unix met het actieve aanmaakmasker. Vervanging neemt op Unix de toegangsbits over. Op Windows bewaart ReplaceFile de bestaande toegangscontrolelijst. Als dit mislukt, meldt Opus een fout. De Unix-garantie omvat geen overdracht van eigenaar, uitgebreide ACL’s of andere bestandssysteemmetadata.

Bij een normale fout vóór publicatie ruimt Opus zijn tijdelijke bestand op. Na een processtop, stroomuitval of een mislukte opruiming kan een bestand met naam `.opus-*.tmp` achterblijven. Opus opent alleen het gekozen document. Het promoveert zulke restbestanden nooit automatisch en verwijdert ze ook niet bij een volgende start. Een ander proces kan er nog aan werken. Controleer eerst het gepubliceerde document en bewaar bij twijfel een kopie. Verwijder een restbestand alleen wanneer geen schrijver het meer gebruikt en herstel niet nodig is.

Windows kan de vervanging afwijzen met een deelconflict (32) of een fout bij het verwijderen van het oude bestand (1175). Opus doet in die twee gevallen maximaal drie extra pogingen, na 8, 24 en 64 ms. Vóór de eerste poging berekent Opus van beide bestanden de SHA-256. Bij elke herhaling moeten beide nog gewone bestanden met dezelfde inhoud zijn. Een gewijzigde inhoud leidt tot `storage.changed`, een onleesbaar bestand of blijvende fout tot een opslagfout. Er is geen tweede vervangingsmethode die de rechten negeert. De extra leesacties kosten tijd naar rato van de bestandsgrootte. De schrijver blijft verantwoordelijk voor exclusieve toegang tijdens de uiteindelijke vervanging.
