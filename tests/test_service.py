"""The web API: the same answers as `PitStore`, clear refusals and bounded work."""

import json
import re
import threading
import tracemalloc
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Any

import polars as pl
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from polars.testing import assert_frame_equal

from pitstore.calendars import CalendarError
from pitstore.service import server
from pitstore.service.server import ARROW_STREAM, SNAPSHOT_HEADER, Limits, create_app, make_server
from pitstore.storage import open_storage
from pitstore.store import PitStore
from pitstore.synthetic import generate

ASOF = "2018-06-29T22:00:00Z"
FEATURES: dict[str, Any] = {"universe": "synth_all", "fields": ["close"], "asof": ASOF}
HISTORY = {
    "entity": "SYN000009", "field": "close", "start": "2018-01-02", "end": "2018-06-29",
    "asof": ASOF,
}  # fmt: skip


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("store")
    storage = open_storage(str(folder))
    storage.append("synthetic", generate(7, 20, 3))
    storage.build()
    return folder


@pytest.fixture(scope="module")
def pit(root: Path) -> PitStore:
    return PitStore(root)


@pytest.fixture(scope="module")
def web(pit: PitStore) -> Iterator[TestClient]:
    with client(pit) as connected:
        yield connected


def client(pit: Any, **limits: int) -> TestClient:
    app = create_app(pit, Limits(**limits))
    return TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)


def batches(body: bytes) -> list[pa.RecordBatch]:
    return list(pa.ipc.open_stream(BytesIO(body)))


def frame(body: bytes) -> pl.DataFrame:
    table = pa.ipc.open_stream(BytesIO(body)).read_all()
    answer = pl.from_arrow(table)
    assert isinstance(answer, pl.DataFrame)
    return answer


# Answers


@pytest.mark.parametrize(
    "question",
    [
        FEATURES,
        FEATURES | {"fields": ["close_adj", "book_to_market", "fx_usdcad", "net_income_fy"]},
        FEATURES | {"asof": "2019-12-31T23:59:59-05:00", "lookback": 30},
        {"entities": ["SYN000010", "NOBODY", "SYN000001"], "fields": ["ret_21d"], "asof": ASOF},
        {"entities": [], "fields": ["ret_21d", "close"], "asof": ASOF},
        FEATURES | {"asof": "2001-01-01T00:00:00Z"},
    ],
)
def test_features_equal_the_store(web: TestClient, pit: PitStore, question: dict[str, Any]) -> None:
    answer = web.post("/v1/features", json=question)
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"] == ARROW_STREAM
    assert answer.headers[SNAPSHOT_HEADER] == pit.resolve()
    assert_frame_equal(frame(answer.content), pit.features(**question))


@pytest.mark.parametrize("field", ["close", "close_adj", "tr_index", "fx_usdcad", "book_equity"])
def test_a_history_equals_the_store(web: TestClient, pit: PitStore, field: str) -> None:
    question = HISTORY | {"field": field}
    answer = web.post("/v1/history", json=question)
    assert answer.status_code == 200, answer.text
    assert answer.headers[SNAPSHOT_HEADER] == pit.resolve()
    assert_frame_equal(frame(answer.content), pit.history(**question))


def test_a_history_without_rows_still_has_its_columns(web: TestClient, pit: PitStore) -> None:
    question = HISTORY | {"entity": "NOBODY"}
    answer = web.post("/v1/history", json=question)
    assert_frame_equal(frame(answer.content), pit.history(**question))


def test_an_old_snapshot_by_its_first_characters(tmp_path: Path) -> None:
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", generate(7, 20, 2))
    old = storage.build()
    pit = PitStore(tmp_path)
    web = client(pit)
    storage.append("synthetic", generate(8, 20, 2))
    new = storage.build()
    assert web.post("/v1/features", json=FEATURES).headers[SNAPSHOT_HEADER] == new
    question = FEATURES | {"snapshot": old[:8], "asof": "2019-06-28T22:00:00Z"}
    answer = web.post("/v1/features", json=question)
    assert answer.headers[SNAPSHOT_HEADER] == old
    assert_frame_equal(frame(answer.content), pit.features(**question))


# Batches


def test_a_large_cross_section_is_worked_out_in_parts(
    pit: PitStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "ENTITIES_AT_ONCE", 6)
    question = FEATURES | {"fields": ["close_adj", "mkt_cap", "fx_usdcad", "close"]}
    answer = client(pit).post("/v1/features", json=question)
    assert [batch.num_rows for batch in batches(answer.content)] == [6, 6, 6, 2]
    assert_frame_equal(frame(answer.content), pit.features(**question))


def test_a_long_series_comes_in_parts(pit: PitStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "ROWS_AT_ONCE", 50)
    answer = client(pit).post("/v1/history", json=HISTORY)
    sizes = [batch.num_rows for batch in batches(answer.content)]
    assert sizes == [50, 50, 25]
    assert_frame_equal(frame(answer.content), pit.history(**HISTORY))


