# Rekenbudget voor geometrievalidatie

De Rust-planner boekt eerst één slot per actieve taak in een groep. Een pool van één blijft dus serieel. Gebruik een pool van vier voor één onderdeel dat drie helpers mag lenen. Bij een groter aantal ingeplande taken dan de proceslimiet splitst de planner het werk in groepen met behoud van het oorspronkelijke volgnummer. Een taak mag geen barrière gebruiken die meer deelnemers verwacht dan er in één groep passen. Een geneste blokkerende aanvraag vanuit een geboekte taak geeft een fout.

```rust
let pool = opus_scheduler::Pool::<MyState>::new(4)?;
let results = pool.run(1, |_, local| Occt.measure(&local.body))?;
```

De limiet voor het proces is één keer bij het eerste gebruik bepaald. De host geeft het gereserveerde aantal slots door via `OPUS_COMPUTE_SLOTS`. De kern gebruikt maximaal de voor dit proces beschikbare paralleliteit. Bij een ongeldige waarde wordt de limiet één. Zonder externe toekenning geldt de door Rust gemelde beschikbare paralleliteit. Alle pools en rechtstreekse metingen in hetzelfde proces delen dit plafond. De rechtstreekse route van de contractadapter werkt ook zonder plannerpool.

## Gelijktijdige aanroepen

Expliciete taken uit `Pool::run` of `Budget::admit` delen één wachtrij in volgorde van aanmelding bij de procesvergrendeling. De huidige planner kent één voorrangsklasse. Een groep reserveert alle benodigde slots tegelijk. Een latere, kleine aanvraag wacht ook als ze nog zou passen. Helpers lenen alleen vrije ruimte als niemand wacht. Dit voorkomt uithongering van een brede aanvraag en kan tijdelijk slots ongebruikt laten.

Een kerneloproep op de ingeplande thread gebruikt diens bestaande reservering. Een losse `std::thread::spawn` neemt de threadlokale reservering van de ouder niet over. Zolang een ingeplande golf slots bezit, krijgt een rechtstreekse kerneloproep zonder reservering onmiddellijk `kernel.BudgetBusy`. Dit geldt ook voor een onafhankelijke externe thread, omdat de kern zijn ouder niet betrouwbaar kan vaststellen. Een snelle vergelijking die geen ongelijkheid kan aantonen levert dan conservatief `false`. De exacte route blijft foutgevoelig en geeft de fout door.

Gebruik de planner voor gelijktijdige hoofdtaken. Dien vanuit een ingeplande taak geen nieuwe blokkerende hoofdtaak in, ook niet via een losse kindthread. Zo'n aanvraag is een expliciete opdracht aan de coördinator om op capaciteit te wachten. De foutbeveiliging voor ongebonden kerneloproepen geldt niet voor het aanmaken van een nieuwe coördinator. Een native workerregistratie of een annuleringsvlag verleent nooit een rekenslot.

Voor een Rust-werkproces onder de bestaande machinebrede planner levert `product.scheduler.host_budget.budgeted_process` de koppeling. De coördinator levert zijn gedeelde ComputeBudget, het commando, het aantal gereserveerde slots en de geheugenraming. Hij vraagt de reservering aan vóór het starten van één worker en geeft deze na het einde terug. Bij annulering of een timeout beëindigt de host eerst die worker. De reservering is eigendom van de coördinator. Bij een fatale crash van de coördinator is er geen garantie voor het beëindigen van de worker. Zelfstandig gestarte processen zonder host delen alleen de slots binnen hun eigen proces. Dubbele reserveringen voor hetzelfde werk moeten worden vermeden.

```python
from product.scheduler.host_budget import budgeted_process

with budgeted_process(budget, command, 4, memory_bytes=estimated_bytes,
                      priority="interactive", timeout=5, run_timeout=180) as worker:
    status = worker.wait()
```

## Plaats van de begrenzing

- De aanroepende thread is inbegrepen. Tijdens de volledige B-rep-controle leent de kern hoogstens drie extra vrije slots. Het afhandelen van al ingeplande taken gaat voor. Bij wachtende taken of een vol budget worden geen helpers aangevraagd. Aanvragen voor extra threads blokkeren nooit.
- De helpers zijn vrij tijdens het bepalen van volume, vormeigenschappen, de conversie naar Rust en de serialisatie. De guard valt weg na de synchrone controle, ook bij annulering of een fout. De Rust-kern behoudt exclusief eigenaarschap van de vorm. OCCT sluit de parallelle taken af voor de aanroep terugkeert.
- De OCCT-pool wordt bij eerste gebruik met vier threads aangevraagd. Een bestaande pool wordt nooit aangepast. Bij een bredere pool houdt een tijdelijke `OSD_ThreadPool::Launcher` de overtollige helpers vast zonder ze te starten. Lukt die uitsluiting maar gedeeltelijk of is een andere backend actief, dan valideert de aanroep serieel. Het maximum is geen garantie dat OCCT daadwerkelijk alle threads inzet.
- In OCCT 8.0.1 gebruikt `BRepCheck_Analyzer::Perform` de globale pool en voert `OSD_Parallel::For` de lus met een expliciete bovengrens uit. Alleen de standaardwaarde voor het aantal te starten threads aanpassen begrenst deze lus niet. De begrenzingsproef moet bij kernelupgrades worden herhaald.
- Geometrische controle staat aan en de bestaande instelling voor exactheidscontrole blijft gelijk. Het annuleringsverzoek wordt voor en na de analyzer getoetst. De controle binnen OCCT is niet onderbreekbaar. De ongebudgetteerde C-interface `opus_measure` blijft serieel.

## Verificatie

Voer de Rust-tests uit met een en vier beschikbare slots. Gebruik de Windows-ontwikkelomgeving van de productbuild. De aparte meetbuild maakt een tijdelijke kopie, voegt het inlezen van de binaire testvormen en een klok rond de productaanroep toe en gebruikt de ongewijzigde productplanner. De bootstrap en A/A-controles zijn gedefinieerd in [de meetregels](../../bench/audit/criteria/validation-product.json).

```powershell
cargo test --manifest-path product/Cargo.toml --release --workspace --locked
python -B bench/test_host_budget.py -v
python -B bench/validation_build.py
python -B bench/validation_run.py .cache/validation-next
```
