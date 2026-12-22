"""Appending rows.

An ingest exists from the moment its record is in `ingests/`, which is written last. Data
files without a record are left from a crash and don't count.
"""

import hashlib
import json
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from pitstore.errors import InvalidPath, InvalidRows
from pitstore.layout import (
    check_relative,
    data_path,
    ingest_path,
    make_ingest_id,
    parse_ingest_id,
    partitions,
    raw_path,
)
from pitstore.manifest import FileEntry, canonical_json
from pitstore.model import SCHEMA, SOURCE_SCHEMA, validate
from pitstore.parquet import rows_digest, write_table
from pitstore.storage.files import LocalFiles

RECORD_FORMAT = 1
_NOTHING: Mapping[str, Any] = MappingProxyType({})


class Store:
    """Rows in files that are never changed. `open_storage` makes one."""

    def __init__(self, files: LocalFiles) -> None:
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
        _check_raw_names(raw)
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
        records = [PurePosixPath(path) for path in self._files.list("ingests")]
        # File managers leave hidden files of their own.
        return [path.stem for path in records if not path.name.startswith(".")]

    def _holds(self, ingest_id: str, source: str, digest: str) -> bool:
        parts = parse_ingest_id(ingest_id)
        if (parts.source, parts.digest) != (source, digest[:8]):
            return False
        record = json.loads(self._files.read(ingest_path(ingest_id)))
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


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _check_rows(source: str, rows: pa.Table) -> None:
    validate(rows, schema=SOURCE_SCHEMA)
    if not rows.num_rows:
        raise InvalidRows("there are no rows to add")
    others = [name for name in pc.unique(rows["source"]).to_pylist() if name != source]
    if others:
        raise InvalidRows(f"rows from {others} can't be added as {source!r}")


def _check_raw_names(raw: Mapping[str, bytes]) -> None:
    """Refuse names that some file system can't keep apart."""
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
