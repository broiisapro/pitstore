"""Every output in the README is what the command above it really prints."""

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[2]
README = (ROOT / "README.md").read_text()
BLOCK = r"((?:(?!```).)*)```"
SHOWN = re.compile(rf"```(bash|python)\n{BLOCK}\n+```text\n{BLOCK}", re.DOTALL)


def test_every_output_comes_from_the_command_above_it(tmp_path: Path) -> None:
    (tmp_path / "examples").symlink_to(ROOT / "examples")
    programs = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    shown = SHOWN.findall(README)
    assert len(shown) == README.count("```text\n") >= 4
    for language, source, output in shown:
        code = source.replace("uv run ", "")
        done = subprocess.run(
            ["bash", "-ec", code] if language == "bash" else [sys.executable, "-c", code],
            cwd=tmp_path,
            env=os.environ | {"PATH": programs},
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, (source, done.stderr)
        assert done.stdout.strip("\n") == output.strip("\n"), source


def test_the_snapshots_compared_in_the_command_page_can_be_made(tmp_path: Path) -> None:
    page = (ROOT / "docs" / "cli.md").read_text()
    blocks = re.findall(r"```bash\n(.*?)```", page, re.DOTALL)
    (compare,) = [block for block in blocks if "snapshot diff" in block]
    programs = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    done = subprocess.run(
        ["bash", "-ec", (blocks[0] + compare).replace("uv run ", "")],
        cwd=tmp_path,
        env=os.environ | {"PATH": programs},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "63 files added, 0 removed" in done.stdout


def test_speeds_are_the_measured_ones() -> None:
    measured = (ROOT / "docs" / "queries.md").read_text().split("## Speed\n", 1)[1]
    speeds = README.split("## Speed\n", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in speeds.splitlines() if line.startswith("|")]
    assert len(rows) >= 11  # two tables
    for row in rows:
        assert row in measured
    blocks = [b for b in re.findall(r"```bash\n(.*?)```", speeds, re.DOTALL) if "bench" in b]
    assert len(blocks) == 2
    for block in blocks:
        assert block in measured
