"""One snapshot has one form and one id."""

import hashlib

import pytest

from pitstore.errors import InvalidManifest
from pitstore.manifest import FileEntry, Manifest, canonical_json

A = FileEntry("data/a.parquet", "a" * 64, 3)
B = FileEntry("ingests/b.json", "b" * 64, 0)


def test_the_id_is_the_hash_of_the_canonical_bytes() -> None:
    manifest = Manifest([B, A])
    assert manifest.to_bytes() == (
        b'{"files":[{"path":"data/a.parquet","rows":3,"sha256":"' + b"a" * 64 + b'"},'
        b'{"path":"ingests/b.json","rows":0,"sha256":"' + b"b" * 64 + b'"}],"format":1}'
    )
    assert manifest.snapshot_id == hashlib.sha256(manifest.to_bytes()).hexdigest()
    assert manifest == Manifest([A, B])
    assert Manifest.from_bytes(manifest.to_bytes()) == manifest


def test_any_change_gives_another_id() -> None:
    variants = [
        [A, B],
        [A],
        [],
        [A, FileEntry(B.path, B.sha256, 1)],
        [A, FileEntry(B.path, "c" * 64, 0)],
        [A, FileEntry("ingests/c.json", B.sha256, 0)],
    ]
    assert len({Manifest(files).snapshot_id for files in variants}) == len(variants)


def test_canonical_json() -> None:
    assert canonical_json({"b": [1, None], "a": "é"}) == '{"a":"é","b":[1,null]}'.encode()
    with pytest.raises(ValueError, match="JSON"):
        canonical_json({"a": float("nan")})


@pytest.mark.parametrize(
    "files",
    [
        [A, A],
        [FileEntry("data/a", "A" * 64, 1)],
        [FileEntry("data/a", "a" * 63, 1)],
        [FileEntry("data/a", "a" * 64, -1)],
        [FileEntry("/data/a", "a" * 64, 1)],
        [FileEntry("data/../a", "a" * 64, 1)],
    ],
)
def test_impossible_entries(files: list[FileEntry]) -> None:
    with pytest.raises(InvalidManifest):
        Manifest(files)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"[]",
        b"\xff",
        b'{"files":[],"format":2}',
        b'{"files":[],"format":1} ',
        b'{"format":1,"files":[]}',
        b'{"files":[],"format":1,"made":"today"}',
        b'{"files":[{"path":"a"}],"format":1}',
        b'{"files":[{"path":"a","rows":"3","sha256":"' + b"a" * 64 + b'"}],"format":1}',
        b'{"files":[{"path":"a","rows":true,"sha256":"' + b"a" * 64 + b'"}],"format":1}',
    ],
)
def test_only_the_canonical_form_is_read(content: bytes) -> None:
    with pytest.raises(InvalidManifest):
        Manifest.from_bytes(content)
