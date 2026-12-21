# OPW2 · contract tussen eigenaar en kernelwerker

Documentversie 2.1, voor x86-64 little-endian. Versie 2.0 beschrijft de beschermde bouw van 17 december. Versie 2.1 voegt een verplichte startcontrole en uitbreidbare opdrachten toe aan dezelfde envelop. De producteigenaar beheert document, graaf, planning, versie, benoemde verwijzingen en publicatie. Eén lokaal kindproces beheert zijn eigen geometrie. Een uitvoerbaar programma mag in elke taal zijn geschreven. De leverancier levert het programma, de bibliotheken en het bijpassende profiel samen.

## Verbinding

De eigenaar start het programma zonder argumenten. Gebruik binaire stdin en stdout, log alleen op stderr, ook tijdens het starten. Eén verzoek tegelijk. Na ieder volledig antwoord flushen. Bij EOF sluit de werker. De eigenaar mag het kind beëindigen bij annulering of het verstrijken van de termijn. Een onvolledig antwoord publiceert niets. De eigenaar accepteert alleen meegeleverde, vertrouwde werkers.

Beide richtingen bestaan per verzoek uit precies drie frames. Een frame begint met de vier ASCII-bytes `OPW2` (hex 4f 50 57 32), gevolgd door de inhoudslengte als unsigned 64-bit little-endian, dan exact zoveel bytes. Ook lege velden hebben een frame. Het eerste frame is UTF-8 JSON tot en met 67.108.864 bytes. Elk ander frame mag tot en met 1.073.741.824 bytes bevatten. Weiger een verkeerde markering, overschrijding, onbekend antwoord, onjuist volgnummer of onvolledig frame. Geen BOM, compressie of afsluitende regeleinden. Gebruik IEEE-754 binary64, eindige getallen, verliesvrije conversie naar en uit decimale JSON en exacte gehele getallen voor ID's. Geen omzetting van 64-bit ID's via double. Alle maten zijn mm en graden tenzij aangegeven.

| Frame | Naar het kind | Naar de eigenaar |
|---|---|---|
| 1 | Aanvraagobject | Array `[seq,result]` |
| 2 | Binaire opname alleen bij Restore | B-rep bij Bytes of opname bij Snapshot(true) |
| 3 | Leeg | Topologie bij Shape of Plan1 |

Voorbeeld van een eerste geometrieopdracht, na de startcontrole.

```json
{"key":["OCCT/8.0.1","BRepTools.Write/default",4502148214488346440],"seq":1,"parent":null,"other":null,"release":[],"task":{"Sweep":[[[0,0],[4,0],[4,3],[0,3]],2,false]}}
```

Het verwachte eerste antwoordframe is `[1,{"Shape":false}]`. Het tweede is leeg. Het derde bevat de hieronder beschreven gegevens. Het volume is 24 mm³, met zes vlakken, twaalf randen, één solid en nul gaten.

- `key` is de exacte namespace van de geometrie, schrijver en de bits van de tolerantie als unsigned getal. Het getoonde OCCT-profiel gebruikt 10⁻⁷ mm. Een ander bewijsprofiel vergt een expliciet bijpassende eigenaar. Verander de naam van een schrijver nooit om een digest te laten passen.
- `seq` is een positief, uniek verzoeknummer. Na Shape is het ook de onveranderlijke lokale vorm-ID. Bij herstel van een ontbrekende voorganger gebruikt de eigenaar dezelfde ID opnieuw voor dezelfde vorm. Nul is gereserveerd voor de startcontrole.
- `release` bevat oude vorm-ID's die vóór uitvoering mogen verdwijnen. Onbekende vrijgaven zijn onschadelijk. Laat overige vormen intact, inclusief vormen waarvan een nieuwe afstamt. Een werker mag geen levende vorm eenzijdig verdringen.
- `parent` verwijst naar de invoervorm of is null bij een wortel. `other` is de tweede ID bij Distinct, anders null. Een nummer heeft alleen betekenis in de afgesproken sessie. Nergens gaan native adressen over de verbinding.

## Startcontrole 2.1

Voor het eerste gebruik, ook na vervanging, stuurt de eigenaar een normale envelop met seq 0, lege release, null voor parent en other en task `"Describe"`. Beide binaire velden zijn leeg. Voorbeeld van antwoordframe 1 van het oorspronkelijke profiel, vóór toevoeging van de lichaamsspiegeling.

```json
[0,{"Catalogue":{"version":[2,1],"owner":"opus.occt","identity":["OCCT/8.0.1","BRepTools.Write/default",4502148214488346440],"operations":{"Box":1,"Sweep":1,"Prism":1,"Bisect":1,"Cut":1,"Finish":1,"Plane":1,"Witness":1,"Brep":1,"Validate":1,"Measure":1,"Snapshot":1,"Restore":1,"Properties":1,"Distinct":1},"extensions":[{"name":"opus.through-hole","version":1,"ports":{"diameter":"length","x":"length","y":"length"}}],"limits":[67108864,1073741824,4],"restrictions":["ordered-ccw-profile","one-parent","holes-xy-stock","witness-face-edge"],"plans":[1],"deltas":[1]}}]
```

De naam van de eigenaar is niet leeg. Bevestig exact versie en key. De limieten zijn respectievelijk de twee framelimieten en het toegestane aantal validatiedraden inclusief de aanroeper (1–4). De werker meldt per basisopdracht een positieve versie. De eigenaar kent versie 1. Een ontbrekende soort of onverenigbare versie is geen opdracht aan een andere werker. De huidige installatie heeft één uitvoerbaar profiel. Wisselen tussen kernels in dezelfde keten zou ook een gekwalificeerde overdracht van vorm en herkomst vereisen.

Een uitbreidingsnaam bestaat uit ten minste twee door punten gescheiden ASCII-segmenten met letters, cijfers, `_` en `-`. Een poortnaam is één segment. Versie is een positief geheel getal van 32 bits. Iedere naam wordt éénmaal geregistreerd, met één eigenaar. Alle benoemde invoeren moeten precies eenmaal en eindig aanwezig zijn. Toegestane eenheden zijn `length`, `angle` en `scalar`. De aanroep bindt eigenaar, volledige descriptor en waarden. Na verlies van een werker moet het nieuwe aanbod dezelfde binding accepteren. Profiel 1 ondersteunt voor uitbreidingen één ouderlichaam zonder randanker en een Shape-antwoord met historie. De ingebouwde invoervormen behouden hun bestaande schrijfwijze.

## Opdrachten en antwoorden

Een taak zonder argumenten is een JSON-string. Anders is het een object met precies één sleutel. Eén argument is de waarde zelf, meerdere vormen een array in de volgorde hieronder. Antwoorden volgen dezelfde regel. Geen invoer kiest automatisch een kleinere maat of een andere bewerking.

