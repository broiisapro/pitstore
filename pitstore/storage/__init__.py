"""Keeps rows for good. Files are added and never changed."""

from pathlib import Path

from pitstore.storage.compare import FieldDiff, SnapshotDiff, diff
from pitstore.storage.files import LocalFiles
from pitstore.storage.s3 import SCHEME, StoreLocked, open_s3
from pitstore.storage.store import DamagedStore, Store

__all__ = [
    "DamagedStore",
    "FieldDiff",
    "SnapshotDiff",
    "Store",
    "StoreLocked",
    "diff",
    "open_storage",
]


def open_storage(root: str, config: str | Path | None = None) -> Store:
    """The store in a local folder or at `s3://bucket/prefix`.

    A folder is made when the first rows arrive; a bucket has to be there. `config` is a
    YAML file with the `endpoint` and `region` of an S3 server, see `docs/storage.md`.
    """
    if root.startswith(SCHEME):
        return Store(open_s3(root, config))
    if "://" in root:
        raise ValueError(f"a store is a local folder or s3://bucket/prefix, not {root!r}")
    if config is not None:
        raise ValueError(f"settings for S3 don't fit a local folder: {root!r}")
    return Store(LocalFiles(Path(root).absolute()))
