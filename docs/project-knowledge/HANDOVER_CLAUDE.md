# Tradingbot V7 — overlevering til Claude, 13.12.2026

**Eier vurderer overtakelsen før den aktiveres.** Claude skal overta utviklingsledelse og koordinering hvis eieren godkjenner etter egen tilgangskontroll. Ingen nye utviklingsoppgaver, merge, deploy, ordre, risikoendring, sletting, kostnad, credential transfer eller schedulerendring under overleveringen. Dette er offentlig dokumentasjon; private data leveres separat i HANDOVER_PRIVAT.md til eieren. Del 2: [AI, arkiv, verktøy, automatiseringer og tilgang](HANDOVER_CLAUDE_2.md).

Evidens: **VERIFISERT** = faktisk lest kode, dokumentasjon, CI eller tidsstemplet observasjon; **ANTATT** = hypotese/anbefaling; **UKJENT** = manglende bevis/ingen tilgang. Kontroll 13.12.2026, loggtider UTC med mindre annet angis. Utførte tester nedenfor er tidligere testresultater, ikke nye testkjøringer under handover. Ikke les kodebevis som runtime-bevis.

## 0. Korrigert status

VERIFISERT GitHub/Render 13.12:
- main 600edfbe9bf48f06c88af870b42b1397d0f435d2 (#159), live fra 03:03:21 UTC.
- project-knowledge før handover: cd7a52ebbb61464b37181a9fdef739027dbce805, nyere enn 8bc8a1c. #161 manglet i Claudes liste.
- Åpne PR-er: 161, 160, 146, 144, 132, 131, 57. #150, #152, #153, #159 er merget. Issue #151 fortsatt åpen.
- #150 resultatrekonsiliering/indikativ crypto: head c1e1dccbcfe915866aa471baa80127c9568f6a32, merge 2982e5bd. #152 Claude-integrasjon, videre #154/#156. #153 inventory/short-FIFO, head 2b0958855df75f686af48740da688e7314ac366e, merge 1e2ccb9c; tre opprinnelige Codex-funn ble reprodusert og rettet, 872 tester og åtte PR-workflows på endelig head.
- #159 head be7ef74fd6892adb1d924cf191cd50480f0271d2, 894 tester, fem PR-workflows, exact-head Codex uten funn. Deploy bekreftet; Microsoft-autorisasjon IKKE bekreftet. Oppstartslogg 03:03 viste rclone/Graph ikke tilkoblet.
- #161 har nå også fullført exact-head Codex review uten rapporterte funn. #160 mangler uavhengig review.
- V7-adapter 18:07 UTC: alle fire operative matched-plan kohorter INSUFFICIENT_EVIDENCE; activation_ready=false, order_authority=false, auto_promotion=false. Eksisterende strategi beholder autoritet.

**Les eksisterende dokumenter, særlig siste checkpoints:** [README](README.md), [PROJECT_RULES](PROJECT_RULES.md), [PROJECT_STATUS](PROJECT_STATUS.md), [KNOWN_ISSUES](KNOWN_ISSUES.md), [CHANGELOG](CHANGELOG.md), [AI_LEARNING_HISTORY](AI_LEARNING_HISTORY.md), [SYSTEM_ARCHITECTURE](SYSTEM_ARCHITECTURE.md), [RECOVERY_GUIDE](RECOVERY_GUIDE.md), [HISTORY_RECOVERY](HISTORY_RECOVERY.md), [TRADE_DECISION_METHOD](TRADE_DECISION_METHOD.md), [ADAPTIVE_V7_PLAN](ADAPTIVE_V7_PLAN.md), [WEEK_PLAN_20261206](WEEK_PLAN_20261206.md). Senere bekreftelser erstatter eldre pending-status. Dokumentasjonsbranch er aldri kode-/deploykilde.

## 1. Alle åpne PR-er og neste steg

VERIFISERT GitHub PR-metadata, eksakte head-workflows og tilgjengelige review-kommentarer 13.12. Siste kolonne er ANTATT anbefaling, ikke utført.

| PR / branch | Head | Status / utførte tester | Neste |
|---|---|---|---|
| [#160](https://github.com/aikongen2026/Trading-remote/pull/160) fix/encrypted-learning-archive-capacity-20261213 | ab9a4ccb16eee57bd036d24e299d72c8b075aff2 | Draft, mergeable, red a350351a, 899 tester inkl. 5 fokuserte, safety, 3 push + 5 PR-workflows bestått. Ingen review-kommentar. | Behold; uavhengig review, realistisk resource/restore-test. |
| [#161](https://github.com/aikongen2026/Trading-remote/pull/161) fix/v7-direct-net-payoff-20261213 | 8d74d1463f2bfd856510206352b42d928637e907 | Draft, mergeable. 5 lokale red/green rapportert; CI 899 tester, safety, 3 push + 4 PR-workflows. Codex 17:54:19 UTC completed, ingen rapporterte funn. | Behold; samlet modell-/CPU-/minnebudsjett, faktisk guarded fit, separat validering. |
| [#146](https://github.com/aikongen2026/Trading-remote/pull/146) research/v7-equal-capacity-rank-20261211 | c5396c23441785637f931936e131b0cc40e3fafa | Åpen, mergeable, tidligere 6 lokale/818 CI-tester, 3 push + 4 PR bestått. Codex miljømelding 11.12. | Offline helper; sammenlign med #145/main, re-review eller lukk først ved dokumentert duplikat. |
| [#144](https://github.com/aikongen2026/Trading-remote/pull/144) test/paper-trading-continuity-20261211 | 2d54b628225e2783bbc6410cc87b1b13c773d057 | Åpen, mergeable, 6 karakteriseringstester, to sett 3 push + 4 PR bestått, exact-head Codex uten funn. | #145 inkluderer kontinuitet; verifiser faktisk paritet før eventuell lukking. |
| [#132](https://github.com/aikongen2026/Trading-remote/pull/132) fix/long-period-report-budget | 1a7f2ef5eb7fcedb9145a055083eaef91bebac27 | Åpen, mergeable, 3 push + 7 PR bestått. Ingen review verifisert. 30d traff 780s rapportgrense. | Behold; revider mot main, test 30d bounded, ikke parallell heavy job. |
| [#131](https://github.com/aikongen2026/Trading-remote/pull/131) fix/encrypted-analysis-onedrive | bd1e499f38205cb6be24b3e684eeb675f44d510f | Åpen, mergeable, 3 push + 4 PR bestått. Ingen review verifisert. | Sammenlign #159 pairing-only, behold unik kode, ingen pruning eller ekstra backupkanal. |
| [#57](https://github.com/aikongen2026/Trading-remote/pull/57) chore/fister-agent-guidance-mx4w804i | 060b6f7a66279ff6dc977bbe8077dd92c4c00052 | Draft, ikke mergeable, 3 push + 4 PR bestått på gammel head; AGENTS.md mangler på main (404). | Ikke merge blindt; bevar unik veiledning, bruk dagens prosjektkunnskap. |

VERIFISERT #160: EVIDENCE_DATABASE_TOO_LARGE / ARCHIVE_RELAY_NOT_READY skyldtes at aktiv learning_v3.sqlite overskred rågrense 2 GiB. Separat fra OAuth. Patch 3 GiB rågrense bare for learning-medlem på verifisert expanded extended-profil; 2 GiB encrypted envelope/øvrige medlemsgrenser, legacy, session/memory/egress/retentionvern beholdes. Offline verifier samsvarende v2-grense. Fem regressjoner tester nedskalert roundtrip, legacy/ukjent profil, andre medlemmer, temp-disk og avvisning av for stort medlem. Ikke reell fler-GiB eksportbevis.

ANTATT ferdigkriterier #160: exact-head review, måle faktisk temp-mount og peak snapshot + disponibel kompakteringskopi + ZIP/envelope/verifier, RAM/cgroup, CPU/I/O, varighet, heartbeat, egress og abort/cleanup. Realistisk isolert test før ordinær godkjent publisering; deretter uavhengig remote byte-readback, autentisert dekryptering, manifest og full SQLite-integritet. Ingen automatisk sletting.

VERIFISERT #161: ai_payoff_research.py får bounded fast L2 ridge for direkte forventet netto-bp, samme tidligere treningsrader og senere holdout, normalisering, p/support/kostnadsstress, 4096 rader per del, maks 16 features, L2=.04. Tester ulik gevinst/tap ved lik p, holdout-uavhengighet, lav p/OOD, budsjett, ugyldig input. Ingen ekstra API/dependency/scheduler/order client. Privat retrospektiv prisreferansetest reduserte RMSE, men ingen kvalifiserte senere valg. Ikke validert handelslønnsomhet. ANTATT neste: kontroll av samlet model/CPU/RAM, serialisering og eksisterende guarded trainer før ordinær integrasjon. Ikke gi modellen ordreautoritet på CI alene.

VERIFISERT: påbegynt arbeid committed i #160/#161. Ingen kjent ucommittet kode fra siste økt. Andre agenters lokale kopier UKJENT (ingen tilgang). Ingen PR lukket eller merge/deploy i handover.

VERIFISERT avtaler, eierinstrukser og eksisterende plan: 04.–05.12 kryptert OneDrive/restore og mål om minst 100 MiB frigjort først etter verifisert recovery/bevaringsplan (ikke dokumentert oppnådd). 06.–12.12 ukeprogram, sluttrapport første ordinære kontroll fra 13.12 (ikke bekreftet levert). 07.12, 12.–13.12 eier vil ha integrert V7 full PAPER/SIM-styring, ikke permanent research; valideringskrav består. 13.12 Alpaca fra 2020 og alle private arkiver, delvis utført. Bruk eksisterende Claude Pro/Codex, ingen ekstra kostnad, ny Entra/Windows ikke standard. Siste instruks: overlever og stopp, eier vurderer Claude først. Ingen lønnsomhetsgaranti eller bekreftet ny tidsfrist.

VERIFISERT tidligere mislykket: se KNOWN_ISSUES/PROJECT_STATUS. Codex cloud-task/Deep Research ikke eksponert i vanlig chat; miljøfeil/kvote historisk, review fungerer på #161. Claude fullreview traff turn-grense; bounded batches #154/#156 virker, rapporttekst utilgjengelig. File-request upload-only; direkte OAuth uferdig. 30d timeout, multiårig crypto-verktøytimeout; tomme 2020 prøver ikke bevis på universelt fravær. Ikke gjenta samme metode blindt.

## 2. Produksjon Render

VERIFISERT service/deploy API 13.12: Trading-remote, Frankfurt, Docker web-service, 0.5c-512mb, én eksisterende persistent disk 10 GB /var/data, main autoDeploy=yes/commit, ikke suspendert, live 600edfbe. Eksisterende plan, faktisk faktura UKJENT. render.yaml på main er eldre Python-blueprint, navn tradingbot-remote, 1GB disk, healthCheckPath /healthz, SAXO_SIM_ENABLED=false. Faktisk Docker/10GB/aktiv SIM avviker; service API har tom healthCheckPath, kode har /healthz. Ikke reapply blueprint. notifyOnFail=default, mottaker og varslingsleveranse UKJENT. Private service-ID-er, målinger i vedlegg.

VERIFISERT 21 service-lokale env-navn, satt ifølge listing, ingen verdier hentet:
ALPACA_KEY, ALPACA_PAPER, ALPACA_SECRET, DASHBOARD_PASSWORD, GOOGLE_DRIVE_FOLDER, ONEDRIVE_EXPECTED_EMAIL, ONEDRIVE_FOLDER, ONEDRIVE_RCLONE_DRIVE_ID, ONEDRIVE_TENANT, RENDER_API_KEY, RENDER_BANDWIDTH_CAP_GB, SAXO_SIM_ACCESS_TOKEN, SAXO_SIM_APP_KEY, SAXO_SIM_APP_SECRET, SAXO_SIM_ENABLED, SEC_USER_AGENT, TRADINGBOT_ARCHIVE_RECOVERY_PUBLIC_KEY, TRADINGBOT_PAPER_AI_STOCK_PILOT, TRADINGBOT_PAPER_ONLY, TRADINGBOT_PAPER_STOCK_ENTRY_MODE, TRADINGBOT_STATE_DIR. Effektiv PAPER=true, stock feed=iex, SIM aktiv, pilot requested=true, entry mode legacy_paper_research fra runtime; faktiske env-strengverdier og andre env groups UKJENT. ALPACA_DATA_FEED ikke i denne listing; effektiv IEX er ikke bevis på satt env. Se privat vedlegg for blueprint-only liste.

VERIFISERT kode: resource_policy.py og [EXPANDED_STATE_CAPACITY](https://github.com/aikongen2026/Trading-remote/blob/main/docs/EXPANDED_STATE_CAPACITY.md): expanded internal cap 8192MiB, 512MiB reserve, legacy 850/96MiB; 16/24/96MiB gates, expanded mount verifisert. Blueprint 5GB bandwidth, WARN/SAVE/STRONG/HARD 60/75/85/95%, polling 900s; faktisk cap/usage må måles. 512MiB RAM, bounded cache, streaming og heavy-work lock. Permanent disk ikke temp-disk.

VERIFISERT kode/runtime: repo control.json trygg seed paused=true, armed=false. Persistent STATE_DIR/control.json og status.json autoritative; første boot .cloud_initialized/safe-start. Heartbeat 18:06 viste armert, ikke pauset, test=false, trend/auto. Full autentisert /api/control og effektive risikoverdier UKJENT. Ikke overskriv med seed.

ANTATT deploy-/rollback-rutine: eiergodkjent exact-head CI/review, state/schema-kompatibilitet, ingen heavy-job-kollisjon. Ordinær main-merge auto-deployer; verifiser live SHA/build_id/healthz, PAPER URL, SIM, heartbeat, controls, dataferskhet, ordrebeskyttelse, AI, RAM/disk/egress og faktisk funksjon. Ved regresjon autorisert Render rollback/revert etter state-kompatibilitet; ikke blind restore. Ingen restart/rollback testet nå.

### 30-dagers hendelsesoversikt

VERIFISERT at checkpoints dokumenteres i HISTORY_RECOVERY, CHANGELOG, KNOWN_ISSUES, PROJECT_STATUS. Render deploy-utvalg 7.–13.12, ikke komplett 14.11–13.12 logg. UKJENT alle nedetidsminutter, OOM/502 og varselhistorikk.
- 14.–19.11 Saxo-auth, OneDrive-evidence, manuell stopdekning; HISTORY_RECOVERY f7b67e7/f119596/23b4e72. Full restore uverifisert.
- 30.11–05.12 fresh quotes/WAIT_ENTRY_CONFIRMATION, FIFO, V6.8, eksport/minnevern, PR88–96. ZIP-i-RAM alene ikke bevist OOM-årsak.
- 06.–07.12 PR97–118 crypto-visning/univers, locked V7, data-proveniens, scoped quotas, strict paths; Saxo chart 403 og datamangler fortsatt. Actions-startup-feil uten jobs, årsak UKJENT.
- 08.12 PR127–130 rapport admission/indekser/streaming/progress; #129 backup deferral/schedule. 7d levert, 30d/remote uavklart. #133 research intake publisert.
- 09.–11.12 PR134–145 univers, IEX-stream, controls/UI, model size/exit provenance, cache advice. #145 main 1a3e564 live, senere fit fullført.
- 12.–13.12 #147/148 datareuse; #150 reconciliation/indicative; #152/154/156 bounded Claude; #153 usikker inventory/short; #155 balanced sampler, #157 fee-FIFO, #158 refresh, #159 pairing-only live. #160/#161 ikke deployet. Full net-ledger/restore/V7-validering uavklart.

## 3. Botstyring

VERIFISERT kode control_server.py/cloud_app.py/trading_bot.py/execution_guard.py/profit_engine.py. Dashboard privat vedlegg. Ruter /login,/logout,/healthz,/api/control GET/POST (same-origin),/api/status,/api/profit_trades,/api/export,/api/analysis/start|status,/api/evidence-backup/start|status,/api/evidence-backup,/onedrive/server-setup,/api/onedrive/status,/api/onedrive/pair,/api/google-drive/status,/api/market-discovery; øvrige chart/research registrerte ruter. Full innlogget UI/alle knapper UKJENT, ingen tilgang.

VERIFISERT kode: armed tillater inngang når alle gates passer; paused stopper nye innganger; kill setter armed=false,paused=true, separat reset før arming. Ikke anta likvidering/kansellering av beskyttelse. market auto/stocks/crypto, stock scalp/hype/trend/cross, crypto scalp/trend/cross, active/balanced, extended hours, AI/router/dynamic universe/sector confirmation/paper_edge_research. Test-buy/sell finnes, ikke tillatt. AEP preview/confirm særskilt eierstyrt PAPER-stop, ikke generell manuell-posisjonsadopsjon. Legacy PAPER research er eksplisitt stock-entry, ikke automatisk fallback. Krypto 24/7. Behold ownership, idempotency, fresh-data, ProfitEngine, session, execution_guard, dagstap og posisjonsgrenser.

VERIFISERT repo-seed, IKKE runtime: max stock 5, crypto 3, gruppe 2, dagstap 2%, max notional stock 5000/crypto 750 USD, risk equity .05%/.035%, max position equity 2%/.75%, stock qty 1, crypto base notional 100, stock TP/SL .4%/.3%, crypto 1%/.6%, max hold 1800/2700s; crypto spread 25bp, fee 25bp/side, min net edge 20bp. Core crypto BTC/ETH/SOL/XRP/DOGE/LINK/AVAX USD. Stock/ETF seed full liste i control.json, runtime univers/risk UKJENT. Ikke bruk defaults som mandat til endring. Private observerte posisjoner i vedlegg, full åpne ordrer/alder UKJENT.

ANTATT operatørrutine: eier/uttrykkelig autorisert operatør sjekker PAPER/SIM, broker/control, utfører nødvendig start/pause/kill/restart, verifiserer resultat og vedvarende state. Ingen mutasjon under handover. Daglig/ukentlig kontroll i del 2.

## 4. Meglere

VERIFISERT kode/startup: Alpaca PAPER https://paper-api.alpaca.markets REST v2, stock IEX, crypto US-feed. [ALPACA_QUOTA_SCOPES](https://github.com/aikongen2026/Trading-remote/blob/main/docs/ALPACA_QUOTA_SCOPES.md) dokumenterer Basic historic 200/min, 30 IEX stream symbols, separat Trading API 200/min; lokal cap <=175/min per scope. Dokumentert kontrakt, ikke garantert entitlement. Unknown origins ikke ekstra bucket. Ingen paid SIP. Delayed SIP ikke fresh execution. Connector markedsdata-only, ingen account/order/positions/activities. Ikke anta samme account.

VERIFISERT kode/runtime: Saxo SIM https://gateway.saxobank.com/sim/openapi; sim.logonvalidation.net authorize/token, LIVE blokkert. Refresh lock, rotert tokenpar atomisk privat saxo_sim_tokens.json, store før env-bootstrap, aldri bland gamle/nye. Ved ugyldig refresh/400/401/403: reauth i eksisterende SIM OAuth med registrert callback, eier godkjenner. Default poll120s/chart600s, 12MB/dag/250MB/mnd. RUNNING_SIM, connected, oauth_refresh_ready og token_persisted 18:06 UTC. Chart403 dokumentert datatilgangsproblem, ikke nødvendigvis kontoauth. Full chart/UI acceptance UKJENT.

VERIFISERT #150/#153/#157: eksakt ordre/activity-id, unknown/stale inventory, long/short provenance, FIFO gross, coin deductions/cash-only USD fees. Full netto allokering og alle rapporter uverifisert. broker_history 35d bounded backfill, lifetime UKJENT. Ingen gjetting av basis, fees eller 0-resultat.

[Fortsett til del 2](HANDOVER_CLAUDE_2.md).