| Taak | Waarde en betekenis | Resultaat |
|---|---|---|
| Box | `[dx,dy,dz]` met positieve lengtes vanaf de oorsprong | `"Bytes"`, geen lokale vorm |
| Sweep | `[p,h,r]` met p een tegen de klok in geordende XY-contour van minstens drie punten `[x,y]` zonder herhaald eindpunt. Positieve h is hoogte in +Z of bij r=true een hoek tot 360° rond +Y door de oorsprong | Shape |
| Prism | `[p,h,[ox,oy,oz,ux,uy,uz,vx,vy,vz]]`. Eenheidsvectoren u en v loodrecht binnen 10⁻¹⁰. Extrusie langs u × v | Shape |
| Bisect | Getal x, splits met vlak X=x, behoud beide delen | Shape |
| Cut | `[centra,diameter,diepte,lokaal]`. Centra zijn XY-paren op voorraad met bekende bovenzijde. Snij in −Z. Null is doorlopend. Diameter en eventuele diepte positief. Lokaal staat een bewezen equivalente lokale snede toe | Shape |
| Finish | `[maat,afschuinen,lid]`, positieve maat, true voor afschuinen, false voor afronden | Shape |
| Registered | `[owner,descriptor,waarden,lokaal]`, descriptor gelijk aan de registratie. De werker adverteert de uitbreidingen in de catalogus, inclusief de profielroute zonder ouder | Shape |
| Witness | Lijst leden in gewenste volgorde | `{"Witness":[[soort,maat,x,y,z],...]}`. Oppervlakte of lengte en zwaartepunt per vlak of rand |
| Plane | Eén vlaklid | `{"Plane":[[x,y,z],[nx,ny,nz]]}`. Punt en uitwendige eenheidsnormaal van het vlak in de solid |
| Properties | Geen | `{"Properties":P}` |
| Validate | Gereserveerd aantal draden, inclusief aanroeper | `{"Value":bool}` voor geldigheid |
| Measure | Als Validate | `{"Measured":[P,bool]}` |
| Brep | Geen | `"Bytes"`, volledige niet-lege uitvoer van de overeengekomen schrijver |
| Distinct | Geen. Vergelijk parent en other | `{"Value":true}` uitsluitend bij bewezen geometrisch verschil. False vereist vergelijking van exact bewijs |
| Snapshot | Geen. Maak een procesonafhankelijke opname van parent | `{"Snapshot":true}` bij exact herstel, anders `{"Snapshot":false}` met lege bytes |
| Restore | Geen. Lees de opname uit frame 2, zonder parent | Shape met dezelfde topologie en lokale vlag |

P is `{"volume":24.0,"faces":6,"edges":12,"solids":1,"holes":[]}` voor het voorbeeld. Tel unieke vlakken, randen en solids. Holes bevat de lexicografisch gesorteerde drietallen [x,y,straal] van naar binnen gekeerde cilindervlakken over de volledige omtrek (2π minus hoogstens 10⁻⁸), waarvan de absolute z-component van de as ten minste 1 − 10⁻¹² is. Een cilindervlak is hier een geometrisch kenmerk, geen bewerkings-ID.

`{"Shape":bool}` meldt of lokaal gesneden is. Een opname is privé voor één kernelprofiel. Een eigen werker mag Snapshot(false) gebruiken wanneer exacte transmissie ontbreekt. De eigenaar kan dan eerder geslaagde stappen reconstrueren. Bij een afwijkende topologie of snijroute weigert hij het resultaat. De gewone schrijverbytes, herkomst, selectie en referenties bepalen de gelijkheidspoort, ook als het bouwrecept het herstelpunt is.

## Topologie in frame 3

Versie 2 gebruikt volledige topologie. Byte 0 is 2 voor woorden van 16 bits little-endian of 0 voor 64-bit woorden op het huidige little-endian profiel. Alle woorden zijn unsigned en ongealigneerd. Gebruik de compacte vorm als alle woorden passen. De eigenaar vergelijkt de codering byte voor byte bij herstel. Er zijn geen opvulbytes. Verwerp afgeknotte lijsten, ongeldige indices, ontbrekende leden in een lijst en restbytes.

1. Eén woord N > 0, dan N soortcodes in lidvolgorde. Index 1 is het eerste lid. Codes 0–7 zijn compound, compsolid, solid, shell, face, wire, edge en vertex. Ieder lid heeft één index binnen dit resultaat. Een lidverwijzing is twee woorden [index,oriëntatie]. Codes 0–3 zijn vooruit, omgekeerd, intern en extern. Alleen [0,0] geeft een ontbrekend optioneel lid aan.
2. Eén woord S. Bij Sweep of Prism is S het aantal profielsegmenten plus één. Schrijf S paren van optionele lidverwijzingen voor begin en einde, eerst van het profielvlak en dan per segment in invoervolgorde. Schrijf vervolgens voor elk van de S−1 segmenten een lijst gegenereerde leden. Iedere lijst begint met het aantal, gevolgd door dat aantal lidverwijzingen. Bij S=0 ontbreken beide groepen.
3. Eén woord H, dan H historieregels in de lidvolgorde van de voorganger, bij een sweep van het invoerprofiel. Iedere regel bevat een woord verwijderd (0 of 1), een optioneel behouden lid, een lijst gewijzigde leden en een lijst gegenereerde leden. Sorteer lijsten op index en oriëntatie. Een behouden lid sluit wijzigingen elders niet uit. De eigenaar kent de duurzame identiteit toe.

## Deltaversie 1

Een eigenaar die in het aanbod `deltas:[1]` ziet mag in het aanvraagobject `delta_from` opnemen met de positieve vorm-ID van de directe ouder. Bij losse Cut, Registered, Finish en Bisect, met dezelfde ID als parent. Bij Restore van een opgeslagen afgeleid resultaat is parent null en duidt delta_from de oorspronkelijke basis aan. De opname bevat zelf alle voor reproductie benodigde gegevens. Een wortel, een oude eigenaar of een werker zonder gedeelde deltaversie gebruikt de bestaande volledige codering. Een aangekondigde delta moet een delta leveren met precies de juiste voorganger en andersom. Verwerp een fout zonder tweede geometrische poging. Bij herstel moet de opname of het opnieuw uitgevoerde recept exact dezelfde topologiebytes en lokale vlag geven.

Frame 3 begint met byte 0xD1 en de oorspronkelijke basis-ID als acht bytes little-endian. De volgende getallen zijn unsigned LEB128, kortst mogelijke codering van hoogstens vijf bytes per getal. N is het aantal leden van het resultaat en H het aantal leden van de voorganger, beide positief. Vervolgens komen H historieregels in de oorspronkelijke lidvolgorde vanaf 1. Een behouden lid erft het type van zijn bron. Positie en oriëntatie mogen veranderen. Het ontbreken van een behouden lid betekent op zichzelf geen bewezen verwijdering.

| Code | Betekenis |
|---|---|
| 0 en 1 | Geen behouden lid en lege lijsten, verwijderd is respectievelijk onwaar of waar |
| 2 | Volledige regel met verwijderd (0 of 1), optioneel behouden lid, gewijzigde lijst en gegenereerde lijst. Elk lid is 4 × doelindex plus oriëntatie. 0 markeert alleen een ontbrekend optioneel lid. Iedere lijst begint met de lengte |
| 3 | Terugafstand k (1 tot 12) en herhalingslengte r (minstens 4). Neem r keer de eenvoudige code k regels terug, opnieuw toegepast op de huidige bronindex. Overlap is toegestaan. Code 2 mag nooit worden herhaald |
| Vanaf 4 | Behouden lid zonder andere verandering. De laagste twee bits geven oriëntatie. Met z = (code − 4) gedeeld door 4, naar beneden afgerond, is de verschuiving bij even z gelijk aan z/2, bij oneven z gelijk aan −(z+1)/2 |

Vul de nog ontbrekende lidtypen aan in stijgende doelvolgorde. Een getal 8 × (aantal − 1) + soort beschrijft 1 tot 128 opeenvolgende ontbrekende typen van dezelfde soort. Stop zodra alle N typen bekend zijn. De verzender kiest bij eenvoudige codes de eerste passende terugafstand met minstens vier herhalingen, neemt de langste reeks op die afstand en begint na iedere volledige regel met een leeg zoekvenster. Verwerp verkeerde basis, onmogelijke aantallen, indices buiten 1 tot en met N, conflicterende typen, onvolledige lijsten en restbytes. De gereconstrueerde historie heeft dezelfde betekenis als bij de volledige vertegenwoordiging. De ontvanger behoudt de oorspronkelijke bewijsroute voor B-reps en namen.

