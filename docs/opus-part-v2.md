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
