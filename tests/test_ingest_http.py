"""The shared HTTP client: waiting, retrying, giving up, and what it says about itself."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from pitstore.errors import PitstoreError
from pitstore.ingest.http import FetchError, HttpClient

URL = "https://example.test/data"


class Clock:
    """Time that only passes when somebody sleeps."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Server:
    """Gives the prepared answers in order and remembers the requests."""

    def __init__(self, clock: Clock, *answers: httpx.Response | Exception) -> None:
        self.clock = clock
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(self.clock.now)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


Start = Callable[..., tuple[HttpClient, Server, Clock]]


@pytest.fixture
def start() -> Start:
    def build(
        *answers: httpx.Response | Exception, per_second: float = 1000, **options: object
    ) -> tuple[HttpClient, Server, Clock]:
        clock = Clock()
        server = Server(clock, *answers)
        client = HttpClient(
            per_second=per_second,
            transport=httpx.MockTransport(server),
            sleep=clock.sleep,
            clock=clock,
            **options,  # type: ignore[arg-type]
        )
        return client, server, clock

    return build


def test_returns_the_body_unchanged(start: Start) -> None:
    client, server, clock = start(httpx.Response(200, content=b'{"a": 1}\r\n'))
    assert client.get(URL, {"start_date": "2024-03-04"}) == b'{"a": 1}\r\n'
    assert str(server.requests[0].url) == f"{URL}?start_date=2024-03-04"
    assert clock.sleeps == []


def test_the_user_agent_names_only_the_package(start: Start) -> None:
    client, server, _ = start(httpx.Response(200))
    client.get(URL)
    name, _, version = server.requests[0].headers["user-agent"].partition("/")
    assert name == "pitstore"
    assert version.replace(".", "").isalnum()


def test_a_source_can_send_its_own_headers(start: Start) -> None:
    client, server, _ = start(httpx.Response(200), headers={"User-Agent": "someone else"})
    client.get(URL)
    assert server.requests[0].headers["user-agent"] == "someone else"


def test_every_request_has_time_limits(start: Start) -> None:
    client, server, _ = start(httpx.Response(200))
    client.get(URL)
    limits = server.requests[0].extensions["timeout"]
    assert set(limits) == {"connect", "read", "write", "pool"}
    assert all(limits.values())


@pytest.mark.parametrize(
    "trouble",
    [
        httpx.Response(500),
        httpx.Response(503),
        httpx.Response(429),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("no route"),
        httpx.RemoteProtocolError("cut off"),
        httpx.DecodingError("garbled"),
    ],
)
def test_retries_trouble_that_may_pass(start: Start, trouble: httpx.Response | Exception) -> None:
    client, server, clock = start(trouble, httpx.Response(200, content=b"ok"))
    assert client.get(URL) == b"ok"
    assert len(server.requests) == 2
    assert sum(clock.sleeps) >= 1


def test_waits_longer_each_time_and_then_gives_up(start: Start) -> None:
    client, server, _ = start(*[httpx.Response(503) for _ in range(9)])
    with pytest.raises(FetchError, match=r"example\.test/data.* 503 .*4 tries"):
        client.get(URL)
    gaps = [after - before for before, after in zip(server.times, server.times[1:], strict=False)]
    assert gaps == [1, 2, 4]


@pytest.mark.parametrize("status", [301, 400, 401, 403, 404])
def test_a_refusal_is_final(start: Start, status: int) -> None:
    client, server, clock = start(httpx.Response(status))
    with pytest.raises(FetchError, match=str(status)) as caught:
        client.get(URL)
    assert caught.value.status == status
    assert len(server.requests) == 1
    assert clock.sleeps == []


def test_waits_as_long_as_the_server_asks(start: Start) -> None:
    client, server, _ = start(
        httpx.Response(429, headers={"Retry-After": "17"}), httpx.Response(200)
    )
    client.get(URL)
    assert server.times[1] - server.times[0] == 17


def test_reads_a_retry_after_that_is_a_date(start: Start) -> None:
    then = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    client, server, _ = start(
        httpx.Response(503, headers={"Retry-After": then}), httpx.Response(200)
    )
    client.get(URL)
    assert 25 < server.times[1] - server.times[0] <= 30


@pytest.mark.parametrize("nonsense", ["soon", "-5", "", "nan"])
def test_ignores_a_retry_after_it_cannot_read(start: Start, nonsense: str) -> None:
    client, server, _ = start(
        httpx.Response(503, headers={"Retry-After": nonsense}), httpx.Response(200)
    )
    client.get(URL)
    assert server.times[1] - server.times[0] == 1


def test_does_not_sit_through_a_long_ban(start: Start) -> None:
    client, server, clock = start(httpx.Response(429, headers={"Retry-After": "3600"}))
    with pytest.raises(FetchError, match="3600 seconds"):
        client.get(URL)
    assert len(server.requests) == 1
    assert clock.sleeps == []


def test_keeps_to_the_rate_limit_retries_included(start: Start) -> None:
    client, server, _ = start(
        httpx.Response(200), httpx.Response(200), httpx.Response(503), httpx.Response(200),
        per_second=0.25,
    )  # fmt: skip
    for _ in range(3):
        client.get(URL)
    assert server.times == [100, 104, 108, 112]


def test_time_already_spent_counts_towards_the_limit(start: Start) -> None:
    client, server, clock = start(httpx.Response(200), httpx.Response(200), per_second=0.25)
    client.get(URL)
    clock.now += 3
    client.get(URL)
    assert server.times == [100, 104]
    assert clock.sleeps == [1]


def test_errors_never_show_headers_or_the_query(start: Start) -> None:
    secret = "s3cret"
    for answer in (httpx.Response(403), httpx.LocalProtocolError(f"Illegal header {secret}")):
        client, _, _ = start(answer, headers={"Authorization": secret}, attempts=1)
        with pytest.raises(FetchError) as caught:
            client.get(URL, {"token": secret})
        assert secret not in str(caught.value)
        assert caught.value.__suppress_context__ or caught.value.__context__ is None


def test_the_error_fits_the_package_and_the_built_in_one() -> None:
    assert issubclass(FetchError, PitstoreError)
    assert issubclass(FetchError, OSError)