## Foutgrens en compatibiliteit

`"Invalid"`, `"Failed"` en `"Allocation"` geven respectievelijk ongeldige maten, mislukte bewerking en allocatiefout aan met lege binaire velden. Geen Shape bij weigering. De eigenaar bewaakt schrijven, lezen en procesuitgang. Hij beëindigt een vastgelopen werker en wacht op afsluiting vóór vrijgave. Herstel en nieuwe taak delen de grens van 180 s. De gefaalde opdracht wordt nooit stilzwijgend opnieuw uitgevoerd. De vorige revisie blijft intact.

Een 2.0-client kan uitsluitend de oorspronkelijke taken gebruiken. Een 2.1-client weigert een 2.0-werker zonder startantwoord. Er is geen stil terugschakelen. Versie 2.1 gebruikt twee lijsten met positieve versienummers voor plannen en delta’s. Een niet-onderhandeld bericht wordt geweigerd. De huidige eigenaar kan plannen en delta’s van versie 1 gebruiken. Zonder gemeenschappelijke deltaversie zijn alleen losse bewerkingen met volledige topologie toegestaan.

De [conformiteitsproef](../contracts/worker_acceptance.py) gebruikt een afzonderlijke tijdelijke installatie met dezelfde client, de kandidaat als werkprogramma en de 67 bestaande opdrachten. Het afwijkingenregister verzacht de orakels niet.

## Planversie 1

Een eigenaar mag een plan versturen bij gemeenschappelijke `plans:[1]` en `deltas:[1]` en alleen als ook de afzonderlijke taken van versie 1 zijn aangeboden. Bij een vergelijking is tevens Distinct vereist. Zonder planondersteuning maakt de eigenaar vóór verzending afzonderlijke opdrachten. Er is geen tweede poging na een fout.

Het taakobject is `{"Plan1":[{"id":42,"against":12,"op":{"Cut":[[[8,7]],4,null,true]}},{"id":43,"against":13,"op":{"Bisect":6}}]}`. Er zijn één tot acht stappen met opeenvolgende, nieuwe positieve u64-ID's vanaf `seq`. De eerste invoer is de aanwezige `parent`, ook opgegeven in `delta_from`. Bij een nieuwe wortel zijn beide afwezig of null en begint het plan met een niet-roterende Sweep. In dat geval zijn er minstens twee stappen en geen vergelijkingen. Alle andere stappen zijn Cut of Bisect met hun gewone argumenten. De uitvoer van de vorige stap vormt de volgende invoer. `other` is null. De twee binaire invoervelden zijn leeg.

Per stap is `against` null of de aanwezige ID van de vorige revisie van precies deze stap. De werker voert dezelfde Distinct uit op het nieuwe en oude lichaam. Alleen een bewezen verschil laat de werker doorgaan. Ontbreekt het bewijs bij een gevraagde vergelijking, dan eindigt het antwoord met de zojuist uitgevoerde stap. De eigenaar beslist daarna over de exacte vergelijking en eventueel hergebruik. Zonder gevraagde vergelijking mag de werker doorgaan en is het veld `distinct` onwaar.

Bij succes is het resultaat `{"Plan1":[{"id":42,"against":12,"distinct":true,"local":true,"bytes":80},{"id":43,"against":13,"distinct":false,"local":false,"bytes":105}]}` met de werkelijke lengtes. Frame 2 blijft leeg, frame 3 bevat achtereenvolgens de opgegeven aantallen bytes. Alleen een nieuwe wortel heeft de volledige codering. Elke andere stap heeft een delta vanaf de directe voorganger. Valideer de hele volgorde, afbreekreden, vlaggen, lengtes, basis-ID's en topologie voordat de werker terug mag naar de pool. Elke vorm krijgt een afzonderlijk herstelrecept zonder vergelijkingsdoel.

De stapfout `{"PlanError":[43,"Failed"]}` noemt de mislukte ID en een van `Invalid`, `Failed` en `Allocation`. Beide binaire velden blijven leeg. De werker voegt geen gedeeltelijk resultaat toe. Een fout, tijdsoverschrijding of annulering breekt het plan af. De 180 seconden gelden voor het hele bericht. Het hoofdproces blijft eigenaar van alle beslissingen in de graaf en controleert annulering op elke graafstap en vóór publicatie.

## Uitvoering van ADR-012 in stap 4

De host kiest de route per soort en versie uit de bij de start ontvangen catalogus. Per installatie is één uitvoerbaar profiel actief. Een tweede leverancier kan een eigen profiel leveren met dezelfde bewijsidentiteit en de vereiste basisopdrachten. Er is geen overdracht tussen twee verschillende kernels in één keten. De eerste geaccepteerde catalogus bindt de volledige procespool tot afsluiting, ook de volgorde van de lijsten. Bij een ander aanbod na verlies weigert de eigenaar de vervanging. Een onbekende beperking vereist expliciete ondersteuning voordat de eigenaar dat profiel kan gebruiken.

De ingebouwde opdrachten van 2.1 behouden hun bestaande constructies in Rust en hun binaire protocol. Een toevoeging loopt via de open variant `Registered`. De werker registreert in één stap de unieke beschrijving en de uitvoerende functie. Hetzelfde register levert de catalogus en kiest de functie. De eigenaar bindt de poorten aan eenheden en waarden in het document. Een ontbrekende parameter, onbekende naam, verkeerde eenheid of conflicterende registratie blokkeert de aanroep. De beleidsregels `profile` en `sections` starten een lichaam. `binary` heeft een doel en één gereedschap. De overige registraties hebben één ouder. Een werkproces met `one-parent` wordt voor binaire bewerkingen overgeslagen als de registratie ontbreekt. De evaluator heeft geen lijst van uitbreidingsnamen.

### Weigeringen en procesgrens

Een dubbele naam in een poortenlijst, argumentenobject of versietabel is een protocolfout. Gebruik geen JSON-parser die de laatste waarde stilzwijgend kiest. Een aanroep met de verkeerde eigenaar, descriptor, versie of uitvoervorm wordt geweigerd. Vrijgaven bij Describe, nummer nul buiten Describe en overschrijven van een levende ID zonder voorafgaande vrijgave zijn ongeldig. Een uitgestelde vrijgave mag bij herstel worden meegestuurd. De eigenaar controleert per antwoord het type en de aanwezigheid van elk binair veld, ook bij fouten. Verkeerde frames mogen het proces niet terug in de pool brengen.

Het uitvoerbare voorbeeld in [opw2_examples.py](../contracts/opw2_examples.py) stuurt de drie frames rechtstreeks zonder Rust-client. De acceptatieproef in [worker_acceptance.py](../contracts/worker_acceptance.py) zet het gekozen programma, de adapter en de DLL's uit de opgegeven doelmap in een tijdelijke installatie. Plaats de bijbehorende bibliotheken in diezelfde map en zorg dat het overige runtimepad naar de juiste versie verwijst. De test vergelijkt alle 67 antwoorden met het vastgelegde profiel en controleert afzonderlijk of een foute inhoud wordt gevonden. Aanvaarding van het profiel zegt niet dat alle 67 functies al in Rust bestaan. De [grenscontrole](../bench/m52_boundary.py) controleert bekende native namen, imports en publieke uitvoer, inclusief tegenvoorbeelden. Zij is een statische controle op bronpatronen, geen formeel bewijs over alle mogelijke macro-expansies.

## Spiegeling van het volledige invoerlichaam

