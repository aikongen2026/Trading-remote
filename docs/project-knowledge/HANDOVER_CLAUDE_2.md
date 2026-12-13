# Tradingbot V7 — overlevering del 2

13.12.2026, [del 1](HANDOVER_CLAUDE.md). Samme evidensmerking og offentlighetsgrenser. Private detaljer leveres direkte til eieren. Ingen nye utviklings-/driftsmutasjoner.

## 5. AI, data, læring

VERIFISERT kode og PROJECT_STATUS/AI_LEARNING_HISTORY/ADAPTIVE_V7_PLAN:
- V6.8 i trading_intelligence_v6.py, trading_ai_models_v6.json på persistent STATE_DIR, immutable eldre modellarkiv i research_archive. ai_training_worker guarded tick ca 5m, fit 6h, bounded cache advice og revision refresh. V7PolicyCoordinator gjenbruker eksisterende intelligence/profit engine/router/stock pilot; ingen ekstra trading engine.
- V6.8 decision_stock/crypto, exit_stock/crypto, pilot_stock, price_stock/crypto, target_stock/crypto. V7 matched-plan stock/crypto entry/exit og separate replay entry/exit-kohorter. adaptive_v7.py, v7_multistrategy.py, v7_plan_learning.py, v7_history_recovery.py, v7_historical_replay.py, ai_payoff_research.py.
- VERIFISERT Render: TRADING_AI_V6_TRAINING completed 14:36:06 UTC 13.12, modell asof 14:34:56, CURRENT 14:41. Adapter 18:07 CONNECTED_VALIDATION_REQUIRED, fire operative kohorter INSUFFICIENT_EVIDENCE, order_authority=false. Modell-ID-er/samples privat vedlegg. #161 ikke i runtime.
- Låst adaptive-v7-regime-20261207: train 7.–14.12 UTC, validation 14.–21.12, test 21.–28.12. 30m mark +120s toleranse/embargo, immutabelt train-only freeze/digest, ekskluder pre-freeze validation, ikke se senere resultater før perioden lukker. Minimums-/screeningkriterier i faktisk adaptive_v7.py og ADAPTIVE_V7_PLAN. Ingen kalender-/terskelendring etter resultater. Freeze og fremtidig holdout UKJENT, 13.12 fortsatt train. V6.8 stock pilot separat: <=24t modell, riktig schema/full source, min 30 valgte/5 dager, netto >25bp, positiv etter +25bp stress, Brier under baseline, p>=.60 og support. Legacy manuell policy ikke V7-promotering.
- Historiske testperioder som er sett er ikke urørte holdouts. Offentlig 2021–26 crypto novemberdeltest i AI_LEARNING_HISTORY: 5m bars, strenge positive-volume paths, skjev dekning, ingen robust edge. 2020 crypto-prøver tomme, større forespørsler timeout. IEX ETF dagsreferanse 2020–26 deltest, ikke full V7 intradag. Ny privat #161 sammenligning reference marks, ikke fills. Ingen tvungne handler.

VERIFISERT kodekart:
| Fil | Formål |
|---|---|
| learning_v3.sqlite | Beslutninger/utfall, market_learning/decision_evidence/decision_plan_evidence/outcome_marking, historiske felt/labels kan mangle |
| runtime_audit.sqlite | runtime_audit, bar/order/exit-proveniens, ownership, feed/revision |
| broker_history.sqlite | trade_events(id,ts,payload), orders(id,payload), activities(id,payload); bounded 35d |
| research_archive.sqlite | records og crypto_bars, hashes/modell-/rapporthistorikk |
| alpaca_edge_v49.sqlite | alpaca_v49, edge-data |
| market_discovery.sqlite | screener/katalog, ikke automatisk ordreunivers |
| trading_ai_models_v6.json, JSONL.gz, status/control | persistente modeller/immutable eldre snapshots og state |
Full aktiv DB-schema/coverage/lifetime: UKJENT (ingen direkte shell/DB-lesing i handover). Bruk eksakt code-schema og privat read-only PRAGMA ved overtakelse.

