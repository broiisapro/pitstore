"""One set of questions, asked of a `PitStore` and of a `PitClient` with a running server."""

import json
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import polars as pl
import pytest
from fastapi.testclient import TestClient
from polars.testing import assert_frame_equal

from pitstore.calendars import CalendarError
from pitstore.errors import NaiveTime, NotAList, SnapshotNotFound, UnknownField
from pitstore.features import NoHistory
from pitstore.service import PitClient, serve
from pitstore.service.protocol import SNAPSHOT_HEADER, ServiceError
from pitstore.service.server import create_app, make_server
from pitstore.storage import open_storage
from pitstore.store import PitStore
from pitstore.synthetic import generate

ASOF = "2018-06-29T22:00:00Z"
DEMO = Path(__file__).parents[1] / "examples" / "client_demo.py"
Pit = PitStore | PitClient


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("store")
    storage = open_storage(str(folder))
    storage.append("synthetic", generate(7, 20, 3))
    storage.build()
    return folder


@pytest.fixture(scope="module")
def store(root: Path) -> PitStore:
    return PitStore(root)


@pytest.fixture(scope="module")
def url(store: PitStore) -> Iterator[str]:
    with running(store) as address:
        yield address


class running:
    """A real server in another thread."""

    def __init__(self, pit: Any) -> None:
        self.server = make_server(pit, port=0)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started:
            assert self.thread.is_alive()
            assert time.monotonic() < deadline
            time.sleep(0.01)
        host, port = self.server.servers[0].sockets[0].getsockname()
        assert host == "127.0.0.1"
        return f"http://{host}:{port}"

    def __exit__(self, *_: object) -> None:
        self.server.should_exit = True
        self.thread.join(30)


@pytest.fixture(params=["store", "client"])
def pit(request: pytest.FixtureRequest, store: PitStore) -> Iterator[Pit]:
    if request.param == "store":
        yield store
        return
    with PitClient(request.getfixturevalue("url")) as client:
        yield client


# The same for both. The numbers are the ones worked out on paper in `test_store.py`.


def test_a_split_nobody_knew_about_yet(pit: Pit) -> None:
    def close(asof: str) -> float:
        day = date(2018, 12, 19)
        [value] = pit.history("SYN000009", "close_adj", day, day, asof)["value"]
        return float(value)

    assert close("2019-01-03T23:00:00Z") == 350.25
    assert close("2019-01-04T23:00:00Z") == pytest.approx(116.75)


def test_a_restated_income(pit: Pit) -> None:
    def income(asof: datetime) -> float:
        frame = pit.features(entities=["SYN000010"], fields=["net_income_fy"], asof=asof)
        [value] = frame["net_income_fy"]
        return float(value)

    assert income(datetime(2019, 7, 29, 20, 27, 59, tzinfo=UTC)) == 82_554_871
    assert income(datetime(2019, 7, 29, 20, 28, tzinfo=UTC)) == 72_647_287


@pytest.mark.parametrize(
    "question",
    [
        {"universe": "synth_all", "fields": ["close", "ret_21d", "close"], "asof": ASOF},
        {"universe": "synth_all", "fields": ["mkt_cap"], "asof": ASOF, "lookback": 3},
        {"universe": "synth_all", "fields": ["close"], "asof": ASOF, "lookback": np.int64(30)},
        {"universe": "synth_all", "fields": ["close"], "asof": ASOF, "lookback": 10**30},
        {"entities": ("SYN000002", "NOBODY"), "fields": ("fx_usdcad",), "asof": ASOF},
        {"entities": [], "fields": ["close"], "asof": ASOF},
    ],
)
def test_cross_sections(pit: Pit, store: PitStore, question: dict[str, Any]) -> None:
    assert_frame_equal(pit.features(**question), store.features(**question))


@pytest.mark.parametrize("field", ["close", "tr_index", "net_income_q"])
def test_series(pit: Pit, store: PitStore, field: str) -> None:
    question = ("SYN000004", field, "2017-06-01", date(2018, 6, 29), ASOF, store.resolve()[:12])
    assert_frame_equal(pit.history(*question), store.history(*question))


def test_a_range_that_ends_before_it_starts_is_empty(pit: Pit) -> None:
    empty = pit.history("SYN000004", "close", "2018-06-29", "2018-06-01", ASOF)
    assert empty.schema == {"entity_id": pl.String, "day": pl.Date, "value": pl.Float64}
    assert empty.height == 0


