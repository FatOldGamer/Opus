# Loft met rechte verbindingslijnen

Dit contract toetst de [specificatie van stap 2](../../../docs/featurelaag-1.md#loft) en de [criteria voor stap 4](../../../bench/audit/criteria/m55-loft.md). De werker biedt `opus.loft` versie 1 aan met het doorsnedebeleid van [ADR-012](../../../docs/OPW2.md). De invoer bestaat uit 2 tot 32 tegen de klok in geordende veelhoeken in evenwijdige XY-vlakken met oplopende Z. Iedere veelhoek heeft hetzelfde aantal punten, tussen 3 en 256. De documenteigenaar heeft de beginpunten en koppelingen vóór de aanvraag vastgelegd. De werker verbindt punten in overeenkomstige kolommen.

## Geometrie

De 12 vormgevallen omvatten onder meer een driehoek, een holle veelhoek in L-vorm, een ander beginpunt, verschillende breedte- en hoogteschalen, een licht scheve mantel en een lichaam met twee tussenprofielen. Elke aanvraag controleert ook een onafhankelijk bewaard lichaam op een onveranderde B-rep.

| Geval | Verwachting |
|---|---|
| [Afgeknotte piramide](cases/frustum.json) | Beginoppervlakte 12 mm², eindoppervlakte 48 mm² en hoogte 9 mm geven 252 mm³. |
| [Verschoven einde](cases/shifted.json) | De verschuiving (8, −6) mm geeft dezelfde inhoud en een middenprofiel met zwaartepunt (4, −3, 4,5) mm en oppervlakte 27 mm². |
| [Verschillende schalen](cases/anisotropic.json) | De breedte neemt 50% toe en de hoogte neemt 50% af. Over 12 mm is de inhoud 132 mm³. |
| [Vier doorsneden](cases/four-sections.json) | De drie intervallen leveren samen 383 mm³. De twee tussenprofielen vormen acht verbindingsranden tussen de mantelvlakken, zonder interne afsluitvlakken. |

De 23 verwachte weigeringen betreffen onder meer een verkeerde eigenaar, versie of schema, een onverwachte ouder, profiel- en volgordefouten, instorting op halve hoogte of op één derde, en een gekruiste tussendoorsnede bij geldige eindprofielen. De werker moet `Invalid` teruggeven zonder topologie. Ook het opvragen van de vorm via het geweigerde aanvraagnummer moet mislukken.

## Onafhankelijke afleiding

Het [orakel](oracle.py) berekent de oppervlakten en zwaartepunten van de doorsneden uit de georiënteerde veelhoekformule. Iedere hoek beweegt lineair met de hoogte. Daardoor is de oppervlakte tussen twee profielen hoogstens kwadratisch en is het volume exact h × (A₀ + 4A½ + A₁) / 6. Het middenprofiel volgt in de toets uit de gemeten zwaartepunten van de rechte verbindingsranden van het volledige lichaam. Bij iedere overgang worden de randlengten, de ligging van de hoekpunten en het resulterende middenprofiel getoetst. Het betreft een reconstructie uit de randen, geen aparte doorsnijding van het lichaam.

Voor elk mantelvlak parameteriseert het orakel de bilineaire verbinding tussen de twee profielzijden. De norm van het kruisproduct van beide afgeleiden weegt oppervlakte en eerste momenten. Een Gauss-Legendre-regel met vier en een met acht punten per parameter moeten binnen 10⁻¹⁰ overeenkomen. Dit controleert de convergentie voor het scheve geval. Voor vlakke trapezia zijn de integranden hoogstens kwadratisch.

Bij m overgangen en n profielzijden verwacht de toets 2 + mn vlakken, (2m + 1)n randen en (m + 1)n hoekpunten. De proef toetst de eindnormalen, beide eindranden en de geordende mantelvlakken per bronsegment, de historie en de geometrie van de verbindingsranden en tussenprofielen. De absolute toleranties zijn 10⁻⁷ mm, mm² en mm³ en 10⁻¹⁰ voor normaalcomponenten. Codes, identiteit en aantallen zijn exact. Het verschoven geval krijgt zeven afzonderlijke foutinjecties op de gemeten inhoud, eindpositie, startnormaal, randkoppeling, mantel, middenpositie en historie. De geometrische afwijzingen in het orakel zijn specifiek voor deze invoeren. Ze dekken niet alle mogelijke vormen van zelfdoorsnijding.

## Herhalen

Gebruik de projectmap met de vereiste OCCT-bibliotheken beschikbaar. Een nieuwe opname verlangt een schone werkboom en een nieuw uitvoerpad. De laatste opdracht controleert de opgeslagen antwoorden zonder de werker.

```powershell
python -B contracts/featurelaag1/loft/oracle.py
python -B contracts/featurelaag1/loft/run.py product/target/release/opus-kernel-worker.exe --out .cache/loft-r1.json
python -B contracts/featurelaag1/loft/run.py --replay .cache/loft-r1.json
```
