"""What the server and the client agree on."""

from pitstore.calendars import CalendarError
from pitstore.errors import (
    AmbiguousSnapshot,
    NaiveTime,
    NotAList,
    PitstoreError,
    SnapshotNotFound,
    UnknownField,
)
from pitstore.features import NoHistory

ARROW_STREAM = "application/vnd.apache.arrow.stream"
SNAPSHOT_HEADER = "X-Pitstore-Snapshot"


class ServiceError(PitstoreError, OSError):
    """The server can't start, can't be reached, or didn't manage to answer."""


REFUSALS: dict[str, type[Exception]] = {
    kind.__name__: kind
    for kind in (
        AmbiguousSnapshot,
        CalendarError,
        NaiveTime,
        NoHistory,
        NotAList,
        SnapshotNotFound,
        UnknownField,
        ValueError,
    )
}
"""Mistakes in a question. The server names one of these, and the client raises it again.
Anything else is trouble on the server's side."""
