# Reproductie van historische proeven

De meetharnassen staan onder hun oorspronkelijke fase- of auditnaam. Sommige historische opdrachten gebruiken vaste relatieve paden. Bouw voor functioneel naspelen een kopie in een **nieuw, leeg pad** met `python bench/materialize.py PAD`. Het script combineert de bevroren bron, de meetharnassen, auditteksten en lokaal aanwezige bewijsstukken volgens de oorspronkelijke paden. Voor formele timing gebruikt men de oorspronkelijke meetcommit.

De contractsuite draait rechtstreeks vanuit de nieuwe checkout. Haar deterministische correctheidstoetsen staan los van prestatieproeven en de Windows-specifieke CPU-, timer- en geheugenmetingen in deze map.
