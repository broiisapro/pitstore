"""The list of real companies, and the rows that say who is in it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

import pyarrow as pa
import yaml

from pitstore.errors import PitstoreError
from pitstore.model import SOURCE_SCHEMA, UNIVERSES
from pitstore.policies import config_file, known_at_for

US_LARGE = "universe_us_large.yaml"


class InvalidUniverse(PitstoreError, ValueError):
    """A list of companies that can't be read."""


@dataclass(frozen=True)
class Universe:
    """A list made at one time. Its companies count as members since `members_from`, and as
    known since then, so it has survivorship bias."""

    name: str
    members_from: date
    ciks: Mapping[str, str]
    """The SEC number of each ticker."""
    content: bytes

    @staticmethod
    def load(path: str | None = None) -> "Universe":
        """Read a file like `configs/universe_us_large.yaml`, which is also the default."""
        try:
            content = (Path(path) if path else config_file(US_LARGE)).read_bytes()
            loaded = yaml.safe_load(content)
            name, members_from = loaded["name"], loaded["members_from"]
            pairs = [(company["ticker"], company["cik"]) for company in loaded["companies"]]
            if name not in UNIVERSES:
                raise ValueError(f"{name!r} is not a universe pitstore knows")
            if not isinstance(members_from, date):
                raise ValueError("members_from is not a date")
            if not all(isinstance(text, str) for pair in pairs for text in pair):
                raise ValueError("a ticker or SEC number needs quotes")
            if len(dict(pairs)) < len(pairs):
                raise ValueError("a ticker is listed twice")
        except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as error:
            raise InvalidUniverse(
                f"can't read the companies in {path or US_LARGE}: {type(error).__name__}: {error}"
            ) from error
        return Universe(name, members_from, dict(pairs), content)

    def members(self, source: str) -> pa.RecordBatch:
        """One row for each company."""
        known_at = known_at_for(
            source, "membership", moment=datetime.combine(self.members_from, time())
        )
        rows = [
            {
                "entity_id": ticker,
                "field": self.name,
                "value": 1.0,
                "valid_from": self.members_from,
                "known_at": known_at,
                "source": source,
            }
            for ticker in self.ciks
        ]
        return pa.RecordBatch.from_pylist(rows, SOURCE_SCHEMA)

    def raw(self) -> dict[str, bytes]:
        return {"universe.yaml": self.content}
