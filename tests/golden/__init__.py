"""Hashes that must be the same on every machine, and the rows they come from.

`file` and `snapshot`: a different hash means that every existing snapshot id would change.
That's only right after a deliberate change of the file format or a new PyArrow, whose
version is written into each file. `rows` only changes with the way rows are hashed, and
`synthetic` with the generator. Then renew the hashes, commit them, and say so in the release notes:

    uv run python -m tests.golden

`tests/test_snapshot.py` has the id of a small snapshot of its own. Renew it as well.
The README shows snapshot ids too, and `tests/core/test_readme.py` fails until they're right.
"""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pyarrow as pa

from pitstore.layout import data_path, make_ingest_id
from pitstore.manifest import FileEntry, Manifest
from pitstore.model import SCHEMA
from pitstore.parquet import rows_digest, write_table
from pitstore.synthetic import generate

HASHES = Path(__file__).with_name("hashes.json")
ROWS = 150_000


def rows() -> pa.Table:
    """Enough rows for several row groups, from whole-number arithmetic only."""
    state = 7
    entities, fields, values, days, known = [], [], [], [], []
    start = date(2018, 1, 1)
    for number in range(ROWS):
        state = (state * 48_271) % 2_147_483_647
        entities.append(f"SYN{number % 500:06d}")
        fields.append("close" if number % 1000 < 500 else "volume")
        values.append(None if state % 997 == 0 else state % 1_000_000 / 100)
        day = start + timedelta(days=number // 1000)
        days.append(day)
        known.append(datetime(day.year, day.month, day.day, 23, tzinfo=UTC))
    columns = {
        "entity_id": entities,
        "field": fields,
        "value": values,
        "valid_from": days,
        "valid_to": [None if day.day == 1 else day + timedelta(days=1) for day in days],
        "known_at": known,
        "source": ["synthetic"] * ROWS,
        "ingest_id": ["000001-synthetic-00000000"] * ROWS,
    }
    return pa.table(columns, schema=SCHEMA)


def compute() -> dict[str, str]:
    table = rows()
    content = write_table(table)
    digest = rows_digest(table)
    path = data_path("facts", "price", 2018, make_ingest_id(1, "synthetic", digest))
    file_hash = hashlib.sha256(content).hexdigest()
    manifest = Manifest([FileEntry(path, file_hash, table.num_rows)])
    return {
        "file": file_hash,
        "rows": digest,
        "snapshot": manifest.snapshot_id,
        "synthetic": rows_digest(generate(7, 20, 3)),
    }


def expected() -> dict[str, str]:
    loaded: dict[str, str] = json.loads(HASHES.read_text())
    return loaded
