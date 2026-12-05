# Gjenbrukbar metode: forbedring av integrerte handelsbeslutninger

Les dette ved arbeid med signalkvalitet, gevinst/tap, inngang/avslutning, markedsregime eller avviste signaler. Suppler den installerte Alpaca research-skillemetoden og Superpowers systematisk feilsøking, test-først og verifisering. Dette er vedlikeholdt prosjektkunnskap, ikke en påstand om at ChatGPTs installerte Skills er endret. Les faktiske kilder og kode. Ikke lag ny modell eller nye ordreveier for å øke aktivitet.

## Fast fremgangsmåte

1. Finn faktisk main og kjørende deploy. Verifiser PAPER/SIM-endepunkt, konto-/ordrestatus, ferske strømmer, markedskalender, planlagte jobber, minne/disk og blokkeringer. Skill signalkandidater fra ordreforsøk, aksept og utførelser.
2. Spor geometri, kostnad, holdetid, spread, faktisk signal-/ordretid og avslutningsmekanisme. En retningssannsynlighet er ikke en kalibrert TARGET-før-STOP-sannsynlighet. Prognosehorisont må sammenholdes med faktisk tillatt hold. Ikke øk risiko eller endre risikogrenser.
3. Bruk eksisterende journal, permanent forskningsarkiv og samme integrerte V6.8. Bevar første valgte kandidat før utfall. Ikke erstatt manglende utfall med senere vinnere. Skille tidligere og senere bar-revisjoner, as-observed bid/ask, retrospektiv OHLCV og faktiske meglerfills.
4. Frys et lite, forhåndsdefinert variantsett. Sammenlign registrert TP/SL, fast 45m referanse, 15m og fem minutters bekreftelse på samme signalmulighet. Ikke påstå at fast 45m gjenskaper historisk runtime-konfigurasjon. Bruk bare fullførte minuttbarer før beslutningen, konservativ STOP-først ved tvetydig bar, adverse gap, og merk nullvolum ved inngang/barrier/timeout og manglende baner. Skip er kun null når en faktisk definert strategi avstår; ukjent er aldri null.
5. Registrer estimert friksjon fra journalen én gang, ekstra 25bp stress, kostnadsbasis og likviditet. Kontroller gjeldende Alpaca-dokumentasjon, små autoriserte markedsdatautvalg og faktisk meglergebyr når tilgjengelig. Ikke anta maker for limitordre eller at OHLCV er gjennomførbare priser.
6. Beregn empiriske TARGET/STOP/TIMEOUT-frekvenser og forventet netto i kjente regimer på tidligere data. Vekt tidsluker, ikke korrelerte symboler som uavhengige. Krev tilstrekkelig målt dekning og kalenderdager. Test senere perioder med embargo; rapporter felles utvalg, manglende data, Brier vs referanse, median/netto, kostnadsstress og usikkerhet. Flyttbare journalutvalg er deskriptive og ikke en uavhengig frosset prospektiv test.
7. Ingen automatisk aktivering. Foreslå eventuell operativ strategiendring først etter tilfredsstillende dokumentert sammenlignbar validering, uten risikofilterendring. Retting av rene kode-/dataproblemer kan gjennomføres innen tidligere autorisasjon. Bruk separate PR-er, verifiser test-først, CI, faktisk deploy og tidsstemplet ny rapport. Ikke tving frem testordre.
8. Ved hver kontroll, oppdater tekniske milepæler, databegrensninger og neste prioritet. Rapportér private driftsmålinger bare i autorisert kontekst, aldri i dette offentlige repoet. Ingen hemmeligheter, personopplysninger, P/L eller rå ordredata her. Dokumenter hvilke hjelpemidler faktisk ble brukt. Codex/subagenter kun dersom en reell autorisert kjøringsfunksjon er tilgjengelig; ikke påstå agentkjøring uten bevis.

## Kode-/driftsreferanser

- `profit_engine.py`, `trading_bot.py`, `decision_evidence.py`, `market_learning.py`, `crypto_archive_evidence.py`, `research_routes.py`, `trading_intelligence_v6.py`.
- `PAPER_DECISION_EVIDENCE`, `CRYPTO_ENTRY_AUDIT`, `INDEPENDENT_MARKET_STATUS`, `PAPER_ARCHIVE_EVIDENCE`, `PAPER_RECORDED_PLAN_PATHS` når implementasjonen er publisert og rapporten faktisk har kjørt.
- Les [ukeplanen](WEEK_PLAN_20261206.md), [kjente feil](KNOWN_ISSUES.md) og [faste krav](PROJECT_RULES.md). Ikke stol på en påstand om ferdig lønnsomhet uten nye, sammenlignbare bevis.
