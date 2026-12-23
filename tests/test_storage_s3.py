"""What is different on S3, and what the other storage tests need to run there too.

They all run on a server when PITSTORE_TEST_S3 names a settings file for one, with its keys
in AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY. Without it they run on local folders only.
"""

import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

import pyarrow as pa
import pyarrow.fs as pafs
import pytest
import yaml

from pitstore.storage import Store, StoreLocked, open_storage
from pitstore.storage import s3 as module
from pitstore.storage.s3 import S3Files, open_s3
from pitstore.synthetic import generate

CONFIG = os.environ.get("PITSTORE_TEST_S3")
needs_server = pytest.mark.skipif(not CONFIG, reason="PITSTORE_TEST_S3 names no S3 server")
BACKENDS = ["folder", pytest.param("s3", marks=needs_server)]
_BUCKET = "pitstore-test"
_BESIDE = {".lock", ".new"}


def client() -> pafs.FileSystem:
    assert CONFIG
    settings = yaml.safe_load(Path(CONFIG).read_text())
    return pafs.S3FileSystem(
        endpoint_override=settings["endpoint"],
        region=settings["region"],
        allow_bucket_creation=True,
    )


class S3Path:
    """As much of `Path` as the tests need, for objects. Folders don't exist here."""

    def __init__(self, server: pafs.FileSystem, key: str) -> None:
        self._server, self._key = server, key

    def __truediv__(self, name: str) -> "S3Path":
        return S3Path(self._server, f"{self._key}/{name}")

    def __str__(self) -> str:
        return f"s3://{self._key}"

    @property
    def name(self) -> str:
        return self._key.rsplit("/", 1)[1]

    @property
    def parent(self) -> "S3Path":
        return S3Path(self._server, self._key.rsplit("/", 1)[0])

    def mkdir(self, **_: bool) -> None:
        pass

    def read_bytes(self) -> bytes:
        with self._server.open_input_stream(self._key, compression=None) as stream:
            content: bytes = stream.read()
        return content

    def write_bytes(self, content: bytes) -> None:
        with self._server.open_output_stream(self._key, compression=None) as stream:
            stream.write(content)

    def unlink(self) -> None:
        self._server.delete_file(self._key)

    def exists(self) -> bool:
        return bool(self.below())

    def below(self) -> list[str]:
        everything = pafs.FileSelector(self._key, recursive=True, allow_not_found=True)
        found = self._server.get_file_info(everything)
        names = [info.path for info in found if info.type == pafs.FileType.File]
        return [name.removeprefix(f"{self._key}/") for name in names]


type Place = Path | S3Path


@contextmanager
def a_place(backend: str, folder: Path) -> Iterator[Place]:
    """An empty place for stores: a folder, or a prefix of its own on the server."""
    if backend == "folder":
        yield folder
        return
    server = client()
    server.create_dir(_BUCKET)
    key = f"{_BUCKET}/{uuid4().hex}"
    yield S3Path(server, key)
    with suppress(FileNotFoundError):  # nothing was written
        server.delete_dir(key)


def open_at(place: Place) -> Store:
    return open_storage(str(place), CONFIG if isinstance(place, S3Path) else None)


def contents(root: Place) -> dict[str, bytes]:
    """Every file of a store, without what the backend keeps beside it."""
    if isinstance(root, S3Path):
        names = root.below()
    else:
        names = [path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()]
    kept = sorted(name for name in names if name.split("/")[0] not in _BESIDE)
    return {name: (root / name).read_bytes() for name in kept}


def at_every_name(patch: pytest.MonkeyPatch, around: Callable[[Callable[[], None]], None]) -> None:
    """Call `around` with each step that gives a file its name, on either backend."""

    def wrapped(original: Callable[..., None]) -> Callable[..., None]:
        # A function and not a partial, so that it also works as a method.
        return lambda *args: around(lambda: original(*args))

    patch.setattr(os, "link", wrapped(os.link))
    patch.setattr(os, "replace", wrapped(os.replace))
    patch.setattr(S3Files, "_copy", wrapped(S3Files._copy))


@pytest.fixture
def place() -> Iterator[Place]:
    with a_place("s3", Path()) as found:
        yield found


@pytest.fixture(scope="module")
def rows() -> pa.Table:
    return generate(seed=7, entities=2, years=2)


