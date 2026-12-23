"""Appending rows: files are only ever added, and an ingest is there completely or not at all."""

import hashlib
import json
import multiprocessing
import os
import re
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pytest

from pitstore.errors import InvalidPath, InvalidRows, SnapshotNotFound, UnknownField
from pitstore.layout import parse_data_path
from pitstore.manifest import canonical_json
from pitstore.model import SCHEMA, SORT_KEY, SOURCE_SCHEMA, group_of
from pitstore.parquet import read_table, rows_digest, write_table
from pitstore.storage import DamagedStore, StoreLocked, open_storage
from pitstore.storage import s3 as s3_module
from pitstore.storage.files import LocalFiles
from pitstore.synthetic import generate
from tests import golden
from tests.test_storage_s3 import (
    BACKENDS,
    CONFIG,
    Place,
    S3Path,
    a_place,
    at_every_name,
    contents,
    open_at,
)

RAW = {"prices.csv": b"a,b\n1,2\n", "daily/one.json": b"{}"}
SETTINGS = {"seed": "7", "entities": "2"}


@pytest.fixture(params=BACKENDS)
def place(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Place]:
    with a_place(request.param, tmp_path) as found:
        yield found


@pytest.fixture(scope="module")
def rows() -> pa.Table:
    return generate(seed=7, entities=2, years=2)


@pytest.fixture(scope="module")
def other() -> pa.Table:
    return generate(seed=8, entities=2, years=2)


def tree(root: Place) -> dict[str, str]:
    """Every file that belongs to the store, with its hash."""
    return {name: hashlib.sha256(content).hexdigest() for name, content in contents(root).items()}


def stored(root: Place) -> pa.Table:
    files = contents(root)
    tables = [read_table(files[name]) for name in files if name.startswith("data/")]
    return pa.concat_tables(tables).sort_by([(name, "ascending") for name in SORT_KEY])


