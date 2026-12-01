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

## Lokalt utviklingsmiljø og CI

Bruk Python 3.12 for utvikling, Node.js 22 for JavaScript-kontrollene og Bash for testskriptet. Docker-oppsettet bruker Python 3.13, som også dekkes av PAPER-sikkerhetsjobben. Fra repoets rot i et utviklingsmiljø uten meglernøkler:

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m playwright install --with-deps --only-shell chromium
bash scripts/check-paper.sh
python browser/test_dashboard.py -v
python scripts/dev_dashboard.py
```

Åpne http://127.0.0.1:5050 og sjekk `/healthz` og `/api/status`. Bruk `--port` for å endre port. Nettlesertesten starter dashboardet selv og verifiserer PC- og mobilprofil i Chromium. `CHROMIUM_EXECUTABLE` kan peke på en installert Chromium. Nettleserjobben i GitHub bruker Ubuntu 24.04.

Det lokale dashboardet starter bare webdelen på loopback, dropper arvede miljøvariabler, sperrer utgående nettverk og skriveforespørsler og bruker en midlertidig tilstandsmappe. Testskriptet starter med tomt miljø, en egen midlertidig mappe og PAPER/SIM-innstillinger. Det avviser konfigurasjonsfiler som kan inneholde meglernøkler. Testene bruker simulerte svar og lokale testdata.

Render starter `python cloud_app.py`, som også starter bakgrunnsprosesser og motoren. Den ordinære driften bruker Alpaca PAPER. Saxo SIM, Render-måling, PostgreSQL og backup er valgfrie integrasjoner. Bruk separat Render Environment eller Secret Files til driftens nøkler. Bruk aldri driftsnøkler, eksisterende meglerhistorikk eller produksjonstilstand i utviklingsmiljøet.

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
- Render-tjenesten **Trading-remote** følger `main`. Velg **After CI Checks Pass** under **Settings → Auto-Deploy** på den eksisterende tjenesten før klargjørings-PR-en flettes. Kontroller innstillingen i Render. `render.yaml` har et annet tjenestenavn og skal ikke synkroniseres for å endre denne tjenesten.
- `stability.yml` kjører isolerte PAPER- og dashboardkontroller på PR og push. Kontroller at alle relevante GitHub-jobber har bestått for aktuell commit før godkjent produksjonspublisering. En manuell Render-publisering omgår automatikkens testkrav.
- Ved publisering: bekreft commit, PAPER/SIM, oppstartslogger og flere relevante driftssykluser. Oppgi datagrunnlaget for eventuelle påstander om handler.
- Beskytt nøkler, tokens, passord og kontoinformasjon. Ikke skriv dem til kildekode, tester, logger eller rapporter.
- Ikke kjøp tjenester, øk abonnement eller slett historikk uten autorisasjon.

## Rapportering
- Skill «prosessen kjører», «data mottas», «signal godkjent», «ordre sendt», «akseptert» og «utført».
- Rapporter utførte kontroller og faktisk observerte resultater. Antall beståtte tester er ikke bevis på at ordre kjører i drift.
- Oppgi presise hindringer og fortsett arbeid som ikke er blokkert. Ikke påstå bakgrunnsarbeid uten en faktisk kjørende oppgave.