De catalogus van de meegeleverde werker voegt onderstaande descriptor toe aan `extensions`. Het oudste profiel kent alleen het doorgaande gat. Een nieuwe eigenaar kan dat profiel blijven gebruiken en wijst een ontbrekende bewerking vooraf af. Een oudere eigenaar die het nieuwe veld niet begrijpt weigert de catalogus bij het starten. Installeer werker en eigenaar als bij elkaar horende versies.

```json
{"name":"opus.mirror-body","version":1,"ports":{"x":"length","y":"length","z":"length","nx":"scalar","ny":"scalar","nz":"scalar","keep":"scalar"},"lineage":"replica"}
```

De opdracht heeft één bestaande `parent`, een lege `other` en de gebruikelijke drie frames. De vlag voor lokale booroptimalisatie in Registered heeft bij deze bewerking geen effect. Het veld `lineage` ontbreekt bij de bestaande doorgaande boring. De optionele waarde `replica` verklaart een één-op-éénrelatie per benoemd element. Een nieuwe implementatie mag dit beleid gebruiken zonder dat de evaluator de naam van de bewerking kent.

Het documentfragment hieronder spiegelt in het vlak X = 10 mm. Vervang 10 bijvoorbeeld door een lengteparameter om het vlak mee te laten bewegen met het ontwerp.

```json
{
  "id": "beeld",
  "kind": "opus.mirror-body",
  "operation_version": 1,
  "values": [["x",10],["y",0],["z",0],["nx",1],["ny",0],["nz",0],["keep",1]]
}
```

- Het punt op het vlak is in mm. De drie normaalcomponenten zijn dimensieloos. Het omkeren of gelijkmatig schalen van een niet-nul normaal verandert het vlak niet.
- Bij keep = 0 komt alleen het beeld terug. Per oorspronkelijk element is er één gewijzigde opvolger van dezelfde soort. De bestaande verwijzingen volgen die opvolger.
- Bij keep = 1 blijven bron en beeld zelfstandige lichamen binnen één compound. De historie vermeldt een behouden en een gegenereerd element van dezelfde soort. Volumes worden opgeteld, ook als de lichamen elkaar raken of overlappen. Dit is geen vereniging. Alle onderdelen van een samengesteld invoerlichaam worden samen gespiegeld.
- Selecteer een beeld met `RefId::derived("beeld", "bottom:A→B")` en leg het vast met `pin`. De sleutel bestaat uit `derived:`, de lengte in UTF-8-bytes van de bewerkings-ID, een dubbele punt, die ID, een dubbele punt en de bronnaam. De herkomst bevat ook de oorspronkelijke profielentiteiten, de eigenaar, bewerking, versie en de ID van de kopie. Bestaande onduidelijke verwijzingen blijven geblokkeerd. Bij herhaald verplaatsen worden samenvallende alternatieve namen voor hetzelfde element niet onbeperkt vermenigvuldigd.
- Bij een nulnormaal, een ongeldige behoudskeuze of een ontbrekende ouder meldt de werker Invalid. De documentlaag kan al eerder weigeren. Slechts een volledig aanvaard resultaat mag de vorige revisie vervangen. De bestaande XY-boorroute blijft beperkt tot haar oorspronkelijke Z-bereik. Een spiegelvlak dat dit bereik kan veranderen geeft daardoor geen toestemming voor een volgende XY-boring op basis van de oude hoogte.

De [zelfstandige contractproef](../contracts/featurelaag1/mirror/contract.md) meet de vormen en de herkomst rechtstreeks op het protocol. De [documentproeven](../product/cli/tests/mirror.rs) toetsen ook bewaren, heropenen en publicatie.

## Lineair patroon van het volledige invoerlichaam

De registratie geeft de eenheden en het beleid voor de herkomst van de elementen.

```json
{"name":"opus.linear-pattern","version":1,"ports":{"dx":"scalar","dy":"scalar","dz":"scalar","step":"length","count":"scalar"},"lineage":"pattern"}
```

Dit documentfragment herhaalt de bestaande invoer langs +X. De vier posities liggen op 0, 15, 30 en 45 mm ten opzichte van het origineel.

```json
{
  "id":"rij",
  "kind":"opus.linear-pattern",
  "operation_version":1,
  "values":[["dx",2],["dy",0],["dz",0],["step",15],["count",4]]
}
```

- De richting wordt genormaliseerd. Voor de omgekeerde richting verandert het teken van de vector. De verplaatsing van positie i is i maal de stap langs deze eenheidsvector, steeds gemeten vanaf de bron. De stap mag een lengte-expressie zijn. Het gehele aantal omvat de bron op positie 0. De huidige capaciteit is 2 t/m 1.024 posities. De werker begrenst daarnaast de ruwe topologie per resultaat op 32 MiB. Een te grote aanvraag faalt volledig.
- De werker bouwt één samengesteld resultaat met afzonderlijke plaatsingen van dezelfde geometrie. Een gedeeltelijke overlap is toegestaan en beide volumes tellen mee. Bij samengestelde invoer controleert de werker of een verplaatst deellichaam samenvalt met een al aanwezig deellichaam. Gelijke omhullingen alleen zijn onvoldoende bewijs. Bij een verplaatsing in Z vervalt de eerdere aanname van één XY-boorhoogte.
- Voor de voorvertoning kan de aanroeper vóór publicatie de exacte posities uitlezen uit de berekende revisie. De [documentproef](../product/cli/tests/linear.rs) toont dit ook voor een vervolgens geannuleerde aanvraag.
- Het beleid `pattern` vereist een dimensieloze poort `count`. De werker levert per invoerelement het behouden element en precies count − 1 gegenereerde elementen in positievolgorde. De bronpoort bewaart de volledige lijst. Elke kopiepoort noemt alleen haar eigen beeld. `RefId::pattern("rij", 2, "bottom:A→B")` kiest de derde positie. De algemene sleutel bestaat uit `pattern:`, de lengte in UTF-8-bytes van de bewerkings-ID, die ID, de positie en de bronnaam, gescheiden door dubbele punten. Het bewaarde herkomstpad bevat bij elke patroonstap het veld `position`. Wijziging van de stap wijzigt de identiteit niet. Een verdwenen positie is `Missing`.
- Ongeldige aantallen, nulrichting en ontbrekende bron geven `Invalid`. Een samenvallende kopie, een stap van ten hoogste 10⁻⁷ mm of een numeriek onuitvoerbare translatie geeft bijvoorbeeld `{"CopyFailed":2}` bij een probleem op positie 2. Bij een ongeldige stap is de eerste kopie op positie 1 al geblokkeerd. Beide binaire velden blijven leeg. De eigenaar accepteert deze fout alleen bij het beleid `pattern` voor een index vanaf 1 en kleiner dan count. De diagnose in de kern is `feature.pattern.copy_failed position=2`. Er volgt geen gedeeltelijk resultaat. De werker weigert ook een positie als de coördinaatgrootte maal de machinenauwkeurigheid van een double boven 10⁻⁷ mm komt.

De eerste uitvoering gebruikt de gewone geregistreerde opdracht met één ouder. Plan v1 blijft beperkt tot zijn bestaande bewerkingen. De [contractproef](../contracts/featurelaag1/linear/contract.md) controleert de protocolantwoorden en de geometrie onafhankelijk.

## Cirkelvormig patroon van het volledige invoerlichaam

Dit documentfragment plaatst de bron op vier posities rond de Z-as door (−11, 1,5, −5) mm. Voor een doorboorde plaat ontstaan vier afzonderlijke doorboorde lichamen. Het herhalen van alleen de snede in één plaat valt buiten deze versie.

