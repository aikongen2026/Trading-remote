# Åpne saker og ferdigkriterier

| Sak | Tidligere arbeid / rotårsaksspor | Ferdig når |
|---|---|---|
| Handelsaktivitet og lønnsomhet | PR 91/92/95/96 forbedrer utvalg, utfallsmerking, backtest, journalplaner og empirisk regimeanalyse. PR 96 krever målt dekning og kjent regime; første faktiske rapport, prospektiv validering og resultat må verifiseres. Produksjonsmodellens geometri-/kostnadsfilter er ikke erstattet av en uavhengig validert lønnsom modell. | Kronologisk sammenligning mot eksisterende strategi og referanse, netto etter friksjon, usikkerhet, reelle PAPER-utførelser og avstemming; ikke tvungen handel. |
| Ufullstendig regnskap | PR 88/93/95 skiller kryptogebyr, bruker arkivert eksakt ordre-ID, resultat per avstemt salg og typespesifikke aktivitetslesinger. | Korrekt beholdnings-/basisrekonstruksjon, short/long-FIFO der støttet, dokumentert gebyrtilknytning og megleravstemming. Ingen gjetting. |
| GDELT/USGS/Statistics Canada | Avgrenset kildebudsjett, retry og offisiell datert kontekst. | Faktisk vellykket innhenting, validert payload, tidsriktig proveniens og ferskhet; ellers synlig degradert. |
| SEC | Kontakt godkjent og konfigurert; første innhenting bekreftet. | Fortsatt vellykkede innhentinger uten betaling. |
| Journaldekning | PR 94 avdekker TIME_BUDGET og bevarer fullførte batcher. | Fullstendig definert utvalg innen ressursvern, eller tydelig dokumentert deldekning. |
| OneDrive | Kryptert eksport, prøvearkiv og offline kontroll finnes. | Faktisk tilbake-lesing, dekryptering med matchende nøkkel, manifest/SQLite-integritet og dokumenterte redaksjoner/utelatelser. Ingen sletting. |
| Kryptopanel og bredere kandidatdekning | PR 97 retter fast BTC/ETH-liste og 15-minuttersberegning; live paneldekning observert. PR 99 implementerer avgrenset USD-spotforskningsunivers, matchede fastpolicyer og prospektive bid/ask-scenarioer; ETF-katalog er undersøkt lesende. | Kjørende PR 99, katalogskanning og første avsluttede forskningsvindu bekreftet 2026-12-06. Full quote-/bardekning og uavhengig verifisering av arkivert oppgjør gjenstår. Deretter tilstrekkelig prospektivt grunnlag, kronologisk uavhengig kostnadsjustert validering og eksplisitt autorisasjon før eventuell ordreuniversendring. |
| Manuell stopdekning | PR 98 retter blanding av historiske og åpne ordre og klassifiserer usikker dekning konservativt. | Ny kjørende revisjon og runtime-rapportert stopdekning bekreftet 2026-12-06. Direkte innlogget visning og uavhengig megleravstemming gjenstår. Eierskap eller ordreautoritet endres ikke. |
| V7 empirisk forskning | PR 100/101 implementerer avgrenset forskning og foreløpig læring, ikke ny operativ lønnsomhetsmotor. | Faktisk V7-rapport, korrekt arkivpar/dekning, låst treningsfit, senere holdout-resultat og uavhengig kontroll av friksjon/barrierer/utførelse. Manglende data kan ikke godkjennes. |
| Historisk læringsbro | Eksisterende V6.8 leser læringsjournal, IEX-kursarkiv og kryptohistorikk. Meglerhistorikk er separat; V7-regimefit bruker kun verifiserte, kompatible quote-arkivpar. | Inventar og proveniens per datasett; avstem gamle signaler mot faktiske fills og gebyrer med eksakt identitet; ikke bruk manglende kostnad/basis som null. Kronologisk historisk replay og separat senere test. |
| Helhetskontroll | Morgen-/kveldskontroll. Direkte innlogget UI og full meglerregnskapstilgang kan mangle. | Verifiserte funksjonstester og rapport over faktisk sjekket/ikke sjekket. |

Ingen åpne saker gir tillatelse til å svekke risiko eller publisere private data. Oppdater kun etter dokumentert endring.

## Oppfølging etter PR 103–106 (2026-12-07)

