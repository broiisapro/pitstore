"""The same rows always give the same bytes."""

import random
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from pitstore.model import SCHEMA, SORT_KEY, SOURCE_SCHEMA
from pitstore.parquet import ROW_GROUP_ROWS, read_table, rows_digest, write_table
from tests import golden


@pytest.fixture(scope="module")
def table() -> pa.Table:
    return golden.rows()


@pytest.fixture(scope="module")
def shuffled(table: pa.Table) -> pa.Table:
    order = list(range(table.num_rows))
    random.Random(1).shuffle(order)
    return table.take(pa.array(order))


def with_value(table: pa.Table, row: int, value: float | None) -> pa.Table:
    values = table["value"].to_pylist()
    values[row] = value
    place = SCHEMA.get_field_index("value")
    return table.set_column(place, "value", pa.array(values, pa.float64()))


def test_golden_hashes() -> None:
    assert golden.compute() == golden.expected()


def test_order_and_chunks_of_the_input_do_not_matter(table: pa.Table, shuffled: pa.Table) -> None:
    content = write_table(table)
    assert write_table(shuffled) == content
    pieces = pa.concat_tables([shuffled.slice(0, 7), shuffled.slice(7, 90_000)])
    pieces = pa.concat_tables([pieces, shuffled.slice(90_007)])
    assert pieces["value"].num_chunks == 3
    assert write_table(pieces) == content
    assert rows_digest(pieces) == rows_digest(table)


def test_one_changed_value_changes_everything(table: pa.Table) -> None:
    before = table["value"][77_777].as_py()
    for value in (before + 0.01, None):
        changed = with_value(table, 77_777, value)
        assert write_table(changed) != write_table(table)
        assert rows_digest(changed) != rows_digest(table)


def test_reading_gives_back_the_rows_in_order(table: pa.Table, shuffled: pa.Table) -> None:
    back = read_table(write_table(shuffled))
    assert back.schema.equals(SCHEMA, check_metadata=True)
    assert back.equals(table.sort_by([(name, "ascending") for name in SORT_KEY]))


def test_duckdb_reads_the_same_types(table: pa.Table, tmp_path: Path) -> None:
    path = tmp_path / "rows.parquet"
    path.write_bytes(write_table(table))
    with duckdb.connect() as connection:
        found = connection.execute(
            "SELECT typeof(known_at), typeof(valid_from), count(*) OVER () FROM read_parquet(?)"
            " LIMIT 1",
            [str(path)],
        ).fetchone()
    assert found == ("TIMESTAMP WITH TIME ZONE", "DATE", table.num_rows)


def test_files_have_small_row_groups(table: pa.Table) -> None:
    metadata = pq.read_metadata(pa.BufferReader(write_table(table)))
    assert table.num_rows > ROW_GROUP_ROWS
    assert metadata.row_group(0).num_rows == ROW_GROUP_ROWS
    assert metadata.metadata is None


def test_other_tables_can_be_written_with_their_own_key() -> None:
    result = pa.table({"entity_id": ["B", "A", "A"], "value": [1.0, 3.0, 2.0]})
    back = read_table(write_table(result, sort_key=["entity_id"]))
    assert back.to_pydict() == {"entity_id": ["A", "A", "B"], "value": [2.0, 3.0, 1.0]}


def test_no_rows() -> None:
    assert read_table(write_table(SCHEMA.empty_table())).schema == SCHEMA


def test_digest_ignores_the_ingest_id_and_sees_everything_else(table: pa.Table) -> None:
    few = table.slice(1000, 5)  # from a day where no column is empty
    assert rows_digest(few) == rows_digest(few.select(SOURCE_SCHEMA.names))
    digests = {rows_digest(few), rows_digest(few.slice(1)), rows_digest(few.slice(0, 0))}
    for name in SOURCE_SCHEMA.names:
        if few[name].null_count < few.num_rows:
            other = few.set_column(few.column_names.index(name), name, pa.nulls(5, few[name].type))
            digests.add(rows_digest(other))
    assert len(digests) == 10


def test_digest_cannot_be_fooled_by_moving_text_between_rows() -> None:
    def named(*entities: str) -> pa.Table:
        row = dict.fromkeys(SOURCE_SCHEMA.names)
        return pa.Table.from_pylist([row | {"entity_id": name} for name in entities], SOURCE_SCHEMA)

    assert rows_digest(named("AB", "C")) != rows_digest(named("A", "BC"))
