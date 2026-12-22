"""One careful HTTP client for every source: time limits, retries and a rate limit."""

import time
from collections.abc import Callable, Container, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from tenacity import RetryCallState, Retrying, retry_if_exception_type, stop_after_attempt

from pitstore import __version__
from pitstore.errors import PitstoreError

USER_AGENT = f"pitstore/{__version__}"
TIMEOUT = httpx.Timeout(30, connect=10)
"""Seconds to connect, and seconds without a single byte arriving."""

LONGEST_WAIT = 60
"""If a server asks for a longer pause than this, the caller has to decide."""


class FetchError(PitstoreError, OSError):
    """A source couldn't be reached or refused. `status` is None if it never answered."""

    def __init__(
        self, message: str, *, status: int | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class InvalidResponse(PitstoreError, ValueError):
    """A source answered with something other than what it documents."""


class _Temporary(FetchError):
    """Trouble that may be gone in a moment."""


class HttpClient:
    """GET requests, one at a time.

    Timeouts, broken connections, 429 and 5xx are tried again after 1, 2, 4... seconds, or
    after as long as the server asks. Any other refusal is final. Tries count towards the
    rate limit. A status in `final` isn't tried again. Errors name neither headers nor the
    query, which may hold a key.
    """

    def __init__(
        self,
        *,
        per_second: float,
        headers: Mapping[str, str] | None = None,
        attempts: int = 4,
        final: Container[int] = (),
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = httpx.Client(
            headers={"User-Agent": USER_AGENT, **(headers or {})},
            timeout=TIMEOUT,
            transport=transport,
        )
        self._pause = 1 / per_second
        self._attempts = attempts
        self._final = final
        self._sleep = sleep
        self._clock = clock
        self._next = clock()

    def get(self, url: str, params: Mapping[str, str] | None = None) -> bytes:
        """The body of the answer, unchanged."""
        retrying = Retrying(
            stop=stop_after_attempt(self._attempts),
            retry=retry_if_exception_type(_Temporary),
            wait=_wait,
            sleep=self._sleep,
            reraise=True,
        )
        try:
            return retrying(self._get_once, url, params)
        except _Temporary as error:
            raise FetchError(
                f"{error} ({self._attempts} tries)",
                status=error.status,
                retry_after=error.retry_after,
            ) from None

    def _get_once(self, url: str, params: Mapping[str, str] | None) -> bytes:
        early = self._next - self._clock()
        if early > 0:
            self._sleep(early)
        self._next = self._clock() + self._pause
        try:
            response = self._client.get(url, params=params)
        except httpx.RequestError as error:
            # Its own text can quote a header.
            raise _Temporary(f"{url}: {type(error).__name__}") from None
        status = response.status_code
        if status == httpx.codes.OK:
            return response.content
        message = f"{url} answered {status} {response.reason_phrase}".rstrip()
        temporary = status == httpx.codes.TOO_MANY_REQUESTS or status >= 500
        if not temporary or status in self._final:
            raise FetchError(message, status=status)
        pause = _retry_after(response)
        if pause is not None and pause > LONGEST_WAIT:
            message += f" and asks to wait {pause:.0f} seconds"
            raise FetchError(message, status=status, retry_after=pause)
        raise _Temporary(message, status=status, retry_after=pause)


def _wait(state: RetryCallState) -> float:
    error = state.outcome.exception() if state.outcome else None
    if isinstance(error, FetchError) and error.retry_after is not None:
        return error.retry_after
    return float(2 ** (state.attempt_number - 1))


def _retry_after(response: httpx.Response) -> float | None:
    """The pause a server asks for: seconds or a date. None if there's nothing usable."""
    text = response.headers.get("Retry-After", "").strip()
    if text.isascii() and text.isdigit():
        return float(text)
    try:
        moment = parsedate_to_datetime(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())
