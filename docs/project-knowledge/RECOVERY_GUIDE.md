# Backup og gjenoppretting

Behold aktiv SQLite på eksisterende permanent disk. OneDrive er arkiv/backup, ikke aktiv SQLite. Bruk eksisterende sikre transport og tilgang. Ikke omgå sikkerhetsgrenser eller krev ny Microsoft-appregistrering som standardløsning.

## Bevisnivåer
1. Eksport fra konsistent snapshot.
2. Kryptert fil med dokumentert SHA-256.
3. Overføring bekreftet med riktig fil og størrelse.
4. Faktisk tilbake-lesing fra autorisert OneDrive-mappe med identisk SHA-256.
5. Autentisert dekryptering med eksisterende matchende private nøkkel.
6. Manifest, medlemskontrollsummer og full SQLite-integritet i isolert midlertidig katalog.
7. Dokumenter redaksjoner/utelatelser og om eksakt logisk gjenoppretting er mulig.

Offentlig RSA-nøkkel krypterer, ikke dekrypterer. Privat nøkkel skal beholdes i sikkert autorisert miljø, aldri i GitHub, logger eller chat. Ikke flytt nøkkelen til server for å omgå manglende tilgang. Prøvearkiv, filhash og vellykket syntetisk test beviser ikke gjenoppretting av den faktiske databasen. Ingen sletting/automatisk produksjonsrestore.

Se [gjeldende kryptert arkivprotokoll](https://github.com/aikongen2026/Trading-remote/blob/main/docs/AUTOMATIC_ENCRYPTED_ONEDRIVE_ARCHIVE.md) og [offline verifikator](https://github.com/aikongen2026/Trading-remote/blob/main/archive_restore_verify.py). Rapporter separat hva som er kontrollert og hva som mangler, uten å publisere private arkiv-ID-er eller nøkler.

## V7: historikk først

Søk prosjektets tidligere samtaler, prosjektfiler, Library og autoriserte OneDrive-kilder før brukeren bes om ny fil. Ikke stans historisk modellutvikling fordi ekstern backup er utilgjengelig. Gjenbruk aktiv `learning_v3.sqlite`, eksisterende brokerhistorikk og auditbarer lesbart og avgrenset; ikke overskriv kildene. Kartlegg tidligere skjema og ordreidentitet, registrer dokumentert provenance og skill ukjente verdier fra rekonstruerbare. Ukrypterte kunnskaps-JSON er ikke rå handels- eller læringsdatabase. Ikke be om hemmeligheter i chat. Faktisk lokalisering av privat arkiv/eksport, integritetsbevis og eventuelle tilgangsproblemer holdes i autorisert prosjektkontekst, ikke offentlig GitHub.


## Felles arkiv og prosjektminne

Eierens ønskede arkivrot er eksisterende OneDrive under `AI/TR bots/Lagring`. Bruk mappene Chatthistorikk, Prosjektminne, Skills, Forskning, Utviklingsrapporter, Testresultater, AI-læringshistorikk, Backups, GitHub, Render og Tidligere versjoner. Opprett bare manglende mapper etter bekreftet tilgang. Det offentlige GitHub-repoet er den tekniske fasiten for kildekode, commits, PR-er og ikke-sensitive prosjektdokumenter; OneDrive er beskyttet arkiv, ikke en ny handelsmotor eller aktiv database. Se [HISTORY_RECOVERY.md](HISTORY_RECOVERY.md) for gjenvunnet historikk og forskningskilder.

- Kartlegg eldre TR 05 og TR 09–24, tradingbot, tradingbot gammel og eksisterende ZIP-/backupkilder. Bevar originalplassering og historisk versjon. Ikke kjør eldre installasjonskode eller gjenopprett gammel database over aktiv state. Ikke kopier .env, passord, tokens, private nøkler eller ufiltrerte konfigurasjoner/logg-/backupfiler til ukryptert arkiv. Gjennomgå arkivmedlemmer og klassifiser sensitive data før kopiering; usikkerhet betyr stopp. Kildeidentiske filer dedupliseres ved SHA-256; like navn/størrelser er kun duplikatkandidater. Ingen sletting.
- Før en privat arkivindeks med kilde, filnavn, versjon, dato (UKJENT hvis ikke dokumentert), byteantall, SHA-256 hvis lesbare bytes, klassifisering, destinasjon og separate statuser for listet, kopiert, byte-verifisert og gjenopprettet. Kontroller faktisk ekstern tilbake-lesing før verifisert status. Ikke publiser privat indeks, arkiv-ID-er eller data i offentlig GitHub.
- Eksisterende `.github/workflows/automatic-onedrive-archive.yml` beholdes som eneste automatiske krypterte historikkoverføring. Ikke legg til konkurrerende backupjobb, nye tjenester, kostnader eller nøkkeloverføring. Behold alle ressurs-/sesjonsgrenser. GitHub-workflowens aktive tilstand eller vellykket transport er ikke bevis på full gjenoppretting. Bekreft integritet og autentisert restore separat.
- Ved eksisterende morgen-/kveldskontroll og verifiserte endringer: les prosjektindeks og historikkoversikt, oppdater status/endringshistorikk bare ved ny evidens, registrer relevante nye filer og rapporter i privat indeks. Ved autorisert, faktisk verifisert OneDrive-skrivetilgang kan nye godkjente dokumenter kopieres inkrementelt, med hash/readback og uten overskriving. Ingen automatisk aktivering av arkivskriving før slik tilgang er bevist. Bevar kontrollens gjeldende pause-/aktiveringstilstand og ikke opprett ny planlagt oppgave.
- ChatGPTs tilgjengelige samtalekontekst er ikke et komplett eksportarkiv. Registrer gjenfunne utdrag og tydelig merk manglende ordrett korrespondanse; arkiver bare tilgjengelig materiale under eksisterende autorisasjon. Ikke anta tilgang til andre chatter, hele Memory eller automatisk fullstendig synk. Gjenbruk autoriserte Skills og deres eksisterende kilde, ikke dupliser eller endre tredjeparts-Skills.

2026-12-07: riktig OneDrive-personlige nettsted og arkivrot kunne listes via eksisterende Microsoft-tilkobling, inkludert de 17 eldre TR-mappene og begge gamle tradingbot-mappene. Ett av elleve ønskede arkivkataloger (Backups) eksisterte. Kryptert evidence og recovery-fixtures ble observert i eksisterende mappe; lesbar evidence-kopi i Backups. Nye mapper, filkopiering, faktisk skrivetilgang og autentisert ekstern gjenoppretting er ikke verifisert. Den eksisterende krypterte GitHub-workflowen er aktiv; morgen-/kveldskontrollen er pauset. Ingen ny deploy, endring av handelsrisiko eller originalhistorikk. Bruk denne protokollen ved neste faktisk autoriserte arkivoperasjon.

- 2026-12-13: Reuse the existing encrypted OneDrive file-request relay for protected uploads. It does not provide remote read access. The owner can write and the SharePoint connector can list the existing folder. Direct Render rclone needs its own valid delegated authorization; no new Entra app or public folder. PR #159 adds a bounded connection-only write/readback probe under Render-test; never submit tokens to chat or GitHub. Existing encrypted archival workflow remains the only automatic OneDrive archive path in the new production pairing configuration. No legacy pruning or automatic restore. Confirm live connection, exact bytes and recovery separately before any historical migration or learning import.
