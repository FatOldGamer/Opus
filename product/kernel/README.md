# Kerneladapter

Een implementatie van `Kernel` bepaalt via `type Body` zelf de representatie van de geometrie. `ReferenceBody` koppelt die representatie aan een bronbewerking en levert de benoemde uitvoerpoorten. De selectie voor een randbewerking is een `RefId`. De oorspronkelijke naam en de reeds vastgelegde herkomst worden samen gecontroleerd voordat de bewerking mag starten.

De bewerkingsketen `opus_features::build` en `build_checked` bewaart de lichamen in `History<K::Body>` op de aanroepende thread. Alleen de bewijslast voor hergebruik gaat naar de graaf. Hergebruik vereist een passende kernelidentiteit, schrijver, tolerantie, geometrie en herkomst. Het lichaam hoeft geen `Clone` of `Send` te implementeren.

De productieadapter `Occt` en de controleroute `FullOcct` gebruiken hetzelfde ondoorzichtige lichaam. De parallelle OCCT-uitvoering met transport tussen workers en de extrusie op een geplaatst profiel blijven adapterspecifiek. De [analytische testkernel](../features/tests/kernel_boundary.rs) toetst de geassocieerde typen, de gewone bewerkingsketen, incrementeel hergebruik en het blokkeren bij gewijzigde herkomst.
