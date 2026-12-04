#!/bin/sh
# Create-once Argo CD Sync-Hook script for Restic repository initialization.
# Initializes ONLY an empty mounted repository; verifies existing repos without re-init.
set -eu
umask 077

RESTIC_BIN="${RESTIC_BIN:-restic}"
REQUIRE_MOUNTPOINT="${REQUIRE_MOUNTPOINT:-true}"
POD_NAME="${POD_NAME:-local}"

log_info() {
    printf 'ts=%s pod=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$POD_NAME" "$*"
}

log_err() {
    printf 'ts=%s pod=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$POD_NAME" "$*" >&2
}

is_mountpoint() {
    if command -v mountpoint >/dev/null 2>&1; then
        mountpoint -q "$1"
        return $?
    fi
    if [ -r /proc/self/mountinfo ]; then
        awk -v target="$1" '$5 == target { found = 1 } END { exit (found ? 0 : 1) }' /proc/self/mountinfo
        return $?
    fi
    return 1
}

if [ -z "${RESTIC_REPOSITORY:-}" ] || [ ! -d "$RESTIC_REPOSITORY" ]; then
    log_err "stage=init-repo error=missing-repository-dir result=FAIL"
    exit 1
fi

if [ -z "${RESTIC_PASSWORD:-}" ]; then
    log_err "stage=init-repo error=missing-restic-password result=FAIL"
    exit 1
fi

if [ "$REQUIRE_MOUNTPOINT" = "true" ] && ! is_mountpoint "$RESTIC_REPOSITORY"; then
    log_err "stage=init-repo error=repository-not-a-mountpoint result=FAIL"
    exit 1
fi

# Case 1: Repository already initialized — verify password & readable config only.
if [ -f "$RESTIC_REPOSITORY/config" ]; then
    if "$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" --no-cache --no-lock cat config >/dev/null; then
        log_info "stage=init-repo action=verify result=PASS"
        exit 0
    fi
    log_err "stage=init-repo error=existing-config-unreadable result=FAIL"
    exit 1
fi

# Case 2: No config file — refuse to initialize if any unexpected entries exist.
unexpected=""
for entry in "$RESTIC_REPOSITORY"/* "$RESTIC_REPOSITORY"/.[!.]* "$RESTIC_REPOSITORY"/..?*; do
    if [ -e "$entry" ] || [ -L "$entry" ]; then
        base=$(basename "$entry")
        if [ "$base" != "lost+found" ]; then
            unexpected="$base"
            break
        fi
    fi
done

if [ -n "$unexpected" ]; then
    log_err "stage=init-repo error=non-empty-uninitialized-repository entry=$unexpected result=FAIL"
    exit 1
fi

# Case 3: Verified empty mountpoint — initialize once and confirm read-back.
if ! "$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" --no-cache init; then
    log_err "stage=init-repo error=restic-init-failed result=FAIL"
    exit 1
fi

if ! "$RESTIC_BIN" --repo "local:$RESTIC_REPOSITORY" --no-cache --no-lock cat config >/dev/null; then
    log_err "stage=init-repo error=post-init-verify-failed result=FAIL"
    exit 1
fi

log_info "stage=init-repo action=init result=PASS"
