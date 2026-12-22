# Recorded files

What real sources sent, and one invented file, so that tests never need the network.

| File | From | Recorded |
|---|---|---|
| `boc/FXUSDCAD.json` | `https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json?start_date=2024-03-04&end_date=2024-04-05` | 22 December 2026 |
| `sec/companyfacts/` | `https://data.sec.gov/api/xbrl/companyfacts/CIK<number>.json` for Apple, Shopify and Royal Bank of Canada | 18 October 2026 |
| `sec/headers/` | The `.hdr.sgml` header of each filing those figures come from | 18 October 2026 |
| `tiingo/made_up.json` | Nowhere: invented numbers in the shape Tiingo describes, because its licence doesn't allow sharing its data. The adjusted columns are nonsense on purpose, so a test fails if one is used | |

The Bank of Canada's answer is unchanged. The SEC's facts are trimmed to years from 2018 on and to the figures pitstore reads; the headers are unchanged. They were copied from the test files of [edgar-pit](https://github.com/broiisapro/edgar-pit).

Source of the exchange rates: Bank of Canada, under its [terms](https://www.bankofcanada.ca/terms/). The range was picked because it has the change to summer time in New York (10 March) and a bank holiday (Good Friday, 29 March).