def record(root: Place, ingest_id: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((root / f"ingests/{ingest_id}.json").read_bytes())
    return found


def test_the_id_is_the_golden_one(place: Place) -> None:
    table = golden.rows().select(SOURCE_SCHEMA.names)
    first = open_at(place).append("synthetic", table)
    assert first == f"000001-synthetic-{golden.expected()['rows'][:8]}"


def test_rows_come_back_with_their_id(place: Place, rows: pa.Table) -> None:
    ingest_id = open_at(place).append("synthetic", rows)
    back = stored(place)
    assert back.schema == SCHEMA
    assert back["ingest_id"].unique().to_pylist() == [ingest_id]
    assert back.num_rows == rows.num_rows
    assert rows_digest(back) == rows_digest(rows)


def test_files_are_split_by_group_and_year(place: Place, rows: pa.Table) -> None:
    ingest_id = open_at(place).append("synthetic", rows)
    files = {name: held for name, held in contents(place).items() if name.startswith("data/")}
    for name, content in files.items():
        table = read_table(content)
        path = parse_data_path(name)
        assert path.ingest_id == ingest_id
        assert {day.year for day in table["valid_from"].to_pylist()} == {path.year}
        assert {group_of(field) for field in table["field"].to_pylist()} == {path[:2]}
        assert content == write_table(table)
    groups = {parse_data_path(name)[:2] for name in files}
    assert groups >= {("facts", "price"), ("universe", "membership")}


def test_the_record_names_everything_and_nothing_else(place: Place, rows: pa.Table) -> None:
    ingest_id = open_at(place).append("synthetic", rows, RAW, SETTINGS)
    found = record(place, ingest_id)
    files = found.pop("files")
    raw = found.pop("raw")
    assert found == {
        "format": 1,
        "ingest_id": ingest_id,
        "source": "synthetic",
        "settings": SETTINGS,
        "rows": rows.num_rows,
        "rows_sha256": rows_digest(rows),
    }
    assert sum(entry["rows"] for entry in files) == rows.num_rows
    listed = {entry["path"]: entry["sha256"] for entry in files + raw}
    on_disk = tree(place)
    del on_disk[f"ingests/{ingest_id}.json"]
    assert listed == on_disk
    assert (place / f"raw/{ingest_id}/daily/one.json").read_bytes() == b"{}"
    content = (place / f"ingests/{ingest_id}.json").read_bytes()
    assert content == canonical_json(json.loads(content))


def test_a_record_can_be_read(place: Place, rows: pa.Table) -> None:
    storage = open_at(place)
    ingest_id = storage.append("synthetic", rows, RAW, SETTINGS)
    assert storage.record(ingest_id) == record(place, ingest_id)
    with pytest.raises(SnapshotNotFound, match="000009-synthetic-00000000"):
        storage.record("000009-synthetic-00000000")
    with pytest.raises(InvalidPath):
        storage.record("../LATEST")
    (place / f"ingests/{ingest_id}.json").write_bytes(b"{}")
    with pytest.raises(DamagedStore, match=ingest_id):
        storage.record(ingest_id)


def test_folder_and_order_do_not_matter(place: Place, rows: pa.Table) -> None:
    backwards = rows.take(pa.array(range(rows.num_rows - 1, -1, -1)))
    pieces = pa.concat_tables([backwards.slice(0, 11), backwards.slice(11)])
    here, there = place / "here", place / "some where" / "else"
    open_at(here).append("synthetic", rows, RAW, {"a": "1", "b": "2"})
    open_at(there).append("synthetic", pieces, dict(reversed(RAW.items())), {"b": "2", "a": "1"})
    assert tree(here) == tree(there)


def test_nothing_that_exists_ever_changes(place: Place, rows: pa.Table, other: pa.Table) -> None:
    storage = open_at(place)
    first = storage.append("synthetic", rows, RAW)
    before = tree(place)
    second = storage.append("synthetic", other, RAW)
    after = tree(place)
    assert (first[:7], second[:7]) == ("000001-", "000002-")
    assert {path: after[path] for path in before} == before
    assert all(second in path for path in after.keys() - before.keys())
    assert storage.ingests() == [first, second]


def test_the_same_rows_again_change_nothing(place: Place, rows: pa.Table, other: pa.Table) -> None:
    storage = open_at(place)
    first = storage.append("synthetic", rows, RAW)
    second = storage.append("synthetic", other)
    before = tree(place)
    shuffled = rows.take(pa.array(range(rows.num_rows - 1, -1, -1)))
    assert storage.append("synthetic", shuffled, {"new.csv": b""}, SETTINGS) == first
    assert open_at(place).append("synthetic", other) == second
    assert tree(place) == before


def test_a_short_digest_in_common_is_not_the_same_rows(
    place: Place, rows: pa.Table, other: pa.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "pitstore.storage.store.rows_digest", lambda table: "ab" * 4 + rows_digest(table)[8:]
    )
    storage = open_at(place)
    ids = [storage.append("synthetic", table) for table in (rows, other, rows)]
    assert ids == ["000001-synthetic-abababab", "000002-synthetic-abababab", ids[0]]


class Crash(BaseException):
    """Not an Exception, so nothing can catch it by accident."""


def crash_at(monkeypatch: pytest.MonkeyPatch, step: int, *, after: bool) -> None:
    """Stop at the `step`-th file, just before or just after it gets its name."""
    seen = 0

    def stopping(give_name: Callable[[], None]) -> None:
        nonlocal seen
        seen += 1
        if seen == step and not after:
            raise Crash
        give_name()
        if seen == step:
            raise Crash

    at_every_name(monkeypatch, stopping)


@pytest.mark.parametrize("after", [False, True])
def test_a_crash_leaves_nothing_visible_and_can_be_repeated(
    place: Place, rows: pa.Table, other: pa.Table, after: bool
) -> None:
    clean = place / "clean"
    for table in (other, rows):
        open_at(clean).append("synthetic", table, RAW)
    wanted = tree(clean)
    files = sum("000002-" in path for path in wanted)
    assert files > 5
    for step in range(1, files + 1):
        root = place / f"crash-{step}"
        storage = open_at(root)
        first = storage.append("synthetic", other, RAW)
        before = tree(root)
        with pytest.MonkeyPatch.context() as patch:
            crash_at(patch, step, after=after)
            with pytest.raises(Crash):
                storage.append("synthetic", rows, RAW)
        complete = after and step == files  # the record was there, only the tidying wasn't done
        assert len(storage.ingests()) == (2 if complete else 1)
        assert storage.ingests()[0] == first
        found = tree(root)
        assert {path: found[path] for path in before} == before
        storage.append("synthetic", rows, RAW)
        assert tree(root) == wanted


def test_leftovers_of_a_crash_do_not_mix_with_the_next_try(
    place: Place, rows: pa.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = open_at(place / "crashed")
    with monkeypatch.context() as patch:
        crash_at(patch, 3, after=True)
        with pytest.raises(Crash):
            storage.append("synthetic", rows, {".a": b"old", "a": b"old"})
    raw = {".a": b"new", "a/b": b"new"}
    storage.append("synthetic", rows, raw)
    open_at(place / "clean").append("synthetic", rows, raw)
    assert tree(place / "crashed") == tree(place / "clean")


def test_an_existing_file_is_never_opened_for_writing(tmp_path: Path) -> None:
    files = LocalFiles(tmp_path)
    files.write_new("data/x", b"first")
    with pytest.raises(FileExistsError):
        files.write_new("data/x", b"second")
    assert files.read("data/x") == b"first"
    (tmp_path / ".new").unlink()
    os.link(tmp_path / "data/x", tmp_path / ".new")  # as after a crash between two steps
    files.write_new("data/y", b"third")
    assert files.read("data/x") == b"first"
    assert files.read("data/y") == b"third"


def _append(root: str, seed: int, start: Any, stop_early: bool = False) -> None:
    table = generate(seed=seed, entities=2, years=2)
    storage = open_storage(root, CONFIG if root.startswith("s3://") else None)
    if stop_early:
        with pytest.MonkeyPatch.context() as patch:
            at_every_name(patch, lambda _: os._exit(3))
            storage.append("synthetic", table)
    start.wait()
    storage.append("synthetic", table)


def test_several_processes_at_once(place: Place) -> None:
    spawn = multiprocessing.get_context("spawn")
    seeds = [1, 2, 3, 1, 2, 3]
    start = spawn.Barrier(len(seeds))
    workers = [spawn.Process(target=_append, args=(str(place), seed, start)) for seed in seeds]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(120)
    assert [worker.exitcode for worker in workers] == [0] * len(seeds)
    ids = open_at(place).ingests()
    assert [ingest_id[:7] for ingest_id in ids] == ["000001-", "000002-", "000003-"]
    digests = {rows_digest(generate(seed=seed, entities=2, years=2)) for seed in (1, 2, 3)}
    assert {record(place, ingest_id)["rows_sha256"] for ingest_id in ids} == digests


def test_a_process_that_dies_leaves_nothing_visible(
    place: Place, rows: pa.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawn = multiprocessing.get_context("spawn")
    worker = spawn.Process(target=_append, args=(str(place), 7, None, True))
    worker.start()
    worker.join(120)
    assert worker.exitcode == 3
    storage = open_at(place)
    assert storage.ingests() == []
    if isinstance(place, S3Path):  # the one thing a folder does better: its lock goes too
        monkeypatch.setattr(s3_module, "PATIENCE", 0.2)
        with pytest.raises(StoreLocked):
            open_at(place).append("synthetic", rows)
        (left,) = (place / ".lock").below()
        (place / ".lock" / left).unlink()
    assert storage.append("synthetic", rows)[:7] == "000001-"


def test_refused_rows_leave_no_trace(place: Place, rows: pa.Table) -> None:
    root = place / "store"
    storage = open_at(root)
    unknown = rows.slice(0, 1).set_column(1, "field", pa.array(["clsoe"]))
    twice = pa.concat_tables([rows, rows.slice(0, 1)])
    with_id = rows.append_column("ingest_id", pa.nulls(rows.num_rows, pa.string()))
    for source, table, error, words in [
        ("synthetic", unknown, UnknownField, "clsoe"),
        ("synthetic", twice, InvalidRows, "twice"),
        ("synthetic", with_id, InvalidRows, "ingest_id"),
        ("synthetic", rows.slice(0, 0), InvalidRows, "no rows"),
        ("tiingo", rows, InvalidRows, "tiingo"),
    ]:
        with pytest.raises(error, match=words):
            storage.append(source, table)
    assert not root.exists()
    assert storage.ingests() == []


@pytest.mark.parametrize(
    "names", [["../x"], ["/x"], ["a//b"], ["a.csv", "A.csv"], ["\u00e9", "e\u0301"], ["a", "a/b"]]
)
def test_raw_names_that_cannot_be_files_side_by_side(
    place: Place, rows: pa.Table, names: list[str]
) -> None:
    root = place / "store"
    with pytest.raises(InvalidPath):
        open_at(root).append("synthetic", rows, dict.fromkeys(names, b""))
    assert not root.exists()


def test_settings_and_raw_files_are_checked_before_anything_is_written(
    place: Place, rows: pa.Table
) -> None:
    root = place / "store"
    storage = open_at(root)
    settings: list[Any] = [{"seed": 7}, {7: "seed"}, {"path": None}, {"name": "\ud800"}]
    for wrong in settings:
        with pytest.raises((TypeError, ValueError), match="setting"):
            storage.append("synthetic", rows, RAW, wrong)
    raws: list[Any] = [{"a": "text"}, {"a": None}, {"\ud800": b""}]
    for wrong in raws:
        with pytest.raises((TypeError, ValueError), match="raw"):
            storage.append("synthetic", rows, wrong)
    assert not root.exists()


@pytest.mark.parametrize("year", [999, 1])
def test_years_that_have_no_folder_are_refused(place: Place, rows: pa.Table, year: int) -> None:
    root = place / "store"
    row = rows.filter(pc.equal(rows["field"], "shares_outstanding")).slice(0, 1)
    old = pa.array([date(year, 12, 31)], pa.date32())
    old_row = row.set_column(row.column_names.index("valid_from"), "valid_from", old)
    with pytest.raises(InvalidRows, match=f"valid_from.*{year}"):
        open_at(root).append("synthetic", pa.concat_tables([rows, old_row]), RAW)
    assert not root.exists()


def test_unrelated_files_are_not_ingests(place: Place, rows: pa.Table, other: pa.Table) -> None:
    storage = open_at(place)
    first = storage.append("synthetic", rows)
    names = ["notes.json", ".DS_Store", f"._{first}.json", f"{first} copy.json", f"{first}.txt"]
    for name in [*names, f"old/{first}.json", "999999-synthetic-0a1b2c3d.json.bak"]:
        path = place / "ingests" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"")
    assert storage.ingests() == [first]
    assert storage.append("synthetic", rows) == first
    assert storage.append("synthetic", other)[:7] == "000002-"


def test_the_example_on_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    page = (Path(__file__).parents[1] / "docs/storage.md").read_text()
    monkeypatch.chdir(tmp_path)
    names: dict[str, Any] = {}
    first, comparing = re.findall(r"```python\n(.*?)```", page, re.DOTALL)
    exec(first, names)
    assert re.findall(r"\d{6}-synthetic-[0-9a-f]{8}", page) == [names["ingest_id"]]
    assert names["storage"].snapshots() == [names["snapshot"]]
    shown = re.findall(r"\b[0-9a-f]{12}\b", page)
    assert shown == [names["snapshot"][:12]]
    exec(comparing, names)
    printed = capsys.readouterr().out.splitlines()
    assert printed[0] == f"from {names['snapshot']}"
    assert any(line.startswith("facts/price ") for line in printed)


def test_a_url_is_not_taken_for_a_folder() -> None:
    with pytest.raises(ValueError, match="ftp://host"):
        open_storage("ftp://host/prefix")


def test_a_relative_root_stays_where_it_was(
    tmp_path: Path, rows: pa.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path)
    storage = open_storage("store")
    monkeypatch.chdir(tmp_path / "elsewhere")
    storage.append("synthetic", rows)
    assert (tmp_path / "store/ingests").is_dir()
