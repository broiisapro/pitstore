"""Which features use which, and whose code hash changes with what."""

import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from types import FrameType
from typing import Any

import pytest

from pitstore.calendars import trading_calendar
from pitstore.errors import InvalidFeature, PitstoreError, UndeclaredInput, UnknownField
from pitstore.features import evaluate, panel
from pitstore.features.code import CodeError, Sources, code_hash, covered_code
from pitstore.features.formulas import formula
from pitstore.features.graph import FeatureCycle, graph, in_order, sort_graph
from pitstore.registry import REGISTRY
from tests.test_features import view
from tests.test_features_shared import ENTITIES, CountingView, market

NAMES = REGISTRY.names()
RETURNS = {"ret_1d", "ret_21d", "ret_252d_skip21"}
ADJUSTED = RETURNS | {"close_adj", "vol_63d"}
VALUED = {"mkt_cap", "book_to_market", "earnings_yield"}
PRICED = ADJUSTED | VALUED | {"dollar_volume_21d"}


# The graph


def test_the_graph_comes_from_the_declared_inputs() -> None:
    uses = {name: used for name, used in graph().items() if used}
    assert uses == {"book_to_market": ("mkt_cap",), "earnings_yield": ("mkt_cap",)}
    assert list(graph()) == NAMES
    # What a feature reads through another one is among its inputs too.
    assert set(REGISTRY.get("book_to_market").inputs) == {
        "book_equity", "close", "shares_outstanding", "split",
    }  # fmt: skip


def test_inputs_keep_the_order_they_were_declared_in() -> None:
    assert REGISTRY.get("ret_1d").inputs == ("close", "split", "dividend")
    market_cap = ("close", "shares_outstanding", "split")
    assert REGISTRY.get("mkt_cap").inputs == market_cap
    assert REGISTRY.get("book_to_market").inputs == (*market_cap, "book_equity")
    assert REGISTRY.get("earnings_yield").inputs == (*market_cap, "net_income_fy")


def test_the_order_is_fixed_and_puts_what_is_used_first() -> None:
    whole = in_order()
    assert sorted(whole) == NAMES
    for name, used in graph().items():
        assert all(whole.index(one) < whole.index(name) for one in used)
    assert in_order(["earnings_yield", "book_to_market"]) == in_order(
        ["book_to_market", "earnings_yield"]
    )
    # What they use comes along.
    assert in_order(["earnings_yield"]) == ["mkt_cap", "earnings_yield"]
    with pytest.raises(UnknownField, match="ret_22d"):
        in_order(["ret_22d"])


def test_sorting_any_graph() -> None:
    # Among those that are ready, the first in the alphabet goes first.
    diamond = {"d": ("b", "c"), "c": ("a",), "b": ("a",), "a": (), "aa": ()}
    assert sort_graph(diamond) == ["a", "aa", "b", "c", "d"]
    assert sort_graph(dict(reversed(diamond.items()))) == ["a", "aa", "b", "c", "d"]
    assert sort_graph({}) == []


@pytest.mark.parametrize(
    ("circle", "named"),
    [
        ({"a": ("a",)}, "a -> a"),
        ({"a": ("b",), "b": ("c",), "c": ("a",), "z": ("a",), "free": ()}, "a -> b -> c -> a"),
    ],
)
def test_cycles_are_refused(circle: Mapping[str, tuple[str, ...]], named: str) -> None:
    with pytest.raises(FeatureCycle, match=named):
        sort_graph(circle)
    assert issubclass(FeatureCycle, PitstoreError)


def test_a_feature_can_only_use_one_that_exists() -> None:
    # So no cycle can be registered: the second of the two isn't there yet.
    with pytest.raises(UnknownField, match="not_yet"):
        formula("too_early", ("close", "not_yet"))(lambda shared: shared.raw("close"))
    assert "too_early" not in panel.FORMULAS
    assert "too_early" not in REGISTRY.names()


def test_past_values_can_only_come_from_a_feature_that_has_them() -> None:
    # The share count is today's, so yesterday's market value would be made with hindsight.
    with pytest.raises(InvalidFeature, match="past values of mkt_cap"):
        formula("growth", ("mkt_cap",), back=1)(lambda shared: shared.feature("mkt_cap"))
    assert "growth" not in panel.FORMULAS


