#!/usr/bin/env bash
# verity-supervisor — pidfile-based supervised restart.
#
# Watches a pidfile. When the pidfile disappears (because a new Verity
# process wrote a new one as part of its own startup), the supervisor
# SIGTERMs the old process and waits for it to exit. If the new process
# signals readiness within the timeout, the supervisor exits cleanly.
# If not, the old process is restarted with the prior code.
#
# This is the "blue/green at the process level" mechanism for Verity.
# It does NOT depend on the agent runtime — it's pure bash + signals.
#
# Usage:
#   scripts/verity-supervisor.sh start <pidfile> <command...>
#       Start a supervised process. The supervisor writes its own pid
#       to <pidfile>.supervisor and the child's pid to <pidfile>.child.
#       When the child exits, the supervisor exits too.
#
#   scripts/verity-supervisor.sh swap <pidfile> <new_command...>
#       SIGTERM the currently-running child, wait for it to exit, then
#       start <new_command> as the new child. If the new child doesn't
#       signal readiness (write its pid to <pidfile>.ready within
#       READY_TIMEOUT seconds), kill it and restart the old command.
#
#   scripts/verity-supervisor.sh status <pidfile>
#       Print whether the supervisor and child are alive.
#
#   scripts/verity-supervisor.sh stop <pidfile>
#       Stop the supervisor and child cleanly.
#
# The supervisor NEVER depends on the agent's own logic. Even if the
# agent is in a broken state, the supervisor can swap it.

set -euo pipefail

READY_TIMEOUT="${VERITY_READY_TIMEOUT:-30}"
GRACE_PERIOD="${VERITY_GRACE_PERIOD:-10}"

die() { echo "✗ $*" >&2; exit 1; }
ok()  { echo "  ok: $*"; }

cmd="${1:-}"
pidfile="${2:-}"
shift 2 || true

[[ -n "$cmd" ]] || die "usage: $0 {start|swap|status|stop} <pidfile> [command...]"
[[ -n "$pidfile" ]] || die "missing pidfile argument"

sup_pidfile="${pidfile}.supervisor"
child_pidfile="${pidfile}.child"
ready_pidfile="${pidfile}.ready"
old_cmdfile="${pidfile}.cmd"

is_running() {
    local pidfile="$1"
    [[ -f "$pidfile" ]] || return 1
    local pid
    pid="$(cat "$pidfile" 2>/dev/null || echo "")"
    [[ -n "$pid" ]] || return 1
    kill -0 "$pid" 2>/dev/null
}

wait_for_exit() {
    local pid="$1"
    local timeout="${2:-$GRACE_PERIOD}"
    local elapsed=0
    while kill -0 "$pid" 2>/dev/null; do
        if (( elapsed >= timeout )); then
            echo "    force-killing pid $pid after ${timeout}s"
            kill -KILL "$pid" 2>/dev/null || true
            return 1
        fi
        sleep 1
        elapsed=$((elapsed + 1))
    done
    return 0
}

case "$cmd" in
    start)
        # Write the command for later swap()
        printf '%s\n' "$*" > "$old_cmdfile"

        # Trap signals so we can clean up the child
        trap 'kill -TERM "$(cat "$child_pidfile" 2>/dev/null)" 2>/dev/null || true; rm -f "$sup_pidfile" "$child_pidfile" "$ready_pidfile"; exit 0' INT TERM

        echo $$ > "$sup_pidfile"
        ok "supervisor pid $$ at $sup_pidfile"

        # Run the child in background, capture its pid
        "$@" &
        child_pid=$!
        echo "$child_pid" > "$child_pidfile"
        ok "child pid $child_pid at $child_pidfile"

        # Wait for child
        wait "$child_pid" || true
        ok "child exited"
        rm -f "$sup_pidfile" "$child_pidfile" "$ready_pidfile"
        ;;

    swap)
        # Read the old command and pid
        [[ -f "$old_cmdfile" ]] || die "no prior command recorded at $old_cmdfile"
        old_cmd="$(cat "$old_cmdfile")"
        old_child="$(cat "$child_pidfile" 2>/dev/null || echo "")"

        if [[ -n "$old_child" ]] && kill -0 "$old_child" 2>/dev/null; then
            echo "  sending SIGTERM to old child (pid $old_child)"
            kill -TERM "$old_child" 2>/dev/null || true
            if wait_for_exit "$old_child" "$GRACE_PERIOD"; then
                ok "old child exited cleanly"
            else
                echo "  warn: old child force-killed"
            fi
        else
            ok "no old child running"
        fi

        # Update command file
        printf '%s\n' "$*" > "$old_cmdfile"

        # Clear any stale ready marker
        rm -f "$ready_pidfile"

        # Start the new child
        echo "  starting new child: $*"
        "$@" &
        new_child=$!
        echo "$new_child" > "$child_pidfile"
        ok "new child pid $new_child"

        # Wait for new child to signal readiness (write pid to ready_pidfile)
        elapsed=0
        while (( elapsed < READY_TIMEOUT )); do
            if [[ -f "$ready_pidfile" ]]; then
                ready_pid="$(cat "$ready_pidfile")"
                if [[ "$ready_pid" == "$new_child" ]] && kill -0 "$new_child" 2>/dev/null; then
                    ok "new child signaled readiness (pid $new_child)"
                    # Re-attach to the new child so the supervisor continues
                    # to supervise it. After swap, we don't exit — we wait
                    # for the new child like start() does.
                    echo $$ > "$sup_pidfile"
                    wait "$new_child" || true
                    ok "new child exited"
                    rm -f "$sup_pidfile" "$child_pidfile" "$ready_pidfile"
                    exit 0
                fi
            fi
            if ! kill -0 "$new_child" 2>/dev/null; then
                die "new child died before signaling readiness"
            fi
            sleep 1
            elapsed=$((elapsed + 1))
        done

        # New child didn't signal readiness within timeout.
        # Roll back: kill the new one and restart the old command.
        echo "  warn: new child did not signal readiness within ${READY_TIMEOUT}s"
        kill -TERM "$new_child" 2>/dev/null || true
        wait_for_exit "$new_child" 5 || true

        echo "  rolling back to old command: $old_cmd"
        $old_cmd &
        rollback_child=$!
        echo "$rollback_child" > "$child_pidfile"
        die "swap aborted; rolled back to old child pid $rollback_child"
        ;;

    status)
        if is_running "$sup_pidfile"; then
            ok "supervisor alive (pid $(cat "$sup_pidfile"))"
        else
            echo "  supervisor: not running"
        fi
        if is_running "$child_pidfile"; then
            ok "child alive (pid $(cat "$child_pidfile"))"
        else
            echo "  child: not running"
        fi
        if [[ -f "$ready_pidfile" ]]; then
            ok "ready marker present (pid $(cat "$ready_pidfile"))"
        else
            echo "  ready marker: not present"
        fi
        ;;

    stop)
        if is_running "$child_pidfile"; then
            kill -TERM "$(cat "$child_pidfile")" 2>/dev/null || true
            wait_for_exit "$(cat "$child_pidfile")" "$GRACE_PERIOD" || true
        fi
        if is_running "$sup_pidfile"; then
            kill -TERM "$(cat "$sup_pidfile")" 2>/dev/null || true
        fi
        rm -f "$sup_pidfile" "$child_pidfile" "$ready_pidfile"
        ok "stopped"
        ;;

    *)
        die "unknown command: $cmd (use start|swap|status|stop)"
        ;;
esac
