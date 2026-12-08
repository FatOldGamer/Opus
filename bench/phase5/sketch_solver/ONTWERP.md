# Voorbereiding van de schetsolver

De schets blijft de bron van maatvoering en ontwerpintentie. De solver krijgt entiteiten met vaste identifiers, geometrie in millimeters en getypeerde constraints. Hij levert gewijzigde variabelen, vrijheidsgraden, residuen per constraint en diagnoses met dezelfde identifiers. Een constraint die alleen een maat toont krijgt geen rij in het stelsel. De editor bewaart de laatst geaccepteerde toestand van elke schets.

## Vergelijkingen en takkeuze

Behoud de betekenis van de bestaande punt-, lijn- en cirkelconstraints. Coördinaten en afstanden gebruiken millimeters. De publieke hoekparameter gebruikt graden en wordt intern eenmaal geconverteerd naar radialen. Genormaliseerde solve-toleranties sturen de numeriek. Bij acceptatie controleert een afzonderlijke geometrische evaluatie fysieke millimeters en radialen. Gebruik twee residuen voor samenvallen. Geef een nulsegment zonder bepaalde richting een expliciete diagnose bij richtingsconstraints.

De laatst geaccepteerde oplossing kiest bij gelijke mogelijkheden de oriëntatie, hoekvoortzetting en zijde bij tangentie. Veranker die keuze tijdens een edit. Bij rangverlies en meerdere plausibele oplossingen blijven de vorige referenties intact en ontvangt de editor een diagnose. Een doelmaat die een echte takwisseling vereist laat de gebruiker die keuze expliciet maken.

## Rekengang

1. Leg een afhankelijkheidsgraaf tussen constraints en variabelen aan. Bereken de onafhankelijke eilanden in vaste volgorde op identifier. Bij een maatwijziging hergebruiken ongewijzigde eilanden de vorige oplossing, rijstructuur en symbolische ontbinding.
2. Vorm per actief eiland de analytische Jacobiaan. Gebruik schaalbewuste pivoted QR voor rang en vrije richtingen. Gebruik een gedempte stap met terugzoeking voor niet-lineaire rijen. Herbereken de rang op de geaccepteerde oplossing. Gebruik SVD als diagnose voor bijna-singuliere kleine stelsels.
3. Vergelijk bij strijd de afzonderlijke residuen en rang van beperkte subsets. Geef een herhaalbare verdachte reeks constraint-identifiers en meld de limiet van het zoekbudget. Bewaar onderscheid tussen een redundante rij, structureel overbepaald stelsel, geometrisch conflict en budgetoverschrijding.
4. Hulpeilanden mogen per CPU-kern oplossen. Sorteer resultaten voor publicatie en geef elke taak de generatie van de gebruikersedit. Een conflict, fout, verlopen generatie of annulering laat de vorige geaccepteerde toestand staan. Een voorlopige dragstap krijgt een beperkt budget en schrijft pas na acceptatie naar de historie.

## Eerste vergelijkingsset

Elke fixture specificeert analytisch toetsbare eigenschappen naast verwachte rang of vrijheidsgraden. Oplossingen met nog vrije beweging worden getoetst op geometrische relaties en takkeuze. Vergelijk oorspronkelijke volgorde met omgekeerde entiteitsvolgorde, kleine startperturbatie en consistente schaling van lengtematen. Scheid structurele rang en lokale rang voor degeneratiegevallen.

Meet na F5.1 de huidige solver met 1, 10, 100 en 1000 eilanden, een verbonden rooster, slepen met opeenvolgende maatwijzigingen en een conflict met verschillende constraintsoorten. Leg tijd, herrekende eilanden, iteraties, restfout, rang, annulering en gepubliceerde generaties vast. Controleer ongewijzigde eilanden vóór een eventuele engine-wissel met dezelfde referentiefixtures. De toleranties in de fixture zijn orakelinstellingen voor deze voorbereiding.
