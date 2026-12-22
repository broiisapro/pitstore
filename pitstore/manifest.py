"""What a snapshot is: a list of files and their hashes, whose own hash is the id."""

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from pitstore.errors import InvalidManifest, InvalidPath
from pitstore.layout import check_relative

FORMAT = 1
_SHA256 = re.compile(r"[0-9a-f]{64}")


def canonical_json(value: Any) -> bytes:
    """The one way to write a value as JSON: sorted keys, no spaces, UTF-8."""
    text = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return text.encode()


@dataclass(frozen=True, order=True)
class FileEntry:
    """One file. `rows` is 0 for a file that isn't Parquet."""

    path: str
    sha256: str
    rows: int


@dataclass(frozen=True)
class Manifest:
    """The files of one snapshot, sorted by path."""

    files: tuple[FileEntry, ...]
    snapshot_id: str = field(init=False, compare=False)

    def __init__(self, files: Iterable[FileEntry]) -> None:
        ordered = tuple(sorted(files))
        for entry in ordered:
            _check(entry)
        paths = [entry.path for entry in ordered]
        if len(set(paths)) != len(paths):
            raise InvalidManifest("a path is listed twice")
        object.__setattr__(self, "files", ordered)
        object.__setattr__(self, "snapshot_id", hashlib.sha256(self.to_bytes()).hexdigest())

    def to_bytes(self) -> bytes:
        return canonical_json({"format": FORMAT, "files": [asdict(entry) for entry in self.files]})

    @staticmethod
    def from_bytes(content: bytes) -> "Manifest":
        """Read a manifest, refusing anything `to_bytes` wouldn't have written."""
        try:
            raw = json.loads(content)
            manifest = Manifest(FileEntry(**entry) for entry in raw["files"])
        except (ValueError, TypeError, KeyError) as error:
            raise InvalidManifest(f"not a manifest: {error}") from error
        if manifest.to_bytes() != content:
            raise InvalidManifest("not in canonical form, or written by another version")
        return manifest


def _check(entry: FileEntry) -> None:
    try:
        check_relative(entry.path)
    except InvalidPath as error:
        raise InvalidManifest(str(error)) from error
    if not _SHA256.fullmatch(entry.sha256):
        raise InvalidManifest(f"{entry.path}: {entry.sha256!r} is not a SHA-256")
    if type(entry.rows) is not int or entry.rows < 0:
        raise InvalidManifest(f"{entry.path}: {entry.rows!r} is not a number of rows")
