"""A snapshot names what the store held, and notices when that isn't what is there now."""

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from pitstore.errors import AmbiguousSnapshot, InvalidManifest, InvalidPath, SnapshotNotFound
from pitstore.manifest import Manifest
from pitstore.model import SCHEMA, SOURCE_SCHEMA, group_of
from pitstore.parquet import rows_digest
from pitstore.query.view import SnapshotView
from pitstore.storage import DamagedStore, Store, open_storage
from pitstore.synthetic import generate
from pitstore.testing import MemoryView
from tests import golden
from tests.test_storage import tree

GOLDEN_SNAPSHOT = "aa954eb086b97889432bf7f2adc46b6fb68ddfb822b4eccb01dbf2debe684a36"
"""The id of the golden rows, appended and built. It changes for the same reasons as the
hashes in `tests/golden`, and with the form of an ingest record."""


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A store with two ingests and a snapshot after each. Copy it before changing it."""
    root = tmp_path_factory.mktemp("built")
    storage = open_storage(str(root))
    for seed in (7, 8):
        storage.append("synthetic", generate(seed=seed, entities=2, years=2), {"raw": b"x"})
        storage.build()
    return root


@pytest.fixture
def store(built: Path, tmp_path: Path) -> tuple[Path, Store]:
    root = tmp_path / "store"
    shutil.copytree(built, root)
    return root, open_storage(str(root))


def older(storage: Store) -> str:
    (found,) = set(storage.snapshots()) - {storage.resolve(None)}
    return found


def a_price_file(storage: Store) -> str:
    files = storage.manifest(older(storage)).files
    return next(entry.path for entry in files if entry.path.startswith("data/facts/price/"))


def test_golden_snapshot_in_two_folders(tmp_path: Path) -> None:
    table = golden.rows().select(SOURCE_SCHEMA.names)
    ids = []
    for root in (tmp_path / "a", tmp_path / "another name" / "b"):
        storage = open_storage(str(root))
        storage.append("synthetic", table, settings={"seed": "7"})
        ids.append(storage.build())
    assert ids == [GOLDEN_SNAPSHOT] * 2
    assert tree(tmp_path / "a") == tree(tmp_path / "another name" / "b")


def test_a_snapshot_lists_the_data_and_the_records(store: tuple[Path, Store]) -> None:
    root, storage = store
    manifest = storage.manifest(storage.resolve(None))
    on_disk = tree(root)
    listed = {entry.path: entry.sha256 for entry in manifest.files}
    assert listed == {
        path: digest for path, digest in on_disk.items() if path.startswith(("data/", "ingests/"))
    }
    records = [json.loads((root / path).read_bytes()) for path in listed if "ingests/" in path]
    assert sum(entry.rows for entry in manifest.files) == sum(found["rows"] for found in records)
    content = (root / f"snapshots/{manifest.snapshot_id}.json").read_bytes()
    assert Manifest.from_bytes(content) == manifest
    assert (root / "LATEST").read_bytes() == manifest.snapshot_id.encode()


def test_building_again_changes_nothing(store: tuple[Path, Store]) -> None:
    root, storage = store
    before = tree(root)
    assert storage.build() == storage.resolve(None)
    assert tree(root) == before


def test_later_ingests_do_not_touch_an_older_snapshot(tmp_path: Path) -> None:
    storage = open_storage(str(tmp_path))
    first_rows = generate(seed=7, entities=2, years=2)
    storage.append("synthetic", first_rows)
    first = storage.build()
    before = tree(tmp_path)
    storage.append("synthetic", generate(seed=8, entities=2, years=2))
    assert storage.resolve(None) == first
    second = storage.build()
    after = tree(tmp_path)
    changed = {path for path in before if after[path] != before[path]}
    assert changed == {"LATEST"}
    assert storage.snapshots() == sorted([first, second])
    assert storage.resolve(None) == second
    assert storage.verify(first) == storage.verify(second) == []
    prices = storage.dataset(first, "facts", "price").to_table()
    wanted = first_rows.filter(pc.is_in(first_rows["field"], pa.array(["close", "volume"])))
    assert rows_digest(prices) == rows_digest(wanted)


def test_modified_file_fails_verify(store: tuple[Path, Store]) -> None:
    """One value is different in a file that is still good Parquet."""
    root, storage = store
    path = a_price_file(storage)
    donor = next(
        entry.path
        for entry in storage.manifest(storage.resolve(None)).files
        if entry.path.startswith("data/facts/price/") and entry.path != path
    )
    shutil.copy(root / donor, root / path)
    assert storage.verify(older(storage)) == [f"{path}: changed since it was written"]


def test_every_kind_of_damage_is_named(store: tuple[Path, Store]) -> None:
    root, storage = store
    snapshot = storage.resolve(None)
    data = [entry.path for entry in storage.manifest(snapshot).files if entry.rows]
    record = f"ingests/{storage.ingests()[0]}.json"
    cut, flipped, missing, folder = data[:4]
    (root / cut).write_bytes((root / cut).read_bytes()[:-9])
    content = bytearray((root / flipped).read_bytes())
    content[len(content) // 2] ^= 1
    (root / flipped).write_bytes(content)
    (root / missing).unlink()
    (root / folder).unlink()
    (root / folder).mkdir()
    (root / record).write_bytes(b"{")
    problems = storage.verify(snapshot)
    found = dict(problem.split(": ", 1) for problem in problems)
    assert list(found) == sorted([cut, flipped, missing, folder, record])
    assert found[cut] == found[record] == "damaged, it can't be read any more"
    assert found[flipped].startswith(("damaged", "changed"))
    assert found[missing] == "missing"
    assert "can't be opened" in found[folder]


def test_a_damaged_manifest_fails_verify(store: tuple[Path, Store]) -> None:
    root, storage = store
    first, second = older(storage), storage.resolve(None)
    path = root / f"snapshots/{first}.json"
    shutil.copy(root / f"snapshots/{second}.json", path)  # good in itself, but another one
    (problem,) = storage.verify(first)
    assert path.name in problem
    with pytest.raises(InvalidManifest, match=first):
        storage.manifest(first)
    path.write_bytes(b"{}")
    (problem,) = storage.verify(first)
    assert path.name in problem
    assert storage.verify(second) == []


def test_build_refuses_a_store_that_was_changed(store: tuple[Path, Store]) -> None:
    root, storage = store
    before = tree(root)
    path = a_price_file(storage)
    content = (root / path).read_bytes()
    (root / path).write_bytes(content + b"x")
    with pytest.raises(DamagedStore, match=path):
        storage.build(full=True)
    (root / path).unlink()
    with pytest.raises(DamagedStore, match=path):
        storage.build(full=True)
    (root / path).write_bytes(content)
    assert tree(root) == before
    record = root / f"ingests/{storage.ingests()[0]}.json"
    record.write_bytes(b"{")
    with pytest.raises(DamagedStore, match=record.name):
        storage.build(full=True)


def test_build_notices_changes_that_look_right(store: tuple[Path, Store]) -> None:
    """A record that was edited, or taken away, has nothing left in it that contradicts."""
    root, storage = store
    before = tree(root)
    record = root / f"ingests/{storage.ingests()[0]}.json"
    content = record.read_bytes()
    record.write_bytes(content.replace(b'"settings":{}', b'"settings":{"seed":"8"}'))
    assert record.read_bytes() != content
    with pytest.raises(DamagedStore, match=record.name):
        storage.build(full=True)
    record.unlink()
    with pytest.raises(DamagedStore, match="000001-"):
        storage.build(full=True)
    record.write_bytes(content)
    assert tree(root) == before


def test_files_without_a_record_are_left_out(store: tuple[Path, Store]) -> None:
    root, storage = store
    before = storage.resolve(None)
    path = a_price_file(storage)
    stray = path.replace("000001-", "000003-")
    shutil.copy(root / path, root / stray)
    assert storage.build() == before


def test_a_crash_while_building(store: tuple[Path, Store], monkeypatch: pytest.MonkeyPatch) -> None:
    _, storage = store
    before = storage.resolve(None)
    storage.append("synthetic", generate(seed=9, entities=2, years=2))

    def crash(*_: Any) -> None:
        raise KeyboardInterrupt

    for step in ("link", "replace"):
        with monkeypatch.context() as patch:
            patch.setattr(os, step, crash)
            with pytest.raises(KeyboardInterrupt):
                storage.build()
        assert storage.resolve(None) == before
    built = storage.build()
    assert storage.resolve(None) == built != before
    assert storage.verify(built) == []


def test_resolve(store: tuple[Path, Store]) -> None:
    root, storage = store
    first, second = older(storage), storage.resolve(None)
    assert storage.resolve(first) == storage.resolve(first[:8]) == first
    assert storage.manifest(first[:12]).snapshot_id == first
    twin = second[:10] + ("0" if second[10] != "0" else "1") * 54
    shutil.copy(root / f"snapshots/{second}.json", root / f"snapshots/{twin}.json")
    with pytest.raises(AmbiguousSnapshot, match=second[:10]):
        storage.resolve(second[:10])
    assert storage.resolve(second[:11]) == second
    for wrong in (first[:7], "", "0" * 64, first + "0", "../LATEST", first.upper()):
        with pytest.raises(SnapshotNotFound):
            storage.resolve(wrong)
    (root / "LATEST").write_bytes(b"0" * 64)
    with pytest.raises(SnapshotNotFound, match="LATEST"):
        storage.resolve(None)


def test_nothing_built_yet(tmp_path: Path) -> None:
    root = tmp_path / "store"
    storage = open_storage(str(root))
    assert storage.snapshots() == []
    with pytest.raises(SnapshotNotFound, match="built"):
        storage.resolve(None)
    with pytest.raises(SnapshotNotFound, match="no rows"):
        storage.build()
    assert not root.exists()


def test_unrelated_files_are_not_snapshots(store: tuple[Path, Store]) -> None:
    root, storage = store
    before = storage.snapshots()
    for name in ("notes.json", ".DS_Store", f"{before[0]} copy.json", f"{before[0]}.txt"):
        (root / "snapshots" / name).write_bytes(b"")
    assert storage.snapshots() == before
    assert storage.resolve(before[0][:8]) == before[0]


def test_dataset(store: tuple[Path, Store]) -> None:
    _, storage = store
    snapshot = storage.resolve(None)
    prices = storage.dataset(snapshot, "facts", "price")
    assert prices.schema == SCHEMA
    assert set(prices.to_table()["field"].unique().to_pylist()) == {"close", "volume"}
    rows = sum(
        entry.rows
        for entry in storage.manifest(snapshot).files
        if entry.path.startswith("data/facts/price/")
    )
    assert prices.count_rows() == rows
    with pytest.raises(InvalidPath, match="facts/prices"):
        storage.dataset(snapshot, "facts", "prices")


def test_a_group_without_files_is_empty(tmp_path: Path) -> None:
    rows = generate(seed=7, entities=2, years=2)
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", rows.filter(pc.equal(rows["field"], "close")))
    empty = storage.dataset(storage.build(), *group_of("dividend"))
    assert empty.schema == SCHEMA
    assert empty.count_rows() == 0


def test_a_view_on_a_snapshot_gives_the_right_answers(store: tuple[Path, Store]) -> None:
    _, storage = store
    snapshot = storage.resolve(None)
    groups = {group_of(name) for name in ("close", "dividend", "net_income_fy")}
    tables = [storage.dataset(snapshot, *group).to_table() for group in sorted(groups)]
    asof = datetime(2019, 6, 28, 22, tzinfo=UTC)
    slow = MemoryView(pa.concat_tables(tables), asof)
    fast = SnapshotView(storage, snapshot, asof)
    entities, fields = ["SYN000001", "SYN000002"], ["close", "net_income_fy"]
    answer = fast.latest(entities, fields)
    assert isinstance(answer, pl.DataFrame)
    assert answer.height == 4
    assert answer.equals(slow.latest(entities, fields))