@pytest.mark.parametrize(
    ("change", "error", "text"),
    [
        ({"asof": datetime(2018, 6, 29, 22)}, NaiveTime, "time zone"),  # noqa: DTZ001
        ({"asof": "last week"}, ValueError, "last week"),
        ({"fields": "close"}, NotAList, "close"),
        ({"fields": ["clsoe"]}, UnknownField, "clsoe"),
        ({"universe": "sp500"}, UnknownField, "sp500"),
        ({"entities": ["SYN000001"]}, ValueError, "either a universe or entities"),
        ({"snapshot": "0" * 64}, SnapshotNotFound, "0000"),
        ({"lookback": -1}, ValueError, "lookback"),
    ],
)
def test_mistakes_about_features(
    pit: Pit, change: dict[str, Any], error: type[Exception], text: str
) -> None:
    question = {"universe": "synth_all", "fields": ["close"], "asof": ASOF} | change
    with pytest.raises(error, match=text) as caught:
        pit.features(**question)
    assert caught.type is error


@pytest.mark.parametrize(
    ("field", "start", "error", "text"),
    [
        ("mkt_cap", "2018-01-01", NoHistory, "mkt_cap"),
        ("close", "January", ValueError, "January"),
        ("close", datetime(2018, 1, 1, tzinfo=UTC), ValueError, "2018-01-01"),
        ("close_adj", "1920-01-01", CalendarError, "1920"),
    ],
)
def test_mistakes_about_a_history(
    pit: Pit, field: str, start: Any, error: type[Exception], text: str
) -> None:
    with pytest.raises(error, match=text) as caught:
        pit.history("SYN000004", field, start, "2018-06-29", ASOF)
    assert caught.type is error


# The client alone


def test_it_says_which_snapshot_answered(url: str, store: PitStore) -> None:
    with PitClient(url) as client:
        assert client.snapshot_id is None
        client.history("SYN000004", "close", "2018-06-01", "2018-06-29", ASOF)
        assert client.snapshot_id == store.resolve()


def test_many_questions_at_once(url: str, store: PitStore) -> None:
    entities = [f"SYN{number:06}" for number in range(1, 21)]
    expected = {
        entity: store.history(entity, "close_adj", "2017-01-03", "2018-06-29", ASOF)
        for entity in entities
    }

    def ask(entity: str) -> pl.DataFrame:
        with PitClient(url) as client:
            return client.history(entity, "close_adj", "2017-01-03", "2018-06-29", ASOF)

    with ThreadPoolExecutor(8) as pool:
        for entity, answer in zip(entities * 3, pool.map(ask, entities * 3), strict=True):
            assert_frame_equal(answer, expected[entity])


def test_a_server_that_is_not_there() -> None:
    with PitClient("http://127.0.0.1:1") as client, pytest.raises(ServiceError, match=":1:"):
        client.history("A", "close", "2018-06-01", "2018-06-29", ASOF)


def test_an_answer_that_breaks_off_is_an_error(store: PitStore) -> None:
    question = {"universe": "synth_all", "fields": ["close"], "asof": ASOF}
    with TestClient(create_app(store), base_url="http://127.0.0.1") as web:
        whole = web.post("/v1/features", json=question)

    def answered(content: bytes) -> pl.DataFrame:
        answer = httpx.Response(200, content=content, headers={SNAPSHOT_HEADER: "a" * 64})
        with PitClient(transport=httpx.MockTransport(lambda request: answer)) as client:
            return client.features(universe="synth_all", fields=["close"], asof=ASOF)

    assert_frame_equal(answered(whole.content), store.features(**question))
    for missing in (1, 8, len(whole.content) // 2):
        with pytest.raises(ServiceError, match="complete"):
            answered(whole.content[:-missing])


def test_a_connection_that_breaks_off_is_an_error() -> None:
    def half_an_answer(listening: socket.socket) -> None:
        connection, _ = listening.accept()
        with connection:
            connection.recv(65_536)
            connection.sendall(
                b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n"
                b"x-pitstore-snapshot: aa\r\n\r\n5\r\nhello\r\n"
            )

    with socket.create_server(("127.0.0.1", 0)) as listening:
        thread = threading.Thread(target=half_an_answer, args=(listening,), daemon=True)
        thread.start()
        port = listening.getsockname()[1]
        with (
            PitClient(f"http://127.0.0.1:{port}") as client,
            pytest.raises(ServiceError, match="complete"),
        ):
            client.features(entities=["A"], fields=["close"], asof=ASOF)
        thread.join(30)


def test_silent_connections_do_not_keep_others_out(url: str) -> None:
    port = int(url.rpartition(":")[2])
    silent = [socket.create_connection(("127.0.0.1", port)) for _ in range(40)]
    try:
        with PitClient(url) as client:
            answer = client.history("SYN000004", "close", "2018-06-01", "2018-06-29", ASOF)
            assert answer.height == 21
    finally:
        for connection in silent:
            connection.close()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, text="Internal Server Error"),
        httpx.Response(200, content=b"hello"),
        httpx.Response(200, content=b"", headers={"X-Pitstore-Snapshot": "a" * 64}),
        httpx.Response(422, text="no"),
        httpx.Response(422, json={"error": "SystemExit", "detail": "1"}),
    ],
)
def test_an_answer_it_does_not_understand(answer: httpx.Response) -> None:
    transport = httpx.MockTransport(lambda request: answer)
    with PitClient(transport=transport) as client, pytest.raises(ServiceError):
        client.features(entities=["A"], fields=["close"], asof=ASOF)