```json
{
  "id":"kring",
  "kind":"opus.circular-pattern",
  "operation_version":1,
  "values":[["x",-11],["y",1.5],["z",-5],["dx",0],["dy",0],["dz",1],["angle",90],["count",4]]
}
```

De richting wordt genormaliseerd. De staphoek in graden volgt de rechterhandregel en mag negatief of een hoekexpressie zijn. Positie 0 is de bron. Iedere positie i volgt rechtstreeks uit een rotatie van de bron over i maal de staphoek. De voorvertoning gebruikt de berekende revisie vóór publicatie. Voor een as die niet evenwijdig is aan Z vervalt de aanname van één XY-boorhoogte.

Dezelfde grenzen van 2 t/m 1.024 posities en 32 MiB ruwe topologie gelden als bij het lineaire patroon. Het registratiebeleid `pattern` bewaart de bron en de geordende beelden. Zo kiest `RefId::pattern("kring", 2, "bottom:A→B")` de derde positie, ook na een hoekwijziging. Gedeeltelijk overlappende lichamen blijven afzonderlijk. Een nulrichting is ongeldig. Een volledige of nulomwenteling als stap geeft `{"CopyFailed":1}`. Met een vijfde positie in dit voorbeeld geeft de werker `{"CopyFailed":4}`. Er volgt geen deelresultaat.

De [documentproef](../product/cli/tests/circular.rs) controleert onder meer opslaan en het afschuinen van één kopie. Het [analytische contract](../contracts/featurelaag1/circular/contract.md) toetst de geometrie en herkomst.

## Sweep langs een vlak pad

Deze [registratie](../product/kernel/src/remote/providers.rs) begint een lichaam. De oudere opdracht `Sweep` in het basisprotocol blijft voor extrusie en omwenteling beschikbaar. De twee opdrachten hebben verschillende invoer. De [sweepproef](../contracts/featurelaag1/sweep/contract.md) gebruikt uitsluitend de nieuwe registratie.

```json
{"name":"opus.sweep","version":1,"ports":{"xx":"scalar","xy":"scalar","xz":"scalar"},"lineage":"profile"}
```

Het generieke beleid `profile` vereist dat `parent`, `other` en `delta_from` ontbreken of null zijn. Naast alle numerieke poorten bevat het argumentobject precies twee gereserveerde velden. `profile` bevat de opgeloste XY-punten van de schets in mm, tegen de klok in en zonder herhaling van het beginpunt. `path` bevat een geordende lijst van ruimtelijke puntenreeksen, ook in mm. Iedere reeks beschrijft één lijn met begin en einde of één cirkelboog met begin, tussenpunt en einde. In het document komen de profielpunten en hun identiteit uit de bestaande schets. De coördinaten van het pad mogen lengte-expressies zijn. De werker ontvangt alleen de opgeloste waarden. De eigenaar bewaart de bron-ID’s.

### Voorbeeld in het onderdeel

Kies voor de schets de vier punten (−2, −1,5), (2, −1,5), (2, 1,5) en (−2, 1,5) mm. Met parameter R = 10 mm beschrijft deze opdracht een kwartcirkel om (10, 0, 0) mm. De raaklijn loopt van +Z naar +X. De doorsnede blijft 12 mm².

```json
{
  "id":"rail",
  "kind":"opus.sweep",
  "operation_version":1,
  "values":[["xx",1],["xy",0],["xz",0]],
  "path":[[[0,0,0],["R/5",0,"R*3/5"],["R",0,"R"]]]
}
```

- De baan begint bij de lokale oorsprong van de schets. X volgt uit normalisatie van de dimensieloze vector (xx, xy, xz), Y uit raaklijn kruis X. De raaklijn vormt de positieve Z-as van de doorsnede. De [werker](../product/kernel/occt-shim/path.hxx) verplaatst de doorsnede op een lijn en draait haar om de as van een boog zonder extra verdraaiing. Naast elkaar liggende delen gebruiken dezelfde sectieranden.
- Het pad is open en vlak in de ruimte. Het bevat 1 t/m 32 delen. Aansluitende punten moeten na oplossen exact gelijk zijn. De eenheidsraaklijnen mogen maximaal 10⁻¹⁰ uiteenlopen. Het inproduct van start-X en raaklijn na normalisatie mag in absolute waarde maximaal 10⁻¹⁰ zijn. De gesloten schets heeft één eenvoudige contour met 3 t/m 256 punten. De versie accepteert geen losse knikken, vrijevormkrommen, binnencontouren, gesloten banen of extra draaihoek.
- De begin- en eindvlakken heten `start` en `end`. De randen volgen bijvoorbeeld als `start:A→B` en `end:A→B`. De poort `swept:A→B` bevat alle bijbehorende mantelvlakken. Bij meerdere treffers blijft een selectie die één vlak vereist geblokkeerd. De eigenaar controleert aantal, soort en uniciteit van de koppelingen. Hij bewaart de registratie met eigenaar, naam en versie in de herkomst. Het beleid is een uitbreiding van de geregistreerde profielen in OPW2.1. Een oudere client die de nieuwe herkomst niet kan lezen moet de catalogus weigeren.
- Een onderbreking, nulrichting, knik, collineaire boog of vastgestelde zelfdoorsnijding geeft `Invalid` zonder vorm of topologie. De bestaande fout- en uitvalbewaking blijft actief voor fouten van de geometriekern. De [documentproef](../product/cli/tests/sweep.rs) controleert beide uiteinden vóór publicatie, de parametergeschiedenis, het heropenen met vastgelegde selecties en de afschuining van één eindrand.

## Loft met rechte verbindingslijnen

De [werker](../product/kernel/src/remote/providers.rs) registreert een tweede soort profielbron. De generieke descriptor voor geordende doorsneden gebruikt het beleid `sections`. De opdracht start een lichaam zonder ouder, tweede lichaam of delta. De documenteigenaar stuurt alleen de opgeloste waarden naar het bewaakte werkproces.

```json
{"name":"opus.loft","version":1,"ports":{},"lineage":"sections"}
```

Een document bevat bijvoorbeeld onderstaande bewerking. De lijst `profile` van het onderdeel bevat alle gebruikte punt-ID’s uit de opgeloste schets. Elke doorsnede selecteert een eigen geordende deelverzameling. Hetzelfde profiel mag op meer dan één hoogte voorkomen. De lengte-expressies van `origin` en de positieve dimensieloze `scale` bepalen (x₀ + kx, y₀ + ky, z₀) in mm.

```json
{
  "id":"skin","kind":"opus.loft","operation_version":1,"values":[],
  "sections":[
    {"id":"base","order":["A","B","C","D"],"start":"A",
     "origin":[0,0,0],"scale":1,"links":[]},
    {"id":"tip","order":["G","H","E","F"],"start":"E",
     "origin":["8 mm","-6 mm","9 mm"],"scale":2,
     "links":[["A","E"],["B","F"],["C","G"],["D","H"]]}
  ]
}
```

