"""Refuses a Python that Rosetta translates, before Polars is loaded.

On a Mac with Apple silicon, a Python built for Intel runs under Rosetta. There Polars can lose
memory that it still uses: parts of a finished table turn into zeros or nulls, and an answer
comes out wrong without an error. A Mac with an Intel processor has no Rosetta.
"""

import platform
import sys

MESSAGE = """\
error: this Python is built for Intel and runs under Rosetta, where Polars can lose data \
without an error, so pitstore doesn't start.
Use a Python built for Apple silicon. In a clone of pitstore:
  uv venv --clear --python cpython-3.12-macos-aarch64-none
  uv sync --frozen"""


def is_translated() -> bool:
    """Whether Rosetta translates this program."""
    if sys.platform != "darwin" or platform.machine() != "x86_64":
        return False
    try:
        import ctypes  # some builds of Python don't have it

        answer = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(answer))
        # An Intel Mac doesn't know this name. The call fails there and the answer stays 0.
        ctypes.CDLL(None).sysctlbyname(
            b"sysctl.proc_translated", ctypes.byref(answer), ctypes.byref(size), None, 0
        )
    except (ImportError, OSError, AttributeError):
        return False
    return answer.value == 1


def refuse() -> None:
    """Print what to do and exit with 1 if Rosetta translates this program."""
    if is_translated():
        # Not an ImportError: a program that catches one would go on without knowing.
        raise SystemExit(MESSAGE)
