# The web API

For programs that aren't written in Python, or don't have the files of a store. It answers the same two questions as [`PitStore`](queries.md) with the same values.

```bash
uv sync --extra serve
uv run pitstore serve --root ./store
```

The server listens on `127.0.0.1`, port 8808. It can't be reached from another machine, and there is no setting for that: it has no accounts and no encryption. The store is chosen when it starts, and nothing in a request can name another one.

It stops on Ctrl-C and on `kill`, after at most 5 more seconds for answers that are being sent. A port that is taken and a store without a snapshot are errors right at the start; the address is printed only once the server can be reached. `--port 9000` takes another port, and `--config` names the settings of a [store on S3](storage.md#on-s3). From Python it's `pitstore.service.serve('./store', port=9000)`.

## From Python

`PitClient` has `features` and `history` with the arguments of `PitStore`, and raises the same errors for the same mistakes. It needs no extra packages.

```python
from pitstore.service import PitClient

with PitClient("http://127.0.0.1:8808") as pit:
    pit.features(universe="synth_all", fields=["close_adj", "ret_21d"], asof="2018-06-29T22:00:00Z")
    pit.history("SYN000001", "close_adj", "2018-06-25", "2018-06-29", asof="2018-06-29T22:00:00Z")
    pit.snapshot_id  # where the last answer came from
```

`examples/client_demo.py` asks both on synthetic data and prints the tables. If the server can't be reached or its answer breaks off, that's a `ServiceError`, never a shorter table.

## From anything else

| Request | Needed | Optional |
|---|---|---|
| `POST /v1/features` | `fields`, `asof`, and `universe` or `entities` | `snapshot`, `lookback` |
| `POST /v1/history` | `entity`, `field`, `start`, `end`, `asof` | `snapshot` |

```bash
curl -X POST http://127.0.0.1:8808/v1/history \
  -H 'content-type: application/json' \
  -d '{"entity": "SYN000001", "field": "close", "start": "2018-06-25",
       "end": "2018-06-29", "asof": "2018-06-29T22:00:00Z"}' \
  -o closes.arrows
```

The body is JSON. The answer is an Arrow IPC stream (`application/vnd.apache.arrow.stream`), which Arrow libraries in most languages can read. The columns are those of `PitStore`.

The header `X-Pitstore-Snapshot` has the full id of the snapshot that answered. Send it back as `snapshot` to get the same answer after a new build.

An Arrow stream ends with the eight bytes `FF FF FF FF 00 00 00 00`. Some readers accept one that stops earlier, so check that your HTTP library reports broken connections, or look for those bytes.

### Refusals

| Status | Meaning |
|---|---|
| 422 | The question is wrong. The body is `{"error": "UnknownField", "detail": "unknown field 'clsoe'; there are ..."}` |
| 413 | The question is longer than 1,000,000 bytes |
| 400 | The request names another host than `127.0.0.1` or `localhost` |
| 503 | 32 questions are being worked out already. Ask again later |
| 500 | Trouble inside. The server's own output says what |

`error` is one of `AmbiguousSnapshot`, `CalendarError`, `NaiveTime`, `NoHistory`, `NotAList`, `SnapshotNotFound`, `UnknownField` and `ValueError`. Options that don't exist are refused as well, not ignored.

## Limits

One question can ask for 10,000 different entities, 100 different fields and 40,000 days at most. A universe with more members than that is refused too.

A cross-section is worked out for 500 entities at a time, and each part becomes a batch of the stream. What's longer than 1 MB waits in a temporary file until all parts are there. So the memory needed depends on the parts and not on the whole answer. This is measured with random numbers in place of a store, to see the server alone. The longest answer that the usual limits allow is the 8 MB one; for the others they were raised:

| Answer | Memory of the server, at most |
|---|---|
| none yet | 184 MB |
| 8 MB | 192 MB |
| 66 MB | 196 MB |
| 265 MB | 196 MB |

```bash
uv run python scripts/measure_server_memory.py
```

This was on 22 December 2026 on an Apple M5. Of two runs it's the one that needed more; the other ended at 190 MB. A series of one entity is worked out at once, because even 100 years of days are only about 1 MB.

The whole answer is worked out before it starts, so a wrong question always gets a refusal, and trouble inside a 500.