class Counting:
    """A store that notes when it's asked, and by whom it's asked for how much."""

    def __init__(self) -> None:
        self.asked: list[int] = []

    def resolve(self, snapshot: str | None = None) -> str:
        return "a" * 64

    def features(self, *, entities: list[str], **question: Any) -> pl.DataFrame:
        assert question["snapshot"] == "a" * 64  # all parts from one snapshot
        self.asked.append(len(entities))
        return pl.DataFrame({"entity_id": entities, "close": [1.0] * len(entities)})


def test_all_parts_are_worked_out_before_the_answer_starts() -> None:
    pit = Counting()
    names = [f"E{n:05}" for n in range(2000)]
    question = server.FeaturesQuestion(entities=names, fields=["close"], asof=ASOF)
    answer = server.answer_features(pit, question, Limits())  # type: ignore[arg-type]
    assert pit.asked == [500] * 4
    with answer.stream:
        assert [batch.num_rows for batch in batches(answer.stream.read())] == [500] * 4


def test_a_mistake_that_shows_in_a_later_part_is_still_refused() -> None:
    class Late(Counting):
        def features(self, *, entities: list[str], **question: Any) -> pl.DataFrame:
            if "E00700" in entities:
                raise CalendarError("252 sessions before 1960-03-03 is unknown")
            return super().features(entities=entities, **question)

    question = {"entities": [f"E{n:05}" for n in range(2000)], "fields": ["close"], "asof": ASOF}
    assert "252 sessions" in refusal(client(Late()), "/v1/features", question)


# Refusals


def refusal(web: TestClient, path: str, question: Any) -> str:
    answer = web.post(path, json=question)
    assert answer.status_code == 422, answer.text
    assert set(answer.json()) == {"error", "detail"}
    detail = answer.json()["detail"]
    assert isinstance(detail, str)
    return f"{answer.json()['error']}: {detail}"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"asof": "2018-06-29T22:00:00"}, "NaiveTime.*time zone"),
        ({"asof": "last week"}, "ValueError.*asof.*last week"),
        ({"asof": "0001-01-01T00:00:00+14:00"}, "ValueError.*asof"),
        ({"asof": 5}, "asof"),
        ({"asof": None}, "asof"),
        ({"fields": ["clsoe"]}, "UnknownField.*clsoe"),
        ({"fields": ["tr_index"]}, "UnknownField.*history"),
        ({"fields": "close"}, "fields"),
        ({"universe": "sp500"}, "UnknownField.*sp500"),
        ({"universe": None}, "universe or entities"),
        ({"entities": ["SYN000001"]}, "universe or entities"),
        ({"snapshot": "0" * 64}, "SnapshotNotFound"),
        ({"snapshot": "short"}, "Snapshot"),
        ({"lookback": -1}, "lookback"),
        ({"lookback": "many"}, "lookback"),
        ({"lookback": 5.5}, "lookback"),
        ({"root": "/etc"}, "root"),
        ({"store": "other"}, "store"),
    ],
)
def test_wrong_questions_about_features(
    web: TestClient, change: dict[str, Any], problem: str
) -> None:
    text = refusal(web, "/v1/features", FEATURES | change)
    assert re.search(problem, text), text


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"start": "January"}, "start.*January"),
        ({"end": "2018-06-29T10:00:00"}, "end"),
        ({"start": 5}, "start"),
        ({"field": "mkt_cap"}, "NoHistory"),
        ({"field": "nothing"}, "UnknownField"),
        ({"field": "close_adj", "start": "1920-01-01", "end": "1930-01-01"}, "CalendarError"),
        ({"entity": ["SYN000001"]}, "entity"),
        ({"universe": "synth_all"}, "universe"),
    ],
)
def test_wrong_questions_about_a_history(
    web: TestClient, change: dict[str, Any], problem: str
) -> None:
    text = refusal(web, "/v1/history", HISTORY | change)
    assert re.search(problem, text), text


def test_a_question_that_is_not_json(web: TestClient) -> None:
    headers = {"content-type": "application/json"}
    answer = web.post("/v1/features", content=b"{", headers=headers)
    assert answer.status_code == 422
    assert "JSON" in answer.json()["detail"]


@pytest.mark.parametrize(
    "body",
    [
        b'{"asof": "\xff"}',
        b'{"lookback": ' + b"9" * 5000 + b"}",
        b"[" * 100_000,
    ],
)
def test_a_question_that_cannot_be_read(web: TestClient, body: bytes) -> None:
    headers = {"content-type": "application/json"}
    answer = web.post("/v1/features", content=body, headers=headers)
    assert answer.status_code == 422, answer.text
    assert set(answer.json()) == {"error", "detail"}


