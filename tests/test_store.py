"""`PitStore` over real files, with answers worked out by hand."""

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from pitstore.errors import NaiveTime, NotAList, SnapshotNotFound, UnknownField
from pitstore.features import NoHistory, evaluate, materialize
from pitstore.features.code import reading_hash
from pitstore.model import FIELDS
from pitstore.policies import to_utc
from pitstore.query import SnapshotView
from pitstore.registry import REGISTRY
from pitstore.repro import Query, run
from pitstore.storage import open_storage
from pitstore.store import PitStore
from pitstore.synthetic import generate
from tests.test_cli import pitstore
from tests.test_storage_s3 import BACKENDS, CONFIG, a_place, needs_server

ASOF = "2018-06-29T22:00:00Z"


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("store")
    storage = open_storage(str(folder))
    storage.append("synthetic", generate(7, 20, 3))
    storage.build()
    return folder


@pytest.fixture(scope="module")
def pit(root: Path) -> PitStore:
    return PitStore(root)


def value(frame: pl.DataFrame, column: str) -> float | None:
    [found] = frame[column].to_list()
    return found


# The numbers below were copied from the generated rows and worked out on paper. They are
# not output of the code they test.


def test_by_hand_a_split_nobody_knew_about_yet(pit: PitStore) -> None:
    # SYN000009 closes at 350.25 on 19 December 2018 and at 311.42 on 3 January. It splits
    # 3-for-1 on 4 January, closing at 103.08; this is announced on 31 December at 13:30 UTC.
    # It pays no dividends.
    def closes(asof: str) -> dict[date, float | None]:
        frame = pit.history("SYN000009", "close_adj", "2018-12-19", "2019-01-04", asof)
        return dict(frame.select("day", "value").iter_rows())

    december, january, ex_date = date(2018, 12, 19), date(2019, 1, 3), date(2019, 1, 4)
    assert closes("2018-12-20T01:00:00Z") == {december: 350.25}
    # Announced, but the shares haven't split yet, so prices are still per old share.
    announced = closes("2019-01-03T23:00:00Z")
    assert (announced[december], announced[january]) == (350.25, 311.42)
    after = closes("2019-01-04T23:00:00Z")
    assert after[december] == pytest.approx(116.75)
    assert after[january] == pytest.approx(103.80666667)
    assert after[ex_date] == 103.08
    # One old share at 311.42 became three at 103.08, together 309.24: a loss of 0.7%.
    day = pit.features(entities=["SYN000009"], fields=["ret_1d"], asof="2019-01-04T23:00:00Z")
    assert value(day, "ret_1d") == pytest.approx(309.24 / 311.42 - 1)


def test_by_hand_a_restated_income(pit: PitStore) -> None:
    # SYN000010 reported 82,554,871 for 2018 and restates it to 72,647,287 on 29 July 2019 at
    # 20:28 UTC. That day's close isn't known until 22:00, so both answers use 193.61 of
    # 26 July and 281,586,858 shares: a market value of 54,518,031,577.38.
    def answer(asof: str) -> pl.DataFrame:
        return pit.features(
            entities=["SYN000010"], fields=["net_income_fy", "earnings_yield"], asof=asof
        )

    before, after = answer("2019-07-29T20:27:59Z"), answer("2019-07-29T20:28:00Z")
    assert value(before, "net_income_fy") == 82_554_871
    assert value(after, "net_income_fy") == 72_647_287
    assert value(before, "earnings_yield") == pytest.approx(82_554_871 / 54_518_031_577.38)
    assert value(after, "earnings_yield") == pytest.approx(72_647_287 / 54_518_031_577.38)


