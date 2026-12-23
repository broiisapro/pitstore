#!/usr/bin/env bash
# Runs what came last, in a fresh clone in a temporary folder: questions on a large store,
# and features that are stored instead of calculated each time. scripts/check_phase1.sh and
# scripts/check_phase2.sh cover the rest.
# Prints PASS or FAIL for each command and exits 1 if any failed. It doesn't judge the
# speed, which depends on the machine and on what else is running.
#
#   scripts/check_phase3.sh [--from <path or URL>]
#
#   --from   what to clone. By default the last commit of the project this script is in.
#
# It needs about 7 GB of memory.
source "$(dirname "$0")/check_common.sh"

clone_and_sync
check "uv run pitstore ingest synthetic --seed 1 --entities 1000 --years 25 --root ./big && uv run pitstore build --root ./big"
check "uv run pitstore bench --root ./big | grep '^| Question'"

# The same question before and after its features are stored has to give the same file.
fields="ret_252d_skip21,vol_63d,book_to_market"
query="uv run pitstore query --root ./big --universe synth_all --fields $fields --asof 2019-06-28T23:00:00Z --out"
materialize="uv run pitstore materialize --root ./big --fields $fields --asof 2019-06-28T23:00:00Z"
check "$query ../calculated.parquet"
check "$materialize | grep 'calculated 3, already there 0'"
check "$materialize | grep 'calculated 0, already there 3'"
check "$query ../stored.parquet && cmp ../calculated.parquet ../stored.parquet"

# Stored values must not outlive the code or the data they came from.
check "uv run pytest -q tests/test_materialize.py"
finish