@pytest.mark.parametrize(
    "question",
    [
        FEATURES | {"entities": [1] * 300_000},
        FEATURES | {"fields": [None] * 150_000},
        FEATURES | {f"x{number}": 1 for number in range(60_000)},
        FEATURES | {"y" * 900_000: 1},
        FEATURES | {"asof": "z" * 900_000},
        FEATURES | {"universe": "z" * 900_000},
    ],
)
def test_a_wrong_question_gets_a_short_and_cheap_answer(
    web: TestClient, question: dict[str, Any]
) -> None:
    body = json.dumps(question).encode()
    assert len(body) < server.LARGEST_QUESTION
    headers = {"content-type": "application/json"}
    tracemalloc.start()
    try:
        answer = web.post("/v1/features", content=body, headers=headers)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert answer.status_code == 422
    assert len(answer.content) < 2_000
    assert peak < 40_000_000


def test_repeated_fields_count_once(web: TestClient, pit: PitStore) -> None:
    question = FEATURES | {"fields": ["close"] * 101}
    answer = web.post("/v1/features", json=question)
    assert_frame_equal(frame(answer.content), pit.features(**question))


def test_only_so_many_questions_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "QUESTIONS_AT_ONCE", 1)
    started, finish = threading.Event(), threading.Event()

    class Slow(Counting):
        def features(self, *, entities: list[str], **question: Any) -> pl.DataFrame:
            started.set()
            assert finish.wait(30)
            return super().features(entities=entities, **question)

    question = {"entities": ["A"], "fields": ["close"], "asof": ASOF}
    with client(Slow()) as web, ThreadPoolExecutor(1) as pool:
        first = pool.submit(web.post, "/v1/features", json=question)
        assert started.wait(30)
        second = web.post("/v1/features", json=question)
        finish.set()
        assert second.status_code == 503
        assert set(second.json()) == {"error", "detail"}
        assert first.result().status_code == 200
        assert web.post("/v1/features", json=question).status_code == 200


def test_half_a_character_is_not_a_name(web: TestClient) -> None:
    for part in ("fields", "entities", "asof", "universe", "snapshot"):
        question = {"entities": ["A"], "fields": ["close"], "asof": ASOF}
        if part == "universe":
            del question["entities"]
        question[part] = ["\ud800"] if part in {"fields", "entities"} else "\ud800"
        headers = {"content-type": "application/json"}
        answer = web.post("/v1/features", content=json.dumps(question), headers=headers)
        assert answer.status_code == 422, (part, answer.text)


def test_limits_on_entities_fields_and_range(pit: PitStore) -> None:
    web = client(pit, entities=3, fields=2, days=10)
    many = {"entities": ["A", "B", "C", "D"], "fields": ["close"], "asof": ASOF}
    assert "4 entities" in refusal(web, "/v1/features", many)
    assert "20 entities" in refusal(web, "/v1/features", FEATURES)
    fields = {"entities": ["A"], "fields": ["close", "volume", "ret_1d"], "asof": ASOF}
    assert "3 fields" in refusal(web, "/v1/features", fields)
    assert "11 days" in refusal(
        web, "/v1/history", HISTORY | {"start": "2018-01-01", "end": "2018-01-11"}
    )
    exactly = HISTORY | {"start": "2018-01-01", "end": "2018-01-10"}
    assert web.post("/v1/history", json=exactly).status_code == 200


def test_a_question_can_only_have_so_many_bytes(web: TestClient) -> None:
    long = FEATURES | {"fields": ["x" * server.LARGEST_QUESTION]}
    assert web.post("/v1/features", json=long).status_code == 413


def test_trouble_inside_is_not_described(pit: PitStore) -> None:
    class Broken(Counting):
        def features(self, **question: Any) -> pl.DataFrame:
            raise RuntimeError("/private/path")

    answer = client(Broken()).post(
        "/v1/features", json=FEATURES | {"universe": None, "entities": ["A"]}
    )
    assert answer.status_code == 500
    assert "private" not in answer.text


def test_only_answers_to_the_name_of_this_machine(web: TestClient) -> None:
    # A web page can point its own name at 127.0.0.1, and the browser then sends that name.
    answer = web.post("/v1/features", json=FEATURES, headers={"host": "example.test"})
    assert answer.status_code == 400


def test_a_web_page_cannot_ask_without_permission(web: TestClient) -> None:
    body = json.dumps(FEATURES).encode()
    answer = web.post("/v1/features", content=body, headers={"content-type": "text/plain"})
    assert answer.status_code == 422


def test_there_is_nothing_else(web: TestClient) -> None:
    for path in ("/", "/docs", "/redoc", "/v1/features"):
        assert web.get(path).status_code in {404, 405}


def test_the_server_listens_on_this_machine_only(pit: PitStore) -> None:
    made = make_server(pit, port=0)
    assert made.config.host == "127.0.0.1"
