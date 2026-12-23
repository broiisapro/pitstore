# shellcheck shell=bash disable=SC2034  # what looks unused is for the scripts that source it
# The part that the check scripts share. They source it, and it isn't run by itself.
#
# It reads the options --live and --from, makes a temporary folder $work that is removed at
# the end, and defines `check`, `clone_and_sync`, `snapshot_id` and `finish`.
set -u

project=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
from=$project
live=no
while [ $# -gt 0 ]; do
    case $1 in
        --live) live=yes ;;
        --from)
            from=${2:?--from needs a path or URL}
            shift
            ;;
        *)
            echo "unknown option: $1" >&2
            exit 2
            ;;
    esac
    shift
done

work=$(mktemp -d "${TMPDIR:-/tmp}/pitstore-check.XXXXXX") || exit 1
# A script that starts something puts its own steps in here.
clean_up() { :; }
trap 'clean_up; rm -rf "$work"' EXIT
unset VIRTUAL_ENV
failures=0
kept="${TMPDIR:-/tmp}/$(basename "$work").failed.log"

# Run one command line and report it. If it fails, the end of its output is shown and all of
# it is kept in a file. The status is that of the command, for steps that mustn't run without it.
check() {
    if bash -c "$1" >"$work/log" 2>"$work/errors"; then
        echo "PASS  $1"
    else
        echo "FAIL  $1"
        cat "$work/log" "$work/errors" | tail -n 5 | sed 's/^/        /'
        failures=$((failures + 1))
        {
            echo "\$ $1"
            cat "$work/log" "$work/errors"
        } >>"$kept"
        return 1
    fi
}

clone_and_sync() {
    check "git clone --quiet '$from' '$work/pitstore'"
    cd "$work/pitstore" || exit 1
    check "uv sync --frozen"
}

# The id that the `build` just checked has printed, without its warnings. If it failed
# there is none, and what needs the id fails too.
snapshot_id() {
    head -n 1 "$work/log" | grep -E '^[0-9a-f]{64}$' || echo no-snapshot
}

finish() {
    echo
    if [ "$failures" -gt 0 ]; then
        echo "all of it is in $kept"
        echo "$failures failed"
        exit 1
    fi
    echo "everything passed"
}
