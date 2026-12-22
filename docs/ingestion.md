# Ingestion

Sources in `pitstore/ingest/` turn what a provider sends into rows with both clocks: the period a value describes, and when it became known. The rules for the second clock are in `configs/policies.yaml` and explained in [Architecture](architecture.md).

| Source | What it gives | State |
|---|---|---|
| Bank of Canada | `fx_usdcad` | built |
| SEC | Shares outstanding, book equity, net income | planned |
| Tiingo | Raw prices and volume, splits, dividends | planned |

Every source has the same three parts, described by `pitstore.interfaces.Source`: a `name`, `fetch()` for the rows and `raw()` for the files exactly as they were sent. Nothing is downloaded until one of them is called.

## Bank of Canada

`pitstore.ingest.boc.BankOfCanada` reads the series [`FXUSDCAD`](https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json): Canadian dollars per US dollar, one average rate per business day since January 2017. It needs no key.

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

## How requests are made

All sources share `pitstore.ingest.http.HttpClient`:

- 10 seconds to connect, and 30 seconds without receiving anything, before a try counts as failed.
- Timeouts, broken connections, 429 and 5xx answers are tried up to 4 times, 1, 2 and 4 seconds apart or as long as the server asks. If it asks for more than a minute, the ingest stops and says so.
- Other refusals, such as 404, are final.
- Each source has its own rate limit, and retries count towards it. The Bank of Canada gets at most one request a second.
- The user agent is `pitstore/<version>` and nothing else. Error messages leave out headers and the query, since those can hold a key.

Tests never use the network. They run on [recorded answers](../tests/fixtures/README.md).
