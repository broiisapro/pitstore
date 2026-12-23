"""The workflow can't quietly stop checking something."""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"
WORKFLOWS = sorted(CI.parent.glob("*.yml"))


def jobs() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(CI.read_text())["jobs"]
    return loaded


def verdict(results: dict[str, str]) -> int:
    """Run the last job's own script against made-up results."""
    needs = json.dumps({name: {"result": r, "outputs": {}} for name, r in results.items()})
    (step,) = jobs()["required"]["steps"]
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={"NEEDS": needs, "PATH": os.environ["PATH"]},
        capture_output=True,
        check=False,
    ).returncode


def test_required_waits_for_every_other_job() -> None:
    every = jobs()
    required = every.pop("required")
    assert sorted(required["needs"]) == sorted(every)


def test_required_runs_whatever_happened_before() -> None:
    assert jobs()["required"]["if"] == "always()"


@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped"])
def test_required_fails_unless_every_job_succeeded(bad: str) -> None:
    good = dict.fromkeys(["lint", "types", "tests"], "success")
    assert verdict(good) == 0
    for name in good:
        assert verdict(good | {name: bad}) != 0
    assert verdict({}) != 0


def test_tests_run_on_three_kinds_of_machine() -> None:
    tests = jobs()["tests"]
    assert tests["strategy"]["matrix"]["os"] == ["ubuntu-24.04", "ubuntu-24.04-arm", "macos-latest"]
    assert tests["strategy"]["fail-fast"] is False


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_actions_are_pinned_by_commit(path: Path) -> None:
    used = re.findall(r"uses:\s*(\S+)", path.read_text())
    assert used
    assert [action for action in used if not re.search(r"@[0-9a-f]{40}$", action)] == []


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_workflows_only_read_by_default(path: Path) -> None:
    assert yaml.safe_load(path.read_text())["permissions"] == {"contents": "read"}


def test_every_test_of_a_server_runs_on_one() -> None:
    # Without a server they are skipped, and nothing turns red.
    (run,) = [step["run"] for step in jobs()["s3"]["steps"] if "pytest" in step.get("run", "")]
    ran = {path for word in run.split() if word.startswith("tests/") for path in ROOT.glob(word)}
    needed = re.compile(r"\b(PITSTORE_TEST_S3|needs_server|a_place)\b")
    others = set(ROOT.glob("tests/**/test_*.py")) - {Path(__file__)}
    tests = {path for path in others if needed.search(path.read_text())}
    assert len(tests) >= 3
    assert sorted(tests - ran) == []
