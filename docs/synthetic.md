# Synthetic data

`pitstore.synthetic` makes market data that looks real enough to do research on and is full of traps. All tests use it, so none of them needs the network or a key.

```python
from pitstore.synthetic import events, generate

rows = generate(seed=7, entities=20, years=15)  # a PyArrow table
traps = events(seed=7, entities=20, years=15)  # what to look out for in it
```

The same arguments give the same rows on every machine. Prices are whole cents, returns are picked from a table by random integers, and the random numbers come from a few lines in the module itself. No sum of floating-point numbers is involved. A hash in `tests/golden` checks this on Linux x64, Linux ARM and macOS ARM.

It proves nothing about markets: the returns are independent noise with a small upward drift.

## What's in it

The data always ends on 31 December 2019 and has 2 to 50 years. Sessions are those of the New York Stock Exchange.

| Entity | Fields | Known |
|---|---|---|
| `SYN000001` onwards | `close`, `volume`: raw, never adjusted | 18:00 New York time on the session |
| | `split`, `dividend` on their ex-date | when announced, 08:30 New York time |
| | `shares_outstanding`, `book_equity`, `net_income_q`, `net_income_fy` | when filed: 25 to 44 days after the quarter ends, 45 to 74 after the year |
| | `synth_all`: membership of the universe | the evening before the first session; a departure 10 sessions ahead |
| `USDCAD` | `fx_usdcad` | 16:30 New York time |

About half of the entities without a trap of their own pay a dividend every quarter. An entity's numbers don't depend on how many others there are, so `SYN000001` to `SYN000020` are the same in a set of 20 and in a set of 200.

## The traps

Every block of 20 entities has each of these once. Which entity gets which depends on the seed.

| `kind` | What happens | What a careless query does |
|---|---|---|
| `restatement` | A year's income is lowered months later | Uses the new number before it was published |
| `split_known_early` | A split is announced 40 sessions ahead | Adjusts prices before the ex-date |
| `split_known_late` | A split is announced 3 sessions ahead. `facts["asof"]` is a moment when nobody knew | Adjusts the history with a split from the future |
| `split_and_dividend` | Both on one ex-date; the dividend is per new share | Mixes up old and new shares in the factor |
| `delisting` | An entity stops trading and leaves the universe | Leaves it out of the past as well |
| `withdrawal` | A book equity is taken back, so there's no value until the next report | Falls back to the older value |
| `missing_price` | One session has no close and no volume | Counts rows instead of sessions |
| `shares_before_split` | At `facts["asof"]` the newest share count is older than a split | Gets a market value that's too small by the ratio |

With fewer than 20 entities some traps are missing.

## Working out an answer by hand

Each event has the numbers in `facts` and the same in words in `text`:

```bash
uv run python -c "
from pitstore.synthetic import events
for event in events(seed=7, entities=20, years=15):
    print(event.text)"
```

```text
SYN000010 reports a net income of 176003319 for 2018 at 2019-02-25 21:34:00+00:00 and restates it to 154881921 at 2019-07-29 20:28:00+00:00.
SYN000006 splits 4-for-1 with ex-date 2014-07-29, known at 2014-06-02 12:30:00+00:00; raw close 1260.72 on 2014-07-28 and 315.72 on the ex-date.
SYN000009 splits 3-for-1 with ex-date 2013-08-14, known at 2013-08-09 12:30:00+00:00; raw close 431.39 on 2013-08-13 and 142.80 on the ex-date; nobody knew at 2013-08-01 00:00:00+00:00.
SYN000018 splits 2-for-1 with ex-date 2009-04-01, known at 2009-03-11 12:30:00+00:00; raw close 376.28 on 2009-03-31 and 176.33 on the ex-date; a dividend of 2.92 per new share the same day.
SYN000003 trades for the last time on 2015-04-01 and is out of synth_all from 2015-04-02, known at 2015-03-18 21:00:00+00:00.
SYN000013 reports a book equity of 2076825502 for 2012-09-30 at 2012-11-02 20:26:00+00:00 and withdraws it at 2012-11-16 21:19:00+00:00; until the next report there is no value.
SYN000004 has no close and no volume on 2011-06-02.
SYN000008 splits 2-for-1 on 2010-03-24, but at 2010-03-27 00:00:00+00:00 the newest share count is 301515717 for 2009-12-31, from before the split; the close is 86.46.
```

For example, what is `SYN000008` worth in the last line? The share count is from before the 2-for-1 split and the close is from after it, so it's 301,515,717 × 2 × 86.46 = 52,138,097,783.64 dollars. Without the split it would come out at half of that.