1. Iedere doorsnede heeft een eigen ID. Het veld `start` wijst de eerste hoek aan binnen de gerichte omloop. Een koppeling A naar E verbindt de segmenten die bij die punten beginnen. Elke volgende omloop moet een expliciete één-op-éénkoppeling met de vorige hebben die start en volgorde respecteert. De eigenaar weigert een onvolledige of tegenstrijdige keuze met `operation.invalid_descriptor section_correspondence`. Herstel de keuze in het document. De eigenaar kiest geen dichtstbijzijnd punt.
2. De [voorvertoning](../product/kernel/src/registry.rs) via `Invocation::connectors()` levert de paren XYZ-eindpunten in volgorde van overgang en profielpunt, vóór de geometrische opbouw. In OPW2 bevat het argumentobject één veld `sections`, een tabel met per rij de geordende XYZ-punten in mm. De koppelingen liggen daarmee vast per kolom. Lengten, eenheden en bronnen blijven in het document.
3. De [opbouw](../product/kernel/occt-shim/loft.hxx) vereist 2 tot 32 eenvoudige gesloten veelhoeken in evenwijdige XY-vlakken met oplopende Z. Elk profiel heeft hetzelfde aantal punten (3 tot 256), tegen de klok in gezien vanaf +Z, zonder herhaald eindpunt. Overeenkomende punten worden recht verbonden. Voor scheve zijden gebruikt de werker een bilineair oppervlak. Opeenvolgende mantelvlakken delen de grensrand zonder intern afsluitvlak. Vastgestelde degeneratie en zelfdoorsnijding geven `Invalid` zonder bruikbaar lichaam.
4. De namen `start`, `end`, `start:A→B`, `end:A→B` en `swept:A→B` gebruiken de eerste omloop als naamruimte. De laatste eindrand in dit voorbeeld bewaart de werkelijke bron `tip` met E en F. De mantel bewaart alle verbonden bronsegmenten. Wie alleen de laatste bron vervangt, maakt de opgeslagen verwijzing naar de eindrand ongeldig, zelfs als de B-rep gelijk blijft. Een meervoudige mantel is dubbelzinnig voor een enkelvoudige selectie. De [documentproef](../product/cli/tests/loft.rs) controleert dit naast opslag, vervolgwerk en publicatie.

## Uithollen

De [registratie](../product/kernel/src/remote/providers.rs) van `opus.shell` versie 1 door `opus.occt` vraagt één ouderlichaam en gebruikt `lineage: openings`. Het document bewaart per opening de vastgelegde bron. Hier is T een lengte en verwijst `block` naar de voorgaande extrusie.

```json
{
  "id":"F2","kind":"opus.shell","operation_version":1,
  "values":[["thickness","T"],["outward",0]],
  "open_faces":[{"name":"top","expected":{"feature":"block","operation":"extrude",
                 "role":"cap_top","entities":["A","B","C","D"]}}]
}
```

1. `Body::preview_openings` verdeelt de vlakken van deze specifieke bron in te verwijderen vlakken en te behouden huid. De aanroeper kan die vóór bevestiging tonen. Een losse naam, dubbele selectie, dubbelzinnige binding of gewijzigde herkomst blokkeert de bewerking. Alleen de vastgelegde selectie hoort in het document.
2. De werker krijgt in `openings` per vlak een paar van index en oriëntatie op de meegeleverde vorm. `thickness` is de gevraagde positieve lengte in mm en `outward` is 0 voor binnen of 1 voor buiten. De [kern](../product/kernel/occt-shim/hollow.hxx) werkt op een kopie en gebruikt scherpe aansluitingen. Versie 1 ondersteunt 1 tot 256 openingsvlakken en één constante dikte boven de OCCT-precisie. De werker eist één gesloten geldig resultaat en controleerbare huidrelaties. Een onoplosbare aansluiting leidt tot weigering. Er is geen tweede poging met een dunnere wand.
3. De [vlaktabel](../product/references/src/table.rs) onderscheidt de oorspronkelijke huid van de nieuwe wand. De geopende bovenzijde vervalt. De nieuwe rand van de opening krijgt die verwijzing niet. De offset van de bodem is bereikbaar via `RefId::derived("F2","bottom")`. De richting van een huidvlak volgt het resultaat, ook bij buitenwaarts uithollen. Voor nieuwe randen wordt geen blijvende naam toegekend.
4. Bij geometrische weigering ontvangt de aanroeper `feature.shell.refused`, de feature-ID en de parameters `open_faces`, `side` en `thickness_mm`. Lichaam en revisie horen bij de aanvraag. De [documenttest](../product/cli/tests/shell.rs) onderscheidt de weigering van een verouderde bron, annulering en verouderde publicatie. Werkerverlies houdt zijn eigen foutcode.

## Lossing

De [registratie](../product/kernel/src/remote/providers.rs) van `opus.draft` versie 1 door `opus.occt` vraagt één ouderlichaam en gebruikt `lineage: draft`. Het document geeft de te kantelen wanden in `faces` en precies één drager in `neutral_edge` of `neutral_plane`. De rand of het vlak moet met herkomst zijn vastgelegd, net als de wanden. Dit voorbeeld gebruikt parameter S = 4 deg en de extrusie `block`.

```json
{
  "id":"F2","kind":"opus.draft","operation_version":1,
  "values":[["angle","S/2"],["dx",0],["dy",0],["dz",1]],
  "faces":[{"name":"swept:A→B","expected":{"feature":"block","operation":"extrude",
           "role":"swept","entities":["A","B"]}}],
  "neutral_edge":{"name":"front_bottom","expected":{"feature":"block","operation":"extrude",
                  "role":"bottom","entities":["A","B"]}}
}
```

1. Het register vraagt `angle` als hoek in graden en de componenten `dx`, `dy`, `dz` van de trekrichting als scalairen. Na controle van de identiteit op de juiste ouder levert OPW2 `faces` als lijst van paren [index, oriëntatie] en `neutral` als één paar. De referenties en hun namen blijven bij de documenteigenaar. De uitvoer behoudt de bron van elk vlak en elke rand. Bij samenvoeging, splitsing, onbedoelde volgvlakken of verlies van een vaste referentie wordt geen nieuwe revisie gepubliceerd.
2. De werker normaliseert de niet-nulle trekrichting. De te kantelen wanden zijn vlak en lopen evenwijdig aan die richting. Gebruik een aangrenzende rechte rand loodrecht op de trekrichting of een loodrecht vlak dat met elke gekozen wand een rechte rand deelt. De neutrale doorsnede blijft bij de bewerking liggen. De werker behandelt de gekozen vlakken in bronvolgorde.
3. [Body::preview_draft](../product/kernel/src/lib.rs) levert de berekende proefvorm zonder publicatie. Voor een punt op een oorspronkelijke wand geeft `inward_at` de verplaatsing naar binnen in mm. Positief betekent materiaal wegnemen. De waarde is de getekende afstand in de trekrichting vanaf de neutrale doorsnede maal de tangens van de getekende hoek. Een negatief teken of omgekeerde richting keert de materiaalzijde om. `removal_direction` wijst vanaf de neutrale doorsnede naar de zijde van afname.
4. De [kern](../product/kernel/occt-shim/draft.hxx) ondersteunt één massief lichaam en 1 tot 256 verschillende geselecteerde vlakken. De absolute hoek moet groter zijn dan 0,0001 radiaal en kleiner dan 90°. Zo blijft een door OCCT overgeslagen kleine hoek herkenbaar als weigering. De richtingstoets gebruikt 10⁻¹⁰ op eenheidsvectoren. Verificatie omvat geldigheid, massa, doorsnijding, vaste hoekpunten, normaalrichtingen en een één-op-éénrelatie voor de topologie. De werker gebruikt de gevraagde hoek zonder correctie.
5. Bij weigering bevat `feature.draft.refused` de feature-ID en de parameters `faces`, `neutral_edge` of `neutral_plane`, `pull_direction`, `angle_deg` en `side`. De [documenttest](../product/cli/tests/draft.rs) controleert de [Nederlandse melding](featurelaag-1-weigeringen.json), bronfouten, correctie, annulering en behoud van de laatst gepubliceerde revisie. De controle op annulering omringt de eigenlijke OCCT-opbouw. Voor een vastgelopen aanroep blijft de werkerbewaking nodig.

## Offset

