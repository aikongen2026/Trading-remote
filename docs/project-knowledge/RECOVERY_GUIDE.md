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
