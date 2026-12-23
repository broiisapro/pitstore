"""Appending rows, and snapshots of what was appended.

An ingest exists from the moment its record is in `ingests/`, which is written last. Data
files without a record are left from a crash and don't count. A snapshot lists the files
of every ingest there was, so later ingests don't touch it.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import asdict
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds

from pitstore.errors import (
    AmbiguousSnapshot,
    InvalidManifest,
    InvalidPath,
    InvalidRows,
    PitstoreError,
    SnapshotNotFound,
)
from pitstore.interfaces import Storage
from pitstore.layout import (
    GROUPS,
    LATEST,
    check_relative,
    data_path,
    ingest_path,
    make_ingest_id,
    parse_data_path,
    parse_ingest_id,
    partitions,
    raw_path,
    snapshot_path,
)
from pitstore.manifest import FileEntry, Manifest, canonical_json
from pitstore.model import SCHEMA, SOURCE_SCHEMA, Group, validate
from pitstore.parquet import read_table, rows_digest, write_table
from pitstore.storage.files import Files

RECORD_FORMAT = 1
SHORTEST_PREFIX = 8
_FEATURE = re.compile(r"[a-z][a-z0-9_]*")
_KEY = re.compile(r"[0-9a-f]{64}")
_NOTHING: Mapping[str, Any] = MappingProxyType({})


class DamagedStore(PitstoreError):
    """A stored file isn't what it was when it was written."""


