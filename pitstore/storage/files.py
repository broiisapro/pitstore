"""Files below one folder that are written once.

Paths are relative and use forward slashes, as in `pitstore.layout`.
"""

import fcntl
import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path
from typing import Protocol

import pyarrow.fs as pafs

_LOCK = ".lock"
_UNFINISHED = ".new"


class Files(Protocol):
    """What a store needs from the place it's kept in. `LocalFiles` says what each does."""

    @property
    def filesystem(self) -> pafs.FileSystem: ...
    def lock(self) -> AbstractContextManager[None]: ...
    def read(self, path: str) -> bytes: ...
    def exists(self, path: str) -> bool: ...
    def write_new(self, path: str, content: bytes) -> None: ...
    def replace(self, path: str, content: bytes) -> None: ...
    def list(self, folder: str) -> list[str]: ...
    def remove(self, path: str) -> None: ...


class LocalFiles:
    """A folder on this machine. Only one writer at a time, see `lock`."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def filesystem(self) -> pafs.FileSystem:
        """For PyArrow, which then takes the same paths as the methods here."""
        return pafs.SubTreeFileSystem(str(self._root), pafs.LocalFileSystem())

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Wait until nobody else writes. The system lets go of it when a process dies."""
        self._root.mkdir(parents=True, exist_ok=True)
        with (self._root / _LOCK).open("ab") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def read(self, path: str) -> bytes:
        return (self._root / path).read_bytes()

    def exists(self, path: str) -> bool:
        return (self._root / path).is_file()

    def write_new(self, path: str, content: bytes) -> None:
        """Add a file, complete from the moment it has its name. Needs the lock.

        Raises FileExistsError if there is one already.
        """
        unfinished = self._write_unfinished(content)
        target = self._root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(unfinished, target)  # unlike a rename, this never replaces a file
        unfinished.unlink()

    def replace(self, path: str, content: bytes) -> None:
        """Write a file whether or not it's there, in one step. Needs the lock.

        Only for a file that points at others. Whatever holds data uses `write_new`.
        """
        os.replace(self._write_unfinished(content), self._root / path)

    def _write_unfinished(self, content: bytes) -> Path:
        unfinished = self._root / _UNFINISHED
        # After a crash this can be a second name for a stored file, so it must never be
        # opened as it is: that would empty the stored file.
        unfinished.unlink(missing_ok=True)
        with unfinished.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        return unfinished

    def list(self, folder: str) -> list[str]:
        """Every file below a folder, sorted."""
        found = (path for path in (self._root / folder).rglob("*") if path.is_file())
        return sorted(path.relative_to(self._root).as_posix() for path in found)

    def remove(self, path: str) -> None:
        """Take away what an unfinished write left, and folders that are empty then."""
        target = self._root / path
        target.unlink(missing_ok=True)
        with suppress(OSError):  # the first folder that isn't empty, or isn't there
            for folder in target.relative_to(self._root).parents:
                if folder != Path():
                    (self._root / folder).rmdir()