@needs_server
def test_the_same_ids_as_in_a_folder(place: Place, tmp_path: Path) -> None:
    ids, trees = [], []
    for root in (place, tmp_path):
        storage = open_at(root)
        for seed in (7, 8):
            table = generate(seed=seed, entities=2, years=2)
            storage.append("synthetic", table, {"a b/ü.json.gz": b"not packed"}, {"seed": "x"})
        ids.append((storage.ingests(), storage.build()))
        trees.append(contents(root))
    assert ids[0] == ids[1]
    assert trees[0] == trees[1]
    assert len(trees[0]) > 10


@needs_server
def test_one_writer_waits_for_the_other(place: Place) -> None:
    files = open_s3(str(place), CONFIG)
    inside, most = 0, 0
    counting = threading.Lock()

    def write() -> None:
        nonlocal inside, most
        for _ in range(3):
            with open_s3(str(place), CONFIG).lock():
                with counting:
                    inside += 1
                    most = max(most, inside)
                time.sleep(0.01)
                with counting:
                    inside -= 1

    writers = [threading.Thread(target=write) for _ in range(4)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(60)
    assert not any(writer.is_alive() for writer in writers)
    assert (inside, most) == (0, 1)
    assert files.list(".lock") == []


@needs_server
def test_a_lock_that_stays_is_named(
    place: Place, rows: pa.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a crash that nothing could tidy up, a person has to look."""
    monkeypatch.setattr(module, "PATIENCE", 0.2)
    left = place / ".lock/0123"
    left.write_bytes(b"")
    storage = open_at(place)
    with pytest.raises(StoreLocked) as raised:
        storage.append("synthetic", rows)
    assert str(raised.value).endswith(f"delete {left}")
    assert storage.ingests() == []  # reading needs no lock
    assert open_s3(str(place), CONFIG).list(".lock") == [".lock/0123"]
    left.unlink()
    assert storage.append("synthetic", rows)[:7] == "000001-"


@needs_server
def test_an_interrupted_upload_has_no_name(place: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    files = open_s3(str(place), CONFIG)

    def half(path: str, content: bytes) -> None:
        with files.filesystem.open_output_stream(path, compression=None) as stream:
            stream.write(content[:3])
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(files, "_put", half)
        with pytest.raises(KeyboardInterrupt):
            files.write_new("ingests/x.json", b"complete")
    assert files.read(".new") == b"com"  # PyArrow keeps what was sent
    assert files.list("ingests") == []
    files.write_new("ingests/x.json", b"complete")
    assert files.read("ingests/x.json") == b"complete"
    with pytest.raises(FileExistsError, match=r"x\.json"):
        files.write_new("ingests/x.json", b"other")
    assert files.read("ingests/x.json") == b"complete"
    files.write_new("raw/x.json.gz", b"as it came")
    assert files.read("raw/x.json.gz") == b"as it came"


@needs_server
def test_the_endpoint_can_come_from_the_environment(
    place: Place, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert CONFIG
    settings = yaml.safe_load(Path(CONFIG).read_text())
    (place / "x").write_bytes(b"1")
    monkeypatch.setenv("AWS_REGION", settings["region"])
    monkeypatch.setenv("AWS_ENDPOINT_URL", settings["endpoint"])
    assert open_s3(str(place)).read("x") == b"1"
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", settings["endpoint"])
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    assert open_s3(str(place)).read("x") == b"1"
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:1")
    assert open_s3(str(place), CONFIG).read("x") == b"1"


@pytest.mark.parametrize("root", ["s3://", "s3:///x", "s3://bucket//x", "s3://bucket/../x"])
def test_a_url_without_a_place(root: str) -> None:
    with pytest.raises(ValueError, match="s3://bucket/prefix"):
        open_storage(root)


@pytest.mark.parametrize(
    "text",
    ["", "[]", "secret: x", "region: 7", "endpoint: ''", "{", "endpoint: http://x\nkey: y"],
)
def test_settings_that_do_not_fit(tmp_path: Path, text: str) -> None:
    config = tmp_path / "settings.yaml"
    config.write_text(text)
    with pytest.raises(ValueError, match=r"settings\.yaml"):
        open_storage("s3://bucket/x", config)
    with pytest.raises(ValueError, match=r"missing\.yaml"):
        open_storage("s3://bucket/x", tmp_path / "missing.yaml")
    with pytest.raises(ValueError, match="local folder"):
        open_storage(str(tmp_path), config)
