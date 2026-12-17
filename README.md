# nve
Data om strømsituasjonen i Norge

## Strømpriser

`docs/prices.json` inneholder ukesnitt av day-ahead-områdepriser (EUR/MWh) for NO1–NO5,
hentet fra [ENTSO-E Transparency Platform](https://transparency.entsoe.eu/) av
`scripts/hent_priser.py`, sammen med tysk pris (DE-LU) som brukes i analysen. Workflowen *Oppdater strømpriser* kjører daglig og krever
repo-secreten `ENTSOE_TOKEN`. Kjør den manuelt med «full» avkrysset for å hente hele
historikken på nytt.

`docs/data.html` viser fylling, priser og hydrologi i tabell per område, med nedlasting til Excel og CSV.

`docs/utforsk.html` er et analyseverktøy (ECharts) med tidslinje, sesongvisning og sammenhengsdiagram
for fylling, priser, utvekslingsflyt og hydrologi. Utvekslingsflyten hentes av `scripts/hent_flyt.py` til
`docs/flows.json` i samme workflow som prisene.

## Hydrologi

`docs/hydrologi.json` inneholder ukeserier fra 1957 for hvert strømområde NO1–NO5: nedbør, temperatur,
snømengde (vannekvivalent), regn og snøsmelting, avrenning og vannmetning i jord. Tallene er arealsnitt
over landarealet i området, beregnet av NVE i seNorge-modellen på et 1 km-rutenett og hentet fra
[GridTimeSeries-API-et](https://api.nve.no/doc/gridtimeseries-data-gts/) (åpent, uten nøkkel) av
`scripts/hent_hydrologi.py`. For å skåne API-et brukes hver andre celle i begge retninger (2 km avstand).

Hvilke celler som hører til hvert område, står i `scripts/senorge_celler.json`. Den lages av
`scripts/lag_senorge_celler.py` fra NVEs kart over budområder og trenger bare kjøres på nytt hvis
områdegrensene endres. Celler langs kysten og nær riksgrensen er utelatt, fordi API-et ikke har data
for alle slike celler.

Workflowen *Oppdater hydrologi* kjører daglig og henter de siste åtte ukene på nytt. Kjør den manuelt
med «full» avkrysset for å hente hele historikken (tar et par timer).

Avrenning er det nærmeste målet på tilsig, men gjelder hele landarealet i området, ikke bare
nedbørfeltene til kraftverkene. Seriene egner seg derfor best til å sammenligne år og uker med hverandre.
Avrenningen kommer fra NVEs vannbalansemodell, som bruker korrigert nedbør. Den kan derfor bli større
enn nedbørserien (`rr`), som undervurderer nedbøren i fjellet. Én dag mangler hos NVE for de fleste
temaene (8. oktober 2026), og noen få døgn har ødelagte felt. Slike døgn hoppes over, og ukesummene
skaleres opp til sju dager.
