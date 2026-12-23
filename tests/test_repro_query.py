"""A question in a file, answered from one snapshot, gives the same folder every time."""

import hashlib
import io
from datetime import UTC, date, datetime
from pathlib import Path

import polars as pl
import pytest

from pitstore.calendars import trading_calendar
from pitstore.errors import NaiveTime
from pitstore.registry import REGISTRY
from pitstore.repro import FolderInUse, InvalidQuery, Query, rounded, run, save
from pitstore.storage import DamagedStore, open_storage
from pitstore.store import PitStore
from pitstore.synthetic import generate
from tests.test_cli import a_data_file, pitstore

EXAMPLE = Path(__file__).parents[1] / "examples" / "momentum_query.yaml"
JUNE, JULY = datetime(2018, 6, 29, 23, tzinfo=UTC), datetime(2018, 7, 31, 23, tzinfo=UTC)
SMALL = Query(universe="synth_all", fields=("ret_21d", "close"), asof=(JUNE, JULY))
GOLDEN = "05cbca8b1a14af89b4a6714a4e927afeb1462c312a7ac748df392983cf75f600"
"""SHA-256 of every feature for 20 entities at three moments. It changes when the synthetic
data, a feature or the rounding changes, and never with the machine."""


def make_store(root: Path) -> str:
    storage = open_storage(str(root))
    storage.append("synthetic", generate(seed=7, entities=20, years=3))
    return storage.build()


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """A store that the tests only read from, and its snapshot."""
    root = tmp_path_factory.mktemp("repro") / "store"
    return root, make_store(root)


