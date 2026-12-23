#!/usr/bin/env bash
# Runs everything the first release promises, in a fresh clone in a temporary folder.
# Prints PASS or FAIL for each command and exits 1 if any failed.
#
#   scripts/check_phase1.sh [--live] [--from <path or URL>]
#
#   --live   also fetch real data from the SEC and the Bank of Canada. The SEC wants to
#            know who is asking: put SEC_USER_AGENT in the .env of this project first.
#   --from   what to clone. By default the last commit of the project this script is in.
source "$(dirname "$0")/check_common.sh"

clone_and_sync
check "cp .env.example .env"
check "uv run ruff check . && uv run mypy pitstore"
check "uv run pytest -q"

# The classic mistakes must each have a test, not only a green run.
classic="tests/test_asof.py::test_restatement_after_asof_not_visible"
classic="$classic tests/test_asof.py::test_property_no_known_at_after_asof"
classic="$classic tests/test_corpactions.py::test_split_announced_after_asof_does_not_adjust_history"
classic="$classic tests/test_corpactions.py::test_dividend_adjustment_factor_matches_hand_calc"
classic="$classic tests/test_universe.py::test_delisted_entity_present_before_delisting"
classic="$classic tests/test_features.py::test_ret_21d_counts_trading_sessions_not_days"
classic="$classic tests/test_snapshot.py::test_modified_file_fails_verify"
check "uv run pytest -q $classic"

check "uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 --root ./store"
check "uv run pitstore build --root ./store"
id=$(snapshot_id)
check "uv run pitstore snapshot verify --root ./store --id $id | grep -qx verified"
check "uv run pitstore query --root ./store --snapshot $id --universe synth_all --fields close_adj,ret_21d,book_to_market --asof 2018-06-29T22:00:00Z --out ../q1.parquet"
repro="uv run pitstore repro --root ./store --snapshot $id --query examples/momentum_query.yaml --out"
check "$repro ../r1 && $repro ../r2 && diff -r ../r1 ../r2"

if [ "$live" = yes ]; then
    if [ -f "$project/.env" ]; then cp "$project/.env" .env; fi
    check "uv run pitstore ingest sec --tickers AAPL,MSFT,JNJ --root ./store && uv run pitstore ingest boc --root ./store && uv run pitstore build --root ./store"
fi

check "uv run pitstore qa --root ./store"
check "uv run python examples/lookahead_trap_demo.py"
finish
