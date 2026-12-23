"""The fresh-clone checks report what passed and what didn't. All programs are stand-ins."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[2] / "scripts"
PHASE1, PHASE2, PHASE3 = "check_phase1.sh", "check_phase2.sh", "check_phase3.sh"
FIRST, SECOND = "ab" * 32, "cd" * 32

GIT = """#!/bin/sh
for last; do :; done
mkdir -p "$last" && touch "$last/.env.example"
"""
# A local store has one more snapshot after its second ingest. The one on S3 is built once.
UV = f"""#!/bin/sh
echo "$*" >> "$CALLS"
echo "a warning that is no part of the answer" >&2
case "$*" in *"$BROKEN"*) echo "No such command" >&2; exit 2;; esac
case "$*" in
  *"pitstore build"*s3://*) echo "$ON_S3";;
  *"pitstore build"*) if grep -q -- "--seed 8" "$CALLS"; then echo {SECOND}; else echo {FIRST}; fi;;
  *"snapshot verify"*) echo "$VERDICT";;
  *"snapshot diff"*) echo "63 files added, 0 removed";;
  *"pitstore lineage"*) echo "  mkt_cap: close"
     echo "  000001-synthetic-ab (seed=7)"; echo "  000002-synthetic-cd"
     echo "    raw/000001-boc-ab/rates.json 12";;
  *"pitstore repro"*) for last; do :; done; mkdir -p "$last"; echo "$REPRO" > "$last/result";;
  *"pitstore bench"*) echo "| Question | First, ms |";;
  *"pitstore materialize"*) if [ $(grep -c "pitstore materialize" "$CALLS") = 1 ]
     then echo "snapshot ab: calculated 3, already there 0"; else echo "$AGAIN"; fi;;
  *"pitstore query"*) for last; do :; done
     if grep -q "pitstore materialize" "$CALLS"; then echo "$STORED"; else echo same; fi > "$last";;
  *"import socket"*) echo 48888;;
  *"pitstore serve"*) echo "$$" > "$CALLS.server"; exec sleep 60;;
  *client_demo*) echo "Snapshot $SERVED";;
