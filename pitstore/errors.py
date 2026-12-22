"""Everything pitstore raises on purpose.

Each error is also the built-in one it's closest to, so callers can catch either.
"""


class PitstoreError(Exception):
    """Base of every error below."""


class InvalidRows(PitstoreError, ValueError):
    """A table breaks a rule of the row format."""


class UnknownField(PitstoreError, ValueError):
    """A field, feature or universe name that doesn't exist."""


class NotAList(PitstoreError, TypeError):
    """One string where a list of names belongs. Python would take it as a list of letters."""


class NaiveTime(PitstoreError, ValueError):
    """A moment without a time zone, which could mean 24 different ones."""


class PolicyError(PitstoreError, ValueError):
    """The known-at rules are broken, or don't cover what was asked."""


class InvalidManifest(PitstoreError, ValueError):
    """A manifest isn't in the one form a snapshot id is computed from."""


class InvalidPath(PitstoreError, ValueError):
    """A name that doesn't fit the store's layout."""


class SnapshotNotFound(PitstoreError, LookupError):
    """No snapshot has this id, or nothing has been built yet."""


class AmbiguousSnapshot(PitstoreError, LookupError):
    """A short id that fits several snapshots."""


class DuplicateFeature(PitstoreError, ValueError):
    """Two features with one name."""


class InvalidFeature(PitstoreError, ValueError):
    """A feature is declared wrongly, or its result isn't one value per entity."""


class UndeclaredInput(PitstoreError, LookupError):
    """A feature asked its view for a field it didn't declare."""
