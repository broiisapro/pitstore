"""The store over HTTP, for programs that aren't Python or don't have the files.

`PitClient` asks a running server and needs nothing extra. `serve` starts one and needs the
packages of the extra `serve`.
"""

from collections.abc import Callable
from pathlib import Path

from pitstore.errors import PitstoreError
from pitstore.service.client import PitClient
from pitstore.service.protocol import ServiceError

__all__ = ["MissingPackages", "PitClient", "ServiceError", "serve"]

DEFAULT_PORT = 8808


class MissingPackages(PitstoreError, ImportError):
    """The packages of an extra aren't installed."""


def serve(
    root: str | Path,
    *,
    port: int = DEFAULT_PORT,
    config: str | Path | None = None,
    when_ready: Callable[[str], object] | None = None,
) -> None:
    """Answer questions about the store in `root` on this machine, until stopped.

    `config` names a file with the settings of a store on S3, as for `PitStore`.
    A port that is taken is a `ServiceError`, and a store that was never built is a
    `SnapshotNotFound`, both right away. `when_ready` is called with the address once
    connections are accepted, so not in those cases.
    """
    try:
        from pitstore.service.server import run
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] not in {"fastapi", "uvicorn", "starlette"}:
            raise
        raise MissingPackages(
            "the web API needs more packages: run `uv sync --extra serve`,"
            " or install pitstore[serve]"
        ) from error
    run(root, port, config, when_ready)
