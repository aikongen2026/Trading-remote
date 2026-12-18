# Volatilitetsstyrt aksjestørrelse og avviste kjøp – historisk test (18.12.2026)

Kun PAPER. Ingen økt risiko: endringen i denne PR-en gjør bare nye aksje/ETF-kjøp mindre. Krypto 200d-filteret kom separat i #198; kapittel 2 er bare en uavhengig bekreftelse av det. Rammene (20 % samlet, 2 % per aksje/ETF, 7 % per mynt, stopp ved 15 % tap) er uendret. Reproduser med `tools/trend_filter_study.py`.

## Data og metode
- Alpaca dagskurser (justert), aksjer/ETF fra juni 2016 (botens 61 navn + 19 ETF), krypto fra 2021 (12 mynter, ulik startdato).
- Regelmotor identisk med boten: aksjer ukentlig, 100d (aksjer, kun med SPY over 200d) og 200d (ETF); krypto 20d-brudd inn, 10d-bunn ut. Signal fra forrige sluttkurs, fylling til den kursen, ingen omdimensjonering etter kjøp, 20 %-ramme, kostnad 5 og 15 bp per side (aksjer), 25 og 50 bp (krypto).
- Tall er på kontonivå (ramma er 20 % av konto). Ute av utvalg = 2023–2026, innenfor = 2017–2022.

## 1. Hva avviste kjøp ble til (snitt etter 14 / 60 dager)
| Kategori | n | 14 d | 60 d |
|---|---|---|---|
| Aksje bestått | 17195 | +1,07 % | +4,79 % |
| Aksje blokkert av SPY-regime | 1761 | +0,81 % | +6,52 % |
| Aksje under 100d, regime av | 3525 | +2,83 % | +9,78 % |
| Krypto-brudd bestått (over 200d) | 1229 | +4,33 % | +4,84 % |
| Krypto-brudd under 200d (ville blitt avvist) | 775 | +0,06 % | +0,85 % |

Aksjenes regimefilter avviser navn som hentet seg inn igjen (hopp etter bunner, særlig 2020 og 2023), men det er filterets jobb å begrense nedtrekk: uten filteret øker maks nedtrekk fra −4,6 % til −6,2 % av konto med omtrent samme Sharpe. Filteret beholdes. Kryptobrudd under 200d var klart dårligere enn de som passerte.

## 2. Krypto: kjøp bare over egen 200d-snitt (og kun nye kjøp)
Kontonivå, 25 bp per side:
| Periode | Dagens regel | Med 200d-krav |
|---|---|---|
| Alt | −1,85 %/år, nedtrekk −26,5 % | +4,51 %/år, nedtrekk −15,9 % |
| 2021–22 | −3,47 % | +9,27 % |
| 2023 (sterk oppgang) | +15,5 % | +8,8 % |
| 2024–26 | −6,1 %, nedtrekk −26,5 % | −0,05 %, nedtrekk −15,9 % |

Med 50 bp per side: −2,82 → +3,89 %/år. Grenser 100d og 150d gir også bedre resultat enn dagens regel (+2,2 og +4,0 %); 250d og et rent BTC-filter gjorde det ikke (−0,8 og −1,3 %). Filteret koster avkastning i en rask bølge som i 2023 og kutter tap i svake år. Gevinsten ligger mest i å unngå svake brudd. Antall kjøp går ned fra 556 til 342.

## 3. Volatilitetsstyrt størrelse
**Aksjer/ETF** (nye kjøp skaleres med min(1, 20 % / SPYs 20d-volatilitet), aldri større enn i dag):
| | Dagens regel | Skalert |
|---|---|---|
| Alt: årlig avkastning | 2,30 % | 2,47 % |
| Maks nedtrekk | −4,59 % | −3,04 % |
| Verste dag | −2,25 % | −1,00 % |
| Sharpe | 0,83 | 0,96 |
| Innenfor / utenfor utvalg (Sharpe) | 0,78 / 0,96 | 0,87 / 1,14 |
Med 15 bp: samme bilde. Per-navn-skalering gir mindre gevinst enn SPY-skalering. Grense 20 % er valgt blant to testede (15 og 20 %), så noe tilpasning kan ligge i den.

**Krypto**: skalering per mynt gir lavere nedtrekk (−15,9 → −11,2 %) men også lavere avkastning (4,5 → 3,6 %) og dårligere 2023, uten bedre Sharpe. Foreslås derfor ikke nå. Skalering etter BTC-volatilitet hjalp ikke.

## Forbehold
- Aksjeutvalget er dagens liste (mange store vinnere): overlevelsesskjevhet, antakelig i favør av alle aksjevarianter. De relative forskjellene er det som tolkes.
- Kryptokurven har få mynter og korte serier; 2021–22 og 2024–26 dominerer. Ikke en prognose.
- Overlappende utfallsvinduer gjør treffprosenter og snitt i kapittel 1 mindre sikre enn n tilsier.
- Skyggestrategien (`trend_shadow`) bruker fortsatt gammel kryptoregel og lik vekting, så sammenligning med PAPER-motoren avviker videre.
