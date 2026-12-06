#!/bin/sh
# Stage 2 (initContainer): verify actual restored VictoriaMetrics samples or VictoriaLogs entries
# against the isolated local verify-server native sidecar (no repository or credential access).
set -eu
umask 077

VERIFY_MODE="${VERIFY_MODE:-}"
VERIFY_URL="${VERIFY_URL:-}"
VERIFY_QUERY="${VERIFY_QUERY:-}"
READY_TIMEOUT_SECONDS="${READY_TIMEOUT_SECONDS:-60}"
QUERY_TIMEOUT_SECONDS="${QUERY_TIMEOUT_SECONDS:-45}"
POD_NAME="${POD_NAME:-local}"

step="init"
err_file=""
out_file=""

log_info() {
    printf 'ts=%s pod=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$POD_NAME" "$*"
}

log_err() {
    printf 'ts=%s pod=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$POD_NAME" "$*" >&2
}

cleanup() {
    result=$?
    trap - EXIT HUP INT TERM
    rm -f "$err_file" "$out_file"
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
    victoria-metrics|victoria-logs) ;;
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
err_file=$(mktemp)
out_file=$(mktemp)

report_query_failure() {
    query_duration=$(( $(date +%s) - query_start ))
    err_excerpt=$(tr '\r\n' '  ' < "$err_file" | cut -c1-200)
    out_excerpt=$(tr '\r\n' '  ' < "$out_file" | cut -c1-200)
    log_err "stage=verify-victoria mode=$VERIFY_MODE step=query duration_s=$query_duration wget_err=\"$err_excerpt\" response=\"$out_excerpt\""
    rm -f "$err_file" "$out_file"
    exit 1
}

case "$VERIFY_MODE" in
    victoria-metrics)
        wget -S -O "$out_file" -T "$QUERY_TIMEOUT_SECONDS" --post-data="query=${VERIFY_QUERY}" "${VERIFY_URL%/}/api/v1/query" 2>"$err_file" || report_query_failure
        grep -E '"status"[[:space:]]*:[[:space:]]*"success"' "$out_file" >/dev/null || report_query_failure
        grep -E '"result"[[:space:]]*:[[:space:]]*\[[[:space:]]*\{' "$out_file" >/dev/null || report_query_failure
        ;;
    victoria-logs)
        wget -S -O "$out_file" -T "$QUERY_TIMEOUT_SECONDS" --post-data="query=${VERIFY_QUERY}&limit=1" "${VERIFY_URL%/}/select/logsql/query" 2>"$err_file" || report_query_failure
        [ -s "$out_file" ] || report_query_failure
        grep -E '"_msg"[[:space:]]*:' "$out_file" >/dev/null || report_query_failure
        ;;
esac
rm -f "$err_file" "$out_file"
