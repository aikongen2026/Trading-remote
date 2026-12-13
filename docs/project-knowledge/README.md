# Tradingbot — fast prosjektkunnskap

Start her ved hver utviklings- og kontrolloppgave. Dette er et vedlikeholdt overleveringspunkt, ikke en erstatning for faktisk kode, logger eller megleropplysninger.

1. [PROJECT_RULES.md](PROJECT_RULES.md) — arbeidsramme.
2. [PROJECT_STATUS.md](PROJECT_STATUS.md) — siste dokumenterte tekniske utgangspunkt.
3. [KNOWN_ISSUES.md](KNOWN_ISSUES.md) — åpne feil, tidligere forsøk og ferdigkriterier.
4. [CHANGELOG.md](CHANGELOG.md) — rettelser og beslutninger.
5. [AI_LEARNING_HISTORY.md](AI_LEARNING_HISTORY.md) — læring og evalueringskrav.
6. [SYSTEM_ARCHITECTURE.md](SYSTEM_ARCHITECTURE.md) — kodekart.
7. [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) — sikker gjenoppretting.
8. [WEEK_PLAN_20261206.md](WEEK_PLAN_20261206.md) — tidsavgrenset forbedringsperiode og sluttevaluering.
9. [TRADE_DECISION_METHOD.md](TRADE_DECISION_METHOD.md) — fast arbeidsmetode for handelsbeslutninger, sannsynligheter, kostnader og validering.
10. [ADAPTIVE_V7_PLAN.md](ADAPTIVE_V7_PLAN.md) — de fem autoriserte arbeidsområdene, låst forskningsprotokoll og separate ferdigkriterier.
11. [HISTORY_RECOVERY.md](HISTORY_RECOVERY.md) — gjenfunnet tidlig historikk, forskningsrapporter, kildeproveniens, deduplisering og dokumentasjonsgap.

Branchen project-knowledge er kun dokumentasjon. Ikke merge eller deploy denne branchen, og ikke bruk den som kilde til oppdatert programkode. Les kode fra main og bekreft kjørende revisjon. Eldre dokumenter kan være foreldet.

## Fast overlevering
Les dokumentene før arbeid. Etter verifisert endring: oppdater status og kjente feil; legg til dato, PR/commit, testbevis, faktisk deploy og uavklarte punkter i endringshistorikken. Behold tidligere beslutninger. Bruk forventet branch-SHA ved oppdatering, ingen force-push. Ikke lag unødvendige commits ved uendret status. Ikke be om informasjon som allerede er tilgjengelig; undersøk eksisterende dokumentasjon, autoriserte tilkoblinger og prosjektkontekst først.

Dette repoet er offentlig. Bare ikke-sensitive tekniske opplysninger. Ingen kontaktopplysninger, konto-/ordredata, privat telemetri, rå logger, personlige resultater, nøkler, tokens, hemmelige URL-er eller private konfigurasjonsverdier. Private resultater forblir i autorisert prosjektkontekst.

Opprettet 2026-12-05. Dokumentasjonsoppdateringer endrer ikke handelsmotor, risiko, abonnement eller originalhistorikk.

## Gjenbrukbar Skill og GitHub-synkronisering
Kilde: [Tradingbot marketplace](../../skill-marketplace/README.md). En liten Skill henter alltid oppdatert kunnskapsindeks fra denne branchen, fremfor å inneholde foreldet status. Admin kan importere den støttede GitHub-marketplace-kilden; faktisk installasjon/synk må bekreftes i ChatGPT. Kildebranchen er fortsatt aldri produksjonskode eller deploy-kilde. Endre ikke tredjeparts-Skills. Hold revisjoner av arbeidsmetoden små og gjennomgåtte.

## Overlevering til Claude 2026-12-13
Les [HANDOVER_CLAUDE.md](HANDOVER_CLAUDE.md) og [HANDOVER_CLAUDE_2.md](HANDOVER_CLAUDE_2.md). Eieren har separat HANDOVER_PRIVAT.md. Ingen produksjonsendring eller aktivert ny koordinator i handover.