| Problem | Nyeste dokumenterte tekniske status | Ferdigkriterium |
|---|---|---|
| Treningsminne | PR 103 published; new model training completed. Cache advice still not directly observed. | Successful later comparable training under sustained cache pressure with original reserves, stable trading latency and no OOM. |
| REST-overbelastning | PR 104 bounded flat-candidate reuse; PR 105 split provider quota scopes and transport counts. Discovery left API-budget pause before regular session. | Actual regular-session scan, fresh quotes and stable per-scope counts; unchanged execution protection. |
| Kildehelse | PR 106 tested official USGS fallback and precise UI source states; first deployed USGS read still degraded. | Verified official response/format and successful source read; retain GDELT backoff and Saxo denied status until provider entitlement/availability actually changes. |
| Ordreinngang | Entry validation and data/edge gates remain restrictive. No forced orders or automatic fallback. | Trace real qualifying candidate through all checks, verified PAPER broker response and fill if observed. Distinguish no opportunity from broken execution. |
| V7 | No repeat shadow pilot. Formal freeze/holdout unchanged, operational integration not approved by evidence. | Independent compatible net-payoff/target-stop-timeout evidence and all original risk/ownership/entry controls. |

See main docs TRAINING_CACHE_HEADROOM.md, FLAT_QUOTE_REST_REUSE.md, ALPACA_QUOTA_SCOPES.md, WORLD_SOURCE_DIAGNOSTICS.md.

- PR 107: separate SIP display context, current vs delayed vs historical, verified in the initial production refresh; ensure delayed context never enters execution, event-route gates or labels. Retain true as-of times. Treasury successful check and unchanged publication are not a failed feed. USGS/GDELT and Saxo denial still need actual provider resolution. Verify regular-session data and candidate-to-fill chain when the exchange is open. The owner has explicitly requested V7 PAPER takeover; the actual missing stock/crypto operational model paths and insufficient compatible validation are not solved by a UI flag.

- PR 108: separate stock/ETF recorded-plan evidence is implemented and running; first report returned WAIT_VALID_OBSERVATIONS. The bounded newest-ID journal can be dominated by premarket or out-of-universe observations; improve sampling of eligible older regular sessions without selecting on outcome, and validate recorded feed, actual horizon and historical coverage. No authority from this retrospective scenario report. Existing older archive provenance and actual broker fill/fee linkage remain unverified.

- PR 109: production stream origin and new audit/graph provenance fixed and deployed. Older bars and pre-existing snapshots are not retroactively certified. The existing mixed-series cache is not entirely reconstructed by this patch; a known full backfill restores audit eligibility. Continue examining regular-session data, evidence coverage and gated entry/exit integration; no weakening of the validated PAPER controls. Saxo chart 403 remains a provider-access blocker.

- PR 110: full-universe price and historical journal training and separate crypto exit cohort deployed; actual new training completed. Supplemental stock journal timed out, and a moving status timestamp caused fallback to configured symbols during training. PR 111 targets both defects. No change to independent V7 protocol, risk or promotion authority. Exact fill linkage and operational readiness still require verification.

- PR 111: corrected full-universe snapshot timing and bounded historical sampling; exact archived bot-tagged buy-fill anchor cohort implemented. Actual new fit/coverage must be checked in runtime. Existing historical exits and full realized net P/L are not automatically proven by the anchor. V7 operational entry/exit integration and compatible independent validation remain open. No extra order paths or risk changes.

- PR 111 runtime follow-up: fixed universe pinning and successful new persistent fit confirmed. The bounded journal probe did not eliminate the runtime deadline, and the stock-bar reader was also partial. The exact broker buy-fill anchor cohort completed, but entry/exit validation remains insufficient. Preserve earlier fits; implement resource-bounded complete sampling before claiming full history coverage. No risk gate or authority bypass.

- PR 112 runtime: complete planned stock history/journal sampling and persistent fit now verified. Existing entry gate moved from INCOMPLETE_SOURCE to INSUFFICIENT_VALIDATION. Bounded windows are sampled, not an exhaustive history scan. Continue separate compatible barrier/net-payoff and held-exit validation; no forced trades, relaxed filters or premature authority. Codex review requested on PR 112; actual response not yet verified.

- PR 113 merged: matched plan research fits and provenance capture, including corrections for both Codex trailing-stop replay findings. Historical records without exact protection context remain unknown. Verify runtime training, source coverage, model size/resource admission, independent evaluation and the operative decision adapter separately. No authority change or confirmed resumed trading from code review alone.
