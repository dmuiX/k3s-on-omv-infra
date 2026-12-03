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
REQUIRED_FILES_PATH="${REQUIRED_FILES_PATH:-/scripts/required-files.txt}"

stage="init"
active_snapshot=""
snapshots_dir=""
owned_dir=""

is_hex64() {
    case "$1" in
        *[!0-9a-f]*) return 1 ;;
    esac
    [ "${#1}" -eq 64 ]
}

is_prom_snapshot_name() {
    awk -v val="$1" 'BEGIN { exit (val ~ /^[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]+$/ ? 0 : 1) }'
}

http_post() {
    url="$1"
    timeout_sec="$2"
    if command -v wget >/dev/null 2>&1; then
        wget -qO- --post-data="" -T "$timeout_sec" "$url"
    elif command -v curl >/dev/null 2>&1; then
        curl -fsS -X POST --max-time "$timeout_sec" "$url"
    else
        echo "stage=$stage error=missing-http-client result=FAIL" >&2
        return 1
    fi
}

cleanup() {
    rc=$?
    trap - EXIT HUP INT TERM
    if [ -n "$active_snapshot" ] && [ -n "$snapshots_dir" ]; then
        if is_prom_snapshot_name "$active_snapshot"; then
            snap_dir="$snapshots_dir/$active_snapshot"
            if [ -d "$snap_dir" ] && [ ! -L "$snap_dir" ]; then
                rm -rf "$snap_dir" || true
            fi
            if [ -n "$owned_dir" ] && [ -e "$owned_dir/$active_snapshot" ] && [ ! -L "$owned_dir/$active_snapshot" ]; then
                rm -f "$owned_dir/$active_snapshot" || true
            fi
            echo "stage=snapshot-cleanup action=remove snapshot=$active_snapshot"
        fi
    fi
    if [ "$rc" -eq 0 ]; then
        echo "stage=backup-and-restore result=PASS"
    else
        echo "stage=backup-and-restore failed_stage=$stage rc=$rc result=FAIL" >&2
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
        echo "stage=verify-files error=missing-required-files-list result=FAIL" >&2
        return 1
    fi
    checked=0
    while IFS= read -r rel || [ -n "$rel" ]; do
        [ -n "$rel" ] || continue
        case "$rel" in
            /*|..|../*|*/..|*/../*)
                echo "stage=verify-files error=unsafe-relative-path path=$rel result=FAIL" >&2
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
                echo "stage=verify-files error=invalid-path-component path=$rel result=FAIL" >&2
                return 1
            fi
            cur="$cur/$part"
            if [ -L "$cur" ]; then
                echo "stage=verify-files error=symlink-not-allowed path=$rel result=FAIL" >&2
                return 1
            fi
        done
        if [ ! -f "$cur" ] || [ ! -s "$cur" ]; then
            echo "stage=verify-files error=missing-or-empty-file path=$rel result=FAIL" >&2
            return 1
        fi
        checked=$((checked + 1))
    done <"$REQUIRED_FILES_PATH"
    if [ "$checked" -eq 0 ]; then
        echo "stage=verify-files error=no-required-files-configured result=FAIL" >&2
        return 1
    fi
    echo "stage=verify-files checked=$checked result=PASS"
}

stage="prepare-scratch"
[ -d "$SCRATCH_DIR" ]
rm -rf "$SCRATCH_DIR/restored" "$SCRATCH_DIR/tsdb" "$SCRATCH_DIR/snapshot-id" "$SCRATCH_DIR/snapshot-seconds" "$SCRATCH_DIR/restored-root"
mkdir -p "$SCRATCH_DIR/tmp" "$SCRATCH_DIR/restic-cache" "$SCRATCH_DIR/restored"
export TMPDIR="$SCRATCH_DIR/tmp"
export RESTIC_CACHE_DIR="$SCRATCH_DIR/restic-cache"

stage="preflight"
[ -d "${RESTIC_REPOSITORY:-}" ]
[ -n "${RESTIC_PASSWORD:-}" ]
[ -n "${RESTIC_HOST:-}" ]
[ -n "${SOURCE_PATH:-}" ]
# Open the existing repository as-is; never call `restic init` on failure.
"$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" cat config >/dev/null
# Clear genuinely stale (>30m) locks left by crashed runs; never use --remove-all.
"$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" unlock
echo "stage=preflight result=PASS"

case "$SOURCE_MODE" in
    direct)
        stage="capture-direct"
        SOURCE_PATH="${SOURCE_PATH%/}"
        [ -d "$SOURCE_PATH" ] && [ ! -L "$SOURCE_PATH" ]
        backup_target="$SOURCE_PATH"
        snapshot_seconds=$(date -u +%s)
        echo "stage=capture-direct source=$backup_target result=PASS"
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
                    if [ -d "$stale_dir" ] && [ ! -L "$stale_dir" ]; then
                        rm -rf "$stale_dir"
                        echo "stage=stale-cleanup action=remove snapshot=$stale_name"
                    fi
                    rm -f "$marker"
                else
                    echo "stage=stale-cleanup action=skip reason=recent snapshot=$stale_name"
                fi
            done
        fi

        stage="capture-prometheus"
        [ -n "${PROMETHEUS_ADMIN_URL:-}" ]
        snap_url="${PROMETHEUS_ADMIN_URL%/}/api/v1/admin/tsdb/snapshot?skip_head=${PROMETHEUS_SKIP_HEAD}"
        snap_response=$(http_post "$snap_url" "$PROMETHEUS_SNAPSHOT_TIMEOUT")
        snap_name=$(printf '%s\n' "$snap_response" | jq -r 'if .status == "success" then (.data.name // empty) else empty end')
        if ! is_prom_snapshot_name "$snap_name"; then
            echo "stage=capture-prometheus error=invalid-snapshot-name result=FAIL" >&2
            exit 1
        fi
        snap_dir="$snapshots_dir/$snap_name"
        if [ ! -d "$snap_dir" ] || [ -L "$snap_dir" ]; then
            echo "stage=capture-prometheus error=missing-snapshot-dir snapshot=$snap_name result=FAIL" >&2
            exit 1
        fi
        mkdir -p "$owned_dir"
        : >"$owned_dir/$snap_name"
        active_snapshot="$snap_name"
        backup_target="$snap_dir"
        snapshot_seconds=$(date -u +%s)
        echo "stage=capture-prometheus snapshot=$snap_name result=PASS"
        ;;
    *)
        echo "stage=capture error=unsupported-source-mode mode=$SOURCE_MODE result=FAIL" >&2
        exit 1
        ;;
esac

stage="backup"
backup_out="$SCRATCH_DIR/tmp/backup.ndjson"
"$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" backup \
    --json \
    --host "$RESTIC_HOST" \
    --tag "$PENDING_TAG" \
    "$backup_target" >"$backup_out"

snapshot_id=$(jq -r 'select(.message_type == "summary") | .snapshot_id // empty' "$backup_out")
if ! is_hex64 "$snapshot_id"; then
    echo "stage=backup error=missing-or-invalid-snapshot-id result=FAIL" >&2
    exit 1
fi

verified_count=$("$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" snapshots --json "$snapshot_id" \
    | jq -r --arg id "$snapshot_id" '[.[] | select(.id == $id)] | length')
if [ "$verified_count" != "1" ]; then
    echo "stage=backup error=snapshot-not-found-by-id snapshot_id=$snapshot_id result=FAIL" >&2
    exit 1
fi
echo "stage=backup snapshot_id=$snapshot_id tag=$PENDING_TAG result=PASS"

stage="restore"
"$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" restore \
    --verify \
    "$snapshot_id" \
    --target "$SCRATCH_DIR/restored"

restored_root="${SCRATCH_DIR%/}/restored/${backup_target#/}"
if [ ! -d "$restored_root" ] || [ -L "$restored_root" ]; then
    echo "stage=restore error=missing-restored-root snapshot_id=$snapshot_id result=FAIL" >&2
    exit 1
fi

case "$VERIFY_MODE" in
    prometheus-tsdb)
        stage="stage-tsdb"
        symlinks=$(find "$restored_root" -type l 2>/dev/null || true)
        if [ -n "$symlinks" ]; then
            echo "stage=stage-tsdb error=symlink-in-restored-tsdb result=FAIL" >&2
            exit 1
        fi
        blocks=$(find "$restored_root" -mindepth 2 -maxdepth 2 -name meta.json -type f 2>/dev/null || true)
        if [ -z "$blocks" ]; then
            echo "stage=stage-tsdb error=no-tsdb-blocks-found result=FAIL" >&2
            exit 1
        fi
        mv "$restored_root" "$SCRATCH_DIR/tsdb"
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
        echo "stage=restore error=unsupported-verify-mode mode=$VERIFY_MODE result=FAIL" >&2
        exit 1
        ;;
esac

printf '%s\n' "$snapshot_id" >"$SCRATCH_DIR/snapshot-id"
echo "stage=restore snapshot_id=$snapshot_id result=PASS"
