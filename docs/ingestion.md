# Ingestion

Sources in `pitstore/ingest/` turn what a provider sends into rows with both clocks: the period a value describes, and when it became known. The rules for the second clock are in `configs/policies.yaml` and explained in [Architecture](architecture.md).

| Source | What it gives | State |
|---|---|---|
| Bank of Canada | `fx_usdcad` | ran live |
| SEC | Shares outstanding, book equity, net income | ran live |
| Tiingo | Raw prices and volume, splits, dividends | tested on invented answers only |

Every source has the same three parts, described by `pitstore.interfaces.Source`: a `name`, `fetch()` for the rows and `raw()` for the files exactly as they were sent. Nothing is downloaded until one of them is called.

`open_source` makes one from plain text options, which is what a command line has:

```python
from pitstore.ingest import open_source

open_source("boc", start="2024-03-04", end="2024-04-05")
open_source("sec", tickers="AAPL,MSFT,JNJ")
open_source("tiingo", tickers="AAPL", start="2015-01-01", end="2024-12-31")
```

| Source | Options |
|---|---|
| `boc` | `start`, `end` |
| `sec` | `tickers`, `universe` |
| `tiingo` | `tickers`, `universe`, `start`, `end`, `cache` |

Without `tickers`, the SEC and Tiingo sources read every company in `configs/universe_us_large.yaml`, or in the file given as `universe`. Only then do the companies also become members of the universe `us_large`. That list was made in 2026 and counts as known since 2000, so it has survivorship bias: don't judge a strategy with it.

## Bank of Canada

`pitstore.ingest.boc.BankOfCanada` reads the series [`FXUSDCAD`](https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json): Canadian dollars per US dollar, one average rate per business day since January 2017. It needs no key. The whole series was read from the live service on 22 December 2026 at commit `2dc9800`.

```python
from datetime import date

from pitstore.ingest.boc import BankOfCanada

boc = BankOfCanada(start=date(2024, 3, 4), end=date(2024, 4, 5))
batches = list(boc.fetch())
boc.days_without_rate  # (date(2024, 3, 29),), which was Good Friday
```

- **Known at 16:30 in New York** on the day of the rate, when the bank publishes it. That's a rule and not something the API says.
- **Days without a rate are skipped, never filled in.** `days_without_rate` lists them: days that were sent empty, and weekdays that are missing between the first and the last day. Most are bank holidays.
- **Corrections can't be seen.** The API gives today's value of every day. If the bank changed one later, it looks as if it had always been so.
- **An answer in an unknown shape is an error.** A rate that isn't a positive number, a day that comes twice or a renamed series stops the ingest.

## SEC

`pitstore.ingest.sec.SecFundamentals` reads the SEC's company facts for a list of companies, given as ticker and 10-digit SEC number. It ran against the live service on 22 December 2026 at commit `2dc9800`, for AAPL, MSFT and JNJ. Everything else was tested on recorded answers.

```python
from pitstore.ingest.sec import SecFundamentals

sec = SecFundamentals({"AAPL": "0000320193"})
batches = list(sec.fetch())
sec.skipped  # what was left out and how often, such as {"not in US dollars": 146}
sec.without_acceptance  # filings without an acceptance time
```

The SEC wants a name and an email address with every request. They're read from the environment variable `SEC_USER_AGENT`; without it the source refuses to start. They're never printed.

| Field | Looked for in this order | Period |
|---|---|---|
| `shares_outstanding` | `dei:EntityCommonStockSharesOutstanding`, `us-gaap:CommonStockSharesOutstanding` | The day of the count |
| `book_equity` | `us-gaap:StockholdersEquity`, the same including minorities, `ifrs-full:EquityAttributableToOwnersOfParent` | The balance date |
| `net_income_q`, `net_income_fy` | `us-gaap:NetIncomeLoss`, `us-gaap:ProfitLoss`, `ifrs-full:ProfitLossAttributableToOwnersOfParent` | 80 to 120 days, or 350 to 380 |

