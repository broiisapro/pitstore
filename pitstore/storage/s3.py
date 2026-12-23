"""Files below one prefix of an S3 bucket that are written once.

PyArrow's client can't write "only if nothing is there", so that is checked first, by the
one process that holds the lock. The lock is made of objects too, see `S3Files.lock`.
"""

import os
import random
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import pyarrow.fs as pafs
import yaml

from pitstore.errors import InvalidPath, PitstoreError
from pitstore.layout import check_relative

SCHEME = "s3://"
PATIENCE = 120.0
"""Seconds to wait for another writer."""

_LOCKS = ".lock"
_UNFINISHED = ".new"


class StoreLocked(PitstoreError, TimeoutError):
    """Someone else writes to the store, or died while doing so."""


class S3Files:
    """A bucket, or a prefix in one. Only one writer at a time, see `lock`.

    It relies on a new object being in every list that is asked for afterwards, which S3
    promises.
    """

    def __init__(self, base: str, client: pafs.FileSystem, patience: float) -> None:
        self._base = base
        self._files = pafs.SubTreeFileSystem(base, client)
        self._patience = patience

    @property
    def filesystem(self) -> pafs.FileSystem:
        """For PyArrow, which then takes the same paths as the methods here."""
        return self._files

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Wait until nobody else writes, for a while. Raises `StoreLocked` after that.

        Everyone who wants to write adds an object of their own and then lists them all.
        Whoever is alone may write. Of two that come at once, the later one to list sees the
        other, so there are never two; if both see each other, both step back and try again.

        A process that is killed leaves its object there. Nothing here can tell that from a
        slow one, so a person has to delete it.
        """
        mine = f"{_LOCKS}/{uuid4().hex}"
        deadline = time.monotonic() + self._patience
        try:
            while True:
                others = self.list(_LOCKS)
                if not others:
                    self._put(mine, b"")
                    others = [path for path in self.list(_LOCKS) if path != mine]
                    if not others:
                        break
                    self.remove(mine)
                if time.monotonic() > deadline:
                    raise StoreLocked(
                        f"someone else has been writing to {SCHEME}{self._base} for "
                        f"{self._patience:.0f} seconds. If nobody is, a process died: delete "
                        + ", ".join(f"{SCHEME}{self._base}/{path}" for path in others)
                    )
                time.sleep(random.uniform(0.05, 0.5))
            yield
            self.remove(_UNFINISHED)
        finally:
            self.remove(mine)

    def read(self, path: str) -> bytes:
        # Without `compression=None`, PyArrow unpacks files whose name ends in .gz.
        with self._files.open_input_stream(path, compression=None) as stream:
            content: bytes = stream.read()
        return content

    def exists(self, path: str) -> bool:
        return bool(self._files.get_file_info(path).type == pafs.FileType.File)

    def write_new(self, path: str, content: bytes) -> None:
        """Add a file, complete from the moment it has its name. Needs the lock.

        Raises FileExistsError if there is one already. Someone who writes without the lock
        between the check and the copy isn't noticed.
        """
        if self.exists(path):
            raise FileExistsError(f"{SCHEME}{self._base}/{path} is there already")
        self.replace(path, content)

    def replace(self, path: str, content: bytes) -> None:
        """Write a file whether or not it's there, in one step. Needs the lock."""
        # An upload that is interrupted still leaves an object, with what was sent so far.
        self._put(_UNFINISHED, content)
        self._copy(_UNFINISHED, path)

    def list(self, folder: str) -> list[str]:
        """Every file below a folder, sorted."""
        everything = pafs.FileSelector(folder, recursive=True, allow_not_found=True)
        found = self._files.get_file_info(everything)
        return sorted(info.path for info in found if info.type == pafs.FileType.File)

    def remove(self, path: str) -> None:
        """Take away what an unfinished write left, or nothing if it isn't there."""
        with suppress(FileNotFoundError):
            self._files.delete_file(path)

    def _put(self, path: str, content: bytes) -> None:
        with self._files.open_output_stream(path, compression=None) as stream:
            stream.write(content)

    def _copy(self, path: str, target: str) -> None:
        """The server does it, and the target is there completely or not at all."""
        self._files.copy_file(path, target)


def open_s3(url: str, config: str | Path | None = None) -> S3Files:
    """The files below `s3://bucket/prefix`.

    `config` is a YAML file that may name an `endpoint` and a `region`. What it doesn't name
    comes from AWS_ENDPOINT_URL_S3 or AWS_ENDPOINT_URL and from what AWS tools use for the
    region. Keys are never in it: they come from AWS_ACCESS_KEY_ID and
    AWS_SECRET_ACCESS_KEY, or from the other places where AWS tools look.
    """
    base = url.removeprefix(SCHEME).removesuffix("/")
    try:
        check_relative(base)
    except InvalidPath as error:
        raise ValueError(f"{url!r} is not like s3://bucket/prefix") from error
    settings = _load(config) if config is not None else {}
    endpoint = (
        settings.get("endpoint")
        or os.environ.get("AWS_ENDPOINT_URL_S3")
        or os.environ.get("AWS_ENDPOINT_URL")
    )
    region = settings.get("region") or os.environ.get("AWS_REGION")
    return S3Files(base, pafs.S3FileSystem(endpoint_override=endpoint, region=region), PATIENCE)


def _load(config: str | Path) -> Mapping[str, str]:
    try:
        found: Any = yaml.safe_load(Path(config).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise ValueError(f"can't read {config}: {error}") from error
    if not isinstance(found, dict) or not found.keys() <= {"endpoint", "region"}:
        raise ValueError(f"{config} may only name an endpoint and a region")
    if not all(isinstance(value, str) and value for value in found.values()):
        raise ValueError(f"{config}: endpoint and region must be text")
    return found
