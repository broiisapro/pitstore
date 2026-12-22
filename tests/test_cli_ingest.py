"""`pitstore ingest` with real sources, on recorded and invented answers. No network."""

import json
import os
from pathlib import Path

import httpx
import pytest

from pitstore.storage import open_storage
from tests.test_cli import pitstore
from tests.test_ingest_sec import RECORDINGS, Sec
from tests.test_ingest_tiingo import MADE_UP

RATES = (Path(__file__).parent / "fixtures" / "boc" / "FXUSDCAD.json").read_bytes()
AGENT = "Made Up made-up@example.com"
KEY = "madeupkey123"
NAMES = ("SEC_USER_AGENT", "TIINGO_API_KEY")
# Two companies without recordings answer with the figures of two others.
STAND_INS = {"0000789019": "0001594805", "0000200406": "0001000275"}


class Internet:
    """Everything the three sources ask for, and what they sent along."""

    def __init__(self) -> None:
        self.sec = Sec()
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "www.bankofcanada.ca":
            return httpx.Response(200, content=RATES)
        if request.url.host == "api.tiingo.com":
            return httpx.Response(200, content=MADE_UP)
        for company, other in STAND_INS.items():
            if f"CIK{company}" in request.url.path:
                document = json.loads((RECORDINGS / f"companyfacts/CIK{other}.json").read_bytes())
                return httpx.Response(200, json=document | {"cik": int(company)})
        return self.sec(request)


@pytest.fixture(autouse=True)
def internet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Internet:
    monkeypatch.chdir(tmp_path)
    for name in NAMES:  # set first, so that whatever a test leaves behind is undone
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr("pitstore.ingest.sec.PER_SECOND", 1000)
    fake = Internet()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: fake(request))
    return fake


def settings_of(ingest_id: str) -> dict[str, str]:
    found = json.loads(Path("store/ingests", f"{ingest_id}.json").read_text())["settings"]
    assert isinstance(found, dict)
    return found


def test_the_commands_of_the_first_release_for_real_data() -> None:
    Path(".env").write_text(f"# who is asking\nSEC_USER_AGENT={AGENT}\nTIINGO_API_KEY=\n")
    commands = (
        "pitstore ingest sec --tickers AAPL,MSFT,JNJ --root ./store",
        "pitstore ingest boc --root ./store",
        "pitstore build --root ./store",
        "pitstore qa --root ./store",
    )
    results = [pitstore(command) for command in commands]
    assert [result.exit_code for result in results] == [0] * 4, results[-1].output
    sec, boc = (result.stdout.strip() for result in results[:2])
    assert sec.startswith("000001-sec-")
    assert boc.startswith("000002-boc-")
    assert settings_of(sec) == {"tickers": "AAPL,MSFT,JNJ"}
    assert settings_of(boc) == {}
    assert "facts/fundamental/book_equity" in results[3].stdout
    assert "facts/fx/fx_usdcad" in results[3].stdout


def test_says_what_was_left_out() -> None:
    os.environ["SEC_USER_AGENT"] = AGENT
    sec = pitstore("pitstore ingest sec --tickers AAPL,JNJ --root ./store")
    assert "left out: " in sec.stderr
    assert "not in US dollars" in sec.stderr
    boc = pitstore("pitstore ingest boc --root ./store")
    assert "days without a rate" in boc.stderr
    assert len(sec.stdout.splitlines()) == len(boc.stdout.splitlines()) == 1


def test_tiingo_with_every_option(internet: Internet, tmp_path: Path) -> None:
    Path(".env").write_text(f'export TIINGO_API_KEY="{KEY}"\n')
    result = pitstore(
        "pitstore ingest tiingo --tickers AAPL --start 2024-03-06 --end 2024-03-11"
        " --cache ./answers --root ./store"
    )
    assert result.exit_code == 0, result.stderr
    assert internet.requests[0].headers["Authorization"] == f"Token {KEY}"
    # The folder is a path of this machine, so it isn't kept.
    assert settings_of(result.stdout.strip()) == {
        "tickers": "AAPL", "start": "2024-03-06", "end": "2024-03-11",
    }  # fmt: skip
    assert list((tmp_path / "answers").rglob("AAPL.json"))


