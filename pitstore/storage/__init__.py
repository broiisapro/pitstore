"""Keeps rows for good. Files are added and never changed."""

from pathlib import Path

from pitstore.storage.compare import FieldDiff, SnapshotDiff, diff
from pitstore.storage.files import LocalFiles
from pitstore.storage.store import DamagedStore, Store

__all__ = ["DamagedStore", "FieldDiff", "SnapshotDiff", "Store", "diff", "open_storage"]


def open_storage(root: str) -> Store:
    """The store in a local folder. The folder is made when the first rows arrive."""
    if "://" in root:
        raise ValueError(f"only local folders can be opened, not {root!r}")
    return Store(LocalFiles(Path(root).absolute()))
