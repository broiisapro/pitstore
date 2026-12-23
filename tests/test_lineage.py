"""What an answer depended on, and nothing else."""

import tempfile
from collections import Counter
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pitstore.errors import UnknownField
from pitstore.model import SCHEMA
from pitstore.query.lineage import Lineage, RawFile, UsedFeature, UsedIngest, lineage, used_ingests
from pitstore.repro import Query
from pitstore.storage import open_storage
from pitstore.store import cross_section
from pitstore.synthetic import generate
from pitstore.testing import ENTITIES, questions
from tests.test_asof import Q1, Q2, SmallSnapshot, at, row


def ask(asof: datetime, *fields: str, **changes: Any) -> Query:
    question: dict[str, Any] = {"entities": ("AAA",), **changes}
    return Query(fields=fields, asof=(asof,), **question)


def numbers(asof: datetime, fields: tuple[str, ...], *rows: dict[str, Any], **changes: Any) -> Any:
    """The numbers of the ingests that were used."""
    with tempfile.TemporaryDirectory() as folder:
        snapshot = SmallSnapshot(Path(folder), pa.Table.from_pylist(list(rows), SCHEMA))
        used = used_ingests(snapshot, snapshot.snapshot_id, ask(asof, *fields, **changes))
    return [int(ingest_id[:6]) for ingest_id in used]


def test_three_ingests_and_one_of_them_irrelevant(tmp_path: Path) -> None:
    storage = open_storage(str(tmp_path))
    market = generate(7, 3, 2)
    of_first = pc.equal(market["entity_id"], "SYN000001")
    prices = pc.is_in(market["field"], pa.array(["close", "volume"]))

    def append(keep: Any, **files: bytes) -> str:
        return storage.append(
            "synthetic", market.filter(keep), files, {"part": ",".join(sorted(files))}
        )

    price_ingest = append(pc.and_(of_first, prices), prices=b"p", notes=b"n")
    append(pc.and_(pc.invert(of_first), prices), others=b"o")  # other companies
    rest_ingest = append(pc.invert(prices), reports=b"r")
    snapshot = storage.build()

    question = Query(
        fields=("mkt_cap", "volume", "ret_21d"),
        asof=(datetime(2019, 6, 28, 22, tzinfo=UTC),),
        entities=("SYN000001",),
    )
    found = lineage(storage, snapshot[:8], question)
    assert found.snapshot_id == snapshot
    assert found.fields == ("volume",)
    assert [(used.name, used.inputs) for used in found.features] == [
        ("mkt_cap", ("close", "shares_outstanding", "split")),
        ("ret_21d", ("close", "split", "dividend")),
    ]
    assert [used.ingest_id for used in found.ingests] == [price_ingest, rest_ingest]
    first, second = found.ingests
    assert first.source == "synthetic"
    assert first.settings == {"part": "notes,prices"}
    assert [file.path for file in first.raw] == [
        f"raw/{price_ingest}/notes",
        f"raw/{price_ingest}/prices",
    ]
    for file in (*first.raw, *second.raw):
        assert sha256((tmp_path / file.path).read_bytes()).hexdigest() == file.sha256
    assert [file.path for file in second.raw] == [f"raw/{rest_ingest}/reports"]


def test_as_text() -> None:
    first = UsedIngest("000001-sec-aaaaaaaa", "sec", {}, (RawFile("raw/1/b.json", "0b"),))
    second = UsedIngest("000003-synthetic-bbbbbbbb", "synthetic", {"years": "2", "seed": "7"}, ())
    features = (UsedFeature("ret_1d", ("close", "split")), UsedFeature("mkt_cap", ("close",)))
    assert Lineage("abc", ("volume", "close"), features, (first, second)).lines() == [
        "snapshot abc",
        "",
        "features and what they read:",
        "  mkt_cap: close",
        "  ret_1d: close, split",
        "",
        "stored fields:",
        "  close",
        "  volume",
        "",
        "ingests and their raw files:",
        "  000001-sec-aaaaaaaa",
        "    raw/1/b.json 0b",
        "  000003-synthetic-bbbbbbbb (seed=7, years=2)",
    ]
    assert Lineage("abc", (), (), ()).lines()[-2:] == ["ingests and their raw files:", "  none"]


def test_only_the_newest_known_version_counts() -> None:
    rows = [
        row(Q1, at(5, 1), 1.0, ingest=1),
        row(Q1, at(6, 1), 2.0, ingest=2),
        row(Q1, at(9, 1), 3.0, ingest=3),
        row(Q2, at(8, 1), 4.0, ingest=4),
    ]
    fields = ("book_equity",)
    assert numbers(at(5, 2), fields, *rows) == [1]
    assert numbers(at(6, 2), fields, *rows) == [2]
    assert numbers(at(10, 1), fields, *rows) == [4]
    assert numbers(at(4, 1), fields, *rows) == []


def test_every_moment_of_the_question_counts(tmp_path: Path) -> None:
    rows = [row(Q1, at(5, 1), 1.0, ingest=1), row(Q1, at(6, 1), 2.0, ingest=2)]
    snapshot = SmallSnapshot(tmp_path, pa.Table.from_pylist(rows, SCHEMA))
    question = Query(fields=("book_equity",), asof=(at(5, 2), at(6, 2)), entities=("AAA",))
    assert len(used_ingests(snapshot, snapshot.snapshot_id, question)) == 2


