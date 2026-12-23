"""The client: `PitStore`'s questions, asked over HTTP."""

from collections.abc import Sequence
from datetime import date, datetime
from types import TracebackType
from typing import Any, Self

import httpx
import polars as pl
import pyarrow as pa

from pitstore.errors import PitstoreError
from pitstore.interfaces import as_names
from pitstore.service.protocol import REFUSALS, SNAPSHOT_HEADER

_END_OF_STREAM = b"\xff\xff\xff\xff\x00\x00\x00\x00"


class ServiceError(PitstoreError, OSError):
    """The server can't be reached, or didn't manage to answer."""


class PitClient:
    """`features` and `history` as in `PitStore`, answered by the server at `url`.

    A mistake in a question raises the same error as it does there. `timeout` is how many
    seconds the server may be silent.
    """

    def __init__(
        self,
        url: str = "http://127.0.0.1:8808",
        *,
        timeout: float = 60,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = url
        # Without `trust_env` a proxy in the environment isn't asked for this machine.
        self._http = httpx.Client(
            base_url=url, timeout=timeout, transport=transport, trust_env=False
        )
        self._snapshot: str | None = None

    @property
    def snapshot_id(self) -> str | None:
        """The full id of the snapshot that the last answer came from. Keep it with a result
        to get the same one later."""
        return self._snapshot

    def features(
        self,
        *,
        fields: Sequence[str],
        asof: str | datetime,
        universe: str | None = None,
        entities: Sequence[str] | None = None,
        snapshot: str | None = None,
        lookback: int | None = None,
    ) -> pl.DataFrame:
        """See `PitStore.features`."""
        as_names(fields)  # refuses a single string
        return self._ask(
            "/v1/features",
            fields=list(fields),
            asof=_text(asof),
            universe=universe,
            entities=None if entities is None else as_names(entities),
            snapshot=snapshot,
            lookback=lookback,
        )

    def history(
        self,
        entity: str,
        field: str,
        start: str | date,
        end: str | date,
        asof: str | datetime,
        snapshot: str | None = None,
    ) -> pl.DataFrame:
        """See `PitStore.history`."""
        return self._ask(
            "/v1/history",
            entity=entity,
            field=field,
            start=_text(start),
            end=_text(end),
            asof=_text(asof),
            snapshot=snapshot,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def _ask(self, path: str, **question: Any) -> pl.DataFrame:
        try:
            answer = self._http.post(path, json=question)
        except httpx.RequestError as error:
            raise ServiceError(
                f"no complete answer from {self._url}: {type(error).__name__}: {error}"
            ) from error
        if answer.status_code == httpx.codes.UNPROCESSABLE_ENTITY:
            raise _refusal(answer)
        if answer.status_code != httpx.codes.OK:
            raise ServiceError(f"{self._url} answered {answer.status_code}")
        # Arrow itself doesn't mind a stream that just stops.
        if SNAPSHOT_HEADER not in answer.headers or not answer.content.endswith(_END_OF_STREAM):
            raise ServiceError(f"{self._url} sent something that isn't a complete answer")
        frame = pl.from_arrow(pa.ipc.open_stream(answer.content).read_all())
        assert isinstance(frame, pl.DataFrame)  # a table never becomes a series
        self._snapshot = answer.headers[SNAPSHOT_HEADER]
        return frame


def _text(moment: str | date) -> str:
    return moment if isinstance(moment, str) else moment.isoformat()


def _refusal(answer: httpx.Response) -> Exception:
    try:
        said = answer.json()
        return REFUSALS[said["error"]](said["detail"])
    except (KeyError, TypeError, ValueError):
        return ServiceError(f"{answer.url} refused the question without a reason")