def test_the_list_of_large_companies(tmp_path: Path) -> None:
    os.environ["TIINGO_API_KEY"] = KEY
    companies = "\n".join(
        f'  - {{ticker: {ticker}, cik: "000000000{n}", name: "{ticker}"}}'
        for n, ticker in enumerate(["AAA", "BBB"])
    )
    Path("list.yaml").write_text(
        f"name: us_large\nmembers_from: 2011-02-03\ncompanies:\n{companies}\n"
    )
    result = pitstore(
        "pitstore ingest tiingo --universe list.yaml --start 2024-03-06 --end 2024-03-11"
        " --root ./store"
    )
    assert result.exit_code == 0, result.stderr
    assert "list.yaml" not in str(settings_of(result.stdout.strip()))
    pitstore("pitstore build --root ./store")
    report = pitstore("pitstore qa --root ./store")
    assert report.exit_code == 0
    (caveat,) = (line for line in report.stdout.splitlines() if line.startswith("caveat: us_large"))
    assert "survivorship bias" in caveat
    # What is true of the list that was used, and nothing about the one that comes with pitstore.
    assert "since 2011-02-03" in caveat
    assert "2026" not in caveat


def test_a_variable_that_is_set_wins_over_the_file(internet: Internet) -> None:
    os.environ["TIINGO_API_KEY"] = KEY
    Path(".env").write_text("TIINGO_API_KEY=otherkey\nHOME=/nowhere\nPITSTORE=1\n")
    home = os.environ.get("HOME")
    result = pitstore(
        "pitstore ingest tiingo --tickers AAPL --start 2024-03-06 --end 2024-03-11 --root ./store"
    )
    assert result.exit_code == 0, result.stderr
    assert internet.requests[0].headers["Authorization"] == f"Token {KEY}"
    assert os.environ.get("HOME") == home
    assert "PITSTORE" not in os.environ


@pytest.mark.parametrize(
    ("line", "value"),
    [
        (f"SEC_USER_AGENT={AGENT}", AGENT),
        (f"  SEC_USER_AGENT = '{AGENT}'  ", AGENT),
        (f'export SEC_USER_AGENT="{AGENT}"', AGENT),
        (f"SEC_USER_AGENT={AGENT}  # my address", AGENT),
        ("SEC_USER_AGENT=", None),
        (f"#SEC_USER_AGENT={AGENT}", None),
        (f"MY_SEC_USER_AGENT={AGENT}", None),
        ("SEC_USER_AGENT", None),
    ],
)
def test_ways_to_write_the_file(internet: Internet, line: str, value: str | None) -> None:
    Path(".env").write_text(f"\ufeff{line}\r\n", encoding="utf-8")
    result = pitstore("pitstore ingest sec --tickers AAPL --root ./store")
    if value is None:
        assert result.exit_code == 2
        assert "SEC_USER_AGENT" in result.stderr
        assert internet.requests == []
    else:
        assert result.exit_code == 0, result.stderr
        assert internet.requests[0].headers["User-Agent"] == value


def test_a_value_is_never_shown_or_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "notakey!"
    Path(".env").write_text(f"TIINGO_API_KEY={secret}\nSEC_USER_AGENT={secret}\n")
    for source in ("tiingo", "sec"):
        result = pitstore(f"pitstore ingest {source} --tickers AAPL --root ./store")
        assert result.exit_code == 2
        assert secret not in result.output
    monkeypatch.setenv("SEC_USER_AGENT", AGENT)
    result = pitstore("pitstore ingest sec --tickers AAPL --root ./store")
    assert result.exit_code == 0
    assert AGENT not in result.output
    stored = [path.read_bytes() for path in Path("store").rglob("*") if path.is_file()]
    assert stored
    assert not any(AGENT.encode() in content for content in stored)


@pytest.mark.parametrize(
    ("command", "words"),
    [
        ("pitstore ingest boc --start 4.3.2024", "must look like 2024-03-04"),
        ("pitstore ingest sec --tickers ,", "must look like AAPL,MSFT"),
        ("pitstore ingest sec --tickers NOPE", "NOPE"),
        ("pitstore ingest sec --tickers AAPL", "SEC_USER_AGENT"),
        ("pitstore ingest tiingo --tickers AAPL", "TIINGO_API_KEY"),
        ("pitstore ingest yahoo", "yahoo"),
    ],
)
def test_mistakes(command: str, words: str) -> None:
    result = pitstore(f"{command} --root ./store")
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr
    assert not Path("store").exists()


def test_a_source_that_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = httpx.Response(404)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *_: refusal)
    result = pitstore("pitstore ingest boc --root ./store")
    assert (result.exit_code, result.stdout) == (1, "")
    assert "404" in result.stderr
    assert open_storage("store").ingests() == []
