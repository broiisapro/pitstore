"""A build reads only what the newest snapshot doesn't have yet."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from pitstore.storage import DamagedStore, Store
from pitstore.storage.files import LocalFiles
from pitstore.storage.s3 import S3Files
from pitstore.synthetic import generate
from tests.test_storage_s3 import BACKENDS, Place, a_place, open_at


def append(storage: Store, seed: int) -> str:
    return storage.append("synthetic", generate(seed=seed, entities=2, years=2))


@pytest.fixture(params=BACKENDS)
def place(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Place]:
    with a_place(request.param, tmp_path) as found:
        yield found


@pytest.fixture
def store(place: Place) -> tuple[Place, Store]:
    storage = open_at(place)
    append(storage, 1)
    append(storage, 2)
    storage.build()
    return place, storage


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The path of every data file and record that is read from now on."""
    paths: list[str] = []

    def count(kind: type[LocalFiles] | type[S3Files]) -> None:
        original: Any = kind.read

        def counting(self: Any, path: str) -> bytes:
            if path.startswith(("data/", "ingests/")):
                paths.append(path)
            content: bytes = original(self, path)
            return content

        monkeypatch.setattr(kind, "read", counting)

    count(LocalFiles)
    count(S3Files)
    return paths


def test_only_new_files_are_read(store: tuple[Place, Store], read: list[str]) -> None:
    _, storage = store
    third = append(storage, 3)
    read.clear()
    snapshot = storage.build()
    new = [entry.path for entry in storage.manifest(snapshot).files if third in entry.path]
    assert len(new) > 5
    assert sorted(read) == new
    read.clear()
    assert storage.build() == snapshot
    assert read == []


def test_a_full_build_reads_everything_and_gives_the_same_id(
    store: tuple[Place, Store], read: list[str]
) -> None:
    root, storage = store
    append(storage, 3)
    quick = storage.build()
    read.clear()
    assert storage.build(full=True) == quick
    everything = [entry.path for entry in storage.manifest(quick).files]
    assert sorted(read) == everything
    (root / "LATEST").unlink()  # nothing to start from
    read.clear()
    assert storage.build() == quick
    assert sorted(read) == everything


def test_steps_do_not_matter(store: tuple[Place, Store], place: Place) -> None:
    _, storage = store
    append(storage, 3)
    at_once = open_at(place / "other")
    for seed in (1, 2, 3):
        append(at_once, seed)
    assert at_once.build() == storage.build()


def test_verify_still_reads_everything(store: tuple[Place, Store], read: list[str]) -> None:
    _, storage = store
    snapshot = storage.build()
    read.clear()
    assert storage.verify(snapshot) == []
    assert sorted(read) == [entry.path for entry in storage.manifest(snapshot).files]


@pytest.mark.parametrize("kind", ["data", "ingests"])
def test_a_missing_file_is_noticed_without_reading(store: tuple[Place, Store], kind: str) -> None:
    root, storage = store
    files = storage.manifest(storage.resolve(None)).files
    path = next(entry.path for entry in files if entry.path.startswith(f"{kind}/"))
    (root / path).unlink()
    append(storage, 3)
    for full in (False, True):
        with pytest.raises(DamagedStore, match=path):
            storage.build(full=full)


def test_a_changed_file_needs_a_full_build_or_verify(store: tuple[Place, Store]) -> None:
    """The price of not reading it. The manifest keeps the old hash, so `verify` sees it."""
    root, storage = store
    before = storage.resolve(None)
    path = next(e.path for e in storage.manifest(before).files if e.path.startswith("data/"))
    (root / path).write_bytes(b"x")
    append(storage, 3)
    after = storage.build()
    assert [problem.split(": ")[0] for problem in storage.verify(after)] == [path]
    with pytest.raises(DamagedStore, match=path):
        storage.build(full=True)
