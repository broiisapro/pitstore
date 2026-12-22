"""The side-by-side demo shows the trap, and fails if pitstore ever falls into it."""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from pitstore.store import PitStore

DEMO = Path(__file__).parents[1] / "examples" / "lookahead_trap_demo.py"


@pytest.fixture
def demo() -> ModuleType:
    spec = importlib.util.spec_from_file_location("lookahead_trap_demo", DEMO)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_command_of_the_first_release(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, DEMO], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert (done.returncode, done.stderr) == (0, "")
    lines = [" ".join(line.split()) for line in done.stdout.splitlines()]
    # usual way, pitstore, by hand
    assert "close of 4 June, adjusted 50.00 100.00 100.00 <- the usual way saw the future" in lines
    assert (
        "net income of 2017, in millions 80.00 120.00 120.00 <- the usual way saw the future"
        in lines
    )
    assert "close of 4 June, adjusted 50.00 50.00 50.00" in lines
    assert "net income of 2017, in millions 80.00 80.00 80.00" in lines
    assert lines[-1] == "pitstore matches every value worked out by hand."
    assert list(tmp_path.iterdir()) == []


def test_fails_if_pitstore_sees_the_future(
    demo: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Clairvoyant(PitStore):
        def history(self, *arguments: Any, asof: Any, **options: Any) -> Any:
            return super().history(*arguments, asof="2030-01-01T00:00:00Z", **options)

    monkeypatch.setattr(demo, "PitStore", Clairvoyant)
    assert demo.main() == 1
    assert "WRONG" in capsys.readouterr().out


def test_fails_if_there_is_no_trap_to_show(
    demo: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(demo, "usual_way", lambda rows: demo.BY_HAND[demo.BEFORE])
    assert demo.main() == 1
    assert "WRONG" in capsys.readouterr().out