- **Known when the SEC accepted the filing**, to the second, from the header of that filing. The SEC's list of submissions has a time as well, but it's often off, and a time that's too early would show the future. If there's no header, or no time in it, the figure counts as known at 23:59:59 in New York on the filing date, which can only be late. Any other trouble with a header stops the ingest.
- **A correction is a new row.** The first filing with a figure makes a row, and so does each later one with another value. That includes changes in rounding: Shopify's loss for 2022 was 3,460,418,000 dollars in one report and 3,460,000,000 in the next. Repeated values add nothing.
- **The length of the period decides what a figure is**, not the type of report. Quarterly reports also give six and nine months; those are never stored.
- **The fourth quarter is usually missing.** Most companies only report the full year, and pitstore doesn't subtract to fill the gap.
- **Twelve months that aren't a fiscal year** look the same as one. A company that reports the last twelve months every quarter gets those in `net_income_fy`.
- **Share counts come from the cover page.** Without one, only the newest count in a filing is used, because reports after a split repeat old counts in new shares. A company with several classes of shares may have no count at all.
- **Only US dollars.** Figures in other currencies are left out and counted, since a row doesn't say its currency.
- **Typing errors are left out and counted**: periods that were not over when the report was filed, and two values for one period in the same filing.

## Tiingo

`pitstore.ingest.tiingo.TiingoPrices` reads daily prices of US stocks. **Nothing here has been checked against the live service yet.** It follows Tiingo's [description](https://www.tiingo.com/documentation/end-of-day), and the tests use invented numbers in that shape.

It needs a free key in the environment variable `TIINGO_API_KEY`. Tiingo's licence doesn't allow sharing its data, so keep a store with it out of any public repository.

| Tiingo's column | Field | Known at |
|---|---|---|
| `close`, `volume` | `close`, `volume` | 20:00 in New York on that day, when exchanges stop sending corrections |
| `splitFactor`, unless it's 1 | `split` | 09:30 in New York on the ex-date |
| `divCash`, unless it's 0 | `dividend` | 09:30 in New York on the ex-date |

The adjusted columns are never read. They're worked out with every split and dividend up to today, so they contain the future.

- **The history wasn't really known then.** It's downloaded today, so `known_at` is a rule and not a fact. If Tiingo corrected a price since, the correction looks as if it had always been there.
- **Splits and dividends look as if nobody knew them before the ex-date.** They're announced days or weeks earlier, but Tiingo gives no announcement date. So a question asked in between doesn't see them.
- **Tickers change, and pitstore doesn't follow.** An entity is a ticker from a fixed list. After a renaming its history may be missing, or belong to another company that had the ticker before.
- **A spin-off may look like a split.** Tiingo uses `splitFactor` for some other distributions too. That's right for prices, but `mkt_cap` would count shares that don't exist.
- **Today is never asked for**, because its price may still be corrected. Without an `end` the newest day is yesterday.
- **Days without a price are left out and counted** in `skipped`.

### The limit of the free plan

Tiingo's free plan allowed 50 requests an hour and 1,000 a day in December 2026. One ticker is one request, so the whole list takes more than one hour. Each answer is kept in a folder, by default `~/.cache/pitstore/tiingo`. When the limit is reached, the source stops and says how far it got; the same command an hour later carries on from there. No rows are stored until every ticker is there.

Without an `end`, the question is a new one after midnight in New York and starts again. The message at the limit says which `--end` to add then, so that it carries on instead. Kept answers are used for as long as they're there: delete the folder to download them again.

## How requests are made

All sources share `pitstore.ingest.http.HttpClient`:

- 10 seconds to connect, and 30 seconds without receiving anything, before a try counts as failed.
- Timeouts, broken connections, 429 and 5xx answers are tried up to 4 times, 1, 2 and 4 seconds apart or as long as the server asks. If it asks for more than a minute, the ingest stops and says so. Tiingo's 429 means that the limit of the plan is reached, so it's never tried again.
- Other refusals, such as 404, are final.
- Each source has its own rate limit, and retries count towards it. The Bank of Canada gets at most one request a second, Tiingo two, the SEC five.
- The user agent is `pitstore/<version>` and nothing else, except for the SEC. Error messages leave out headers and the query, since those can hold a key.

Tests never use the network. They run on [recorded and invented answers](../tests/fixtures/README.md).
