# Trading Intelligence V7 — autorisert plan, 2026-12-06

Bruk én integrert AI og uendret operativ V6.8 som referanse. Kun PAPER/SIM, ingen nye abonnementer, økt risiko, endret holdetid, nytt ordreunivers eller automatisk promotering. Bevar eksisterende ukeprogram og kontroller; dette er ikke en ny planlagt agentoppgave.

## Fem arbeidsområder og ferdigkriterier

1. **Empirisk Profit Engine V2.** PR 100 viser betingede TARGET/STOP/TIMEOUT-utfall og netto bidrag i eksisterende planrapport. Gjenstående: tidsriktig barrieredekning, korrekt estimert og faktisk friksjon, regime og horisont; senere dokumentert sammenligning med gammel motor. Ingen erstatning av operativ motor før uavhengig validering.
2. **Utvidet læring.** PR 99/100 arkiverer bredt USD-spotunivers, bevarer forfalte markeringer før nye datakall og verifiserer arkivpar. Gjenstående: dekning også for avviste aksjekandidater, manglende labels, faktisk kostnadsgrunnlag, relevante horisonter og journalbaserte sammenligninger. Nye V7-resultater er forskning; ikke påstå at alle symboler inngår i operativ V6.8-fit.
3. **Regimer og strategivalg.** PR 100 gjenbruker eksisterende regimelearner og fastpolicyer på core/utvidet observerbart utvalg; referanser BTC/kontant og samme tidsluker. Gjenstående: frosset sammenligning av alternative horisonter/strategier, robusthet, likviditet, usikkerhet og senere modellkvalitet. Ingen nye risikoparametre.
4. **Uavhengig evaluering.** V7-protokoll versjon adaptive-v7-regime-20261207: trening 7.–14. des UTC, validering 14.–21. des UTC, test 21.–28. des UTC. 30m utfall + 120s toleranse/embargo. Arkiver treningsmodell og digest immutabelt ved frys; utelat pre-freeze observasjoner. Ikke les senere utfallsperioder før de lukkes. Ikke bytt model eller terskler basert på holdout. Manglende dekning/forsinket frys er en begrensning, ikke grunn til å gjenopprette en kunstig test. Se faktisk kodeprotokoll for terskler; kriterier er foreløpig forskningsscreening, ikke bevis på avkastning.
5. **Kontrollert PAPER-aktivering.** PR 100 har ingen ordreautoritet. Hold V6.8 og risikovern uendret. Før eventuell aktivering: uavhengig gjennomgang, kostnader, faktisk megleravstemming, regression, restart, rollback, samme risikorammer og eksplisitt autorisasjon der nødvendig. Ingen tvungen handel.

## Milepæler
- PR 100 (main 73c5bdd): første avgrensede V7-forskningsmilepæl, 615 enhetstester, 12 nye, 7 premerge CI bestått. Tre main-arbeidsflyter bestått (10 totalt). Render bekrefter kjørende revisjon; første V7-rapport og fersk PAPER/SIM-status må verifiseres separat.
- Ved første ordinære ukeprogram-sluttrapport 13. desember: rapportér treningsdekning og delmilepæler, ikke påstå ferdig senere validering. Fortsett eksisterende morgen-/kveldskontroller med samme datakvalitets-, ordre-, regnskaps-, backup- og ressurskrav.
- Verifiser faktisk periodegrense, modellfrys og senere rapporter. Ingen lovnad om lønnsomhet eller bakgrunnsarbeid; resultat krever faktiske data og faktisk kontroll.

Kode og kilder: [ADAPTIVE_V7_EVIDENCE.md](https://github.com/aikongen2026/Trading-remote/blob/main/docs/ADAPTIVE_V7_EVIDENCE.md), [PR 100](https://github.com/aikongen2026/Trading-remote/pull/100), [Alpaca crypto fees](https://docs.alpaca.markets/us/docs/crypto-fees), [PAPER limitations](https://docs.alpaca.markets/us/docs/paper-trading), [time-series split](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html), [Deflated Sharpe Ratio](https://doi.org/10.2139/ssrn.2460551). Ikke publiser privat telemetri eller kontodata.
