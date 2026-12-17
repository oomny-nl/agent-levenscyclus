# Wat gebeurt er als de eigenaar van een agent vertrekt?

[Terug naar de demo](../README.nl.md) · [Opname · 64 s](agent-lifecycle.nl.mp4)

Lindevoort   /   Lokale test · samenvatting

| Stap | Gebeurtenis | Uitkomst | Detail |
| --- | --- | --- | --- |
| 1 | SCIM registreert de eigenaar en het team. | OK | `SCIM / eigenaar / team` |
| 2 | De agent mag pas lezen na bevestiging door de eigenaar. | OK | `eigenaar / agent` |
| 3 | OpenFGA weigert een dossier van een ander team. | OK | `OpenFGA / dossier` |
| 4 | Na de teamwissel sluiten oude dossiers. Bevestiging is opnieuw nodig. | OK | `SCIM / team` |
| 5 | Bij vertrek van de eigenaar stopt de volgende actie. | OK | `eigenaar uit dienst` |
| 6 | Verlopen rechten en gemiste beoordelingen stoppen de agents. | OK | `herbeoordeling / verloopdatum` |
| 7 | Het register vergelijkt de logketen met een afzonderlijk anker. | OK | `logboek / controlepunt` |