def test_by_hand_a_delisting(pit: PitStore) -> None:
    # SYN000003 trades for the last time on 31 December 2018, at 69.89, after 70.29 on the
    # 28th. It leaves the universe on 1 January, which in New York begins at 05:00 UTC.
    def answer(asof: str) -> dict[str, tuple[float | None, ...]]:
        frame = pit.features(universe="synth_all", fields=["close", "ret_1d"], asof=asof)
        return {name: tuple(values) for name, *values in frame.iter_rows()}

    last_day = answer("2019-01-01T04:59:59Z")
    assert len(last_day) == 20
    assert last_day["SYN000003"] == (69.89, pytest.approx(69.89 / 70.29 - 1))
    gone = answer("2019-01-01T05:00:00Z")
    assert sorted(gone) == sorted(set(last_day) - {"SYN000003"})


def test_a_cross_section_mixes_stored_fields_and_features(pit: PitStore) -> None:
    fields = ["volume", "close_adj", "ret_21d", "book_to_market", "close", "fx_usdcad"]
    frame = pit.features(universe="synth_all", fields=fields, asof=ASOF, snapshot=pit.resolve()[:8])
    assert frame.columns == ["entity_id", *fields]
    assert frame["entity_id"].to_list() == pit.view(ASOF).members("synth_all")
    assert frame["close_adj"].to_list() == frame["close"].to_list()
    assert frame["fx_usdcad"].n_unique() == 1
    assert all(count == 0 for count in frame.null_count().row(0))


def test_every_name_can_be_asked_for(pit: PitStore) -> None:
    names = sorted({*FIELDS, *REGISTRY.names()})
    frame = pit.features(entities=["SYN000001"], fields=names, asof=ASOF)
    assert frame.columns == ["entity_id", *names]
    assert frame.height == 1


def test_one_row_per_different_entity_even_if_nothing_is_known(pit: PitStore) -> None:
    fields = ["close", "ret_1d", "close"]
    frame = pit.features(entities=["ZZZ", "SYN000002", "ZZZ"], fields=fields, asof=ASOF)
    assert frame.columns == ["entity_id", "close", "ret_1d"]
    assert frame["entity_id"].to_list() == ["SYN000002", "ZZZ"]
    assert frame.row(1) == ("ZZZ", None, None)
    before_everything = pit.features(
        universe="synth_all", fields=["close", "ret_1d"], asof="2010-01-01T00:00:00Z"
    )
    assert before_everything.is_empty()
    assert dict(before_everything.schema) == {
        "entity_id": pl.String(),
        "close": pl.Float64(),
        "ret_1d": pl.Float64(),
    }


def test_lookback_makes_old_values_null_also_inside_features(pit: PitStore) -> None:
    # The last close of SYN000003 is of 31 December 2018, ten days before 10 January.
    fields = ["close", "ret_1d", "mkt_cap"]

    def answer(lookback: int | None) -> tuple[float | None, ...]:
        frame = pit.features(
            entities=["SYN000003"], fields=fields, asof="2019-01-10T23:00:00Z", lookback=lookback
        )
        return frame.select(fields).row(0)

    assert answer(None)[0] == 69.89
    assert None not in answer(None)
    assert answer(200) == answer(None)
    # The share count is older than the price: only the market value needs it.
    close, daily, value_of_all = answer(10)
    assert (close, daily) == answer(None)[:2]
    assert value_of_all is None
    assert answer(9) == (None, None, None)
    with pytest.raises(ValueError, match="lookback"):
        answer(-1)


def test_history_of_a_stored_field_and_of_a_series(pit: PitStore) -> None:
    start, end = date(2018, 12, 27), date(2019, 1, 3)
    raw = pit.history("SYN000009", "close", start, end, "2019-01-02T23:00:00Z")
    assert raw.columns == ["entity_id", "day", "value"]
    assert raw["day"].to_list() == [
        date(2018, 12, 27),
        date(2018, 12, 28),
        date(2018, 12, 31),
        date(2019, 1, 2),
    ]
    assert raw["value"].to_list() == [332.48, 333.28, 317.28, 316.42]
    index = pit.history("SYN000009", "tr_index", start, end, "2019-01-02T23:00:00Z")
    assert index.schema == raw.schema
    assert index["value"].to_list() == pytest.approx([v / 332.48 for v in raw["value"]])


