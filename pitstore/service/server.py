"""The web API: `POST /v1/features` and `POST /v1/history`, answered as Arrow streams.

The store is chosen when the server starts and nothing in a request can name another. It
listens on this machine only, because there are no accounts and no encryption.
"""

import socket
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from itertools import batched, chain
from pathlib import Path
from typing import Annotated

import polars as pl
import pyarrow as pa
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from pitstore.errors import NaiveTime
from pitstore.interfaces import as_names
from pitstore.policies import new_york_day, to_utc
from pitstore.service.protocol import ARROW_STREAM, REFUSALS, SNAPSHOT_HEADER, ServiceError
from pitstore.store import PitStore

HOST = "127.0.0.1"
ENTITIES_AT_ONCE = 500
"""A cross-section is worked out for this many entities at a time. No feature compares
entities with each other, so the parts together are the whole answer."""
ROWS_AT_ONCE = 8192
LARGEST_QUESTION = 1_000_000  # bytes
QUESTIONS_AT_ONCE = 32


@dataclass(frozen=True)
class Limits:
    """The most one question can ask for."""

    entities: int = 10_000
    fields: int = 100
    days: int = 40_000


def _writable(text: str) -> str:
    try:
        text.encode()
    except UnicodeEncodeError:
        raise ValueError("half a character isn't text") from None
    return text


Text = Annotated[str, AfterValidator(_writable)]