`opus.occt` registreert `opus.offset` versie 1 met afstammingsregel `offset` en twee verplichte poorten. De documenteigenaar bewaart de uitdrukking voor de getekende lengte `distance` en de expliciete keuze `round` (0 voor snijdende vlakken, 1 voor ronde overgangen). Zo kan een blok met parameter D = 2 mm aan de buitenkant 1 mm groeien.

```json
{"id":"F2","kind":"opus.offset","operation_version":1,
 "values":[["distance","D/2"],["round",1]]}
```

1. Het register controleert versie, eigenaar, schema en eenheden. De [werker](../product/kernel/occt-shim/offset.hxx) ontvangt de afstand in mm en de overgang als getal. Hij werkt op een kopie van één massief lichaam. Positief vergroot, negatief verkleint. De absolute afstand moet boven de lineaire OCCT-resolutie van 10⁻⁷ mm liggen. De werker past de gekozen methode eenmaal toe en controleert onder meer geslotenheid, geldigheid, snijding met zichzelf en de richting van de volumeverandering.
2. Een verplaatst vlak heeft één opvolger. Een scherp gebleven rand volgt de doorsnede van de twee verplaatste buurvlakken bij eenduidige herkomst. Bij een afronding verdwijnt de oude rand en genereert zij een overgangsvlak. Een hoekpunt kan eveneens een vlak genereren. De nieuwe raaklijnen erven de oude naam niet. Bij een binnenwaartse verplaatsing van een convex blok snijden de vlakken ook in de ronde stand. De opgeslagen stand blijft van toepassing wanneer de afstand later van teken wisselt.
3. [Body::preview_offset](../product/kernel/src/lib.rs) geeft de berekende vorm, afstand, keuze en de koppelingen tussen oude randen of punten en nieuwe overgangsvlakken terug zonder publicatie. Gebruik de lokale indices alleen bij dit vormpaar. Voor controle levert de optionele OPW2-vraag `Curvature([index,oriëntatie])` de getekende straal en de drie componenten van de cilinderas. De as van een bol wordt weergegeven als drie nullen. De straal is positief op een uitwendige mantel. Andere oppervlakken weigeren deze specifieke vraag. `Witness` levert voor een hoekpunt [7,0,x,y,z].
4. Bij mislukking, instorting of onzekere herkomst weigert de werker de bewerking. De documenteigenaar geeft [feature.offset.refused](featurelaag-1-weigeringen.json) met de oorspronkelijke maat, zijde en gekozen overgang. Er is geen tweede methode of automatische maatcorrectie. Verlies van het proces en annulering volgen de bestaande afzonderlijke routes.
5. De [analytische toets](../contracts/featurelaag1/offset/contract.md) bestrijkt blokken en driehoekige prisma’s. Vrije vormen, samengestelde lichamen en willekeurige veranderingen van topologie vallen buiten het aangetoonde bereik. Een afzonderlijke STEP-crashproef meet de procesbewaking en het behoud van de revisie.

## Werkvlak

Een werkvlak is een blijvende plaatsing in het document. Het geometrische resultaat is een assenstelsel. Het volume van het onderdeel blijft gelijk. De documenteigenaar `opus.document` registreert `opus.work-plane` versie 1 met een getekende afstand als lengte en de richtingkeuze als scalair. De [plaatsingsmodule](../product/features/src/placement.rs) leest de expressie met de huidige parameters en controleert het schema via het register. Alleen de bestaande vraag `Plane` voor de vastgelegde drager gaat naar de geometriewerker. Een afhankelijke schets kan via de bestaande vraag `Prism` een afzonderlijk proeflichaam vormen.

```json
{"kind":"registered","id":"wp","name":"opus.work-plane","version":1,
 "reference":{"name":"top","expected":{"feature":"block","operation":"extrude",
              "role":"cap_top","entities":["A","B","C","D"]}},
 "datum_mm":[2,3,7],"x_direction":[1,0,0],"distance":"-D/2","reverse":false}
```

Projecteer het opgegeven nulpunt op het vlak en verplaats de oorsprong langs de gekozen normaal. Projecteer de X-richting in het vlak, normaliseer en construeer de Y-as met de rechterhandregel. Omkeren van de normaal keert de Y-as en de positieve afstandsrichting om. De lokale schetsmaten blijven behouden. De plaatsing kan als `placed.support` in het bestaande onderdeelbestand worden opgeslagen. Bij heropening worden drager en afstand opnieuw bepaald. Zowel bij een verdwenen of vervangen bron als bij een gesplitste drager, een onjuiste eenheid of een onbepaalde X-richting stopt de afhankelijke opdracht.

## Gat op een gekozen vlak

De aanbieder `opus.occt` registreert `opus.face-hole` versie 1 met afstammingsregel `bores`. De opdracht omvat één massief ouderlichaam, een vastgelegde vlakverwijzing en 1 tot 256 middelpunten met unieke, blijvende ID's. Diameters, diepte en wereldcoördinaten zijn lengtes. De dimensieloze keuze `through` is 0 voor blind met positieve diepte of 1 voor doorlopend met diepte 0. De [documentroute](../product/features/src/lib.rs) bewaart de uitdrukkingen. Een voorbeeld gebruikt de voorwand van een extrusie.

```json
{"id":"bore","kind":"opus.face-hole","operation_version":1,
 "support":{"name":"swept:A→B","expected":{"feature":"block","operation":"extrude",
            "role":"swept","entities":["A","B"]}},
 "values":[["diameter","4 mm"],["depth","5 mm"],["through",0]],
 "centres":[{"id":"a","at":[12,0,9]},{"id":"b","at":[28,0,14]}]}
```

1. De documenteigenaar controleert de unieke herkomst en vervangt de selectie in het rekenbericht door één lokaal lidpaar. Alleen de numerieke coördinaten gaan mee in `centres`. De puntidentiteiten blijven bij het document. Een verdwenen, gesplitste of vervangen drager blokkeert de bewerking.
2. De [werker](../product/kernel/occt-shim/face_hole.hxx) toetst per punt de begrenzing en normaal op de georiënteerde drager. De intrede en uittrede begrenzen één materiaalinterval. De proef omvat volledig omsloten, gescheiden boringen op gladde dragers. De gereedschappen snijden samen in een kopie. Dezelfde berekende snijlijnen dienen om de daadwerkelijk weggenomen stukken te meten. Een ontbrekende wand, een aangetaste blinde bodem, een ongeldige snede of één fout punt weigert de hele opdracht met `feature.face-hole.refused`. Referentiefouten, annulering en procesverlies blijven aparte uitkomsten.
3. Het antwoord gebruikt de volledige topologie met ouderhistorie. Het eerste eindpaar is leeg. Per gereedschap volgt één paar van wand en optionele bodem, en één wandlijst met dezelfde wand. De [referentietabel](../product/references/src/table.rs) geeft elk lid de herkomst bewerking, middelpunt en rol. Gebruik `RefId::bore_wall` en `RefId::bore_floor` en leg de keuze vast met `pin`. Een doorlopend gat heeft geen bodem. Een identieke vorm kan na herordening uit de vorige revisie komen. Ook de asgegevens volgen daarom de oorspronkelijke leden van die vorm.
4. `BoreInfo(n)` geeft voor de onmiddellijk geboorde vorm n rijen met intrede, binnenwaartse eenheidsvector, einde op de as en weggenomen mm³. `Body::preview_bores` geeft de vorm en benoemde assen vóór publicatie. Het interne herstelbeeld met deze rijen draagt versie `0x4f505303`. De overige herstelbeelden behouden hun indeling. In het onderdeelbestand staan uitsluitend de opdracht en de gekozen verwijzingen. Het [contract](../contracts/featurelaag1/face-hole/contract.md) toetst de resultaten tegen de twee onafhankelijke berekeningen.