def tree(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def test_the_command_of_the_first_release(
    store: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, snapshot = store
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / EXAMPLE.name).write_bytes(EXAMPLE.read_bytes())
    (tmp_path / "store").symlink_to(root)
    monkeypatch.chdir(tmp_path)
    for out in ("r1", "r2"):
        command = (
            "pitstore repro --root ./store --snapshot S1 --query examples/momentum_query.yaml"
            f" --out /tmp/{out}"
        )
        result = pitstore(command.replace("S1", snapshot).replace("/tmp", str(tmp_path)))
        assert (result.exit_code, result.stderr) == (0, "")
    first = tree(tmp_path / "r1")
    assert first == tree(tmp_path / "r2")
    assert sorted(first) == ["query.yaml", "result.csv", "snapshot.txt"]
    assert first["snapshot.txt"].decode() == f"{snapshot}\n"


def test_another_folder_and_time_zone_give_the_same(
    store: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, snapshot = store
    here = run(str(root), snapshot, SMALL)
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    other = tmp_path / "somewhere else"
    assert make_store(other) == snapshot
    there = run(str(other), snapshot[:8], SMALL)
    assert here == there
    assert not any(str(tmp_path).encode() in content for content in there.values())


def test_every_feature_has_the_golden_hash(store: tuple[Path, str]) -> None:
    root, snapshot = store
    moments = (JUNE, JULY, datetime(2019, 12, 31, 23, tzinfo=UTC))
    query = Query(universe="synth_all", fields=tuple(sorted(REGISTRY.names())), asof=moments)
    result = run(str(root), snapshot, query)["result.csv"]
    assert result.count(b"\n") > 50
    assert hashlib.sha256(result).hexdigest() == GOLDEN


def test_the_result_is_what_the_store_answers(store: tuple[Path, str]) -> None:
    root, snapshot = store
    files = run(str(root), snapshot, SMALL)
    found = pl.read_csv(io.BytesIO(files["result.csv"]))
    assert found.columns == ["asof", "entity_id", "ret_21d", "close"]
    for moment, text in ((JUNE, "2018-06-29T23:00:00Z"), (JULY, "2018-07-31T23:00:00Z")):
        answer = PitStore(root).features(
            universe="synth_all", fields=["ret_21d", "close"], asof=moment, snapshot=snapshot
        )
        assert found.filter(pl.col("asof") == text).drop("asof").equals(rounded(answer))


def test_later_data_changes_nothing(tmp_path: Path) -> None:
    snapshot = make_store(tmp_path)
    before = run(str(tmp_path), snapshot, SMALL)
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", generate(seed=8, entities=20, years=3))
    assert storage.build() != snapshot
    assert run(str(tmp_path), snapshot, SMALL) == before


def test_refuses_a_damaged_snapshot(tmp_path: Path) -> None:
    snapshot = make_store(tmp_path / "store")
    path = a_data_file(tmp_path / "store")
    content = path.read_bytes()
    path.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
    with pytest.raises(DamagedStore, match=path.name):
        run(str(tmp_path / "store"), snapshot, SMALL)
    result = pitstore(
        f"pitstore repro --root {tmp_path}/store --snapshot {snapshot} --query {EXAMPLE}"
        f" --out {tmp_path}/out"
    )
    assert result.exit_code == 1
    assert not (tmp_path / "out").exists()


def test_never_mixes_with_other_files(tmp_path: Path) -> None:
    files = {"result.csv": b"new", "query.yaml": b"q"}
    save(files, tmp_path / "a" / "b")
    save(files | {"result.csv": b"newer"}, tmp_path / "a" / "b")
    assert tree(tmp_path / "a" / "b") == {"result.csv": b"newer", "query.yaml": b"q"}
    (tmp_path / "a" / "b" / "notes.txt").write_text("mine")
    with pytest.raises(FolderInUse, match=r"notes\.txt"):
        save(files, tmp_path / "a" / "b")
    assert tree(tmp_path / "a" / "b")["result.csv"] == b"newer"


def test_writes_again_after_finder_looked_into_the_folder(
    store: tuple[Path, str], tmp_path: Path
) -> None:
    root, snapshot = store
    command = (
        f"pitstore repro --root {root} --snapshot {snapshot} --query {EXAMPLE}"
        f" --out {tmp_path}/run1"
    )
    assert pitstore(command).exit_code == 0
    first = tree(tmp_path / "run1")
    (tmp_path / "run1" / ".DS_Store").write_bytes(b"Finder's")
    (tmp_path / "run1" / "result.csv").write_bytes(b"old")
    result = pitstore(command)
    assert (result.exit_code, result.stderr) == (0, "")
    assert tree(tmp_path / "run1") == first | {".DS_Store": b"Finder's"}
    (tmp_path / "run1" / ".hidden").write_bytes(b"mine")
    result = pitstore(command)
    assert result.exit_code == 2
    assert ".hidden" in result.stderr


@pytest.mark.parametrize("out", ["taken", "taken/run1"])
def test_out_must_be_a_folder(store: tuple[Path, str], tmp_path: Path, out: str) -> None:
    root, snapshot = store
    (tmp_path / "taken").write_text("mine")
    result = pitstore(
        f"pitstore repro --root {root} --snapshot {snapshot} --query {EXAMPLE}"
        f" --out {tmp_path}/{out}"
    )
    assert (result.exit_code, result.stdout) == (2, "")
    assert f"{tmp_path}/taken is a file, and results need a folder" in result.stderr
    assert (tmp_path / "taken").read_text() == "mine"


# Reading a query


def read(tmp_path: Path, text: str) -> Query:
    path = tmp_path / "query.yaml"
    path.write_text(text)
    return Query.load(path)


def test_reads_every_key(tmp_path: Path) -> None:
    text = """
        entities: [SYN000002, SYN000001, SYN000002]
        fields: [close, ret_21d]
        asof: [2018-07-31T19:00:00-04:00, "2018-06-29T23:00:00Z"]
        lookback: 30
    """
    assert read(tmp_path, text) == Query(
        entities=("SYN000001", "SYN000002"), fields=("close", "ret_21d"),
        asof=(JUNE, JULY), lookback=30,
    )  # fmt: skip


def test_one_moment_needs_no_list(tmp_path: Path) -> None:
    text = "universe: synth_all\nfields: [close]\nasof: 2018-06-29T23:00:00Z\n"
    assert read(tmp_path, text) == Query(universe="synth_all", fields=("close",), asof=(JUNE,))


def test_what_is_written_reads_the_same(tmp_path: Path) -> None:
    moment = datetime(2018, 6, 29, 23, 0, 0, 5, tzinfo=UTC)
    queries = [
        Query.load(EXAMPLE),
        Query(entities=("NO", "ON"), fields=("close",), asof=(moment,), lookback=0),
    ]
    for query in queries:
        assert read(tmp_path, query.to_yaml()) == query


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("universe: a\nfields: [close]\nasof: 2018-06-29T23:00:00Z\nasOf: 1", "asOf"),
        ("fields: [close]\nasof: 2018-06-29T23:00:00Z", "either universe or entities"),
        ("universe: a\nentities: [B]\nfields: [close]\nasof: 2018-06-29T23:00:00Z", "either"),
        ("universe: a\nasof: 2018-06-29T23:00:00Z", "fields"),
        ("universe: a\nfields: close\nasof: 2018-06-29T23:00:00Z", "fields must be a list"),
        ("universe: a\nfields: []\nasof: 2018-06-29T23:00:00Z", "fields must be a list"),
        ("universe: a\nfields: [close]", "asof"),
        ("universe: a\nfields: [close]\nasof: []", "asof"),
        ("universe: a\nfields: [close]\nasof: 2018-06-29", "asof"),
        ("universe: a\nfields: [close]\nasof: soon", "asof"),
        ("universe: a\nfields: [close]\nasof: 2018-13-29T23:00:00Z", "month"),
        ("entities: [ON]\nfields: [close]\nasof: 2018-06-29T23:00:00Z", "quotes"),
        ("universe: a\nfields: [close]\nasof: 2018-06-29T23:00:00Z\nlookback: -1", "lookback"),
        ("universe: a\nfields: [close]\nasof: 2018-06-29T23:00:00Z\nlookback: yes", "lookback"),
        ("just text", "names and values"),
        ("", "names and values"),
        ("universe: [", "can't be read"),
    ],
)
def test_refuses_what_it_does_not_understand(tmp_path: Path, text: str, words: str) -> None:
    with pytest.raises(InvalidQuery, match=words):
        read(tmp_path, text)