VERIFISERT siste analyse: crypto cost-adjusted edge/score/freshness blokkerer før ordre. Historisk profit_engine-blob identisk med tidligere tradingrevision, mindre planlagte moves nå; p-direction != TP-before-SL. Selv p-cap kan gi negativ EV. #161 netto-challenger forskningsforbedring, ikke demonstrert lønnsomhet. Tap/hold/exit, slippage/spread, coin-fees, cash-fees og actual fills må knyttes til eksakt provenance, ikke gjette. Private målinger i vedlegg. [TRADE_DECISION_METHOD](TRADE_DECISION_METHOD.md), [AI_LEARNING_HISTORY](AI_LEARNING_HISTORY.md), main docs/RECORDED_PLAN_PATH_EVIDENCE.md og V7_MULTISTRATEGY_RESEARCH.md.

## 6. OneDrive og recovery

VERIFISERT dokumentasjon: [RECOVERY_GUIDE](RECOVERY_GUIDE.md), [HISTORY_RECOVERY](HISTORY_RECOVERY.md), [AUTOMATIC_ENCRYPTED_ONEDRIVE_ARCHIVE](https://github.com/aikongen2026/Trading-remote/blob/main/docs/AUTOMATIC_ENCRYPTED_ONEDRIVE_ARCHIVE.md), main docs/ONEDRIVE_LOCAL_RECOVERY.md. OneDrive hovedarkiv for rapporter/historie/læring/prosjektminne/backup, aktiv SQLite forblir Render. Privat mappeinventar i vedlegg; ikke anta ønskede undermapper er opprettet.

VERIFISERT kode: eksisterende automatic-onedrive-archive.yml cron 01:37,03:37,05:37 UTC, timeout38m, 6h attempt cooldown/72h transfer interval, session/RAM/egress lock, repo/workflow/ref/runner-bundet kortlevd OIDC. Push probe er liten recovery fixture, ikke full backup. AES-256-GCM random key/nonce + RSA-3072 OAEP-SHA256 wrapping, header SHA256/GCM tag. Privat recovery PEM passphrase-beskyttet hos eier, dokumentert standard LOCALAPPDATA/Tradingbot/Recovery utenfor OneDrive; faktisk plass/tilgjengelighet UKJENT. Kun matching public PEM i Render. Ingen nye nøkler eller private key transfer.

VERIFISERT #159: pairing_only=True; binær og drive-konfig finnes, men oppstart 03:03 rclone_connected=false, graph_configured=false, graph_connected=false. Eksisterende /onedrive/server-setup forklarer delegated auth uten ny Entra-app:
```sh
rclone authorize "onedrive" --onedrive-access-scopes "Files.ReadWrite offline_access" --onedrive-disable-site-permission
```
Eier bruker godkjent miljø med rclone/browser, Microsoft-samtykke kun innen org-policy, hemmelig JSON og eksisterende dashboard-passord kun i beskyttet HTTPS bot-UI. Ingen chat, GitHub eller ny tenant-grant. Server skriver unik liten testfil og leser bytes tilbake før privat onedrive-rclone.conf; status /api/onedrive/status/onedrive_rclone_health.json. IT kan kreve samtykke; ikke omgå. Pairing starter ikke ekstra backup eller model import. File-request upload-only; SharePoint connector listing/read bekreftet, ingen write/overførbar auth. Direkte Render lese/skrive UKJENT.

VERIFISERT tidligere lokale evidence-ZIP manifest/SQLite-integritetskontroller og ciphertext-hash mot receipt. Redigerte sensitive felt gjør dokumentasjonskopi ikke eksakt produksjonsbackup. Full uavhengig remote download, autentisert dekryptering og manifest/SQLite-restore av faktisk kryptert arkiv IKKE verifisert. scripts/restore_encrypted_archive.py og archive_restore_verify.py; sjekk --help i aktuell kode, --probe kun fixture, offline isolated; ingen produksjonsrestore/sletting. #160 separat kapasitet.

VERIFISERT kode: GoogleDriveBackup fortsatt startes fra cloud_app.py, google_drive_rclone.py, google-drive-rclone.conf, 3600s interval, /api/google-drive/status. Faktisk connected/bruk/utfasing UKJENT; ingen direkte Google Drive-connector. Ikke slå av, ikke start ny kopi.

Filtypekart (VERIFISERT kode/dokumentasjon, nyeste faktiske filer privat):
- TradingBot_AI_ANALYSE_*d_*.zip: avgrensede journal-/decision-/outcome-/ordre-/rapportdata, manifest/CSV/JSON; les medlemsliste/schema, dedupliser overlapp, ikke anta komplett.
- TradingBot_EVIDENCE_*.zip: allowlist SQLite/evidence + manifest, redaksjoner/utelatelser mulig. local_backup_export.py/evidence_backup_jobs.py; offline verifier.
- Tradingbot_Archive_*.trbk: encrypted envelope; Recovery_Test liten syntetisk fixture, Evidence arkivtype. Hash + autentisert dekryptering før ZIP-verifier.
- Tradingbot_Test_Trading_Knowledge_V6_*.json: små kunnskap/transporttester, ikke modelltrening eller full backup.
- V7_privat_laeringspakke_*.zip: avledet privat research-pakke; les provenance, ikke dobbelttell.
- install-local-onedrive-backup.ps1: historisk Windows/lokal backup installer, CI -SelfTest; ikke krav om å kjøre den.
- archive-recovery-public.pem: offentlig krypteringsnøkkel, dekrypterer ikke.

## 7. GitHub, CI og review

VERIFISERT praksis: separat fix/test/research/chore branch/PR, red-green, exact-head CI og uavhengig review, squash merge historisk. Eier autoriserer publisering, ingen force-push, project-knowledge kun dokumentasjon. Branch protection/full approverliste UKJENT.

VERIFISERT 13 workflows på main, les full YAML for alle path-triggers og kommandoer:
| YAML | Funksjon / trigger | Secrets referert |
|---|---|---|
| global-intelligence-v5 | push/PR, full unittest/safety/JS/compile | ingen |
| paper-research | push/PR, full unittest/safety/node/compile | ingen |
| stability | push/PR, Saxo/JS/chart/discovery/resource/research/backup/memory/ruff | ingen |
| paper-only-safety | PR + historisk branch-push, PAPER assertions/full tests | ingen |
| aep-paper-stop | relevante PR-paths, explicit stop/origin | ingen |
| outcome-marking | relevante PR-paths, labels | ingen |
| strategy-selection | relevante PR-paths, persistence | ingen |
| unmanaged-stock-protection | relevante PR-paths, diagnostics | ingen |
| local-onedrive-backup | relevante PR-paths, PS selftest/Python3.12/3.13 | ingen |
| onedrive-powershell | PR-paths, connect-onedrive-v2 -SelfTest | ingen |
| google-drive-powershell | PR-paths, connect-google-drive -SelfTest | ingen |
| automatic-onedrive-archive | cron/manual/relevant main push probe | ONEDRIVE_REQUEST_URL, GitHub OIDC |
| claude-v7-review | owner issue_comment #151 | CLAUDE_CODE_OAUTH_TOKEN, github.token |

Secret-listing avvist, ingen tilgang; tidligere vellykkede runs beviser ikke at alle secrets fortsatt er satt. Andre names/values UKJENT.

VERIFISERT testkommandoer (fremtidig isolert test, ikke nye utførte tester):
```sh
pip install -r requirements.txt ruff
python -m unittest discover -s tests -v
python -m unittest discover -s tests -q
python -m unittest onedrive_backup_test -v
python safety_test.py
python -m compileall -q .
python -m unittest saxo_oauth_test saxo_oauth_flow_test -v
python -m unittest tests.test_onedrive_rclone -v
python -m unittest v414_test -v
python -m unittest export_memory_test -v
python v442_test.py
node --check static/paper-research.js
node sw_test.js
node world_panel_test.js
node symbol_pnl_test.js
node simple_results_test.js
node onedrive_setup_test.js
node report_download_test.js
node dashboard_polling_test.js
node market_terminal_layout_test.js
node market_terminal_test.js
node market_screener_test.js
node market_discovery_test.js
python -m unittest discover -s tests -p 'test_expanded_learning_archive.py' -v
python -m unittest discover -s tests -p 'test_direct_payoff.py' -v
```
Siste to kun respektive PR. Komplett stability Python/ruff-liste i [eksakt workflow](https://github.com/aikongen2026/Trading-remote/blob/600edfbe9bf48f06c88af870b42b1397d0f435d2/.github/workflows/stability.yml). Andre eksakte testkommandoer i tilsvarende [YAML-map](https://github.com/aikongen2026/Trading-remote/tree/600edfbe9bf48f06c88af870b42b1397d0f435d2/.github/workflows). Ingen broker credentials/testordre.

VERIFISERT [Claude workflow](https://github.com/aikongen2026/Trading-remote/blob/main/.github/workflows/claude-v7-review.yml), scripts/claude_review_batch.py, [issue151](https://github.com/aikongen2026/Trading-remote/issues/151). Eier-kommentar @claude review-v7 eller @claude review-v7 batch-N, owner/OWNER, kun issue151, public main/knowledge. Pinned action, 25m timeout,30 turns, concurrency no cancel, permissions read, Read/Grep/Glob only; ikke Bash/Edit/Write/Agent/network/mcp. Ingen paid fallback. **Review-agent, ikke full koordinator.** Batchnummer revisjonsavhengig. Tidligere fullreview traff turn-grense.
VERIFISERT tidligere runs: 49053276250 (#154 7 turns), 49054682051 (etter #153,7), 49055723289/49055857443 (#156,7/6,90 batches daværende), 49056788769 (batch13 e6d93b4 journal/engine,6), batch16 e31553e training worker completed, 49058728097 (batch45 e31553e OneDrive OAuth/rclone/tests,7), 49141738676 (batch15 main600edfbe plan/history,7). Rapporttekst/ranges faktisk gjennomgått/funn UKJENT, ikke full clearance. Eier viste ample Claude Pro usage 13.12, løpende kvote og extra paid setting må sjekkes. Ingen ny review nå.
VERIFISERT Codex @codex review på PR, sjekk exact-head state/receipt og findings. #159/#161/#144 uten rapporterte funn, #160 ingen review, #146 gammel miljøfeil, #153 funn rettet. PROJECT_STATUS har øvrige commits. Direkte cloud task ikke tilgjengelig her; ikke anta dagens quota/Legacy-status.

## 8. Skills, instrukser, automasjoner

VERIFISERT [PROJECT_RULES](PROJECT_RULES.md), [TRADE_DECISION_METHOD](TRADE_DECISION_METHOD.md), [RECOVERY_GUIDE](RECOVERY_GUIDE.md), [marketplace](../../skill-marketplace/README.md), [full Tradingbot Continuity skill](../../skill-marketplace/plugins/tradingbot-continuity/skills/tradingbot-continuity/SKILL.md). Skill henter fersk knowledge, sammenholder main/deploy, bruker historikk, én integrert AI, root cause/TDD/review/verification, private evidence, begrenset kost/risiko. Alpaca research: primary sources/entitlement, feed/venue/asof, separate kvoter, bounded data, rejected/unfilled, realistic friction, chronological holdout. Superpowers systematisk debug/test-first/verifisering, Context7 API/library contract. Ikke endre third-party skill. Egen relevant skilltekst og eierarbeidsinstruks privat. Full konto-memory, alle chathistorikker og third-party referanser UKJENT. Ikke overfør irrelevante persondata eller interne systeminstrukser.

VERIFISERT eierkrav: én AI, autonom fremdrift og gjenbruk, faktisk verktøybruk, ingen LIVE, økt risiko, forced trades, ny betalt kapasitet, uvalidert promotering, historikksletting, ny Entra/Windows som standard. Kun Trading (og separat Fiste når uttrykkelig aktuelt); ikke andre person-/jobbprosjekter. Eieren vurderer Claude før overtakelsen.

VERIFISERT faktisk ChatGPT automation listing 13.12, detaljer/prompter privat:
- Tradingbot full funksjonskontroll og feilretting 08/19 Europe/Oslo: PAUSED selv om siste prompt ber gjenoppta; siste kjøring 12.12. Ikke aktiv overvåking. Eier må beslutte handover av denne.
- OneDrive-kontroll: enabled/active label, 24 hourly runs COUNT=24 fra 3.12, siste 4.12, next=null. Ingen fremtidig run bekreftet.
- V7 skyggeprøve paused, seks avgrensede timer fra 6.12, ikke gjenstart.
- Ferdigkontroll paused, historisk PR55.
- Tretimerskontroll, to backup/arkivkontroller, 30m sammenligning, AI-halvtimesrapport: finished. Bevar som historikk, ikke gjenta.
VERIFISERT kode/runtime øvrige jobber: memory maintenance 03/13 Oslo, 30m retry, young GC/allocator trim, 13:00 completed persisted 13.12. AI tick 5m/fit6h, research ca5m, watchdog/autorestart, local StateBackup, Edge/discovery, Render usage guard, Saxo SIM poll, Google-backup instans. GitHub encrypted archive §6. Ingen endret eller deaktivert.

ANTATT daglig/ukentlig rutine: gjenbruk eksisterende full kontrollprompt og PROJECT_RULES, sjekk faktiske UI/API/CI/broker, heartbeat/freshness/market session, bot/manual positions/ordre/fills/reconcile/net/gross, journal/AI completed, RAM/disk/egress/backup/restore. GUL ved uavklart regnskap/manglende bevis, RØD ved LIVE/safety/stans/OOM/alvorlig protection. Ukerapport målt sammenlignbarhet, frosne holdouts; ikke ny parallell scheduler.

## 9. Tilgang og overtakelsesakseptanse

VERIFISERT faktisk brukt tilgang; ANTATT godkjent onboarding. Claude må selv bekrefte tilgjengelige funksjoner, konto/rolle/scope, ikke anta ChatGPT-plugins følger med. Private identifikatorer i vedlegg.
| Tjeneste | Nåværende tilgang | Eier/Claude må gjøre |
|---|---|---|
| GitHub | connector read/write branch/commit/ref/PR/issue, CI/logg. Claude Action read-only. | Autorisert Claude Code/Claude-klient med eksisterende GitHub-konto, avgrens repo; les main/knowledge/PR/CI, test separat docs-/testbranch med eiergodkjenning. Ikke gi org-wide secrets eller ubegrenset main-write. |
| Render | service/deploy/logs/env-navn lesing, ingen shell/env-values/browser control her. | Eksisterende godkjent Render-integrasjon/console i riktig workspace, start read-only; les SHA/log/RAM/disk/status. Deploy/config kun særskilt godkjent, ikke del API-key. |
| Alpaca | market-data-only connector, begrenset innlogget PAPER-tab; ingen konto/order/activity tools. | Bruk eksisterende PAPER-konto og godkjent read-only broker/marketdata, bekreft kontotype/base, history/positions/orders. Ingen LIVE eller nye trade scopes. |
| Saxo | indirekte SIM via Render/kode, ingen direkte connector. | Gjenbruk SIM-app/token store, eier OAuth reauth ved behov; verifiser SIM snapshot/403 med provider. |
| OneDrive | SharePoint listing/read, ikke write eller transferable auth. | Godkjent organisasjonsintegrasjon for nødvendig mappe; test list/read fixture. Render pairing separat §6; write-test unik ufarlig fil kun autorisert. |
| Google Drive | ingen direkte connector; serverkode finnes. | Sjekk eksisterende status, ikke koble ny konto uten behov. |
| E-post | ingen trading-mail brukt/verifisert. | Ikke nødvendig; eier velger eksisterende varslingskanal, ingen sending uten tillatelse. |
| Skills/Context7/Codex/Browser/Research | metode/docs, GitHub Codex review, read-only tabs; Work/Cloud Browser-kontroll og direkte cloud tasks ikke eksponert. | Gjenbruk godkjente verktøy, les skills, bekreft faktisk kode-/testmiljø og kostnadsinnstillinger. |
UKJENT eksakt Claude UI/connector availability, scope/expiry/kvote; eier må følge faktisk klient/organisasjons policy. Ikke kopier tokens. Forny OAuth/session ved reauth; Saxo roterer automatisk når gyldig; Claude subscription auth/OneDrive delegated access kan kreve eier. Fjernes ChatGPT-tilgang kan fremtidige ChatGPT-kontroller/reads/PR-writes feile; eksisterende Render-process, GitHub workflows og broker-auth er separate og stopper ikke nødvendigvis. Kontroller avhengighet før tilbakekalling. Ikke fjern nå.

## 10. Ordliste

VERIFISERT kodebegreper: PAPER=Alpaca simulert handel; SIM=Saxo simulert handel; LIVE=forbudt ekte handel; V6.8=integrert eksisterende intelligence; V7=integrert nyere policy/research/entry/exit; matched-plan=eksakt plan og kompatibelt prisforløp; indicative mark=prisreferanse ikke fill; replay=historisk scenario; EV=forventet nettofordel; bp=0,01 prosentpoeng; RMSE=prognosefeil, Brier=sannsynlighetsfeil; OOD=utenfor modellens support; TP/SL=target/stop; trail=etterfølgende stop; FIFO=først inn først ut; IEX/SIP=ulike equity feeds; 429=rate limit;403=tilgang nektet; OOM=cgroup minnegrense; RSS/working-set/headroom=minnemål; WAL=SQLite write-ahead log; OIDC=kortlevd identity; rclone=cloud file transport; Graph=Microsoft API; file-request=upload-only; trbk=encrypted envelope; checksum=integritet, ikke recovery alene; red/green=test feiler før fix, består etter; head/SHA=commit; PR/CI=review-/testflyt; holdout/freeze/embargo=chronological leakage safeguards; shadow=no order authority; WAIT_TIER2_EDGE/WAIT_ENTRY_CONFIRMATION=inngangsveto; CONNECTED_VALIDATION_REQUIRED=adapter ikke validert; heavy-work lock=unngå kolliderende tunge jobber; INSUFFICIENT_EVIDENCE=manglende validert grunnlag.

## Avslutning — de fem viktigste risikoene

ANTATT prioritert risikovurdering:
1. V7 ordreautoritet før reell uavhengig validering eller endrede risikogates.
2. Voksende SQLite/arkivgrense og manglende autentisert full restore.
3. 512MiB RAM/temp-disk/egress ved store rapporter og modellfit.
4. Manglende/indikative crypto labels, fee-/basis-/ownership-usikkerhet og retrospektiv overtilpasning.
5. Ubekreftede Claude-tilganger og pauset ordinær kontroll; fare for å forveksle vellykket review med full driftsovertakelse.

## De fem første oppgavene Claude skal vurdere

ANTATT, ingen startet nå:
1. Les begge handoverfiler/private vedlegg, verifiser egen faktisk GitHub/Render/OneDrive/broker/CI tilgang og kostnadsgrenser; svar eieren hva som kan overtas.
2. Bekreft nåværende live safety, posisjoner, ordre og eksisterende automasjoner; planlegg trygg overføring av kontrollrutine uten dobbeltjobber.
3. #160 exact-head review, bounded ressurs-test, eiergodkjent ordinær release/remote restore-bevis. Behold all historikk.
4. Eksisterende OneDrive pairing med eierens samtykke og byte-readback, deretter verifisert archive recovery. Ikke ny Entra/backup.
5. #161 resource/fit og historisk datapipeline; verifiser frosset train 14.12 og senere val/test, complete matched-plan labels, fee-/execution-reconciliation og uavhengig nettofordel før V7 authority. Revider øvrige PR-er mot main, avslutt ukeplanens rapport.

## Bare eieren kan avgjøre/gjøre

ANTATT/UKJENT nødvendig eierhandling: godkjenne Claude som koordinator etter tilgangstest; gjennomføre egne Microsoft/Saxo/Claude/GitHub/Render consent og MFA der krevd; kontrollere Claude extra paid use og kvote; holde private recovery key/passphrase sikkert og medvirke offline restore; autorisere ordinær publisering, endring i scheduler eller eventuell senere validert ordreautoritet; bestemme når gamle tilgangskoblinger fjernes. Ikke del hemmeligheter i chat. Ingen eksisterende Render jobs, GitHub archive workflow, OAuth, monitoring eller ChatGPT automasjoner slått av/endret i handover. Dokumentasjonscommit eneste endring. Arbeidet er stoppet, ingen nye utviklingsoppgaver.
