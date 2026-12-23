"""pitstore refuses to start under Rosetta, and only there."""

import ctypes
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from pitstore import rosetta

ROOT = Path(__file__).parents[2]


def has_translated_python() -> bool:
    """Apple's own Python holds code for both processors, so `arch` can start the Intel half."""
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return False
    # Without the developer tools, starting that Python would open a window.
    if subprocess.run(["xcode-select", "-p"], capture_output=True, check=False).returncode:
        return False
    command = ["arch", "-x86_64", "/usr/bin/python3", "-c", "import platform"]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not has_translated_python(), reason="needs Rosetta and Apple's Python")
def test_a_translated_python_is_refused() -> None:
    # That Python has none of the packages, so this also shows that nothing is loaded before.
    done = subprocess.run(
        ["arch", "-x86_64", "/usr/bin/python3", "-c", "import pitstore; print('went on')"],
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.stderr == rosetta.MESSAGE + "\n"
    assert done.stdout == ""
    assert done.returncode == 1


class FakeSystem:
    """Stands in for the C library. `answer` is None where the name isn't known."""

    def __init__(self, answer: int | None) -> None:
        self.answer = answer

    def sysctlbyname(self, name: bytes, value: Any, *_: Any) -> int:
        assert name == b"sysctl.proc_translated"
        if self.answer is None:
            return -1
        value._obj.value = self.answer
        return 0


@pytest.mark.parametrize(
    ("system", "machine", "answer", "refused"),
    [
        ("Darwin", "x86_64", 1, True),
        ("Darwin", "x86_64", None, False),  # a Mac with an Intel processor
        ("Darwin", "arm64", 0, False),
        ("Linux", "x86_64", None, False),
        ("Linux", "aarch64", None, False),
    ],
)
def test_only_rosetta_is_refused(
    monkeypatch: pytest.MonkeyPatch, system: str, machine: str, answer: int | None, refused: bool
) -> None:
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(ctypes, "CDLL", lambda _: FakeSystem(answer))
    if refused:
        with pytest.raises(SystemExit) as stopped:
            rosetta.refuse()
        assert stopped.value.code == rosetta.MESSAGE
    else:
        rosetta.refuse()


def test_a_python_without_ctypes_still_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setitem(sys.modules, "ctypes", None)
    rosetta.refuse()


@pytest.mark.parametrize("page", ["README.md", "docs/cli.md"])
def test_the_pages_name_the_same_way_out(page: str) -> None:
    text = (ROOT / page).read_text()
    assert "Rosetta" in text
    for line in rosetta.MESSAGE.splitlines():
        if line.startswith("  "):
            assert line.strip() in text