esac
"""
DOCKER = """#!/bin/sh
echo "docker $* as $COMPOSE_PROJECT_NAME" >> "$CALLS"
case "$*" in *"$BROKEN"*) echo "no more space" >&2; exit 1;; esac
# The system picks the port, if it's asked to.
case "$*" in "compose port s3 8333") [ "$PITSTORE_S3_PORT" = 0 ] && echo 127.0.0.1:49999;; esac
"""
# Like the real one with --retry, it waits until the server is there.
CURL = """#!/bin/sh
for _ in $(seq 300); do [ -s "$CALLS.server" ] && exit 0; sleep 0.1; done
exit 7
"""
PROGRAMS = {"git": GIT, "uv": UV, "docker": DOCKER, "curl": CURL}


class Run:
    def __init__(self, folder: Path, script: str, *arguments: str, **settings: str) -> None:
        for name, content in PROGRAMS.items():
            (folder / name).write_text(content)
            (folder / name).chmod(0o755)
        calls = folder / "calls"
        defaults = {
            "BROKEN": "nothing is broken",
            "VERDICT": "verified",
            "REPRO": "same",
            "ON_S3": SECOND,
            "SERVED": SECOND,
            "AGAIN": "snapshot ab: calculated 0, already there 3",
            "STORED": "same",
        }
        self.result = subprocess.run(
            ["bash", str(SCRIPTS / script), *arguments],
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
        self.calls = calls.read_text() if calls.exists() else ""


def test_everything_passes(tmp_path: Path) -> None:
    run = Run(tmp_path, PHASE1)
    assert run.result.returncode == 0, run.result.stdout
    assert run.failed == []
    assert len(run.passed) == 13
    assert f"snapshot verify --root ./store --id {FIRST}" in run.calls
    assert f"--snapshot {FIRST} --universe synth_all" in run.calls
    # It cleans up after itself.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["calls", *sorted(PROGRAMS)]


def test_the_platform_parts_pass(tmp_path: Path) -> None:
    run = Run(tmp_path, PHASE2)
    assert run.result.returncode == 0, run.result.stdout
    assert run.failed == []
    assert len(run.passed) == 14
    assert f"snapshot diff --root ./store {FIRST} {SECOND}" in run.calls
    assert f"lineage --root ./store --snapshot {SECOND}" in run.calls
    # Ports of its own, so that servers which are running already don't matter.
    assert "serve --root ./store --port 48888" in run.calls
    assert "client_demo.py http://127.0.0.1:48888" in run.calls
    assert "configs/s3.yaml" not in run.calls
    server = int((tmp_path / "calls.server").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(server, 0)
    left = {path.name for path in tmp_path.iterdir()} - {"calls", "calls.server", *PROGRAMS}
    assert left == set()


def test_the_last_parts_pass(tmp_path: Path) -> None:
    run = Run(tmp_path, PHASE3)
    assert run.result.returncode == 0, run.result.stdout
    assert run.failed == []
    assert len(run.passed) == 9
    assert "ingest synthetic --seed 1 --entities 1000 --years 25" in run.calls
    assert "pytest -q tests/test_materialize.py" in run.calls
    assert {path.name for path in tmp_path.iterdir()} == {"calls", *PROGRAMS}


def test_it_stops_if_its_own_server_does_not_start(tmp_path: Path) -> None:
    run = Run(tmp_path, PHASE2, BROKEN="compose up")
    assert run.result.returncode == 1
    assert "no more space" in run.result.stdout
    assert ["docker compose up" in line for line in run.failed] == [True]
    assert run.lines[-1] == "1 failed"
    docker = [line for line in run.calls.splitlines() if line.startswith("docker")]
    projects = {line.split(" as ")[1] for line in docker}
    assert "pitstore" not in projects
    assert "" not in projects
    assert any("compose down" in line for line in docker)
    # Another server may be there, which must not be written to.
    assert "s3://" not in run.calls


@pytest.mark.parametrize("script", [PHASE1, PHASE2, PHASE3])
def test_a_missing_command_fails_and_the_rest_goes_on(tmp_path: Path, script: str) -> None:
    broken, last = {
        PHASE1: ("pitstore qa", "lookahead_trap_demo"),
        PHASE2: ("pitstore lineage", "docker compose down"),
        PHASE3: ("pitstore bench", "tests/test_materialize.py"),
    }[script]
    run = Run(tmp_path, script, BROKEN=broken)
    assert run.result.returncode == 1
    assert len(run.failed) == 1
    assert broken in run.failed[0]
    assert "No such command" in run.result.stdout
    # What it printed is kept, because the temporary folder isn't.
    (kept,) = [line.split()[-1] for line in run.lines if "all of it is in" in line]
    assert "No such command" in Path(kept).read_text()
    assert broken in Path(kept).read_text()
    assert last in run.passed[-1]


@pytest.mark.parametrize(
    ("script", "settings", "words"),
    [
        (PHASE1, {"BROKEN": "pitstore build"}, "pitstore build"),
        (PHASE1, {"VERDICT": "2 problems"}, "snapshot verify"),
        (PHASE1, {"BROKEN": "--out ../r2"}, "pitstore repro"),
        (PHASE1, {"BROKEN": "test_split_announced_after_asof"}, "test_split_announced_after_asof"),
        (PHASE2, {"BROKEN": "pitstore build"}, "pitstore build"),
        (PHASE2, {"ON_S3": FIRST}, "pitstore build --root s3://pitstore/store"),
        (PHASE2, {"ON_S3": ""}, "pitstore build --root s3://pitstore/store"),
        (PHASE2, {"VERDICT": "2 problems"}, "snapshot verify --root s3://pitstore/store"),
        (PHASE2, {"SERVED": FIRST}, "client_demo.py"),
        (PHASE2, {"BROKEN": "snapshot diff"}, "snapshot diff"),
        (PHASE3, {"BROKEN": "tests/test_materialize.py"}, "tests/test_materialize.py"),
        (PHASE3, {"STORED": "another answer"}, "cmp"),
        (PHASE3, {"AGAIN": "snapshot ab: calculated 3, already there 0"}, "calculated 0"),
    ],
)
def test_what_counts_as_a_failure(
    tmp_path: Path, script: str, settings: dict[str, str], words: str
) -> None:
    run = Run(tmp_path, script, **settings)
    assert run.result.returncode == 1
    assert any(words in line for line in run.failed), run.result.stdout


def test_live_steps_only_when_asked(tmp_path: Path) -> None:
    assert "ingest sec" not in Run(tmp_path, PHASE1).calls
    live = Run(tmp_path, PHASE1, "--live")
    assert "ingest sec --tickers AAPL,MSFT,JNJ" in live.calls
    assert "ingest boc" in live.calls
    assert len(live.passed) == 14


def test_raw_files_need_a_real_source(tmp_path: Path) -> None:
    assert "ingest boc" not in Run(tmp_path, PHASE2).calls
    live = Run(tmp_path, PHASE2, "--live")
    assert "ingest boc" in live.calls
    assert len(live.passed) == 15


@pytest.mark.parametrize("script", [PHASE1, PHASE2, PHASE3])
def test_unknown_options_are_refused(tmp_path: Path, script: str) -> None:
    run = Run(tmp_path, script, "--lvie")
    assert run.result.returncode == 2
    assert run.calls == ""