class Store(Storage):
    """Rows in files that are never changed. `open_storage` makes one."""

    def __init__(self, files: Files) -> None:
        self._files = files

    def append(
        self,
        source: str,
        rows: pa.Table,
        raw: Mapping[str, bytes] = _NOTHING,
        settings: Mapping[str, str] = _NOTHING,
    ) -> str:
        """Add rows in `SOURCE_SCHEMA` and return their `ingest_id`.

        The same rows from the same source again change nothing and return the first id,
        even if `raw` or `settings` differ. `settings` end up in the record and so in the
        snapshot id: no keys, times or paths of this machine.
        """
        _check_rows(source, rows)
        _check_raw(raw)
        _check_settings(settings)
        digest = rows_digest(rows)
        with self._files.lock():
            ingests = self.ingests()
            for ingest_id in ingests:
                if self._holds(ingest_id, source, digest):
                    return ingest_id
            number = parse_ingest_id(ingests[-1]).number + 1 if ingests else 1
            ingest_id = make_ingest_id(number, source, digest)
            self._write(ingest_id, rows, digest, raw, settings)
        return ingest_id

    def ingests(self) -> list[str]:
        """The ids of all complete ingests, oldest first."""
        return self._names("ingests", ingest_path)

    def record(self, ingest_id: str) -> Mapping[str, Any]:
        """Where the rows of an ingest came from: `source`, `settings`, `files` and `raw`.

        `files` and `raw` name each file with its SHA-256.
        """
        try:
            return self._record(ingest_id)[1]
        except FileNotFoundError as error:
            raise SnapshotNotFound(f"there is no ingest {ingest_id!r}") from error

    def build(self, *, full: bool = False) -> str:
        """Make a snapshot of every complete ingest and return its id.

        It starts from the newest snapshot and reads only the files of later ingests. Of the
        others it checks that they are there. `full` reads everything again; the id is the
        same.

        Raises `DamagedStore` if a file is missing, or if one that was read isn't what its
        record or the newest snapshot says.
        """
        if not self.ingests():
            raise SnapshotNotFound("there are no rows to build a snapshot of")
        with self._files.lock():
            known = self.snapshots()
            has_newest = known and self._files.exists(LATEST)
            newest = self.manifest(self.resolve(None)).files if has_newest else ()
            there = {*self._files.list("data"), *self._files.list("ingests")}
            missing = {entry.path for entry in newest} - there
            if missing:
                raise DamagedStore(f"{min(missing)}: missing")
            entries = set() if full else set(newest)
            done = {entry.path for entry in entries}
            for ingest_id in self.ingests():
                if ingest_path(ingest_id) not in done:
                    entries.update(self._entries(ingest_id))
            changed = set(newest) - entries
            if changed:
                raise DamagedStore(f"{min(changed).path} changed since the newest snapshot")
            manifest = Manifest(entries)
            snapshot = manifest.snapshot_id
            if snapshot not in known:
                self._files.write_new(snapshot_path(snapshot), manifest.to_bytes())
            self._files.replace(LATEST, snapshot.encode())
        return snapshot

    def snapshots(self) -> list[str]:
        """The ids of all snapshots, in the order of the alphabet. `resolve(None)` is the newest."""
        return self._names("snapshots", snapshot_path)

    def resolve(self, snapshot: str | None) -> str:
        """The full id for a prefix of 8 or more characters; the newest build for None."""
        known = self.snapshots()
        if snapshot is None:
            if not self._files.exists(LATEST):
                raise SnapshotNotFound("no snapshot has been built yet")
            newest = self._files.read(LATEST).decode(errors="replace")
            if newest not in known:
                raise SnapshotNotFound(f"LATEST names {newest!r}, which isn't there")
            return newest
        if len(snapshot) < SHORTEST_PREFIX:
            raise SnapshotNotFound(f"{snapshot!r} is too short, give {SHORTEST_PREFIX} characters")
        found = [name for name in known if name.startswith(snapshot)]
        if not found:
            raise SnapshotNotFound(f"there is no snapshot {snapshot!r}")
        if len(found) > 1:
            raise AmbiguousSnapshot(f"{snapshot!r} fits {len(found)} snapshots: {found}")
        return found[0]

    def manifest(self, snapshot: str) -> Manifest:
        """The files of a snapshot. Takes a prefix too, like every method below."""
        snapshot = self.resolve(snapshot)
        path = snapshot_path(snapshot)
        try:
            manifest = Manifest.from_bytes(self._files.read(path))
        except InvalidManifest as error:
            raise InvalidManifest(f"{path} is damaged: {error}") from error
        if manifest.snapshot_id != snapshot:
            raise InvalidManifest(f"{path} is damaged: it holds {manifest.snapshot_id}")
        return manifest

    def verify(self, snapshot: str) -> list[str]:
        """What is wrong with the files of a snapshot, as `<path>: <problem>`.

        Reads every file. Empty means that each byte is what it was when it was built.
        """
        try:
            files = self.manifest(snapshot).files
        except InvalidManifest as error:
            return [str(error)]
        checked = ((entry.path, self._problem(entry)) for entry in files)
        return [f"{path}: {problem}" for path, problem in checked if problem]

    def dataset(self, snapshot: str, dataset: str, group: str) -> ds.Dataset:
        """The rows of one group in a snapshot, in `SCHEMA`. Without files it's empty."""
        wanted = Group(dataset, group)
        if wanted not in GROUPS:
            raise InvalidPath(f"there is no {dataset}/{group}")
        paths = [
            entry.path
            for entry in self.manifest(snapshot).files
            if entry.path.startswith("data/") and parse_data_path(entry.path)[:2] == wanted
        ]
        return ds.dataset(paths, SCHEMA, format="parquet", filesystem=self._files.filesystem)

    def put_derived(self, feature: str, key: str, rows: pa.Table) -> None:
        """Keep what was computed for a feature, sorted by `entity_id`.

        `key` is a SHA-256 of everything the values depend on, so the same key with other
        values is a mistake and raises `DamagedStore`. No snapshot contains these files.
        """
        path = _derived_path(feature, key)
        content = write_table(rows, sort_key=["entity_id"])
        with self._files.lock():
            if not self._files.exists(path):
                self._files.write_new(path, content)
            elif self._files.read(path) != content:
                raise DamagedStore(f"{path} holds other values for the same key")

    def get_derived(self, feature: str, key: str) -> pa.Table | None:
        """What `put_derived` kept, or None. Raises `DamagedStore` if it can't be read."""
        path = _derived_path(feature, key)
        try:
            content = self._files.read(path)
        except FileNotFoundError:
            return None
        try:
            return read_table(content)
        except (ValueError, OSError, pa.ArrowException) as error:
            raise DamagedStore(f"{path} is damaged; it can be deleted") from error

    def _names(self, folder: str, path_of: Callable[[str], str]) -> list[str]:
        """The ids that files in a folder are named after. Other files are none of ours."""
        found = []
        for path in self._files.list(folder):
            name = PurePosixPath(path).stem
            with suppress(InvalidPath):
                if path_of(name) == path:
                    found.append(name)
        return found

    def _record(self, ingest_id: str) -> tuple[bytes, dict[str, Any]]:
        """The record of an ingest, as it is on disk and read."""
        path = ingest_path(ingest_id)
        content = self._files.read(path)
        try:
            record = json.loads(content)
            intact = record["ingest_id"] == ingest_id and canonical_json(record) == content
        except (ValueError, TypeError, KeyError):
            intact = False
        if not intact:
            raise DamagedStore(f"{path} is damaged")
        return content, record

    def _entries(self, ingest_id: str) -> Iterator[FileEntry]:
        """What a manifest says about one ingest, after a look at every file."""
        content, record = self._record(ingest_id)
        yield FileEntry(ingest_path(ingest_id), _sha256(content), 0)
        for listed in record["files"]:
            entry = FileEntry(**listed)
            problem = self._problem(entry)
            if problem:
                raise DamagedStore(f"{entry.path}: {problem}")
            yield entry

    def _problem(self, entry: FileEntry) -> str | None:
        """What is wrong with a file, or None."""
        try:
            content = self._files.read(entry.path)
        except FileNotFoundError:
            return "missing"
        except OSError as error:
            return f"can't be opened ({error.strerror or error})"
        if _sha256(content) == entry.sha256:
            return None
        try:
            json.loads(content) if entry.path.endswith(".json") else read_table(content)
        except (ValueError, OSError, pa.ArrowException):
            return "damaged, it can't be read any more"
        return "changed since it was written"

    def _holds(self, ingest_id: str, source: str, digest: str) -> bool:
        parts = parse_ingest_id(ingest_id)
        if (parts.source, parts.digest) != (source, digest[:8]):
            return False
        _, record = self._record(ingest_id)
        return bool(record["rows_sha256"] == digest)

    def _write(
        self,
        ingest_id: str,
        rows: pa.Table,
        digest: str,
        raw: Mapping[str, bytes],
        settings: Mapping[str, str],
    ) -> None:
        # No record has this id, so files that do were left by a crash. They go, and the
        # store ends up the same as if the crash had never happened.
        for path in self._files.list(f"raw/{ingest_id}"):
            self._files.remove(path)
        raw_files = []
        for name in sorted(raw):
            path = raw_path(ingest_id, name)
            self._files.write_new(path, raw[name])
            raw_files.append({"path": path, "sha256": _sha256(raw[name])})
        ids = pa.repeat(pa.scalar(ingest_id, pa.string()), rows.num_rows)
        table = rows.append_column(SCHEMA.field("ingest_id"), ids)
        data_files = []
        for group, year, part in partitions(table):
            path = data_path(*group, year, ingest_id)
            content = write_table(part)
            self._files.remove(path)
            self._files.write_new(path, content)
            data_files.append(asdict(FileEntry(path, _sha256(content), part.num_rows)))
        record = {
            "format": RECORD_FORMAT,
            "ingest_id": ingest_id,
            "source": parse_ingest_id(ingest_id).source,
            "settings": dict(settings),
            "rows": rows.num_rows,
            "rows_sha256": digest,
            "files": data_files,
            "raw": raw_files,
        }
        self._files.write_new(ingest_path(ingest_id), canonical_json(record))


