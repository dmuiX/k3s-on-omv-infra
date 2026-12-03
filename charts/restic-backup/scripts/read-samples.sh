#!/bin/sh
# Stage 2 (initContainer): read actual PromQL samples from restored TSDB blocks.
# POSIX sh for minimal Prometheus image (promtool/sh, no Python, no repository access).
set -eu
umask 077

SCRATCH_DIR="${SCRATCH_DIR:-/scratch}"
PROMETHEUS_BIN="${PROMETHEUS_BIN:-/bin/prometheus}"
PROMTOOL_BIN="${PROMTOOL_BIN:-/bin/promtool}"
PROMETHEUS_LISTEN="${PROMETHEUS_LISTEN:-127.0.0.1:9090}"
if [ -z "${VERIFY_QUERY:-}" ]; then
    VERIFY_QUERY='kube_node_info{node!=""}[24h1ms]'
fi
VERIFY_EXPECTED_VALUE="${VERIFY_EXPECTED_VALUE:-1}"
READY_TIMEOUT_SECONDS="${READY_TIMEOUT_SECONDS:-60}"
QUERY_TIMEOUT_SECONDS="${QUERY_TIMEOUT_SECONDS:-45}"
POD_NAME="${POD_NAME:-local}"

server=""
step="init"

log_info() {
    printf 'ts=%s pod=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$POD_NAME" "$*"
}

log_err() {
    printf 'ts=%s pod=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$POD_NAME" "$*" >&2
}

cleanup() {
    result=$?
    trap - EXIT HUP INT TERM
    if [ -n "$server" ]; then
        kill "$server" 2>/dev/null || :
        for _ in 1 2 3 4 5; do
            kill -0 "$server" 2>/dev/null || break
            sleep 1
        done
        if kill -0 "$server" 2>/dev/null; then
            kill -KILL "$server" 2>/dev/null || :
        fi
        wait "$server" 2>/dev/null || :
    fi
    if [ "$result" -eq 0 ]; then
        log_info 'stage=read-samples result=PASS'
    else
        log_err "stage=read-samples failed_step=$step result=FAIL"
    fi
    exit "$result"
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

step="validate-inputs"
cd "$SCRATCH_DIR"
[ -d ./tsdb ] && [ ! -L ./tsdb ]
[ -f ./snapshot-seconds ] && [ ! -L ./snapshot-seconds ]
read -r seconds <./snapshot-seconds
case "$seconds" in ''|0*|*[!0-9]*|???????????*) exit 1 ;; esac

step="start-prometheus"
# No scrape, discovery, rules, or remote endpoints; disable retention on disposable TSDB.
printf 'storage: {tsdb: {retention: {time: 0s}}}\n' >./prometheus.yml
"$PROMETHEUS_BIN" \
    --config.file=./prometheus.yml \
    --storage.tsdb.path=./tsdb \
    --storage.tsdb.max-block-duration=2h \
    --web.listen-address="$PROMETHEUS_LISTEN" \
    --query.timeout=30s >/dev/null 2>&1 &
server=$!

step="wait-ready"
url="http://$PROMETHEUS_LISTEN"
attempt=0
until timeout -k 1 2 "$PROMTOOL_BIN" check ready --url="$url" >/dev/null 2>&1; do
    kill -0 "$server" 2>/dev/null || exit 1
    attempt=$((attempt + 1))
    [ "$attempt" -lt "$READY_TIMEOUT_SECONDS" ] || exit 1
    sleep 1
done
kill -0 "$server" 2>/dev/null

step="query"
# Inspect actual stored samples (not resampled points or metadata alone).
# Match a float sample pair inside a real JSON values array, never text inside a label.
{ timeout -k 1 "$QUERY_TIMEOUT_SECONDS" "$PROMTOOL_BIN" query --format=json instant --time="$seconds" "$url" \
      "$VERIFY_QUERY" 2>/dev/null && echo query-complete; } |
    awk -F ',"values":\\[' -v expected="$VERIFY_EXPECTED_VALUE" '
        NR == 1 && /^\[\{"metric":/ && /\}\]$/ {
            needle = ",\"" expected "\"]"
            for (i=2; i<=NF; i++) {
                if (match($i, /^(\[[0-9]+([.][0-9]+)?,"[^"]+"\],)*\[[0-9]+([.][0-9]+)?,"[^"]+"\]\]/) &&
                    index(substr($i, 1, RLENGTH), needle) > 0) {
                    sample=1
                }
            }
        }
        NR == 2 && $0 == "query-complete" { complete=1 }
        END { exit !(NR == 2 && sample && complete) }'
step="server-alive"
kill -0 "$server" 2>/dev/null
