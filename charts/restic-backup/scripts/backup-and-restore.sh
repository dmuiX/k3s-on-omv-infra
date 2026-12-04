#!/bin/sh
# Stage 1 (initContainer): preflight -> capture -> restic backup -> exact-ID restore.
# POSIX sh for minimal Alpine/restic container images; never initializes a missing repo.
set -eu
umask 077

RESTIC_BIN="${RESTIC_BIN:-restic}"
SCRATCH_DIR="${SCRATCH_DIR:-/scratch}"
SOURCE_MODE="${SOURCE_MODE:-direct}"
VERIFY_MODE="${VERIFY_MODE:-files}"
PENDING_TAG="${PENDING_TAG:-restic-backup-pending}"
PROMETHEUS_SNAPSHOTS_SUBDIR="${PROMETHEUS_SNAPSHOTS_SUBDIR:-snapshots}"
PROMETHEUS_SKIP_HEAD="${PROMETHEUS_SKIP_HEAD:-false}"
PROMETHEUS_STALE_MINUTES="${PROMETHEUS_STALE_MINUTES:-15}"
PROMETHEUS_SNAPSHOT_TIMEOUT="${PROMETHEUS_SNAPSHOT_TIMEOUT:-60}"
VICTORIA_API_URL="${VICTORIA_API_URL:-}"
VICTORIA_CREATE_PATH="${VICTORIA_CREATE_PATH:-/snapshot/create}"
VICTORIA_DELETE_PATH="${VICTORIA_DELETE_PATH:-/snapshot/delete}"
VICTORIA_LIST_PATH="${VICTORIA_LIST_PATH:-/snapshot/list}"
VICTORIA_DELETE_STALE_PATH="${VICTORIA_DELETE_STALE_PATH:-/internal/partition/snapshot/delete_stale}"
VICTORIA_SNAPSHOTS_SUBDIR="${VICTORIA_SNAPSHOTS_SUBDIR:-snapshots}"
VICTORIA_STALE_MINUTES="${VICTORIA_STALE_MINUTES:-60}"
VICTORIA_SNAPSHOT_TIMEOUT="${VICTORIA_SNAPSHOT_TIMEOUT:-60}"
REQUIRED_FILES_PATH="${REQUIRED_FILES_PATH:-/scripts/required-files.txt}"
POD_NAME="${POD_NAME:-local}"

stage="init"
active_snapshot=""
active_victoria_snapshot=""
active_vlogs_list=""
snapshots_dir=""
owned_dir=""

log_info() {
    printf 'ts=%s pod=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$POD_NAME" "$*"
}

log_err() {
    printf 'ts=%s pod=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$POD_NAME" "$*" >&2
}

is_hex64() {
    case "$1" in
        *[!0-9a-f]*) return 1 ;;
    esac
    [ "${#1}" -eq 64 ]
}

is_prom_snapshot_name() {
    awk -v val="$1" 'BEGIN { exit (val ~ /^[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]+$/ ? 0 : 1) }'
}

is_victoria_snapshot_name() {
    awk -v val="$1" 'BEGIN { exit (val ~ /^[0-9]{14}-[0-9A-Fa-f]+$/ ? 0 : 1) }'
}

http_get() {
    url="$1"
    timeout_sec="$2"
    if command -v wget >/dev/null 2>&1; then
        wget -qO- -T "$timeout_sec" "$url"
    elif command -v curl >/dev/null 2>&1; then
        curl -fsS --max-time "$timeout_sec" "$url"
    else
        log_err "stage=$stage error=missing-http-client result=FAIL"
        return 1
    fi
}

http_post() {
    url="$1"
    timeout_sec="$2"
    if command -v wget >/dev/null 2>&1; then
        wget -qO- --post-data="" -T "$timeout_sec" "$url"
    elif command -v curl >/dev/null 2>&1; then
        curl -fsS -X POST --max-time "$timeout_sec" "$url"
    else
        log_err "stage=$stage error=missing-http-client result=FAIL"
        return 1
    fi
}

