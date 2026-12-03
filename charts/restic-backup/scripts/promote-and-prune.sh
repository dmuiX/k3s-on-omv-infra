#!/bin/sh
# Stage 3 (main container): promote verified snapshot via restic tag, check repo, and run scoped retention.
# Kubernetes executes this container only after Stage 1 (backup+restore) and Stage 2 (verify) exited 0.
set -eu
umask 077

RESTIC_BIN="${RESTIC_BIN:-restic}"
SCRATCH_DIR="${SCRATCH_DIR:-/scratch}"
PENDING_TAG="${PENDING_TAG:-restic-backup-pending}"
PRUNE_ENABLED="${PRUNE_ENABLED:-false}"
CHECK_DATA_SUBSET="${CHECK_DATA_SUBSET:-}"
KEEP_DAILY="${KEEP_DAILY:-0}"
KEEP_WEEKLY="${KEEP_WEEKLY:-0}"
KEEP_MONTHLY="${KEEP_MONTHLY:-0}"
KEEP_LAST="${KEEP_LAST:-0}"
POD_NAME="${POD_NAME:-local}"

stage="init"
tag_applied="false"
promoted="false"
snapshot_id=""
promoted_id=""

log_info() {
    printf 'ts=%s pod=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$POD_NAME" "$*"
}

log_err() {
    printf 'ts=%s pod=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$POD_NAME" "$*" >&2
}

is_hex64() {
    case "$1" in
        *[!0-9a-f]*) return 1 ;;
    esac
    [ "${#1}" -eq 64 ]
}

is_nonneg_int() {
    case "$1" in
        ''|*[!0-9]*) return 1 ;;
    esac
    return 0
}

cleanup() {
    rc=$?
    trap - EXIT HUP INT TERM
    if [ "$rc" -eq 0 ]; then
        log_info "stage=promote-and-prune promoted=$promoted verified_snapshot_id=$snapshot_id promoted_snapshot_id=$promoted_id result=PASS"
    elif [ "$promoted" = "true" ]; then
        log_err "stage=post-promotion-maintenance failed_stage=$stage tag_applied=true promoted=true verified_snapshot_id=$snapshot_id promoted_snapshot_id=$promoted_id rc=$rc result=FAIL"
    elif [ "$tag_applied" = "true" ]; then
        log_err "stage=promote-resolve-id failed_stage=$stage tag_applied=true promoted=unknown verified_snapshot_id=$snapshot_id rc=$rc result=FAIL"
    else
        log_err "stage=promote failed_stage=$stage tag_applied=false promoted=false verified_snapshot_id=$snapshot_id rc=$rc result=FAIL"
    fi
    exit "$rc"
}

trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p "$SCRATCH_DIR/tmp" "$SCRATCH_DIR/restic-cache"
export TMPDIR="$SCRATCH_DIR/tmp"
export RESTIC_CACHE_DIR="$SCRATCH_DIR/restic-cache"

stage="read-handoff"
[ -d "${RESTIC_REPOSITORY:-}" ]
[ -n "${RESTIC_PASSWORD:-}" ]
[ -n "${RESTIC_HOST:-}" ]
[ -n "${PROMOTE_TAGS:-}" ]
[ -f "$SCRATCH_DIR/snapshot-id" ] && [ ! -L "$SCRATCH_DIR/snapshot-id" ]
snapshot_id=$(cat "$SCRATCH_DIR/snapshot-id")
if ! is_hex64 "$snapshot_id"; then
    log_err "stage=read-handoff error=invalid-handoff-snapshot-id result=FAIL"
    exit 1
fi

stage="verify-pending-snapshot"
pending_match=$("$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" snapshots --json "$snapshot_id" \
    | jq -r --arg id "$snapshot_id" --arg tag "$PENDING_TAG" \
        '[.[] | select(.id == $id and ((.tags // []) | index($tag) != null))] | length')
if [ "$pending_match" != "1" ]; then
    log_err "stage=verify-pending-snapshot error=expected-pending-snapshot-missing snapshot_id=$snapshot_id result=FAIL"
    exit 1
fi

stage="promote"
# Changing tags rewrites snapshot metadata and produces a new snapshot ID linked via .original.
"$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" tag \
    --add "$PROMOTE_TAGS" \
    --remove "$PENDING_TAG" \
    "$snapshot_id"
tag_applied="true"

stage="resolve-promoted-id"
promoted_id=$("$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" snapshots --json \
    --host "$RESTIC_HOST" \
    --tag "$PROMOTE_TAGS" \
    | jq -r --arg orig "$snapshot_id" '[.[] | select(.original == $orig) | .id] | if length == 1 then .[0] else empty end')
if ! is_hex64 "$promoted_id"; then
    log_err "stage=resolve-promoted-id error=unable-to-resolve-promoted-snapshot-id verified_snapshot_id=$snapshot_id result=FAIL"
    exit 1
fi
promoted="true"
log_info "stage=promote verified_snapshot_id=$snapshot_id promoted_snapshot_id=$promoted_id tags=$PROMOTE_TAGS result=PASS"

stage="check"
if [ -n "$CHECK_DATA_SUBSET" ]; then
    "$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" check --read-data-subset="$CHECK_DATA_SUBSET"
else
    "$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" check
fi
log_info "stage=check result=PASS"

stage="prune"
if [ "$PRUNE_ENABLED" != "true" ]; then
    log_info "stage=prune result=SKIPPED reason=prune-disabled"
    exit 0
fi

for val in "$KEEP_LAST" "$KEEP_DAILY" "$KEEP_WEEKLY" "$KEEP_MONTHLY"; do
    is_nonneg_int "$val"
done
keep_total=$((KEEP_LAST + KEEP_DAILY + KEEP_WEEKLY + KEEP_MONTHLY))
if [ "$keep_total" -le 0 ]; then
    log_err "stage=prune error=no-positive-retention-bounds result=FAIL"
    exit 1
fi

# Intentionally omit --path so legacy archive snapshots and directory snapshots share one retention budget.
set -- --repo "local:$RESTIC_REPOSITORY" forget --prune --host "$RESTIC_HOST" --tag "$PROMOTE_TAGS" --group-by host
if [ "$KEEP_LAST" -gt 0 ]; then set -- "$@" --keep-last "$KEEP_LAST"; fi
if [ "$KEEP_DAILY" -gt 0 ]; then set -- "$@" --keep-daily "$KEEP_DAILY"; fi
if [ "$KEEP_WEEKLY" -gt 0 ]; then set -- "$@" --keep-weekly "$KEEP_WEEKLY"; fi
if [ "$KEEP_MONTHLY" -gt 0 ]; then set -- "$@" --keep-monthly "$KEEP_MONTHLY"; fi
"$RESTIC_BIN" "$@"
log_info "stage=prune host=$RESTIC_HOST tags=$PROMOTE_TAGS result=PASS"
