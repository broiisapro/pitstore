"""Appending rows: files are only ever added, and an ingest is there completely or not at all."""

import hashlib
import json
import multiprocessing
import os
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pytest

from pitstore.errors import InvalidPath, InvalidRows, SnapshotNotFound, UnknownField
from pitstore.manifest import canonical_json
from pitstore.model import SCHEMA, SORT_KEY, SOURCE_SCHEMA
from pitstore.parquet import read_table, rows_digest, write_table
from pitstore.storage import DamagedStore, open_storage
from pitstore.storage.files import LocalFiles
from pitstore.synthetic import generate
from tests import golden

RAW = {"prices.csv": b"a,b\n1,2\n", "daily/one.json": b"{}"}
SETTINGS = {"seed": "7", "entities": "2"}


@pytest.fixture(scope="module")
def rows() -> pa.Table:
    return generate(seed=7, entities=2, years=2)


@pytest.fixture(scope="module")
def other() -> pa.Table:
    return generate(seed=8, entities=2, years=2)


def tree(root: Path) -> dict[str, str]:
    """Every file that belongs to the store, with its hash."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file() and path.name != ".lock"
    }


def stored(root: Path) -> pa.Table:
    tables = [read_table(path.read_bytes()) for path in sorted(root.glob("data/*/*/*/*.parquet"))]
    return pa.concat_tables(tables).sort_by([(name, "ascending") for name in SORT_KEY])


def record(root: Path, ingest_id: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((root / f"ingests/{ingest_id}.json").read_bytes())
    return found


def test_the_id_is_the_golden_one(tmp_path: Path) -> None:
    table = golden.rows().select(SOURCE_SCHEMA.names)
    first = open_storage(str(tmp_path)).append("synthetic", table)
    assert first == f"000001-synthetic-{golden.expected()['rows'][:8]}"


def test_rows_come_back_with_their_id(tmp_path: Path, rows: pa.Table) -> None:
    ingest_id = open_storage(str(tmp_path)).append("synthetic", rows)
    back = stored(tmp_path)
    assert back.schema == SCHEMA
    assert back["ingest_id"].unique().to_pylist() == [ingest_id]
    assert back.num_rows == rows.num_rows
    assert rows_digest(back) == rows_digest(rows)


def test_files_are_split_by_group_and_year(tmp_path: Path, rows: pa.Table) -> None:
    ingest_id = open_storage(str(tmp_path)).append("synthetic", rows)
    for path in tmp_path.glob("data/*/*/*/*.parquet"):
        content = path.read_bytes()
        table = read_table(content)
        assert path.stem == ingest_id
        assert {day.year for day in table["valid_from"].to_pylist()} == {int(path.parent.name)}
        assert content == write_table(table)
    folders = {path.parent.as_posix() for path in tmp_path.glob("data/*/*/*")}
    assert f"{tmp_path.as_posix()}/data/facts/price" in folders
    assert f"{tmp_path.as_posix()}/data/universe/membership" in folders


def test_the_record_names_everything_and_nothing_else(tmp_path: Path, rows: pa.Table) -> None:
    ingest_id = open_storage(str(tmp_path)).append("synthetic", rows, RAW, SETTINGS)
    found = record(tmp_path, ingest_id)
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
    on_disk = tree(tmp_path)
    del on_disk[f"ingests/{ingest_id}.json"]
    assert listed == on_disk
    assert (tmp_path / f"raw/{ingest_id}/daily/one.json").read_bytes() == b"{}"
    content = (tmp_path / f"ingests/{ingest_id}.json").read_bytes()
    assert content == canonical_json(json.loads(content))


def test_a_record_can_be_read(tmp_path: Path, rows: pa.Table) -> None:
    storage = open_storage(str(tmp_path))
    ingest_id = storage.append("synthetic", rows, RAW, SETTINGS)
    assert storage.record(ingest_id) == record(tmp_path, ingest_id)
    with pytest.raises(SnapshotNotFound, match="000009-synthetic-00000000"):
        storage.record("000009-synthetic-00000000")
    with pytest.raises(InvalidPath):
        storage.record("../LATEST")
    (tmp_path / f"ingests/{ingest_id}.json").write_bytes(b"{}")
    with pytest.raises(DamagedStore, match=ingest_id):
        storage.record(ingest_id)


def test_folder_and_order_do_not_matter(tmp_path: Path, rows: pa.Table) -> None:
    backwards = rows.take(pa.array(range(rows.num_rows - 1, -1, -1)))
    pieces = pa.concat_tables([backwards.slice(0, 11), backwards.slice(11)])
    here, there = tmp_path / "here", tmp_path / "some where" / "else"
    open_storage(str(here)).append("synthetic", rows, RAW, {"a": "1", "b": "2"})
    open_storage(str(there)).append(
        "synthetic", pieces, dict(reversed(RAW.items())), {"b": "2", "a": "1"}
    )
    assert tree(here) == tree(there)


def test_nothing_that_exists_ever_changes(tmp_path: Path, rows: pa.Table, other: pa.Table) -> None:
    storage = open_storage(str(tmp_path))
    first = storage.append("synthetic", rows, RAW)
    before = tree(tmp_path)
    second = storage.append("synthetic", other, RAW)
    after = tree(tmp_path)
    assert (first[:7], second[:7]) == ("000001-", "000002-")
    assert {path: after[path] for path in before} == before
    assert all(second in path for path in after.keys() - before.keys())
    assert storage.ingests() == [first, second]


def test_the_same_rows_again_change_nothing(
    tmp_path: Path, rows: pa.Table, other: pa.Table
) -> None:
    storage = open_storage(str(tmp_path))
    first = storage.append("synthetic", rows, RAW)
    second = storage.append("synthetic", other)
    before = tree(tmp_path)
    shuffled = rows.take(pa.array(range(rows.num_rows - 1, -1, -1)))
    assert storage.append("synthetic", shuffled, {"new.csv": b""}, SETTINGS) == first
    assert open_storage(str(tmp_path)).append("synthetic", other) == second
    assert tree(tmp_path) == before


def test_a_short_digest_in_common_is_not_the_same_rows(
    tmp_path: Path, rows: pa.Table, other: pa.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "pitstore.storage.store.rows_digest", lambda table: "ab" * 4 + rows_digest(table)[8:]
    )
    storage = open_storage(str(tmp_path))
    ids = [storage.append("synthetic", table) for table in (rows, other, rows)]
    assert ids == ["000001-synthetic-abababab", "000002-synthetic-abababab", ids[0]]


class Crash(BaseException):
    """Not an Exception, so nothing can catch it by accident."""


def crash_at(monkeypatch: pytest.MonkeyPatch, step: int, *, after: bool) -> None:
    """Stop at the `step`-th file, just before or just after it gets its name."""
    link: Callable[..., None] = os.link
    seen = 0

    def stopping(*args: Any, **options: Any) -> None:
        nonlocal seen
        seen += 1
        if seen == step and not after:
            raise Crash
        link(*args, **options)
        if seen == step:
            raise Crash

    monkeypatch.setattr(os, "link", stopping)


@pytest.mark.parametrize("after", [False, True])
def test_a_crash_leaves_nothing_visible_and_can_be_repeated(
    tmp_path: Path, rows: pa.Table, other: pa.Table, after: bool
) -> None:
    clean = tmp_path / "clean"
    for table in (other, rows):
        open_storage(str(clean)).append("synthetic", table, RAW)
    wanted = tree(clean)
    files = sum("000002-" in path for path in wanted)
    assert files > 5
    for step in range(1, files + 1):
        root = tmp_path / f"crash-{step}"
        storage = open_storage(str(root))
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
        found = tree(root)
        found.pop(".new", None)
        assert found == wanted


def test_leftovers_of_a_crash_do_not_mix_with_the_next_try(
    tmp_path: Path, rows: pa.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = open_storage(str(tmp_path / "crashed"))
    with monkeypatch.context() as patch:
        crash_at(patch, 3, after=True)
        with pytest.raises(Crash):
            storage.append("synthetic", rows, {".a": b"old", "a": b"old"})
    raw = {".a": b"new", "a/b": b"new"}
    storage.append("synthetic", rows, raw)
    open_storage(str(tmp_path / "clean")).append("synthetic", rows, raw)
    assert tree(tmp_path / "crashed") == tree(tmp_path / "clean")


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
    if stop_early:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(os, "link", lambda *_: os._exit(3))
            open_storage(root).append("synthetic", table)
    start.wait()
    open_storage(root).append("synthetic", table)


def test_several_processes_at_once(tmp_path: Path) -> None:
    spawn = multiprocessing.get_context("spawn")
    seeds = [1, 2, 3, 1, 2, 3]
    start = spawn.Barrier(len(seeds))
    workers = [spawn.Process(target=_append, args=(str(tmp_path), seed, start)) for seed in seeds]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(120)
    assert [worker.exitcode for worker in workers] == [0] * len(seeds)
    ids = open_storage(str(tmp_path)).ingests()
    assert [ingest_id[:7] for ingest_id in ids] == ["000001-", "000002-", "000003-"]
    digests = {rows_digest(generate(seed=seed, entities=2, years=2)) for seed in (1, 2, 3)}
    assert {record(tmp_path, ingest_id)["rows_sha256"] for ingest_id in ids} == digests


def test_a_dead_process_does_not_keep_others_out(tmp_path: Path, rows: pa.Table) -> None:
    spawn = multiprocessing.get_context("spawn")
    worker = spawn.Process(target=_append, args=(str(tmp_path), 7, None, True))
    worker.start()
    worker.join(120)
    assert worker.exitcode == 3
    storage = open_storage(str(tmp_path))
    assert storage.ingests() == []
    assert storage.append("synthetic", rows)[:7] == "000001-"


def test_refused_rows_leave_no_trace(tmp_path: Path, rows: pa.Table) -> None:
    root = tmp_path / "store"
    storage = open_storage(str(root))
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
    tmp_path: Path, rows: pa.Table, names: list[str]
) -> None:
    root = tmp_path / "store"
    with pytest.raises(InvalidPath):
        open_storage(str(root)).append("synthetic", rows, dict.fromkeys(names, b""))
    assert not root.exists()


def test_settings_and_raw_files_are_checked_before_anything_is_written(
    tmp_path: Path, rows: pa.Table
) -> None:
    root = tmp_path / "store"
    storage = open_storage(str(root))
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
def test_years_that_have_no_folder_are_refused(tmp_path: Path, rows: pa.Table, year: int) -> None:
    root = tmp_path / "store"
    row = rows.filter(pc.equal(rows["field"], "shares_outstanding")).slice(0, 1)
    old = pa.array([date(year, 12, 31)], pa.date32())
    old_row = row.set_column(row.column_names.index("valid_from"), "valid_from", old)
    with pytest.raises(InvalidRows, match=f"valid_from.*{year}"):
        open_storage(str(root)).append("synthetic", pa.concat_tables([rows, old_row]), RAW)
    assert not root.exists()


def test_unrelated_files_are_not_ingests(tmp_path: Path, rows: pa.Table, other: pa.Table) -> None:
    storage = open_storage(str(tmp_path))
    first = storage.append("synthetic", rows)
    names = ["notes.json", ".DS_Store", f"._{first}.json", f"{first} copy.json", f"{first}.txt"]
    for name in [*names, f"old/{first}.json", "999999-synthetic-0a1b2c3d.json.bak"]:
        path = tmp_path / "ingests" / name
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
    with pytest.raises(ValueError, match="s3://bucket"):
        open_storage("s3://bucket/prefix")


def test_a_relative_root_stays_where_it_was(
    tmp_path: Path, rows: pa.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path)
    storage = open_storage("store")
    monkeypatch.chdir(tmp_path / "elsewhere")
    storage.append("synthetic", rows)
    assert (tmp_path / "store/ingests").is_dir()