def test_an_older_snapshot_keeps_its_answer(tmp_path: Path) -> None:
    storage = open_storage(str(tmp_path))
    rows = generate(7, 2, 2)
    storage.append("synthetic", rows.slice(0, rows.num_rows // 2))
    first = storage.build()
    storage.append("synthetic", rows.slice(rows.num_rows // 2))
    second = storage.build()
    pit = PitStore(tmp_path)
    assert pit.resolve() == second

    def answer(snapshot: str | None) -> pl.DataFrame:
        return pit.features(
            entities=["SYN000001", "SYN000002"],
            fields=["close", "volume"],
            asof="2019-12-31T23:00:00Z",
            snapshot=snapshot,
        )

    assert answer(None).equals(answer(second))
    assert not answer(first).equals(answer(second))
    assert pit.view(ASOF, first).snapshot_id == first


def test_a_new_snapshot_is_noticed_by_an_open_store(tmp_path: Path) -> None:
    storage = open_storage(str(tmp_path))
    rows = generate(7, 1, 2)
    late = pc.greater(rows["valid_from"], date(2019, 6, 28))
    storage.append("synthetic", rows.filter(pc.invert(late)))
    storage.build()
    pit = PitStore(tmp_path)

    def last_day() -> date:
        frame = pit.history(
            "SYN000001", "close", "2019-01-01", "2019-12-31", "2019-12-31T23:00:00Z"
        )
        return frame["day"].to_list()[-1]

    assert last_day() == date(2019, 6, 28)
    storage.append("synthetic", rows.filter(late))
    storage.build()
    assert last_day() == date(2019, 12, 31)


def test_features_that_ask_the_same_get_one_answer_each(
    pit: PitStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, ...]] = []
    latest = SnapshotView.latest

    def counting(self: SnapshotView, entities: Any, fields: Any, **options: Any) -> pl.DataFrame:
        asked.append(tuple(fields))
        return latest(self, entities, fields, **options)

    monkeypatch.setattr(SnapshotView, "latest", counting)
    pit.features(entities=["SYN000001"], fields=["ret_1d", "ret_21d", "vol_63d"], asof=ASOF)
    assert asked.count(("close",)) == 1
    pit.features(entities=["SYN000001"], fields=["ret_1d"], asof=ASOF)
    assert asked.count(("close",)) == 2  # nothing is remembered from one call to the next


def test_settings_reach_the_storage(tmp_path: Path) -> None:
    settings = tmp_path / "s3.yaml"
    settings.write_text("endpoint: http://127.0.0.1:1\nbucket: mine\n")
    with pytest.raises(ValueError, match="may only name an endpoint and a region"):
        PitStore("s3://bucket/store", config=settings)
    with pytest.raises(ValueError, match="settings for S3"):
        PitStore(tmp_path, config=settings)


@needs_server
def test_answers_from_s3_are_those_from_a_folder(tmp_path: Path) -> None:
    fields = [*FIELDS, *REGISTRY.names()]
    with a_place("s3", tmp_path) as place:
        answers = []
        for root, config in ((str(place), CONFIG), (str(tmp_path), None)):
            storage = open_storage(root, config)
            storage.append("synthetic", generate(7, 20, 3))
            storage.build()
            pit = PitStore(root, config=config)
            cross_section = pit.features(universe="synth_all", fields=fields, asof=ASOF)
            series = pit.history("SYN000009", "close_adj", "2018-01-02", "2018-06-29", ASOF)
            answers.append((pit.resolve(), cross_section.rows(), series.rows()))
    on_s3, in_folder = answers
    assert len(in_folder[1]) > 10
    assert on_s3 == in_folder


def test_stored_features_give_the_same_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", generate(7, 12, 3))
    storage.build()
    pit = PitStore(tmp_path)
    names = REGISTRY.names()
    questions: list[dict[str, Any]] = [
        {"universe": "synth_all", "fields": names},
        {"entities": ["SYN000009", "SYN000002", "NOBODY"], "fields": ["ret_21d", *FIELDS]},
        {"universe": "synth_all", "fields": ["vol_63d", "close", "vol_63d"]},
    ]
    calculated = [pit.features(**question, asof=ASOF) for question in questions]
    materialize.materialize(storage, names, [ASOF])
    about: set[str] = set()

    def noting(wanted: Any, view: Any, entities: Any) -> pl.DataFrame:
        about.update(entities if wanted else [])
        return evaluate(wanted, view, entities)

    monkeypatch.setattr(materialize, "evaluate", noting)
    for question, expected in zip(questions, calculated, strict=True):
        found = pit.features(**question, asof=ASOF)
        assert found.schema == expected.schema
        assert repr(found.rows()) == repr(expected.rows())
    assert about == {"NOBODY"}  # the only one the snapshot has no value for


@pytest.mark.parametrize("backend", BACKENDS)
def test_without_stored_features_the_code_is_not_read(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hashing the code takes longer than many answers. Only the key of a stored value needs it."""
    hashed: list[str] = []

    def noting() -> str:
        hashed.append("once")
        return reading_hash()

    monkeypatch.setattr(materialize, "reading_hash", noting)
    ask: dict[str, Any] = {"entities": ["SYN000001"], "fields": ["ret_21d", "close"], "asof": ASOF}
    with a_place(backend, tmp_path) as place:
        config = CONFIG if backend == "s3" else None
        storage = open_storage(str(place), config)
        storage.append("synthetic", generate(7, 2, 2))
        snapshot = storage.build()
        pit = PitStore(str(place), config=config)
        [right] = pit.features(**ask)["ret_21d"]
        assert right is not None
        assert hashed == []
        # Someone else stores a value while this program is running.
        planted = pa.table({"entity_id": ["SYN000001", "SYN000002"], "value": [99.0, 99.0]})
        key = materialize.derived_key("ret_21d", snapshot, to_utc(ASOF))
        storage.put_derived("ret_21d", key, planted)
        hashed.clear()
        assert pit.features(**ask)["ret_21d"].to_list() == [99.0]
        assert hashed == ["once"]


def test_who_uses_a_stored_feature_and_who_does_not(tmp_path: Path) -> None:
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", generate(7, 2, 2))
    snapshot = storage.build()
    pit = PitStore(tmp_path)
    moment = to_utc(ASOF)
    ask: dict[str, Any] = {"entities": ["SYN000001"], "fields": ["ret_21d"]}
    [right] = pit.features(**ask, asof=ASOF)["ret_21d"]
    planted = pa.table({"entity_id": ["SYN000001", "SYN000002"], "value": [99.0, 99.0]})
    key = materialize.derived_key("ret_21d", snapshot, moment)
    storage.put_derived("ret_21d", key, planted)

    assert pit.features(**ask, asof=ASOF)["ret_21d"].to_list() == [99.0]
    # With a lookback the answer is another one, and a repeatable run checks the calculation.
    assert pit.features(**ask, asof=ASOF, lookback=30)["ret_21d"].to_list() == [right]
    files = run(str(tmp_path), snapshot, Query(**ask, asof=(moment,)))
    assert f",{right:.10g}" in files["result.csv"].decode()


@needs_server
def test_commands_say_the_same_on_s3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    question = "universe: synth_all\nfields: [ret_21d]\nasof: 2018-06-29T22:00:00Z\n"
    config = Path(__file__).parents[1] / (CONFIG or "")
    with a_place("s3", tmp_path) as place:
        monkeypatch.chdir(tmp_path)
        Path("query.yaml").write_text(question)
        places = {"s3": f"--root {place} --config {config}", "folder": "--root ./store"}

        def same(command: str) -> str:
            on_s3, in_folder = (
                pitstore(f"{command.replace('OUT', name)} {where}")
                for name, where in places.items()
            )
            assert (on_s3.exit_code, on_s3.stdout) == (0, in_folder.stdout), on_s3.stderr
            return on_s3.stdout.strip()

        assert same("pitstore ingest synthetic --seed 7 --entities 2 --years 2")
        built = same("pitstore build")
        assert same("pitstore snapshot list")
        assert same("pitstore snapshot show")
        assert same("pitstore snapshot verify") == "verified"
        assert same(f"pitstore snapshot diff {built}")
        assert same("pitstore qa")
        assert same("pitstore lineage --query query.yaml")
        assert "calculated 1" in same(f"pitstore materialize --fields ret_21d --asof {ASOF}")
        ask = f"--universe synth_all --fields close_adj,ret_21d --asof {ASOF}"
        assert same(f"pitstore query {ask}")
        same(f"pitstore repro --snapshot {built} --query query.yaml --out OUT")
        for name in ("result.csv", "query.yaml", "snapshot.txt"):
            assert Path("s3", name).read_bytes() == Path("folder", name).read_bytes()


def test_mistakes_are_named(pit: PitStore, tmp_path: Path) -> None:
    def ask(**changes: object) -> pl.DataFrame:
        question = {"entities": ["SYN000001"], "fields": ["close"], "asof": ASOF, **changes}
        return pit.features(**question)  # type: ignore[arg-type]

    with pytest.raises(UnknownField, match=r"'clsoe'.*close"):
        ask(fields=["close", "clsoe"])
    with pytest.raises(UnknownField, match="synth_all"):
        ask(fields=["synth_all"])
    with pytest.raises(UnknownField, match="tr_index is only a series"):
        ask(fields=["tr_index"])
    with pytest.raises(UnknownField, match="everyone"):
        ask(entities=None, universe="everyone")
    for wrong in ({"entities": None}, {"universe": "synth_all"}):
        with pytest.raises(ValueError, match="either a universe or entities"):
            ask(**wrong)
    for name in ("entities", "fields"):
        with pytest.raises(NotAList):
            ask(**{name: "close"})
    for asof in ("2018-06-29T22:00:00", datetime(2018, 6, 29)):  # noqa: DTZ001
        with pytest.raises(NaiveTime):
            ask(asof=asof)
    with pytest.raises(SnapshotNotFound):
        ask(snapshot="0" * 64)
    with pytest.raises(SnapshotNotFound):
        PitStore(tmp_path).resolve()
    with pytest.raises(UnknownField, match="'clsoe'"):
        pit.history("SYN000001", "clsoe", "2018-01-01", "2018-02-01", ASOF)
    with pytest.raises(NoHistory):
        pit.history("SYN000001", "mkt_cap", "2018-01-01", "2018-02-01", ASOF)
    with pytest.raises(ValueError, match="days, not moments"):
        pit.history("SYN000001", "close", datetime(2018, 1, 1, tzinfo=UTC), "2018-02-01", ASOF)


def test_the_number_of_threads_changes_nothing(tmp_path: Path) -> None:
    # Enough rows for DuckDB to split the work: about 300,000 prices in five files.
    storage = open_storage(str(tmp_path))
    storage.append("synthetic", generate(7, 120, 5))
    storage.build()
    answers = []
    for threads in (1, 8):
        pit = PitStore(tmp_path, threads=threads)
        view = pit.view(ASOF)
        everyone = view.members("synth_all")
        answers.append(
            [
                pit.features(universe="synth_all", fields=[*FIELDS, *REGISTRY.names()], asof=ASOF),
                view.latest(everyone, list(FIELDS)),
                view.history(everyone, list(FIELDS), date(2010, 1, 1), date(2019, 12, 31)),
                view.actions(everyone),
                pl.DataFrame({"member": everyone}),
            ]
        )
    assert answers[0][2].height > 200_000
    for one, eight in zip(*answers, strict=True):
        assert one.schema == eight.schema
        assert one.equals(eight)
        for name in one.select(pl.col(pl.Float64)).columns:
            # The last bit of a sum counts too.
            assert one[name].reinterpret(signed=True).equals(eight[name].reinterpret(signed=True))