def _derived_path(feature: str, key: str) -> str:
    if not _FEATURE.fullmatch(feature):
        raise InvalidPath(f"{feature!r} is not the name of a feature")
    if not _KEY.fullmatch(key):
        raise InvalidPath(f"{key!r} is not a SHA-256")
    return f"derived/{feature}/{key}.parquet"


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _check_rows(source: str, rows: pa.Table) -> None:
    validate(rows, schema=SOURCE_SCHEMA)
    if not rows.num_rows:
        raise InvalidRows("there are no rows to add")
    others = [name for name in pc.unique(rows["source"]).to_pylist() if name != source]
    if others:
        raise InvalidRows(f"rows from {others} can't be added as {source!r}")
    years = pc.min_max(pc.year(rows["valid_from"])).as_py()
    if years["min"] < 1000 or years["max"] > 9999:
        raise InvalidRows(f"valid_from goes from year {years['min']} to {years['max']}")


def _is_text(value: object) -> bool:
    """Whether it's a string that can be stored as UTF-8."""
    if not isinstance(value, str):
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _check_settings(settings: Mapping[str, str]) -> None:
    for name, value in settings.items():
        if not _is_text(name) or not _is_text(value):
            # Without the value, in case it's something that shouldn't be shown.
            raise TypeError(f"setting {name!r} and its value must be text")


def _check_raw(raw: Mapping[str, bytes]) -> None:
    """Refuse what can't be stored, and names that some file system can't keep apart."""
    for name, content in raw.items():
        if not _is_text(name) or not isinstance(content, bytes):
            raise TypeError(f"raw file {name!r} must have a name in text and hold bytes")
    seen: dict[PurePosixPath, str] = {}
    for name in sorted(raw):
        path = PurePosixPath(unicodedata.normalize("NFC", check_relative(name)).casefold())
        if path in seen:
            raise InvalidPath(f"{name!r} and {seen[path]!r} are the same file on some systems")
        seen[path] = name
    for path, name in seen.items():
        for folder in path.parents:
            if folder in seen:
                raise InvalidPath(f"{seen[folder]!r} is a file and also the folder of {name!r}")