## Meerdere randen per opdracht

De registraties `opus.fillet` en `opus.chamfer` hebben versie 1, eigenaar `opus.occt`, afstamming `edges` en één ouder. Ze vullen de bestaande enkelvoudige `Finish` aan. De [documentproef](../product/cli/tests/multi_edge.rs) en het [analytische contract](../contracts/featurelaag1/multi-edge/contract.md) laten de twee routes voor randgroepen zien.

```json
{"id":"rand","kind":"opus.chamfer","operation_version":1,
 "edges":[
   {"name":"top:A→B","expected":{"feature":"block","operation":"extrude","role":"top","entities":["A","B"]}},
   {"name":"top:C→D","expected":{"feature":"block","operation":"extrude","role":"top","entities":["C","D"]}}
 ], "values":[["distance","2 mm"]]}
```

1. De documenteigenaar bewaart de gepinde randen en de expressies. Voor afronden is er één positieve lengte `radius`. Voor afschuinen is er een positieve lengte `distance` en desgewenst `second`. Bij weglaten van die tweede maat volgt zij de eerste, ook na een parameterwijziging. Bij ongelijke maten kiest de gebruiker per bronrand een aangrenzend vlak in `supports`. Op dat vlak geldt de eerste afstand. Afstanden langs een drager zijn geen loodrechte afstanden tussen vlakken.
2. De eigenaar breidt een bron uit tot alle bewezen fragmenten met dezelfde herkomst. Het rekenbericht bevat 1 tot 256 unieke lokale randparen in `edges`, evenveel paren in `supports` (allemaal [0,0] zonder dragers) en evenveel nulgebaseerde selectienummers in `groups`. Het eerste nummer is nul. Een volgend nummer is gelijk aan het vorige of één hoger. Een groep deelt één dragerkeuze. Deze versie bewerkt één doellichaam. Een gatrand of een toevallig nabije rand wordt nooit toegevoegd.
3. Eén OCCT-bouwer verwerkt alle fragmenten op een privé-kopie. Iedere bron moet per fragment één eigen nieuw overgangsvlak met twee aantoonbare aansluitranden opleveren. Ongevraagde tangentvoortplanting, een ontbrekende aansluiting, een niet aangrenzende drager of een ongeldige uitkomst blokkeert de opdracht. Bij ongelijke maten moeten alle randen op één doorlopende raaklijncontour expliciet dezelfde eerste drager aanwijzen.
4. `EdgeFailed(i)` wijst het onuitvoerbare fragment aan. De eigenaar zet de afgeplatte index terug naar `failed_edge` en een lokale fragmentindex in `feature.fillet.refused` of `feature.chamfer.refused`. Bij een collectieve fout blijft de selectie met de maten beschikbaar zonder een individuele oorzaak te verzinnen. `EdgeAmbiguous(i)` geeft een splitsing over lichamen aan. Een verouderde herkomst, annulering of procesverlies blijft een afzonderlijke fout. Geen ervan publiceert een gedeeltelijk resultaat.
5. Bij succes bevat het antwoord de ouderhistorie en een leeg eerste eindpaar. Per fragment volgt het paar aansluitranden en een wandlijst met het gegenereerde overgangsvlak. De eigenaar verifieert de koppeling met de generatiehistorie. `Body::preview_edges` geeft de vorm en de aansluitingen vóór publicatie. `RefId::transition` bewaart de identiteit via bewerking, bronrand en rol. Bij meerdere vlakken voor dezelfde bron kan een enkelvoudige vervolgreferentie geen willekeurig fragment kiezen. Lokale lidnummers worden nooit als blijvende selectie opgeslagen.

## Eén fragment van een profielrand

Een werker kan `EdgeVertices` versie 1 aanbieden. De vraag geeft voor elke gerichte lokale rand het paar lokale hoekpunten in dezelfde vorm. De indices hebben uitsluitend betekenis binnen dat antwoord. Ze bewijzen dat een randstuk en zijn aangrenzende profielrand een hoekpunt delen. Alleen bij precies één aantoonbare kandidaat kan de eigenaar een fragment via de bronrand en de naam van de profielhoek vastleggen. Bij ontbrekend of dubbel bewijs blijft een losse keuze geblokkeerd. Oudere werkers blijven de collectieve randgroep volgen. Fouten tijdens een aangeboden query worden doorgegeven.

De registratie `opus.remove-strip-x` versie 1 van `opus.occt` verwacht één ouderlichaam en twee lengten `left` en `right` in mm. De werker verwijdert de open strook tussen de twee x-vlakken over de volledige doorsnede. Hij aanvaardt alleen twee afzonderlijke geldige massieven aan weerszijden. De normale historie van de snede bepaalt de randafstamming. Een afwerking die beide massieven zou treffen vraagt om een keuze. Een expliciete fragmentkeuze beperkt die afwerking tot het gekozen lichaam.

## Meerdere doel- en gereedschapslichamen

De eigenaar [BodySet](../product/features/src/bodies.rs) verzamelt de afzonderlijke invoerlichamen en hun blijvende ID's. De documentopdracht `Combine` bewaart de doel- en gereedschapslijsten, de modus, `keep_tools` en de eventuele keuzen per deel. Elke ID mag maar één rol hebben. De invoervolgorde blijft bewaard. De rekenvolgorde is gesorteerd op ID. De vereniging van de gereedschappen wordt één keer opgebouwd voor de nog te berekenen doelen. Per doel betekent `union` toevoegen, `cut` materiaal afnemen en `common` de gemeenschappelijke inhoud behouden. Dit is geen doorsnede van alle gereedschappen onderling.

De nieuwe catalogus vermeldt `one-target-optional-tool`. De eerder beschreven vorm van de catalogus met `one-parent` blijft leesbaar. Versie 1 van `opus.combine` declareert `binary` en poort `mode` met een dimensieloze waarde 0, 1 of 2 in bovengenoemde volgorde. Alleen hier en bij `Distinct` is de tweede object-ID `other` verplicht. De twee binaire operanden moeten verschillend zijn en in hetzelfde werkproces leven. De eigenaar bewaart beide recepten en beschermt het doel tegen verdringing tijdens heropbouw van het gereedschap. De gewone lineaire geschiedenis blijft iteratief. De recursieve heropbouw weigert zodra 32 buitenste objecten beschermd zijn. De werker werkt op afzonderlijke kopieën en levert de topologiehistorie ten opzichte van het doel. De bewerking geeft geen doelnaam aan een nieuw gereedschapsvlak.

Versie 1 van `opus.select-solid` declareert `piece`. De eigenaar herleidt een gepind bronvlak tot één lokaal paar in `face`. Alleen het unieke massief met dat vlak mag onder de nieuwe lichaams-ID blijven. Een gesplitst doel zonder keuze, een ontbrekende bron, een vervallen splitsing of een dubbele keuze blokkeert de publicatie. Een gereedschap zonder resterende verwijzing kan pas na succes van de gehele opdracht uit de verzameling verdwijnen. Behouden gereedschappen en ongewijzigde overige lichamen blijven dezelfde objecten. De werkruimte publiceert de complete nieuwe verzameling atomair.

Een incrementele evaluatie mag per doel alleen dezelfde onveranderlijke doel- en gereedschapsobjecten en dezelfde opdracht hergebruiken. `MassBounds` versie 1 levert minimum, maximum en volumezwaartepunt als drie XYZ-drietallen in mm. De [contractproef](../contracts/featurelaag1/multi-body/contract.md) vergelijkt deze waarden met een analytische celopdeling.
