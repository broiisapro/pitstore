"""When a source's data counts as known, read from `configs/policies.yaml`."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from functools import cache
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from pitstore.errors import NaiveTime, PolicyError

NEW_YORK = ZoneInfo("America/New_York")
_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?")


def config_file(name: str) -> Traversable:
    """A settings file that comes with pitstore: from the installed package, or from `configs/`
    in a clone."""
    for folder in (files("pitstore"), Path(__file__).parents[1] / "configs"):
        found = folder.joinpath(name)
        if found.is_file():
            return found
    raise FileNotFoundError(f"pitstore has no settings file {name}")


def to_utc(moment: str | datetime) -> datetime:
    """Read an `asof`: ISO 8601 or a datetime, refused without a time zone."""
    parsed = datetime.fromisoformat(moment) if isinstance(moment, str) else moment
    if parsed.utcoffset() is None:
        raise NaiveTime(f"{moment!s} has no time zone; write it like 2018-06-29T22:00:00Z")
    return parsed.astimezone(UTC)


def new_york_day(asof: datetime) -> date:
    """The day it is in New York at `asof`, which decides universe membership."""
    return to_utc(asof).astimezone(NEW_YORK).date()


def _latest_reading(clock: datetime, zone: ZoneInfo) -> datetime:
    """A clock time in a zone, as UTC. If it's ambiguous or impossible, the later reading."""
    return max(clock.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1))


@dataclass(frozen=True)
class Rule:
    """One entry of the file. `zone` is None when it depends on the exchange."""

    zone: ZoneInfo | None
    time: time | None
    moment: bool
    may_precede: bool


class Policies:
    """The known-at rule of every source and group."""

    def __init__(
        self, rules: Mapping[tuple[str, str], Rule], exchanges: Mapping[str, ZoneInfo]
    ) -> None:
        self._rules = dict(rules)
        self._exchanges = dict(exchanges)

    @staticmethod
    @cache
    def default() -> "Policies":
        """The rules this package came with."""
        return Policies.load(config_file("policies.yaml"))

    @staticmethod
    def load(path: Path | Traversable) -> "Policies":
        """Read a file in the format of `configs/policies.yaml`."""
        try:
            return _parse(yaml.safe_load(path.read_text(encoding="utf-8")))
        except (PolicyError, yaml.YAMLError) as error:
            raise PolicyError(f"{path}: {error}") from error

    def pairs(self) -> Iterator[tuple[str, str]]:
        """Every (source, group) with a rule."""
        return iter(self._rules)

    def rule(self, source: str, group: str) -> Rule:
        try:
            return self._rules[source, group]
        except KeyError:
            raise PolicyError(f"no rule says when {source!r} data of {group!r} is known") from None

    def may_precede(self, source: str, group: str) -> bool:
        """Whether a row may be known before the first day it describes."""
        return self.rule(source, group).may_precede

    def start_of_day(self, source: str, group: str, day: date) -> datetime:
        """The moment `day` starts, in UTC. A row doesn't name its exchange, so where the zone
        depends on it this is the earliest of them."""
        zone = self.rule(source, group).zone
        zones = [zone] if zone else self._exchanges.values()
        midnight = datetime.combine(day, time())
        return min(midnight.replace(tzinfo=each).astimezone(UTC) for each in zones)

    def earliest(self, source: str, group: str, day: date) -> datetime:
        """The first moment a value about `day` can be known, in UTC: the time of day when the
        rule fixes one, otherwise the start of the day."""
        rule = self.rule(source, group)
        if rule.time is None or rule.moment:
            return self.start_of_day(source, group, day)
        zones = [rule.zone] if rule.zone else self._exchanges.values()
        return min(_latest_reading(datetime.combine(day, rule.time), zone) for zone in zones)

    def known_at(
        self,
        source: str,
        group: str,
        *,
        day: date | None = None,
        moment: datetime | None = None,
        exchange: str = "XNYS",
    ) -> datetime:
        """When something became known, in UTC.

        Give `day` when the source only says which day, or `moment` when it says exactly
        when. A `moment` without a time zone is read in the zone of the rule.
        """
        rule = self.rule(source, group)
        name = f"{source}/{group}"
        if (day is None) == (moment is None):
            raise PolicyError(f"{name}: give either a day or a moment")
        if rule.zone is None and exchange not in self._exchanges:
            raise PolicyError(f"{name}: no time zone for exchange {exchange!r}")
        zone = rule.zone or self._exchanges[exchange]
        if moment is not None:
            if not rule.moment:
                raise PolicyError(f"{name}: the rule fixes the time of day, so give the day")
            if moment.utcoffset() is not None:
                return moment.astimezone(UTC)
            return _latest_reading(moment, zone)
        if day is None or isinstance(day, datetime):
            raise PolicyError(f"{name}: a day is a date without a time")
        if rule.time is None:
            raise PolicyError(f"{name}: only the source knows when, so give the moment")
        return _latest_reading(datetime.combine(day, rule.time), zone)


def known_at_for(
    source: str,
    group: str,
    *,
    day: date | None = None,
    moment: datetime | None = None,
    exchange: str = "XNYS",
) -> datetime:
    """`Policies.known_at` with the default rules."""
    return Policies.default().known_at(source, group, day=day, moment=moment, exchange=exchange)


def _parse(raw: Any) -> Policies:
    top = _mapping(raw, "the file", {"exchanges", "sources"})
    exchanges = {
        str(name): _zone(zone) for name, zone in _mapping(top["exchanges"], "exchanges").items()
    }
    rules = {
        (str(source), str(group)): _rule(entry, f"{source}/{group}")
        for source, groups in _mapping(top["sources"], "sources").items()
        for group, entry in _mapping(groups, str(source)).items()
    }
    return Policies(rules, exchanges)


def _mapping(raw: Any, name: str, keys: set[str] | None = None) -> dict[Any, Any]:
    if not isinstance(raw, dict):
        raise PolicyError(f"{name} must hold names and values, not {raw!r}")
    if keys is not None and set(raw) != keys:
        raise PolicyError(f"{name} must have exactly {sorted(keys)}, not {sorted(map(str, raw))}")
    return raw


def _rule(raw: Any, name: str) -> Rule:
    entry: dict[Any, Any] = {"time": None, "moment": False, **_mapping(raw, name)}
    _mapping(entry, name, {"zone", "time", "moment", "may_precede"})
    for key in ("moment", "may_precede"):
        if not isinstance(entry[key], bool):
            raise PolicyError(f"{name}: {key} must be true or false, not {entry[key]!r}")
    clock = entry["time"]
    if clock is not None and not (isinstance(clock, str) and _TIME.fullmatch(clock)):
        raise PolicyError(f'{name}: time must look like "18:00", in quotes, not {clock!r}')
    if clock is None and not entry["moment"]:
        raise PolicyError(f"{name}: needs a time, or moment: true")
    return Rule(
        zone=None if entry["zone"] == "exchange" else _zone(entry["zone"]),
        time=time.fromisoformat(clock) if clock else None,
        moment=entry["moment"],
        may_precede=entry["may_precede"],
    )


def _zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError, OSError):
        raise PolicyError(f"unknown time zone {name!r}") from None
