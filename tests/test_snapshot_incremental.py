"""A build reads only what the newest snapshot doesn't have yet."""

from pathlib import Path

import pytest

from pitstore.storage import DamagedStore, Store, open_storage
from pitstore.storage.files import LocalFiles
from pitstore.synthetic import generate


def append(storage: Store, seed: int) -> str:
    return storage.append("synthetic", generate(seed=seed, entities=2, years=2))


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, Store]:
    storage = open_storage(str(tmp_path))
    append(storage, 1)
    append(storage, 2)
    storage.build()
    return tmp_path, storage


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The path of every data file and record that is read from now on."""
    paths: list[str] = []
    original = LocalFiles.read

    def counting(self: LocalFiles, path: str) -> bytes:
        if path.startswith(("data/", "ingests/")):
            paths.append(path)
        return original(self, path)

    monkeypatch.setattr(LocalFiles, "read", counting)
    return paths


def test_only_new_files_are_read(store: tuple[Path, Store], read: list[str]) -> None:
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
    store: tuple[Path, Store], read: list[str]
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


def test_steps_do_not_matter(store: tuple[Path, Store], tmp_path: Path) -> None:
    _, storage = store
    append(storage, 3)
    at_once = open_storage(str(tmp_path / "other"))
    for seed in (1, 2, 3):
        append(at_once, seed)
    assert at_once.build() == storage.build()


def test_verify_still_reads_everything(store: tuple[Path, Store], read: list[str]) -> None:
    _, storage = store
    snapshot = storage.build()
    read.clear()
    assert storage.verify(snapshot) == []
    assert sorted(read) == [entry.path for entry in storage.manifest(snapshot).files]


@pytest.mark.parametrize("kind", ["data", "ingests"])
def test_a_missing_file_is_noticed_without_reading(store: tuple[Path, Store], kind: str) -> None:
    root, storage = store
    files = storage.manifest(storage.resolve(None)).files
    path = next(entry.path for entry in files if entry.path.startswith(f"{kind}/"))
    (root / path).unlink()
    append(storage, 3)
    for full in (False, True):
        with pytest.raises(DamagedStore, match=path):
            storage.build(full=full)


def test_a_changed_file_needs_a_full_build_or_verify(store: tuple[Path, Store]) -> None:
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