def test_a_withdrawal_and_a_leaving_were_used() -> None:
    withdrawn = [row(Q1, at(5, 1), 1.0, ingest=1), row(Q1, at(6, 1), None, ingest=2)]
    assert numbers(at(7, 1), ("book_equity",), *withdrawn) == [2]

    def member(known: datetime, end: date | None, ingest: int, start: date = Q1) -> dict[str, Any]:
        return row(start, known, 1.0, field="synth_all", valid_to=end, ingest=ingest)

    left = [
        member(at(1, 2), None, 1),
        member(at(3, 1), Q2, 2),
        member(at(3, 1), None, 3, start=date(2018, 12, 1)),  # comes back much later
    ]
    everyone: dict[str, Any] = {"entities": None, "universe": "synth_all"}
    assert numbers(at(2, 1), ("close",), *left, **everyone) == [1]
    assert numbers(at(5, 1), ("close",), *left, **everyone) == [2]


def test_a_return_used_both_prices_and_the_split_between_them() -> None:
    thursday, friday = date(2018, 6, 28), date(2018, 6, 29)
    rows = [
        row(date(2018, 6, 27), at(6, 27, 22), 9.0, field="close", ingest=1),  # not needed
        row(thursday, at(6, 28, 22), 10.0, field="close", ingest=2),
        row(friday, at(6, 29, 22), 5.0, field="close", ingest=3),
        row(friday, at(6, 1), 3.0, field="split", ingest=4),
    ]
    assert numbers(at(6, 30), ("close",), *rows) == [3]
    assert numbers(at(6, 30), ("ret_1d",), *rows) == [2, 3, 4]
    corrected = row(friday, at(6, 20), 2.0, field="split", ingest=5)
    assert numbers(at(6, 30), ("ret_1d",), *rows, corrected) == [2, 3, 5]
    called_off = row(friday, at(6, 25), None, field="split", ingest=6)
    assert numbers(at(6, 30), ("ret_1d",), *rows, corrected, called_off) == [2, 3, 6]


def test_a_value_too_old_for_the_lookback_was_not_used() -> None:
    rows = [row(Q1, at(5, 1), 1.0, ingest=1), row(Q2, at(5, 1), 2.0, ingest=2, entity="BBB")]
    both: dict[str, Any] = {"entities": ("AAA", "BBB")}
    assert numbers(at(5, 2), ("book_equity",), *rows, **both) == [1, 2]
    assert numbers(at(5, 2), ("book_equity",), *rows, **both, lookback=60) == [2]


def test_mistakes_are_refused(tmp_path: Path) -> None:
    snapshot = SmallSnapshot(tmp_path, SCHEMA.empty_table())
    with pytest.raises(UnknownField):
        used_ingests(snapshot, snapshot.snapshot_id, ask(at(5, 1), "clsoe"))
    question = ask(at(5, 1), "close", entities=None, universe="everyone")
    with pytest.raises(UnknownField):
        used_ingests(snapshot, snapshot.snapshot_id, question)


def test_the_answer_is_the_same_without_every_other_ingest() -> None:
    seen: Counter[str] = Counter()
    names = ("close", "book_equity", "split", "dividend", "close_adj", "ret_1d")
    some_fields = st.lists(st.sampled_from(names), min_size=2, unique=True).map(tuple)
    # An empty store has no ingest to take away, and a small question seldom needs them all.
    not_empty = questions().filter(lambda question: question[0].num_rows > 0)
    fields = st.one_of(st.just(names), some_fields)
    everyone = {"entities": ENTITIES}
    whose = st.sampled_from(
        [{"universe": "synth_all"}, {"entities": ENTITIES[:2]}, everyone, everyone]
    )
    lookbacks = st.one_of(st.none(), st.integers(0, 40))

    @settings(max_examples=250, deadline=None)
    @given(not_empty, fields, whose, lookbacks)
    def compare(
        question: tuple[pa.Table, datetime],
        fields: tuple[str, ...],
        whose: dict[str, Any],
        lookback: int | None,
    ) -> None:
        rows, asof = question
        query = Query(fields=fields, asof=(asof,), lookback=lookback, **whose)

        def answer(snapshot: SmallSnapshot) -> list[Any]:
            view = snapshot.view(asof)
            return cross_section(view, fields, lookback=lookback, **whose).rows()

        with tempfile.TemporaryDirectory() as all_of_it, tempfile.TemporaryDirectory() as part:
            whole = SmallSnapshot(Path(all_of_it), rows)
            used = used_ingests(whole, whole.snapshot_id, query)
            kept = rows.filter(pc.is_in(rows["ingest_id"], pa.array(used, pa.string())))
            assert answer(SmallSnapshot(Path(part), kept)) == answer(whole)
        everything = len(pc.unique(rows["ingest_id"]))
        seen["none"] += not used
        seen["some"] += 0 < len(used) < everything
        seen["all"] += 0 < len(used) == everything

    compare()
    assert min(seen["none"], seen["some"], seen["all"]) >= 10, seen
