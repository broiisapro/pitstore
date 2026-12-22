"""The list of real companies is usable and honest about what it is."""

import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from pitstore.model import UNIVERSES

ROOT = Path(__file__).parents[2]


@pytest.fixture(scope="module")
def universe() -> dict[str, Any]:
    path = ROOT / "configs" / "universe_us_large.yaml"
    loaded: dict[str, Any] = yaml.safe_load(path.read_text())
    return loaded


def test_it_says_what_it_is(universe: dict[str, Any]) -> None:
    assert universe["name"] in UNIVERSES
    assert isinstance(universe["made_on"], date)
    assert universe["members_from"] < universe["made_on"]
    assert "survivorship bias" in universe["caveat"]
    assert "survivorship bias" in (ROOT / "docs" / "architecture.md").read_text()


def test_companies_have_tickers_and_ten_digit_numbers(universe: dict[str, Any]) -> None:
    companies = universe["companies"]
    assert 90 <= len(companies) <= 110
    for company in companies:
        assert set(company) == {"ticker", "cik", "name"}
        assert re.fullmatch(r"[A-Z]+(-[A-Z])?", company["ticker"]), company
        assert isinstance(company["cik"], str), company
        assert re.fullmatch(r"\d{10}", company["cik"]), company
        assert company["name"]


@pytest.mark.parametrize("key", ["ticker", "cik", "name"])
def test_nobody_is_listed_twice(universe: dict[str, Any], key: str) -> None:
    listed = [company[key] for company in universe["companies"]]
    assert len(set(listed)) == len(listed)
