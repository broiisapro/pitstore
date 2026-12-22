"""The only way a Parquet file is made: the same rows always give the same bytes.

Snapshot ids are hashes of files, so nothing here may depend on the order rows arrive in,
the machine or the time. PyArrow writes its own version into each file, which is why
`pyproject.toml` pins it exactly. `tests/golden` holds the hashes that prove it and says
how to renew them after an upgrade.
"""

import hashlib
from collections.abc import Sequence

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from pitstore.model import SORT_KEY, SOURCE_SCHEMA

ROW_GROUP_ROWS = 65_536
"""Small enough that a question about one entity skips most of a file."""


def write_table(table: pa.Table, *, sort_key: Sequence[str] = SORT_KEY) -> bytes:
    """The table as a Parquet file, sorted by `sort_key` and then by its other columns."""
    sink = pa.BufferOutputStream()
    pq.write_table(
        _sorted(table, sort_key).replace_schema_metadata(None),
        sink,
        row_group_size=ROW_GROUP_ROWS,
        version="2.6",
        data_page_version="1.0",
        compression="zstd",
        compression_level=3,
        use_dictionary=True,
        write_statistics=True,
        store_schema=False,
    )
    content: bytes = sink.getvalue().to_pybytes()
    return content


def read_table(content: bytes) -> pa.Table:
    """The rows of a file made by `write_table`."""
    return pq.read_table(pa.BufferReader(content))


def rows_digest(table: pa.Table) -> str:
    """SHA-256 of the rows themselves, in any order and without their `ingest_id`.

    It recognises rows that were ingested before. It doesn't go through Parquet, so it
    stays the same when PyArrow changes.
    """
    rows = _sorted(table.select(SOURCE_SCHEMA.names), SORT_KEY)
    digest = hashlib.sha256(rows.num_rows.to_bytes(8, "little"))
    for name in SOURCE_SCHEMA.names:
        column = rows[name]
        digest.update(_bytes(pc.is_valid(column), "u1"))
        if pa.types.is_string(column.type):
            text = pc.fill_null(column, "")
            digest.update(_bytes(pc.binary_length(text), "<i4"))
            for chunk in text.chunks:
                digest.update("".join(chunk.to_pylist()).encode())
        elif pa.types.is_floating(column.type):
            digest.update(_bytes(pc.fill_null(column, 0.0), "<f8"))
        else:
            whole = pa.int32() if pa.types.is_date32(column.type) else pa.int64()
            digest.update(_bytes(pc.fill_null(column.cast(whole), 0), "<i8"))
    return digest.hexdigest()


def _sorted(table: pa.Table, sort_key: Sequence[str]) -> pa.Table:
    """In order, in one piece. Every column takes part, so equal keys can't swap places."""
    names = [name for name in sort_key if name in table.column_names]
    names += [name for name in table.column_names if name not in names]
    return table.sort_by([(name, "ascending") for name in names]).combine_chunks()


def _bytes(column: pa.ChunkedArray, kind: str) -> bytes:
    return np.asarray(column.to_numpy()).astype(kind).tobytes()
