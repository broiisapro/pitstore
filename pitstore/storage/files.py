"""Files below one folder that are written once.

Paths are relative and use forward slashes, as in `pitstore.layout`.
"""

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

_LOCK = ".lock"
_UNFINISHED = ".new"


class LocalFiles:
    """A folder on this machine. Only one writer at a time, see `lock`."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Wait until nobody else writes. The system lets go of it when a process dies."""
        self._root.mkdir(parents=True, exist_ok=True)
        with (self._root / _LOCK).open("ab") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def read(self, path: str) -> bytes:
        return (self._root / path).read_bytes()

    def write_new(self, path: str, content: bytes) -> None:
        """Add a file, complete from the moment it has its name. Needs the lock.

        Raises FileExistsError if there is one already.
        """
        unfinished = self._root / _UNFINISHED
        # After a crash this can be a second name for a stored file, so it must never be
        # opened as it is: that would empty the stored file.
        unfinished.unlink(missing_ok=True)
        with unfinished.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        target = self._root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(unfinished, target)  # unlike a rename, this never replaces a file
        unfinished.unlink()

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
