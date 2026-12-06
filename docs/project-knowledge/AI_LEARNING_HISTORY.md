# AI og læring

Behold integrert V6.8 og tidligere modellversjoner. Ikke bygg ny separat handelsmotor bare for å endre versjonsnavn. Nye forskningsberegninger må tilføre dokumentert verdi, ikke få automatisk ordreautoritet.

- Aktiv journal learning_v3.sqlite. Permanent research_archive.sqlite med observerte vinduer, kursrevisjoner, modell-/rapportversjoner. Tidligere RAM-historikk er delvis gjenopprettet fra frosne/oppgjorte loggpar; ikke oppdiktede utfall for uparrede hendelser.
- Kryptoutvalg: indekserte tidsbøtter, avgrensede rader, utfallsuavhengig seleksjon. Teknisk challenger er forskning.
- Arkivbasert regimeanalyse kan lese opptil 90 dager faktisk tilgjengelig historikk. Rapporter reell 14/30/60/90-dagers dekning. Dette betyr ikke at alle 90 dager er tilgjengelige eller at hele arkivet brukes direkte i V6.8-fit.
- Skill prospektive bid/ask-utfall, historiske kurslysscenarioer, modellestimater og meglerutført P/L. Historiske data er ikke nødvendigvis tidsriktige tilbud. Manglende data er ikke nullresultat.
- Adskilte tidsperioder med embargo, kalibrering, robusthet per dag, kostnader, drawdown, eksponering, usikkerhet og referanser. Behold negative og ufullstendige resultater. Ikke tving frem handler for å produsere treningsdata.
- Les [integrert forskningsreview](https://github.com/aikongen2026/Trading-remote/blob/main/docs/INTEGRATED_RESEARCH_REVIEW_20261205.md) og [kunnskapsreview](https://github.com/aikongen2026/Trading-remote/blob/main/docs/TRADING_KNOWLEDGE_AND_EVIDENCE.md). Eldre RAM-only/14-dagers beskrivelser kan være supersedert av PR 89–92. Verifiser aktuell kode.

- PR 96: integrert journalbasert 15/45-minutters og forsinket inngangsevaluering, empirisk TARGET/STOP/TIMEOUT i kronologiske kohorter, ukjent regime og utilstrekkelig dekning kan ikke godkjennes. Les [fast handelsmetode](TRADE_DECISION_METHOD.md) og [kodebeskrivelse](https://github.com/aikongen2026/Trading-remote/blob/main/docs/RECORDED_PLAN_PATH_EVIDENCE.md). Dette er historiske prisscenarioer, ikke et nytt aktivt modellfit eller en separat AI. Faktisk rapport/ny trening må kontrolleres. Ingen automatisk aktivering.

- PR 99: `crypto_universe_research.py` gjenbruker eksisterende `market_learning`-policyer i samme integrerte AI-system. Observasjoner og senere bid/ask-utfall ligger i separate append-only `crypto_universe_frozen`/`crypto_universe_settled`-poster i det eksisterende forskningsarkivet. Matchet core/utvidet sammenligning er deskriptiv, ikke modellfit eller uavhengig holdout. Kontroller faktisk dekning og kostnadsstress; ikke promoter automatisk.

- PR 100: `adaptive_v7.py` leser den samme append-only quote-historikken med integritetskontroll av frosne og oppgjorte poster. Gjenbruker `market_learning.learn` med vekt per tidsluke og eksplisitt utfallsdekning. Empirisk nettoestimat i `decision_plan_evidence.py` skiller TARGET/STOP/TIMEOUT. V7-rapportens faste 30m quote-scenario er ikke en barrieresannsynlighet, faktiske fills eller nytt operativt V6.8-fit. Holdout 21.–28. desember UTC er avskjermet inntil perioden er slutt. Ingen automatisk promotering.
