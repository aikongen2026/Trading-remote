# Arbeidsinstruksjoner for Trading-remote

## Prosjekt og mandat
- Dette er repositoryet aikongen2026/Trading-remote. Behold eksisterende GitHub-/Render-oppsett og brukerens pågående arbeid.
- Følg brukerens konkrete oppgave. Arbeid selvstendig med nødvendige reversible tiltak og fullfør implementering og kontroll innenfor mandatet.
- Bruk aktuell kode, konfigurasjon, logger og megleropplysninger som bevis. README og eldre versjonsnotater kan være utdaterte.
- Ikke overskriv andres endringer, force-push eller endre grenbeskyttelse uten uttrykkelig bestilling.

## PAPER/SIM
- Kun PAPER/SIM. Ikke aktiver ekte handel eller bruk live-ordreendepunkter.
- Bekreft faktisk endepunkt, kontotype og ordreklient. En tekst i grensesnittet er ikke tilstrekkelig.
- Behold tapsgrenser og kapital-/risikobegrensninger med mindre brukeren uttrykkelig bestiller en konkret endring.
- Test med syntetiske data og isolerte testtilstander som standard. Eksterne ordretester krever brukerens mandat, verifisert PAPER/SIM og tydelig merking.
- Skill testordre fra strategigenererte handler og resultatmåling.
- Ikke opprett, nullstill eller slett kontohistorikk eller produksjonstilstand som del av vanlig testing.

## Oppsett og verifiserte CI-kommandoer
- Python-avhengigheter står i requirements.txt. Bruk et isolert virtuelt miljø.
- Installer med `python -m pip install -r requirements.txt`.
- Eksisterende CI bruker Python 3.12 og 3.13 i ulike jobber; kontroller kompatibiliteten ved endringer i avhengigheter eller syntaks.
- Den eksisterende PAPER-jobben kjører blant annet:
  - `python -m compileall -q .`
  - `python -m unittest discover -s tests -p 'test*.py' -v`
  - `python -m unittest onedrive_backup_test -v`
- Stabilitetsjobben bruker også Node.js til `node sw_test.js` og flere Python-regresjonsskript. Les aktuell .github/workflows/stability.yml før du rapporterer full dekning.
- Bekreft oppstartsmetoden i cloud_app.py, Dockerfile og render.yaml før du starter tjenesten. Oppstart kan starte bakgrunnsarbeid og eksterne forbindelser.
- Ikke importer eller start handelsmotoren ukritisk bare for å inspisere en funksjon. Undersøk oppstartsbivirkninger og testisolasjon først.
- Ikke legg inn produksjonsnøkler i utviklings- eller CI-miljøet for å få vanlige tester til å bestå.

## Feilsøking av handelsaktivitet
- Skill mellom driftsfeil, dataproblemer, signalberegning, utvalgsfiltre, poengkrav, risikokontroll, ordreinnsending og utførelse.
- Spor kandidatene gjennom hvert ledd med tidsstempler og konkrete stoppårsaker.
- Registrer relevante poeng, terskler og delbidrag. Undersøk skala, fortegn, standardverdier, dobbel straff, manglende data og faktisk konfigurasjonsprioritet.
- Skillet mellom tilsiktet filtrering og feilaktig blokkering skal kunne etterprøves.
- Når regel- eller terskelendring er bestilt: implementer det konkrete mandatet og dokumenter effekten mot uendrede regler med sammenlignbare inngangsdata. Ikke presenter godkjenningsandel som bevis på lønnsomhet.
- Undersøk hvorfor forskningsoppgaver avsluttes, forkastes eller gjentas. Tilsiktet utløp/duplikatfjerning skal skilles fra tap av gyldige oppgaver.
- Begrens gjentatte forsøk, køvekst og ekstern ventetid. Ikke la valgfrie analyser blokkere motoren uten dokumentert behov.
- Ved manglende nødvendige data: avvis den relevante beslutningen med en presis årsak, ikke oppdiktede erstatningsverdier.

## Ytelse og ordreintegritet
- Mål tidsbruk per ledd, ekstern venting, køtid, databasebruk og overlappende sykluser før optimalisering.
- Sammenlign før/etter med like data og sammenlignbar belastning. Oppgi antall målinger og relevante fordelingsmål.
- Kontroller avviste, delvis utførte, kansellerte og uavklarte ordre.
- Avstem lokale posisjoner og åpne ordre mot megleren ved relevante endringer.
- Test omstart, gjenoppkobling og gjentatte forsøk for duplikater og tap av tilstand.
- Kontroller faktisk kontotilgang og feilsvar ved Saxo-problemer. Tilkoblet konto beviser ikke tilgang til alle datatyper.

## Strategi og datagrunnlag
- Bruk kronologisk adskilte data der strategitesting er relevant. Undersøk fremtidsinformasjon og overtilpasning.
- Inkluder spread, slippage og relevante handelskostnader i evalueringen.
- Skill nettoresultat fra bruttoresultat og realisert resultat fra endring i samlet porteføljeverdi.
- Rapporter periode, datamengde, handelsantall, eksponering og risiko der datagrunnlaget støtter det.
- Skill teknisk reparasjon, observert handel og dokumentert strategiresultat. Ikke garanter avkastning.

## Tester, dashboard og publisering
- Reproduser bekreftede feil, rett rotårsaken og legg til målrettede regresjonstester når nyttig.
- Kjør relevante eksisterende testpakker og kontroller egne kodeendringer. Ikke svekk tester for å få grønt resultat.
- Test berørte dashboardfunksjoner på mobil og PC: rulling, nedtrekk, kolonner, synlige og trykkbare kontroller.
- main kan utløse eksisterende Render-publisering. Kontroller dette før push/merge.
- Fullfør relevante kontroller før autorisert produksjonspublisering. Ikke endre drift bare for å klargjøre utviklingsmiljøet.
- Ved publisering: bekreft commit, PAPER/SIM, oppstartslogger og flere relevante driftssykluser. Oppgi datagrunnlaget for eventuelle påstander om handler.
- Beskytt nøkler, tokens, passord og kontoinformasjon. Ikke skriv dem til kildekode, tester, logger eller rapporter.
- Ikke kjøp tjenester, øk abonnement eller slett historikk uten autorisasjon.

## Rapportering
- Skill «prosessen kjører», «data mottas», «signal godkjent», «ordre sendt», «akseptert» og «utført».
- Rapporter utførte kontroller og faktisk observerte resultater. Antall beståtte tester er ikke bevis på at ordre kjører i drift.
- Oppgi presise hindringer og fortsett arbeid som ikke er blokkert. Ikke påstå bakgrunnsarbeid uten en faktisk kjørende oppgave.