def test_a_moment_needs_a_time_zone(tmp_path: Path) -> None:
    with pytest.raises(NaiveTime):
        read(tmp_path, "universe: a\nfields: [close]\nasof: 2018-06-29T23:00:00")


def test_the_example_asks_on_the_last_session_of_each_month() -> None:
    query = Query.load(EXAMPLE)
    calendar = trading_calendar("XNYS")
    ends = [date(2018, month, 1) for month in range(2, 13)] + [date(2019, 1, 1)]
    wanted = [calendar.between(date(2018, 1, 1), end)[-1] for end in ends]
    wanted = [
        day if day < end else calendar.back(day, 1) for day, end in zip(wanted, ends, strict=True)
    ]
    assert [moment.date() for moment in query.asof] == wanted


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (("--query q.yaml", "--query none.yaml"), "none.yaml"),
        (("--query q.yaml", "--query bad.yaml"), "asOf"),
        (("--snapshot 00000000", ""), "--snapshot"),
        (("", ""), "no snapshot '00000000'"),
    ],
)
def test_wrong_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: tuple[str, str], words: str
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("q.yaml").write_bytes(EXAMPLE.read_bytes())
    Path("bad.yaml").write_text("asOf: 1")
    command = "pitstore repro --root ./store --snapshot 00000000 --query q.yaml --out out"
    result = pitstore(command.replace(*change))
    assert (result.exit_code, result.stdout) == (2, "")
    assert words in result.stderr
    assert not Path("out").exists()
