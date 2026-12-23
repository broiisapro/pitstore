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
# It needs Docker. Both servers it starts get free ports of their own, so servers that are
# running already aren't touched.
source "$(dirname "$0")/check_common.sh"

export COMPOSE_PROJECT_NAME="pitstore-check-$$"
export PITSTORE_S3_PORT=0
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

lineage="uv run pitstore lineage --root ./store --snapshot $id --query examples/momentum_query.yaml"
check "$lineage >../lineage && grep 'mkt_cap: close' ../lineage && grep '000001-synthetic-' ../lineage && grep '000002-synthetic-' ../lineage"
if [ "$live" = yes ]; then
    printf 'entities: [USDCAD]\nfields: [fx_usdcad]\nasof: 2018-06-29T23:00:00Z\n' >"$work/rate.yaml"
    check "uv run pitstore ingest boc --start 2018-06-01 --end 2018-06-29 --root ./rates && uv run pitstore build --root ./rates && uv run pitstore lineage --root ./rates --query ../rate.yaml | grep raw/"
fi

port=$(uv run python -c "import socket; s = socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1])")
uv run pitstore serve --root ./store --port "$port" >"$work/server" 2>&1 &
server=$!
# The demo prints the snapshot it was answered from.
check "curl -s -o ../answer --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:$port/; uv run python examples/client_demo.py http://127.0.0.1:$port | grep -x 'Snapshot $id' || { cat ../server; exit 1; }"
kill "$server" 2>/dev/null
wait "$server" 2>/dev/null
server=

# The same data on S3, in one build that reads everything, has to give the same id. Without
# a server of its own the script ends here, because it could write to somebody else's.
check "docker compose up -d --wait s3" || finish
printf 'endpoint: http://%s\nregion: us-east-1\n' "$(docker compose port s3 8333)" >"$work/s3.yaml"
s3="--root s3://pitstore/store --config ../s3.yaml"
check "uv run pitstore ingest synthetic --seed 7 --entities 200 --years 15 $s3 && uv run pitstore ingest synthetic --seed 8 --entities 20 --years 15 $s3"
check "test \"\$(uv run pitstore build $s3)\" = $id"
check "uv run pitstore snapshot verify $s3 | grep -qx verified"
check "docker compose down"
finish
