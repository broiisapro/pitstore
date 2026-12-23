"""Measure how much memory the web API needs for longer and longer answers.

    uv run python scripts/measure_server_memory.py

It prints the table in docs/service.md. The server runs in a process of its own, with random
numbers in place of a store, so that only its own memory counts. Its limits are raised for the
longer answers. The memory is the most that the process has ever used, as the system says.
"""

import json
import resource
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

import numpy as np
import polars as pl

FIELDS = [f"field_{number:02}" for number in range(100)]
# The first is the longest answer that the usual limits allow.
ENTITIES = [10_000, 80_000, 320_000]


class RandomNumbers:
    """Answers like a `PitStore`. The universe's name says how many entities it has."""

    def __init__(self) -> None:
        self._random = np.random.default_rng(7)

    def resolve(self, snapshot: str | None = None) -> str:
        return "0" * 64

    def view(self, asof: datetime, snapshot: str) -> "RandomNumbers":
        return self

    def members(self, universe: str) -> list[str]:
        return [f"SYN{number:06}" for number in range(int(universe))]

    def features(self, *, entities: Sequence[str], fields: Sequence[str], **_: Any) -> pl.DataFrame:
        values = {name: self._random.random(len(entities)) for name in fields}
        return pl.DataFrame({"entity_id": entities, **values})


def run_server(port: int) -> None:
    import uvicorn

    from pitstore.service.server import Limits, create_app

    app = create_app(RandomNumbers(), Limits(entities=max(ENTITIES)))  # type: ignore[arg-type]

    @app.get("/peak")
    def peak() -> int:
        most = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return most if sys.platform == "darwin" else most * 1024  # Linux counts in KiB

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def ask(url: str, question: dict[str, Any] | None = None) -> tuple[int, bytes]:
    """How long the answer is, and how it starts. The rest isn't kept."""
    body = None if question is None else json.dumps(question).encode()
    request = Request(url, body, {"content-type": "application/json"})
    with urlopen(request, timeout=120) as answer:
        start = answer.read(100)
        length = len(start)
        while part := answer.read(1_000_000):
            length += len(part)
    return length, start


def main() -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    server = subprocess.Popen([sys.executable, __file__, "--serve", str(port)])
    try:
        while True:
            try:
                ask(f"{url}/peak")
                break
            except URLError:
                if server.poll() is not None:
                    sys.exit("the server didn't start")
                time.sleep(0.05)

        def peak() -> str:
            return f"{int(ask(f'{url}/peak')[1]) / 1e6:.0f} MB"

        print("| Answer | Memory of the server, at most |\n|---|---|")
        print(f"| none yet | {peak()} |")
        for entities in ENTITIES:
            question = {"universe": str(entities), "fields": FIELDS, "asof": "2018-06-29T22:00:00Z"}
            length, _ = ask(f"{url}/v1/features", question)
            print(f"| {length / 1e6:.0f} MB | {peak()} |")
    finally:
        server.terminate()
        server.wait()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        run_server(int(sys.argv[2]))
    else:
        main()
