"""The fresh-clone check reports what passed and what didn't. `uv` and `git` are stand-ins."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "check_phase1.sh"
ID = "ab" * 32

GIT = """#!/bin/sh
for last; do :; done
mkdir -p "$last" && touch "$last/.env.example"
"""
UV = f"""#!/bin/sh
echo "$*" >> "$CALLS"
case "$*" in *"$BROKEN"*) echo "No such command" >&2; exit 2;; esac
case "$*" in
  *"pitstore build"*) echo {ID};;
  *"snapshot verify"*) echo "$VERDICT";;
  *"pitstore repro"*) for last; do :; done; mkdir -p "$last"; echo "$REPRO" > "$last/result";;
esac
"""


class Run:
    def __init__(self, folder: Path, *arguments: str, **settings: str) -> None:
        for name, content in {"git": GIT, "uv": UV}.items():
            (folder / name).write_text(content)
            (folder / name).chmod(0o755)
        calls = folder / "calls"
        defaults = {"BROKEN": "nothing is broken", "VERDICT": "verified", "REPRO": "same"}
        self.result = subprocess.run(
            ["bash", str(SCRIPT), *arguments],
            env=defaults
            | {"PATH": f"{folder}:{os.environ['PATH']}", "CALLS": str(calls)}
            | {"TMPDIR": str(folder)}
            | settings,
            capture_output=True,
            text=True,
            check=False,
        )
        self.lines = self.result.stdout.splitlines()
        self.passed = [line for line in self.lines if line.startswith("PASS")]
        self.failed = [line for line in self.lines if line.startswith("FAIL")]
        self.calls = calls.read_text()


def test_everything_passes(tmp_path: Path) -> None:
    run = Run(tmp_path)
    assert run.result.returncode == 0, run.result.stdout
    assert run.failed == []
    assert len(run.passed) == 13
    assert f"snapshot verify --root ./store --id {ID}" in run.calls
    assert f"--snapshot {ID} --universe synth_all" in run.calls
    # It cleans up after itself.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["calls", "git", "uv"]


def test_a_missing_command_fails_and_the_rest_goes_on(tmp_path: Path) -> None:
    run = Run(tmp_path, BROKEN="pitstore qa")
    assert run.result.returncode == 1
    assert len(run.failed) == 1
    assert "pitstore qa" in run.failed[0]
    assert "No such command" in run.result.stdout
    assert "lookahead_trap_demo" in run.passed[-1]


@pytest.mark.parametrize(
    ("settings", "words"),
    [
        ({"BROKEN": "pitstore build"}, "pitstore build"),
        ({"VERDICT": "2 problems"}, "snapshot verify"),
        ({"BROKEN": "--out ../r2"}, "pitstore repro"),
        ({"BROKEN": "test_split_announced_after_asof"}, "test_split_announced_after_asof"),
    ],
)
def test_what_counts_as_a_failure(tmp_path: Path, settings: dict[str, str], words: str) -> None:
    run = Run(tmp_path, **settings)
    assert run.result.returncode == 1
    assert any(words in line for line in run.failed), run.result.stdout


def test_live_steps_only_when_asked(tmp_path: Path) -> None:
    assert "ingest sec" not in Run(tmp_path).calls
    live = Run(tmp_path, "--live")
    assert "ingest sec --tickers AAPL,MSFT,JNJ" in live.calls
    assert "ingest boc" in live.calls
    assert len(live.passed) == 14


def test_unknown_options_are_refused(tmp_path: Path) -> None:
    (tmp_path / "calls").touch()
    run = Run(tmp_path, "--lvie")
    assert run.result.returncode == 2
    assert run.calls == ""