# Starting it


def test_serve_needs_a_snapshot(tmp_path: Path) -> None:
    with pytest.raises(SnapshotNotFound, match="built"):
        serve(tmp_path, port=0)


def test_serve_reads_the_settings(tmp_path: Path) -> None:
    settings = tmp_path / "s3.yaml"
    settings.write_text("region: us-east-1\n")
    with pytest.raises(ValueError, match="settings for S3"):
        serve(tmp_path, port=0, config=settings)


def test_a_port_that_is_taken(url: str, root: Path) -> None:
    port = int(url.rpartition(":")[2])
    ready: list[str] = []
    with pytest.raises(ServiceError, match=f"{port}.*in use"):
        serve(root, port=port, when_ready=ready.append)
    assert ready == []


def test_when_it_is_ready_it_can_be_reached(root: Path) -> None:
    class Stop(Exception):
        """Ends the server before it answers anything."""

    def reach(address: str) -> None:
        host, port = address.removeprefix("http://").split(":")
        socket.create_connection((host, int(port)), timeout=5).close()
        raise Stop

    with pytest.raises(Stop):
        serve(root, port=0, when_ready=reach)


def test_a_port_that_does_not_exist(root: Path) -> None:
    with pytest.raises(ValueError, match="70000"):
        serve(root, port=70_000)


@contextmanager
def started(root: Path) -> Iterator[tuple[subprocess.Popen[str], int]]:
    """`serve` in a process of its own, ready to answer."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    script = (
        "import sys; from pitstore.service import serve; serve(sys.argv[1], port=int(sys.argv[2]))"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(root), str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        with PitClient(f"http://127.0.0.1:{port}") as client:
            while True:
                try:
                    client.history("SYN000004", "close", "2018-06-01", "2018-06-29", ASOF)
                    break
                except ServiceError:
                    assert process.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
        yield process, port
    finally:
        process.kill()


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_it_stops_quietly(root: Path, stop: signal.Signals) -> None:
    with started(root) as (process, _):
        process.send_signal(stop)
        output, _ = process.communicate(timeout=10)
    assert output == ""
    assert process.returncode in {0, -stop}


def test_it_stops_although_a_caller_has_stopped_reading(root: Path) -> None:
    names = [f"{number:05}" + "x" * 90 for number in range(9_500)]
    body = json.dumps({"entities": names, "fields": ["close"], "asof": ASOF}).encode()
    head = (
        "POST /v1/features HTTP/1.1\r\nhost: 127.0.0.1\r\ncontent-type: application/json\r\n"
        f"content-length: {len(body)}\r\n\r\n"
    )
    with started(root) as (process, port), socket.socket() as caller:
        caller.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        caller.connect(("127.0.0.1", port))
        caller.sendall(head.encode() + body)
        assert caller.recv(300).startswith(b"HTTP/1.1 200")
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=15)
    assert process.returncode in {0, -signal.SIGTERM}


def test_without_the_extra_the_client_works_and_serve_says_what_is_missing() -> None:
    script = """
import sys
sys.modules["fastapi"] = None
from pitstore.service import MissingPackages, PitClient, serve
PitClient().close()
try:
    serve("nowhere")
except MissingPackages as error:
    print(error)
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert "uv sync --extra serve" in done.stdout, done.stderr


def test_the_demo_prints_a_table(url: str, store: PitStore) -> None:
    done = subprocess.run([sys.executable, str(DEMO), url], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert store.resolve() in done.stdout
    expected = store.features(universe="synth_all", fields=["close"], asof=ASOF)
    [(entity, close)] = expected.head(1).iter_rows()
    assert re.search(rf"{entity} .*{close:.2f}", done.stdout), done.stdout


def test_the_demo_without_a_server() -> None:
    done = subprocess.run(
        [sys.executable, str(DEMO), "http://127.0.0.1:1"], capture_output=True, text=True
    )
    assert done.returncode == 1
    assert "docs/service.md" in done.stderr
    assert "Traceback" not in done.stderr


def test_the_app_can_be_made_without_a_server(store: PitStore) -> None:
    assert {route.path for route in create_app(store).routes} >= {"/v1/features", "/v1/history"}  # type: ignore[attr-defined]
