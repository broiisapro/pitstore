#!/usr/bin/env bash
# Runs what the second release adds, in a fresh clone in a temporary folder: a store on S3,
# lineage, the web API, and builds that only read what's new. scripts/check_phase1.sh
# covers the rest.
# Prints PASS or FAIL for each command and exits 1 if any failed.
#
#   scripts/check_phase2.sh [--live] [--from <path or URL>]
#
#   --live   also fetch rates from the Bank of Canada. Made-up data has no raw files, so
#            only this shows that lineage lists them.
#   --from   what to clone. By default the last commit of the project this script is in.
#
# It needs Docker, and the ports 8333 and 8808 have to be free.
source "$(dirname "$0")/check_common.sh"

# A name of its own, so that it never stops a server that somebody else started.
export COMPOSE_PROJECT_NAME="pitstore-check-$$"
# They only open the server of compose.yaml.
export AWS_ACCESS_KEY_ID=local-test-only AWS_SECRET_ACCESS_KEY=local-test-only
unset AWS_SESSION_TOKEN AWS_PROFILE

server=
clean_up() {
    if [ -n "$server" ]; then kill "$server" 2>/dev/null; fi
    docker compose down >/dev/null 2>&1
}

clone_and_sync

# Two builds in a folder. The second one only reads what came after the first.
check "uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 --root ./store"
check "uv run pitstore build --root ./store"
first=$(snapshot_id)
check "uv run pitstore ingest synthetic --seed 8 --entities 20 --years 15 --root ./store"
check "uv run pitstore build --root ./store"
id=$(snapshot_id)
check "uv run pitstore snapshot diff --root ./store $first $id | grep -q 'files added, 0 removed'"

# The same data on S3, in one build that reads everything, has to give the same id.
s3="--root s3://pitstore/store --config configs/s3.yaml"
if check "docker compose up -d --wait s3"; then
    check "uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 $s3 && uv run pitstore ingest synthetic --seed 8 --entities 20 --years 15 $s3"
    check "test \"\$(uv run pitstore build $s3)\" = $id"
    check "uv run pitstore snapshot verify $s3 | grep -qx verified"
else
    # If the port is taken, these would write into a store on somebody else's server.
    echo "SKIP  everything on S3, because its server didn't start"
fi

lineage="uv run pitstore lineage --root ./store --snapshot $id --query examples/momentum_query.yaml"
check "$lineage >../lineage && grep 'mkt_cap: close' ../lineage && grep '000001-synthetic-' ../lineage && grep '000002-synthetic-' ../lineage"
if [ "$live" = yes ]; then
    printf 'entities: [USDCAD]\nfields: [fx_usdcad]\nasof: 2018-06-29T23:00:00Z\n' >"$work/rate.yaml"
    check "uv run pitstore ingest boc --start 2018-06-01 --end 2018-06-29 --root ./rates && uv run pitstore build --root ./rates && uv run pitstore lineage --root ./rates --query ../rate.yaml | grep raw/"
fi

uv run pitstore serve --root ./store >"$work/server" 2>&1 &
server=$!
# The demo prints the snapshot it was answered from, so another server can't pass for this one.
check "curl -s -o ../answer --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:8808/; uv run python examples/client_demo.py | grep -x 'Snapshot $id' || { cat ../server; exit 1; }"
kill "$server" 2>/dev/null
wait "$server" 2>/dev/null
server=

check "docker compose down"
finish
