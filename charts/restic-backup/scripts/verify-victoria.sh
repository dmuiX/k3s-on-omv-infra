#!/bin/sh
# Stage 2 (initContainer): verify actual restored VictoriaMetrics samples or VictoriaLogs entries
# against the isolated local verify-server native sidecar (no repository or credential access).
set -eu
umask 077

VERIFY_MODE="${VERIFY_MODE:-}"
VERIFY_URL="${VERIFY_URL:-}"
VERIFY_QUERY="${VERIFY_QUERY:-}"
VERIFY_LOOKBACK="${VERIFY_LOOKBACK:-2h}"
READY_TIMEOUT_SECONDS="${READY_TIMEOUT_SECONDS:-60}"
QUERY_TIMEOUT_SECONDS="${QUERY_TIMEOUT_SECONDS:-45}"
POD_NAME="${POD_NAME:-local}"

step="init"

log_info() {
    printf 'ts=%s pod=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$POD_NAME" "$*"
}

log_err() {
    printf 'ts=%s pod=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$POD_NAME" "$*" >&2
}

cleanup() {
    result=$?
    trap - EXIT HUP INT TERM
    if [ "$result" -eq 0 ]; then
        log_info "stage=verify-victoria mode=$VERIFY_MODE result=PASS"
    else
        log_err "stage=verify-victoria mode=$VERIFY_MODE failed_step=$step result=FAIL"
    fi
    exit "$result"
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

step="validate-inputs"
[ -n "$VERIFY_URL" ]
[ -n "$VERIFY_QUERY" ]
case "$VERIFY_URL" in
    http://127.0.0.1:*) ;;
    *) exit 1 ;;
esac
case "$VERIFY_MODE" in
    victoria-metrics)
        case "$VERIFY_LOOKBACK" in
            ''|*[!0-9smhdw]*) exit 1 ;;
        esac
        ;;
    victoria-logs) ;;
    *) exit 1 ;;
esac

step="wait-ready"
attempt=0
until wget -qO- -T 2 "${VERIFY_URL%/}/health" >/dev/null 2>&1; do
    attempt=$((attempt + 1))
    [ "$attempt" -lt "$READY_TIMEOUT_SECONDS" ] || exit 1
    sleep 1
done

step="query"
query_start=$(date +%s)
response=""
wget_rc=0

report_query_failure() {
    reason="$1"
    query_duration=$(( $(date +%s) - query_start ))
    excerpt=$(printf '%s' "$response" | tr '\r\n"' '   ' | cut -c1-300)
    log_err "stage=verify-victoria mode=$VERIFY_MODE step=query reason=$reason wget_rc=$wget_rc duration_s=$query_duration output=\"$excerpt\""
    exit 1
}

run_query() {
    post_data="$1"
    url="$2"
    set +e
    response=$(wget -S -O - -T "$QUERY_TIMEOUT_SECONDS" --post-data="$post_data" "$url" 2>&1)
    wget_rc=$?
    set -e
    [ "$wget_rc" -eq 0 ] || report_query_failure "wget-failed"
}

case "$VERIFY_MODE" in
    victoria-metrics)
        run_query "query=${VERIFY_QUERY}&step=${VERIFY_LOOKBACK}" "${VERIFY_URL%/}/api/v1/query"
        printf '%s\n' "$response" | grep -E '"status"[[:space:]]*:[[:space:]]*"success"' >/dev/null || report_query_failure "missing-success"
        printf '%s\n' "$response" | grep -E '"result"[[:space:]]*:[[:space:]]*\[[[:space:]]*\{' >/dev/null || report_query_failure "empty-result"
        ;;
    victoria-logs)
        run_query "query=${VERIFY_QUERY}&limit=1" "${VERIFY_URL%/}/select/logsql/query"
        [ -n "$response" ] || report_query_failure "empty-response"
        printf '%s\n' "$response" | grep -E '"_msg"[[:space:]]*:' >/dev/null || report_query_failure "missing-msg"
        ;;
esac
