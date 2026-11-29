#!/usr/bin/env bash
#
# Capture evidence when the control loop stalls.
#
# Run this on the production host as soon as the controller stops responding:
#
#   ./deploy/capture-stall.sh
#
# If the data directory is not ./data, set EVSE_DATA_DIR first:
#
#   EVSE_DATA_DIR=/srv/evse-controller/data ./deploy/capture-stall.sh
#
# The script collects process state, memory/disk pressure, kernel messages,
# network sockets and the evse.log* files.  It does not restart anything.
# Some kernel details (/proc/PID/stack, dmesg) need root; run with sudo if you
# want those included.

set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DATA_DIR="${EVSE_DATA_DIR:-$ROOT/data}"
LOG_DIR="${EVSE_LOG_DIR:-$DATA_DIR/logs}"
OUT="${1:-$ROOT/stall-capture-$(date +%Y%m%d-%H%M%S)}"

mkdir -p "$OUT" || exit 1

note() {
    printf '%s\n' "$*" | tee -a "$OUT/capture.log"
}

# Run a command, recording failures instead of stopping the capture.
capture() {
    local name="$1"
    shift
    {
        printf '$ %s\n\n' "$*"
        "$@"
    } > "$OUT/$name" 2>&1 || true
}

PID="$(pgrep -f 'evse_controller\.app|evse_controller\.smart_evse_controller' 2>/dev/null | head -n 1 || true)"
if [ -z "$PID" ]; then
    PID="$(pgrep -f 'evse_controller' 2>/dev/null | head -n 1 || true)"
fi

note "Capturing at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
note "Host: $(hostname 2>/dev/null || echo unknown)"
note "Data directory: $DATA_DIR"
note "Log directory: $LOG_DIR"
note "Controller PID: ${PID:-not found}"

{
    date -u +%Y-%m-%dT%H:%M:%SZ
    uname -a
    uptime
    free -h
    df -h
} > "$OUT/summary.txt" 2>&1

capture ps.txt ps -eo pid,ppid,stat,pcpu,pmem,etime,wchan:24,cmd --sort=-pcpu
if command -v top >/dev/null 2>&1; then
    top -b -n 1 2>/dev/null | head -n 60 > "$OUT/top.txt" || true
fi
if command -v vmstat >/dev/null 2>&1; then
    vmstat 1 3 > "$OUT/vmstat.txt" 2>&1 || true
fi
if command -v iostat >/dev/null 2>&1; then
    iostat -x 1 2 > "$OUT/iostat.txt" 2>&1 || true
fi

if command -v ss >/dev/null 2>&1; then
    ss -tan > "$OUT/sockets.txt" 2>&1 || true
elif command -v netstat >/dev/null 2>&1; then
    netstat -an > "$OUT/sockets.txt" 2>&1 || true
fi

# Kernel messages often show OOM kills, disk errors or network resets.
if dmesg -T > "$OUT/dmesg.txt" 2>/dev/null; then
    tail -n 100 "$OUT/dmesg.txt" > "$OUT/dmesg-tail.txt"
else
    echo "dmesg needs root; rerun with sudo to include it." > "$OUT/dmesg.txt"
fi
if command -v journalctl >/dev/null 2>&1; then
    journalctl -k -n 100 --no-pager > "$OUT/journal-kernel.txt" 2>&1 || true
fi

if [ -n "$PID" ] && [ -d "/proc/$PID" ]; then
    {
        printf 'PID: %s\n\n' "$PID"
        tr '\0' ' ' < "/proc/$PID/cmdline" 2>/dev/null
        printf '\n'
    } > "$OUT/process.txt"
    capture proc-status.txt cat "/proc/$PID/status"
    capture proc-wchan.txt cat "/proc/$PID/wchan"
    capture proc-io.txt cat "/proc/$PID/io"
    capture proc-limits.txt cat "/proc/$PID/limits"
    capture proc-fds.txt sh -c "ls -l /proc/$PID/fd 2>/dev/null | head -n 100"
    if [ -r "/proc/$PID/stack" ]; then
        cat "/proc/$PID/stack" > "$OUT/proc-kernel-stack.txt" 2>&1 || true
    else
        echo "Kernel stack needs root; rerun with sudo to include it." \
            > "$OUT/proc-kernel-stack.txt"
    fi
fi

# Preserve the complete log set and make the stall markers easy to find.
if [ -d "$LOG_DIR" ]; then
    ls -lh "$LOG_DIR" > "$OUT/log-files.txt" 2>&1 || true
    if ls "$LOG_DIR"/evse.log* >/dev/null 2>&1; then
        mkdir -p "$OUT/logs"
        ( cd "$LOG_DIR" && tar czf "$OUT/evse-logs.tar.gz" evse.log* ) \
            > "$OUT/log-archive.log" 2>&1 || true
        grep -Hn "CONTROL LOOP STALLED" "$LOG_DIR"/evse.log* \
            > "$OUT/stall-markers.txt" 2>&1 || true
        tail -n 2000 "$LOG_DIR/evse.log" > "$OUT/evse-tail.log" 2>/dev/null || true
    else
        echo "No evse.log* files found in $LOG_DIR" > "$OUT/log-files.txt"
    fi
else
    echo "Log directory not found: $LOG_DIR" > "$OUT/log-files.txt"
fi

cat > "$OUT/README.txt" <<EOF
Stall capture taken at $(date -u +%Y-%m-%dT%H:%M:%SZ)

Important files:
  stall-markers.txt       every CONTROL LOOP STALLED line
  evse-logs.tar.gz        the complete evse.log* set
  evse-tail.log           the last 2,000 lines of the current log
  ps.txt / top.txt        process and CPU state
  dmesg-tail.txt          recent kernel messages (if permitted)
  proc-kernel-stack.txt   kernel stack for the controller (if root)

Copy the whole directory or the .tar.gz next to it back to the development
system for analysis.  Do not restart the controller before copying if you can
avoid it, so the live state is preserved.
EOF

ARCHIVE="${OUT}.tar.gz"
if tar czf "$ARCHIVE" -C "$(dirname "$OUT")" "$(basename "$OUT")" 2>/dev/null; then
    note "Capture archive: $ARCHIVE"
else
    note "Could not create $ARCHIVE; copy the directory instead."
fi
note "Capture directory: $OUT"
note "Start with: $OUT/stall-markers.txt and $OUT/evse-logs.tar.gz"
