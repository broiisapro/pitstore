"""The package installs with everything it promises."""

import importlib
import importlib.metadata
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest

import pitstore

ROOT = Path(__file__).parents[2]


def test_version_matches_the_installed_package() -> None:
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert pitstore.__version__ == importlib.metadata.version("pitstore") == declared


def test_package_ships_its_type_information() -> None:
    assert files("pitstore").joinpath("py.typed").is_file()


def test_command_points_at_the_command_line_app() -> None:
    (script,) = importlib.metadata.entry_points(group="console_scripts", name="pitstore")
    assert script.value == "pitstore.cli:app"


@pytest.mark.parametrize(
    "module",
    [
        "duckdb",
        "exchange_calendars",
        "httpx",
        "numpy",
        "polars",
        "pyarrow.dataset",
        "pyarrow.parquet",
        "tenacity",
        "typer",
        "yaml",
    ],
)
def test_runtime_package_can_be_imported(module: str) -> None:
    importlib.import_module(module)


def test_example_settings_hold_no_values() -> None:
    lines = (ROOT / ".env.example").read_text().splitlines()
    settings = [line for line in lines if line and not line.startswith("#")]
    assert settings == ["SEC_USER_AGENT=", "TIINGO_API_KEY="]