class _Question(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asof: Text
    snapshot: Text | None = None


class FeaturesQuestion(_Question):
    """The arguments of `PitStore.features`."""

    fields: list[Text]
    universe: Text | None = None
    entities: list[Text] | None = None
    lookback: Annotated[int, Field(strict=True, le=1_000_000)] | None = None


class HistoryQuestion(_Question):
    """The arguments of `PitStore.history`."""

    entity: Text
    field: Text
    start: Text
    end: Text


@dataclass(frozen=True)
class Answer:
    """The parts of an Arrow stream, each worked out when it's asked for."""

    snapshot: str
    parts: Iterator[bytes]


def create_app(pit: PitStore, limits: Limits | None = None) -> FastAPI:
    """The web API for one store."""
    allowed = limits or Limits()
    app = FastAPI(
        title="pitstore",
        docs_url=None,  # these pages would load scripts from elsewhere
        redoc_url=None,
        max_body_size=LARGEST_QUESTION,
        telemetry={"tracing": False, "metrics": False, "logs": False, "auto_configure": False},
    )
    # A web page can give its own name this machine's address. Its requests carry that name.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    @app.exception_handler(RequestValidationError)
    def wrong_shape(request: Request, error: RequestValidationError) -> JSONResponse:
        problems = (
            f"{'.'.join(str(part) for part in each['loc'][1:]) or 'question'}: {each['msg']}"
            for each in error.errors()
        )
        return _refuse("ValueError", "; ".join(problems))

    @app.post("/v1/features")
    def features(question: FeaturesQuestion) -> Response:
        return _respond(lambda: answer_features(pit, question, allowed))

    @app.post("/v1/history")
    def history(question: HistoryQuestion) -> Response:
        return _respond(lambda: answer_history(pit, question, allowed))

    return app


def make_server(pit: PitStore, port: int) -> uvicorn.Server:
    """A server for this machine only. With port 0 the system picks a free one."""
    return uvicorn.Server(
        uvicorn.Config(
            create_app(pit),
            host=HOST,
            port=port,
            log_level="warning",
            limit_concurrency=QUESTIONS_AT_ONCE,
        )
    )


def run(root: str | Path, port: int) -> None:
    pit = PitStore(root)
    pit.resolve()  # without a snapshot there is nothing to answer from
    server = make_server(pit, port)
    # uvicorn would end the whole program if the port is taken.
    with _listen(port) as listening, suppress(KeyboardInterrupt):
        server.run(sockets=[listening])


def _listen(port: int) -> socket.socket:
    if not 0 <= port <= 65_535:
        raise ValueError(f"{port} is not a port; they go from 0 to 65535")
    listening = socket.socket()
    try:
        listening.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listening.bind((HOST, port))
        listening.listen()
    except OSError as error:
        listening.close()
        raise ServiceError(f"can't listen on {HOST}:{port}: {error.strerror}") from error
    return listening


def answer_features(pit: PitStore, question: FeaturesQuestion, limits: Limits) -> Answer:
    asof = _moment(question.asof)
    _at_most(limits.fields, len(question.fields), "fields")
    snapshot = pit.resolve(question.snapshot)  # all parts from the same one
    if question.entities is not None and question.universe is None:
        entities = as_names(question.entities)
    elif question.universe is not None and question.entities is None:
        entities = pit.view(asof, snapshot).members(question.universe)
    else:
        raise ValueError("name either a universe or entities")
    _at_most(limits.entities, len(entities), "entities")
    parts = list(batched(entities, ENTITIES_AT_ONCE)) or [()]
    frames = (
        pit.features(
            entities=list(part),
            fields=question.fields,
            asof=asof,
            snapshot=snapshot,
            lookback=question.lookback,
        )
        for part in parts
    )
    return Answer(snapshot, _stream(frames))


def answer_history(pit: PitStore, question: HistoryQuestion, limits: Limits) -> Answer:
    asof = _moment(question.asof)
    start, end = _day("start", question.start), _day("end", question.end)
    _at_most(limits.days, (end - start).days + 1, "days")
    snapshot = pit.resolve(question.snapshot)
    rows = pit.history(question.entity, question.field, start, end, asof, snapshot)
    return Answer(snapshot, _stream(rows.iter_slices(ROWS_AT_ONCE) if len(rows) else [rows]))


def _stream(frames: Iterable[pl.DataFrame]) -> Iterator[bytes]:
    """Arrow's stream format, one part for each frame and one that ends it.

    The first frame is worked out right away. A mistake in the question shows there, while the
    answer can still be a refusal.
    """
    rest = iter(frames)
    first = next(rest)

    def parts() -> Iterator[bytes]:
        sink = BytesIO()
        schema = _table(first).schema
        with pa.ipc.new_stream(sink, schema) as writer:
            for frame in chain([first], rest):
                writer.write_table(_table(frame))
                yield _take(sink)
        yield _take(sink)

    return parts()


def _table(frame: pl.DataFrame) -> pa.Table:
    """In types that every version of Arrow can read."""
    return frame.to_arrow(compat_level=pl.CompatLevel.oldest()).combine_chunks()


def _take(sink: BytesIO) -> bytes:
    written = sink.getvalue()
    sink.seek(0)
    sink.truncate()
    return written


def _respond(work: Callable[[], Answer]) -> Response:
    try:
        answer = work()
    except tuple(REFUSALS.values()) as error:
        name = type(error).__name__
        if name not in REFUSALS:  # such as a damaged manifest, which is also a ValueError
            raise
        return _refuse(name, str(error))
    return StreamingResponse(
        answer.parts, media_type=ARROW_STREAM, headers={SNAPSHOT_HEADER: answer.snapshot}
    )


def _refuse(error: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": error, "detail": detail}, status_code=422)


def _at_most(limit: int, asked: int, what: str) -> None:
    if asked > limit:
        raise ValueError(f"{asked} {what} are too many for one question; ask for {limit} at most")


def _moment(asof: str) -> datetime:
    try:
        moment = to_utc(asof)
        new_york_day(moment)  # the first day there is has no New York time
    except NaiveTime:
        raise
    except (ValueError, OverflowError):
        raise ValueError(f"asof must look like 2018-06-29T22:00:00Z, not {asof!r}") from None
    return moment


def _day(name: str, text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{name} must look like 2018-06-29, not {text!r}") from None