def test_a_used_feature_is_worked_out_once_and_must_be_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asof, rows = market()
    calls: list[str] = []
    honest = panel.FORMULAS["mkt_cap"]

    def counting(shared: panel.Panel) -> panel.Matrix:
        calls.append("mkt_cap")
        return honest.function(shared)

    monkeypatch.setitem(panel.FORMULAS, "mkt_cap", honest._replace(function=counting))
    seen = CountingView(view(asof, *rows))
    evaluate(sorted(VALUED), seen, ENTITIES)
    assert calls == ["mkt_cap"]
    nosy = panel.Formula("nosy", ("close",), 0, lambda shared: shared.feature("mkt_cap"))
    reads = panel.recent(seen, ENTITIES, [nosy, honest])
    with pytest.raises(UndeclaredInput, match="nosy reads mkt_cap undeclared"):
        nosy.function(reads.panel(nosy))


def test_a_feature_of_a_feature_reads_far_enough_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 1-session return 5 sessions ago needs closes from 6 sessions ago."""
    asof, rows = market()

    def earlier(shared: panel.Panel) -> panel.Matrix:
        returns = shared.feature("ret_1d")
        return returns[:, : returns.shape[1] - 5]

    made = panel.Formula("earlier", ("ret_1d",), 5, earlier)
    reads = panel.recent(view(asof, *rows), ENTITIES, [made])
    values = panel.newest_values(made, reads, ["AAA"])["value"].item()
    # Closes are 50 + n % 7 for n from 0 to 259: 254 % 7 = 2 and 253 % 7 = 1.
    assert values == pytest.approx(52 / 51 - 1)


# The code hash


def edited(module: str, old: str, new: str) -> Sources:
    """The code as it would be with one change. Nothing is written or imported."""
    real = Sources()
    text = real.read(module) or ""
    assert text.count(old) == 1, f"{old!r} should be in {module} once"
    return Sources(lambda name: text.replace(old, new) if name == module else real.read(name))


BEFORE = {name: code_hash(name) for name in NAMES}
F, C = "pitstore.features.", "pitstore.corpactions.adjust"


@pytest.mark.parametrize(
    ("module", "old", "new", "wanted"),
    [
        # A feature, and those that use it.
        (
            F + "prices",
            "return _change(panel.close_adj, 0, 21)",
            "return _change(panel.close_adj, 1, 21)",
            {"ret_21d"},
        ),
        (F + "prices", "_ADJUSTED, back=63", "_ADJUSTED, back=64", {"vol_63d"}),
        (F + "fundamentals", "caps > 0", "caps > 1", VALUED),
        (
            F + "fundamentals",
            '"net_income_fy") / panel',
            '"net_income_fy") * panel',
            {"earnings_yield"},
        ),
        # Helpers and constants beside them.
        (F + "prices", "after / np.where", "after * np.where", RETURNS | {"vol_63d"}),
        (F + "prices", "total += term if", "total -= term if", {"vol_63d", "dollar_volume_21d"}),
        (F + "prices", "_SESSIONS_IN_A_YEAR = 252", "_SESSIONS_IN_A_YEAR = 250", {"vol_63d"}),
        (F + "fundamentals", "numbers.reshape(-1, 1)", "numbers.reshape(1, -1)", VALUED),
        (F + "rates", '_PAIR = "USDCAD"', '_PAIR = "CADUSD"', {"fx_usdcad"}),
        # What they share.
        (F + "panel", 'pl.col("kind") == "split"', 'pl.col("kind") != "split"', VALUED),
        (
            F + "panel",
            'self._matrix(adjusted["close_adj"])',
            'self._matrix(adjusted["close"])',
            ADJUSTED,
        ),
        (F + "panel", "value.is_finite()", "value.is_not_nan()", set(NAMES)),
        (
            F + "evaluation",
            "values = one(view, wanted)",
            "values = one(view, entities)",
            set(NAMES),
        ),
        # Other packages.
        (C, "(kept > 0)", "(kept > 1)", ADJUSTED),
        (C, '.is_between("first", "last")', '.is_between("last", "first")', PRICED),
        (
            "pitstore.calendars",
            "self._position(session) - n",
            "self._position(session) + n",
            PRICED,
        ),
        # Code that no feature uses at one moment.
        ("pitstore.calendars", "opens, closes = ", "closes, opens = ", set()),
        (C, "pl.when(base > 0)", "pl.when(base > 1)", set()),
        (F + "rates", "calendar.first, end)", "calendar.last, end)", set()),
        # Words that don't run.
        (F + "prices", "Raw on purpose", "Not adjusted on purpose", set()),
        (C, "# A dividend is per share", "# Every dividend is per share", set()),
    ],
)
def test_a_change_reaches_every_feature_that_uses_it_and_no_other(
    module: str, old: str, new: str, wanted: set[str]
) -> None:
    changed = edited(module, old, new)
    after = {name: code_hash(name, changed) for name in NAMES}
    assert {name for name in NAMES if after[name] != BEFORE[name]} == wanted


def test_hashes_are_whole_and_all_different() -> None:
    assert all(len(one) == 64 and set(one) <= set("0123456789abcdef") for one in BEFORE.values())
    assert len(set(BEFORE.values())) == len(NAMES)
    assert {name: code_hash(name, Sources()) for name in NAMES} == BEFORE
    with pytest.raises(UnknownField, match="ret_22d"):
        code_hash("ret_22d")


@contextmanager
def recording(ran: set[str]) -> Iterator[None]:
    """Notes every function of the covered modules that runs, as module:function."""

    def note(frame: FrameType, event: str, _: Any) -> None:
        module = frame.f_globals.get("__name__", "")
        if event == "call" and covered(module):
            ran.add(f"{module}:{frame.f_code.co_qualname.split('.<locals>')[0]}")

    def covered(module: str) -> bool:
        folders = ("pitstore.features.", "pitstore.corpactions.")
        return module.startswith(folders) or module == "pitstore.calendars"

    before = sys.getprofile()
    sys.setprofile(note)
    try:
        yield
    finally:
        sys.setprofile(before)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("ask", [lambda name, *rest: evaluate([name], *rest),
                                 lambda name, *rest: REGISTRY.get(name)(*rest)],
                         ids=["evaluate", "alone"])  # fmt: skip
def test_no_code_that_runs_is_left_out(name: str, ask: Callable[..., Any]) -> None:
    """The hash finds code by reading it. This finds it by running it."""
    asof, rows = market()
    seen = view(asof, *rows)
    trading_calendar.cache_clear()  # or making the calendar wouldn't be seen
    ran: set[str] = set()
    with recording(ran):
        ask(name, seen, ENTITIES)
    assert len(ran) > 2
    assert ran <= covered_code(name)


def sources(**modules: str) -> Sources:
    """Made-up modules inside `pitstore.features`."""
    texts = {F + name: text for name, text in modules.items()}
    return Sources(texts.get)


def reached(where: Sources, module: str, name: str) -> set[str]:
    return {one.removeprefix(F) for one in where.reach(F + module, name)}


def test_following_names_through_imports_methods_and_constants() -> None:
    made = sources(
        a="from pitstore.features import b\n"
        "from pitstore.features.b import Tool as Renamed, LIMIT\n"
        "def start(x):\n    return Renamed(x).used + LIMIT\n"
        "def whole():\n    return b.free()\n"
        "def unused():\n    return 0\n",
        b="LIMIT: int = 3\nOTHER = 4\n"
        "class Tool:\n"
        "    size = OTHER\n"
        "    def __init__(self, x):\n        self.x = x\n"
        "    @property\n    def used(self):\n        return self._helper()\n"
        "    def _helper(self):\n        return inside()\n"
        "    def unused(self):\n        return never()\n"
        "def inside():\n    from pitstore.features.c import late\n    return late\n"
        "def never():\n    return 1\n"
        "def free():\n    return 2\n",
        c="late = 5\nlater = 6\n",
    )
    tool = {"b:Tool", "b:Tool.__init__", "b:Tool.used", "b:Tool._helper", "b:OTHER"}
    assert reached(made, "a", "start") == {"a:start", "b:LIMIT", "b:inside", "c:late"} | tool
    assert reached(made, "a", "whole") == {"a:whole", "b:free"}


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("TABLE = {}\nTABLE['x'] = 1\ndef start():\n    return TABLE\n", "line 2"),
        ("def start(x):\n    return getattr(x, 'name')\n", "getattr"),
        ("from pitstore.features.b import *\ndef start():\n    return 1\n", "line 1"),
        ("if True:\n    def start():\n        return 1\n", "line 1"),
        ("def start():\n    return 1\ndef start():\n    return 2\n", "start"),
    ],
)
def test_code_that_cannot_be_followed_is_refused(text: str, why: str) -> None:
    """Better an error than a hash that misses something."""
    with pytest.raises(CodeError, match=why):
        sources(a=text, b="").reach(F + "a", "start")


def test_a_feature_from_another_package_counts_with_its_whole_file() -> None:
    texts = {
        "mine": "from pitstore.features.a import helper\nX = 1\nprint(X)\n"
        "def mine():\n    helper()\n"
    }
    texts[F + "a"] = "def helper():\n    return 1\ndef other():\n    return 2\n"
    where = Sources(texts.get)
    assert set(where.reach("mine", "mine")) == {"mine:*", F + "a:helper"}
