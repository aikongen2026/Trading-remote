# Backtest: rangering av nye kjøp (18. des 2026)

Data: Alpaca dagsdata (IEX, justert), aksjer/ETF 2021-06 til 2026-12 (61 aksjer + 19 ETF fra control.json), krypto 2021-07 til 2026-12 (12 mynter).
Skript: `tools/backtest_rank_stocks.py bars.json`, `tools/backtest_rank_crypto.py crypto.json`.
Antakelser: ukentlig beslutning, samme trendregler som PAPER-motoren, maks 10 posisjoner à 2 % (20 % totalt), poster beholdes til trenden brytes, kostnad 5 bp/side (aksjer), 25 bp/side (krypto). Tall = avkastning på hele kontoen (altså på 20 %-delen). Nåværende univers brukes, så det er overlevelsesskjevhet i alle varianter likt.

## Aksjer/ETF (totalavkastning på konto, største verdifall)
| Regel | 21-22 | 2023 | 2024 | 2025-> | Totalt | Verdifall |
|---|---|---|---|---|---|---|
| Alfabetisk (i dag) | -0,5 % | 1,9 % | 4,3 % | 1,1 % | 6,7 % | -4,6 % |
| 12 mnd momentum | 1,5 | 1,1 | 7,1 | 4,0 | 15,9 | -5,1 |
| 3/6/12 mnd snitt (valgt) | 0,3 | 2,0 | 7,7 | 3,6 | 13,8 | -5,4 |
| 3/6/12 delt på volatilitet | -1,6 | 1,5 | 6,3 | 3,0 | 10,8 | -5,1 |

Alle momentum-varianter slår alfabetisk samlet; forskjellene mellom dem er små og innenfor støy. Valgt 3/6/12 snitt fordi den er enkel og ikke avhengig av ett vindu. Relativ styrke mot SPY gir samme rekkefølge som ren avkastning (SPY trekkes fra alle likt), så den er ikke egen faktor. Sektorrelativ styrke er ikke testet (mangler sektordata).
Merk: rangeringen avgjør bare hvem som får plass når rommet er begrenset. Verdifall er litt høyere (-5,4 mot -4,6 %), alt innenfor 20 %-taket.

## Krypto (maks 3 mynter à 7 %)
Momentum-rangering er ikke bedre enn alfabetisk (totalt 20,0 % mot 29,1 %, verre i 4 av 5 perioder). Krypto-motoren er derfor IKKE endret.