cleanup() {
    rc=$?
    trap - EXIT HUP INT TERM
    cleanup_failed=0
    if [ -n "$active_snapshot" ] && [ -n "$snapshots_dir" ]; then
        if is_prom_snapshot_name "$active_snapshot"; then
            snap_dir="$snapshots_dir/$active_snapshot"
            marker_path=""
            if [ -n "$owned_dir" ]; then
                marker_path="$owned_dir/$active_snapshot"
            fi
            if [ -e "$snap_dir" ] || [ -L "$snap_dir" ]; then
                if [ -d "$snap_dir" ] && [ ! -L "$snap_dir" ] && rm -rf "$snap_dir" && [ ! -e "$snap_dir" ]; then
                    if [ -n "$marker_path" ] && [ -e "$marker_path" ] && [ ! -L "$marker_path" ]; then
                        if ! rm -f "$marker_path"; then
                            cleanup_failed=1
                            log_err "stage=snapshot-cleanup action=remove-marker snapshot=$active_snapshot result=FAIL"
                        fi
                    fi
                    if [ "$cleanup_failed" -eq 0 ]; then
                        log_info "stage=snapshot-cleanup action=remove snapshot=$active_snapshot result=PASS"
                    fi
                else
                    # Preserve ownership marker so a subsequent exclusive run can still clean up this snapshot.
                    cleanup_failed=1
                    log_err "stage=snapshot-cleanup action=remove snapshot=$active_snapshot marker=preserved result=FAIL"
                fi
            elif [ -n "$marker_path" ] && [ -e "$marker_path" ] && [ ! -L "$marker_path" ]; then
                if ! rm -f "$marker_path"; then
                    cleanup_failed=1
                    log_err "stage=snapshot-cleanup action=remove-marker snapshot=$active_snapshot result=FAIL"
                fi
            fi
        fi
    fi
    if [ -n "$active_victoria_snapshot" ] && [ -n "$VICTORIA_API_URL" ]; then
        if is_victoria_snapshot_name "$active_victoria_snapshot"; then
            del_url="${VICTORIA_API_URL%/}${VICTORIA_DELETE_PATH}?snapshot=${active_victoria_snapshot}"
            if del_resp=$(http_post "$del_url" "$VICTORIA_SNAPSHOT_TIMEOUT") \
                && printf '%s\n' "$del_resp" | jq -e '.status == "ok"' >/dev/null 2>&1; then
                log_info "stage=snapshot-cleanup action=delete-victoria snapshot=$active_victoria_snapshot result=PASS"
            else
                cleanup_failed=1
                log_err "stage=snapshot-cleanup action=delete-victoria snapshot=$active_victoria_snapshot result=FAIL"
            fi
        fi
    fi
    if [ -n "$active_vlogs_list" ] && [ -f "$active_vlogs_list" ] && [ -n "$VICTORIA_API_URL" ]; then
        while IFS= read -r vlogs_snap_path || [ -n "$vlogs_snap_path" ]; do
            [ -n "$vlogs_snap_path" ] || continue
            del_url="${VICTORIA_API_URL%/}${VICTORIA_DELETE_PATH}?path=${vlogs_snap_path}"
            if http_post "$del_url" "$VICTORIA_SNAPSHOT_TIMEOUT" >/dev/null 2>&1; then
                log_info "stage=snapshot-cleanup action=delete-vlogs path=$vlogs_snap_path result=PASS"
            else
                cleanup_failed=1
                log_err "stage=snapshot-cleanup action=delete-vlogs path=$vlogs_snap_path result=FAIL"
            fi
        done <"$active_vlogs_list"
    fi
    if [ "$rc" -eq 0 ] && [ "$cleanup_failed" -ne 0 ]; then
        rc=1
        stage="snapshot-cleanup"
    fi
    if [ "$rc" -eq 0 ]; then
        log_info "stage=backup-and-restore result=PASS"
    else
        log_err "stage=backup-and-restore failed_stage=$stage rc=$rc result=FAIL"
    fi
    exit "$rc"
}

trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

verify_required_files() {
    root_dir="$1"
    if [ ! -f "$REQUIRED_FILES_PATH" ]; then
        log_err "stage=verify-files error=missing-required-files-list result=FAIL"
        return 1
    fi
    checked=0
    while IFS= read -r rel || [ -n "$rel" ]; do
        [ -n "$rel" ] || continue
        case "$rel" in
            /*|..|../*|*/..|*/../*)
                log_err "stage=verify-files error=unsafe-relative-path path=$rel result=FAIL"
                return 1
                ;;
        esac
        cur="$root_dir"
        old_ifs=$IFS
        IFS=/
        set -f
        # shellcheck disable=SC2086
        set -- $rel
        set +f
        IFS=$old_ifs
        for part in "$@"; do
            if [ -z "$part" ] || [ "$part" = "." ] || [ "$part" = ".." ]; then
                log_err "stage=verify-files error=invalid-path-component path=$rel result=FAIL"
                return 1
            fi
            cur="$cur/$part"
            if [ -L "$cur" ]; then
                log_err "stage=verify-files error=symlink-not-allowed path=$rel result=FAIL"
                return 1
            fi
        done
        if [ ! -f "$cur" ] || [ ! -s "$cur" ]; then
            log_err "stage=verify-files error=missing-or-empty-file path=$rel result=FAIL"
            return 1
        fi
        checked=$((checked + 1))
    done <"$REQUIRED_FILES_PATH"
    if [ "$checked" -eq 0 ]; then
        log_err "stage=verify-files error=no-required-files-configured result=FAIL"
        return 1
    fi
    log_info "stage=verify-files checked=$checked result=PASS"
}

stage="prepare-scratch"
[ -d "$SCRATCH_DIR" ]
rm -rf "$SCRATCH_DIR/restored" "$SCRATCH_DIR/tsdb" "$SCRATCH_DIR/victoria-data" "$SCRATCH_DIR/snapshot-id" "$SCRATCH_DIR/snapshot-seconds" "$SCRATCH_DIR/restored-root"
mkdir -p "$SCRATCH_DIR/tmp" "$SCRATCH_DIR/restic-cache" "$SCRATCH_DIR/restored"
export TMPDIR="$SCRATCH_DIR/tmp"
export RESTIC_CACHE_DIR="$SCRATCH_DIR/restic-cache"

stage="preflight"
[ -d "${RESTIC_REPOSITORY:-}" ]
[ -n "${RESTIC_PASSWORD:-}" ]
[ -n "${BACKUP_HOST:-}" ]
[ -n "${SOURCE_PATH:-}" ]
# 1. Run stale-only unlock first (opens & authenticates the existing repository itself;
#    never runs `restic init` and never passes --remove-all). Running unlock before
#    lock-taking commands ensures a stale exclusive lock cannot deadlock recovery.
"$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" unlock
# 2. Explicitly reject any remaining active lock (shared or exclusive) before capture.
#    --no-lock is used only on this read-only lock inspection so it does not list itself.
active_locks=$("$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" --no-lock list locks)
if [ -n "$active_locks" ]; then
    log_err "stage=preflight error=active-lock-present result=FAIL"
    exit 1
fi
# 3. Verify repository config is readable under normal locking.
"$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" cat config >/dev/null
log_info "stage=preflight result=PASS"

case "$SOURCE_MODE" in
    direct)
        stage="capture-direct"
        SOURCE_PATH="${SOURCE_PATH%/}"
        [ -d "$SOURCE_PATH" ] && [ ! -L "$SOURCE_PATH" ]
        backup_target="$SOURCE_PATH"
        snapshot_seconds=$(date -u +%s)
        log_info "stage=capture-direct source=$backup_target result=PASS"
        ;;
    prometheus-tsdb)
        stage="stale-cleanup"
        SOURCE_PATH="${SOURCE_PATH%/}"
        [ -d "$SOURCE_PATH" ] && [ ! -L "$SOURCE_PATH" ]
        snapshots_dir="$SOURCE_PATH/$PROMETHEUS_SNAPSHOTS_SUBDIR"
        owned_dir="$snapshots_dir/.restic-backup-owned"
        if [ -d "$owned_dir" ] && [ ! -L "$owned_dir" ]; then
            for marker in "$owned_dir"/*; do
                if [ ! -e "$marker" ] && [ ! -L "$marker" ]; then
                    continue
                fi
                if [ -L "$marker" ] || [ ! -f "$marker" ]; then
                    continue
                fi
                stale_name=$(basename "$marker")
                if ! is_prom_snapshot_name "$stale_name"; then
                    continue
                fi
                is_stale=$(find "$marker" -maxdepth 0 -mmin "+$PROMETHEUS_STALE_MINUTES" 2>/dev/null || true)
                if [ -n "$is_stale" ]; then
                    stale_dir="$snapshots_dir/$stale_name"
                    if [ -e "$stale_dir" ] || [ -L "$stale_dir" ]; then
                        if [ -d "$stale_dir" ] && [ ! -L "$stale_dir" ] && rm -rf "$stale_dir" && [ ! -e "$stale_dir" ]; then
                            rm -f "$marker"
                            log_info "stage=stale-cleanup action=remove snapshot=$stale_name result=PASS"
                        else
                            log_err "stage=stale-cleanup action=remove snapshot=$stale_name marker=preserved result=FAIL"
                            exit 1
                        fi
                    else
                        rm -f "$marker"
                    fi
                else
                    log_info "stage=stale-cleanup action=skip reason=recent snapshot=$stale_name"
                fi
            done
        fi

        stage="capture-prometheus"
        [ -n "${PROMETHEUS_ADMIN_URL:-}" ]
        snap_url="${PROMETHEUS_ADMIN_URL%/}/api/v1/admin/tsdb/snapshot?skip_head=${PROMETHEUS_SKIP_HEAD}"
        snap_response=$(http_post "$snap_url" "$PROMETHEUS_SNAPSHOT_TIMEOUT")
        snap_name=$(printf '%s\n' "$snap_response" | jq -r 'if .status == "success" then (.data.name // empty) else empty end')
        if ! is_prom_snapshot_name "$snap_name"; then
            log_err "stage=capture-prometheus error=invalid-snapshot-name result=FAIL"
            exit 1
        fi
        snap_dir="$snapshots_dir/$snap_name"
        if [ ! -d "$snap_dir" ] || [ -L "$snap_dir" ]; then
            log_err "stage=capture-prometheus error=missing-snapshot-dir snapshot=$snap_name result=FAIL"
            exit 1
        fi
        mkdir -p "$owned_dir"
        : >"$owned_dir/$snap_name"
        active_snapshot="$snap_name"
        backup_target="$snap_dir"
        snapshot_seconds=$(date -u +%s)
        log_info "stage=capture-prometheus snapshot=$snap_name result=PASS"
        ;;
    victoria-snapshot)
        stage="stale-cleanup-victoria"
        SOURCE_PATH="${SOURCE_PATH%/}"
        [ -d "$SOURCE_PATH" ] && [ ! -L "$SOURCE_PATH" ]
        [ -n "$VICTORIA_API_URL" ]
        list_url="${VICTORIA_API_URL%/}${VICTORIA_LIST_PATH}"
        if list_resp=$(http_get "$list_url" "$VICTORIA_SNAPSHOT_TIMEOUT" 2>/dev/null); then
            cutoff_epoch=$(( $(date -u +%s) - VICTORIA_STALE_MINUTES * 60 ))
            cutoff_ts=$(date -u -d "@$cutoff_epoch" +%Y%m%d%H%M%S 2>/dev/null || true)
            if [ -n "$cutoff_ts" ]; then
                for old_snap in $(printf '%s\n' "$list_resp" | jq -r '.snapshots[]? // empty'); do
                    if is_victoria_snapshot_name "$old_snap"; then
                        old_ts="${old_snap%%-*}"
                        if [ "$old_ts" -lt "$cutoff_ts" ] 2>/dev/null; then
                            del_url="${VICTORIA_API_URL%/}${VICTORIA_DELETE_PATH}?snapshot=${old_snap}"
                            if http_post "$del_url" "$VICTORIA_SNAPSHOT_TIMEOUT" >/dev/null 2>&1; then
                                log_info "stage=stale-cleanup-victoria action=delete snapshot=$old_snap result=PASS"
                            fi
                        fi
                    fi
                done
            fi
        fi

        stage="capture-victoria"
        snapshots_dir="$SOURCE_PATH/$VICTORIA_SNAPSHOTS_SUBDIR"
        snap_url="${VICTORIA_API_URL%/}${VICTORIA_CREATE_PATH}"
        snap_response=$(http_post "$snap_url" "$VICTORIA_SNAPSHOT_TIMEOUT")
        snap_name=$(printf '%s\n' "$snap_response" | jq -r 'if .status == "ok" then (.snapshot // empty) else empty end')
        if ! is_victoria_snapshot_name "$snap_name"; then
            log_err "stage=capture-victoria error=invalid-snapshot-name result=FAIL"
            exit 1
        fi
        active_victoria_snapshot="$snap_name"
        if [ ! -d "$snapshots_dir" ] || [ -L "$snapshots_dir" ]; then
            log_err "stage=capture-victoria error=missing-or-symlink-snapshots-dir result=FAIL"
            exit 1
        fi
        snap_dir="$snapshots_dir/$snap_name"
        if [ ! -d "$snap_dir" ] || [ -L "$snap_dir" ]; then
            log_err "stage=capture-victoria error=missing-snapshot-dir snapshot=$snap_name result=FAIL"
            exit 1
        fi
        backup_target="$snap_dir"
        vm_files="$SCRATCH_DIR/tmp/vm-snapshots.txt"
        vm_map="$SCRATCH_DIR/tmp/vm-map.txt"
        : >"$vm_files"
        : >"$vm_map"
        find "$snap_dir" \( -type l -o -type f \) | sort | while IFS= read -r entry; do
            rel="${entry#"${snap_dir}/"}"
            if [ -L "$entry" ]; then
                real_target=$(readlink -f "$entry")
                case "$real_target" in
                    "${SOURCE_PATH}/"*) ;;
                    *)
                        log_err "stage=capture-victoria error=symlink-escapes-source path=$rel result=FAIL"
                        exit 1
                        ;;
                esac
                if [ ! -e "$real_target" ]; then
                    log_err "stage=capture-victoria error=dangling-snapshot-symlink path=$rel result=FAIL"
                    exit 1
                fi
                printf '%s\n' "$real_target" >>"$vm_files"
                printf '%s|%s\n' "$rel" "$real_target" >>"$vm_map"
            else
                printf '%s\n' "$entry" >>"$vm_files"
                printf '%s|%s\n' "$rel" "$entry" >>"$vm_map"
            fi
        done
        if [ ! -s "$vm_files" ]; then
            log_err "stage=capture-victoria error=empty-snapshot-manifest snapshot=$snap_name result=FAIL"
            exit 1
        fi
        snapshot_seconds=$(date -u +%s)
        log_info "stage=capture-victoria snapshot=$snap_name result=PASS"
        ;;
    victoria-logs-snapshot)
        stage="stale-cleanup-vlogs"
        SOURCE_PATH="${SOURCE_PATH%/}"
        [ -d "$SOURCE_PATH" ] && [ ! -L "$SOURCE_PATH" ]
        [ -n "$VICTORIA_API_URL" ]
        stale_url="${VICTORIA_API_URL%/}${VICTORIA_DELETE_STALE_PATH}?max_age=${VICTORIA_STALE_MINUTES}m"
        http_post "$stale_url" "$VICTORIA_SNAPSHOT_TIMEOUT" >/dev/null 2>&1 || true

        stage="capture-vlogs"
        snap_url="${VICTORIA_API_URL%/}${VICTORIA_CREATE_PATH}?partition_prefix="
        snap_response=$(http_post "$snap_url" "$VICTORIA_SNAPSHOT_TIMEOUT")
        vlogs_list="$SCRATCH_DIR/tmp/vlogs-snapshots.txt"
        printf '%s\n' "$snap_response" | jq -r '.[]? // empty' >"$vlogs_list"
        active_vlogs_list="$vlogs_list"
        vlogs_count=0
        while IFS= read -r vlogs_path || [ -n "$vlogs_path" ]; do
            [ -n "$vlogs_path" ] || continue
            case "$vlogs_path" in
                "${SOURCE_PATH}/partitions/"*) ;;
                *)
                    log_err "stage=capture-vlogs error=unsafe-snapshot-path path=$vlogs_path result=FAIL"
                    exit 1
                    ;;
            esac
            case "$vlogs_path" in
                *..*)
                    log_err "stage=capture-vlogs error=path-traversal path=$vlogs_path result=FAIL"
                    exit 1
                    ;;
            esac
            if [ ! -d "$vlogs_path" ] || [ -L "$vlogs_path" ]; then
                log_err "stage=capture-vlogs error=missing-snapshot-dir path=$vlogs_path result=FAIL"
                exit 1
            fi
            vlogs_count=$((vlogs_count + 1))
        done <"$vlogs_list"
        if [ "$vlogs_count" -eq 0 ]; then
            log_err "stage=capture-vlogs error=no-partition-snapshots-created result=FAIL"
            exit 1
        fi
        backup_target=""
        snapshot_seconds=$(date -u +%s)
        log_info "stage=capture-vlogs partitions=$vlogs_count result=PASS"
        ;;
    *)
        log_err "stage=capture error=unsupported-source-mode mode=$SOURCE_MODE result=FAIL"
        exit 1
        ;;
esac

stage="backup"
backup_out="$SCRATCH_DIR/tmp/backup.ndjson"
if [ "$SOURCE_MODE" = "victoria-logs-snapshot" ]; then
    "$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" backup \
        --json \
        --host "$BACKUP_HOST" \
        --tag "$PENDING_TAG" \
        --files-from "$active_vlogs_list" >"$backup_out"
elif [ "$SOURCE_MODE" = "victoria-snapshot" ]; then
    "$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" backup \
        --json \
        --host "$BACKUP_HOST" \
        --tag "$PENDING_TAG" \
        --files-from "$SCRATCH_DIR/tmp/vm-snapshots.txt" >"$backup_out"
else
    "$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" backup \
        --json \
        --host "$BACKUP_HOST" \
        --tag "$PENDING_TAG" \
        "$backup_target" >"$backup_out"
fi

snapshot_id=$(jq -r 'select(.message_type == "summary") | .snapshot_id // empty' "$backup_out")
if ! is_hex64 "$snapshot_id"; then
    log_err "stage=backup error=missing-or-invalid-snapshot-id result=FAIL"
    exit 1
fi

verified_count=$("$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" snapshots --json "$snapshot_id" \
    | jq -r --arg id "$snapshot_id" '[.[] | select(.id == $id)] | length')
if [ "$verified_count" != "1" ]; then
    log_err "stage=backup error=snapshot-not-found-by-id snapshot_id=$snapshot_id result=FAIL"
    exit 1
fi
log_info "stage=backup snapshot_id=$snapshot_id tag=$PENDING_TAG result=PASS"

stage="restore"
"$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" restore \
    --verify \
    "$snapshot_id" \
    --target "$SCRATCH_DIR/restored"

if [ "$SOURCE_MODE" = "victoria-logs-snapshot" ]; then
    restored_root="${SCRATCH_DIR%/}/restored/${SOURCE_PATH#/}/partitions"
elif [ "$SOURCE_MODE" = "victoria-snapshot" ]; then
    restored_root="${SCRATCH_DIR%/}/restored/${SOURCE_PATH#/}"
else
    restored_root="${SCRATCH_DIR%/}/restored/${backup_target#/}"
fi
if [ ! -d "$restored_root" ] || [ -L "$restored_root" ]; then
    log_err "stage=restore error=missing-restored-root snapshot_id=$snapshot_id result=FAIL"
    exit 1
fi

case "$VERIFY_MODE" in
    prometheus-tsdb)
        stage="stage-tsdb"
        symlinks=$(find "$restored_root" -type l 2>/dev/null || true)
        if [ -n "$symlinks" ]; then
            log_err "stage=stage-tsdb error=symlink-in-restored-tsdb result=FAIL"
            exit 1
        fi
        blocks=$(find "$restored_root" -mindepth 2 -maxdepth 2 -name meta.json -type f 2>/dev/null || true)
        if [ -z "$blocks" ]; then
            log_err "stage=stage-tsdb error=no-tsdb-blocks-found result=FAIL"
            exit 1
        fi
        mv "$restored_root" "$SCRATCH_DIR/tsdb"
        printf '%s\n' "$snapshot_seconds" >"$SCRATCH_DIR/snapshot-seconds"
        ;;
    victoria-metrics|victoria-logs)
        stage="stage-victoria"
        symlinks=$(find "$restored_root" -type l 2>/dev/null || true)
        if [ -n "$symlinks" ]; then
            log_err "stage=stage-victoria error=symlink-in-restored-data result=FAIL"
            exit 1
        fi
        entries=$(find "$restored_root" -mindepth 1 -maxdepth 2 2>/dev/null || true)
        if [ -z "$entries" ]; then
            log_err "stage=stage-victoria error=empty-restored-data result=FAIL"
            exit 1
        fi
        if [ "$SOURCE_MODE" = "victoria-logs-snapshot" ]; then
            mkdir -p "$SCRATCH_DIR/victoria-data/partitions"
            while IFS= read -r vlogs_path || [ -n "$vlogs_path" ]; do
                [ -n "$vlogs_path" ] || continue
                rel_part="${vlogs_path#"${SOURCE_PATH}/partitions/"}"
                part_name="${rel_part%%/*}"
                restored_part="${SCRATCH_DIR%/}/restored/${vlogs_path#/}"
                [ -d "$restored_part" ] && [ ! -L "$restored_part" ]
                mv "$restored_part" "$SCRATCH_DIR/victoria-data/partitions/$part_name"
            done <"$active_vlogs_list"
        elif [ "$SOURCE_MODE" = "victoria-snapshot" ]; then
            mkdir -p "$SCRATCH_DIR/victoria-data"
            while IFS='|' read -r rel_entry real_entry || [ -n "$rel_entry" ]; do
                [ -n "$rel_entry" ] || continue
                restored_entry="${SCRATCH_DIR%/}/restored/${real_entry#/}"
                [ -e "$restored_entry" ] && [ ! -L "$restored_entry" ]
                dest_entry="$SCRATCH_DIR/victoria-data/$rel_entry"
                mkdir -p "$(dirname "$dest_entry")"
                mv "$restored_entry" "$dest_entry"
            done <"$SCRATCH_DIR/tmp/vm-map.txt"
        else
            mv "$restored_root" "$SCRATCH_DIR/victoria-data"
        fi
        printf '%s\n' "$snapshot_seconds" >"$SCRATCH_DIR/snapshot-seconds"
        ;;
    files)
        stage="verify-files"
        verify_required_files "$restored_root"
        printf '%s\n' "$restored_root" >"$SCRATCH_DIR/restored-root"
        ;;
    custom)
        printf '%s\n' "$restored_root" >"$SCRATCH_DIR/restored-root"
        printf '%s\n' "$snapshot_seconds" >"$SCRATCH_DIR/snapshot-seconds"
        ;;
    *)
        log_err "stage=restore error=unsupported-verify-mode mode=$VERIFY_MODE result=FAIL"
        exit 1
        ;;
esac

printf '%s\n' "$snapshot_id" >"$SCRATCH_DIR/snapshot-id"
log_info "stage=restore snapshot_id=$snapshot_id result=PASS"
