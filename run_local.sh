#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_FILE="$SCRIPT_DIR/app.py"
PORT="${PORT:-8080}"
PID_FILE="/tmp/opusnexus-local.pid"
LOG_FILE="/tmp/opusnexus-local.log"

find_python() {
    if [[ -x "$SCRIPT_DIR/venv/bin/python" ]]; then
        echo "$SCRIPT_DIR/venv/bin/python"
    elif [[ -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
        echo "$SCRIPT_DIR/.venv/bin/python"
    elif command -v python3 >/dev/null 2>&1; then
        command -v python3
    else
        echo "Error: No Python interpreter found (checked venv, .venv, and python3)." >&2
        exit 1
    fi
}

get_running_pids() {
    local pids=()
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(cat "$PID_FILE" 2>/dev/null || true)"
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            pids+=("$pid")
        fi
    fi

    if command -v lsof >/dev/null 2>&1; then
        while IFS= read -r lsof_pid; do
            [[ -n "$lsof_pid" ]] && pids+=("$lsof_pid")
        done < <(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)
    fi

    if [[ ${#pids[@]} -gt 0 ]]; then
        printf '%s\n' "${pids[@]}" | sort -u
    fi
}

is_running() {
    local pids
    pids="$(get_running_pids)"
    [[ -n "$pids" ]]
}

do_run() {
    if is_running; then
        echo "OpusNexus AI is already running on port $PORT (PID(s): $(get_running_pids | tr '\n' ' '))."
        echo "Use '$0 restart' to restart it or '$0 stop' to stop it."
        exit 1
    fi
    local py
    py="$(find_python)"
    echo "Starting OpusNexus AI in foreground (http://localhost:$PORT)..."
    cd "$SCRIPT_DIR"
    exec "$py" "$APP_FILE"
}

do_start() {
    if is_running; then
        echo "OpusNexus AI is already running (PID(s): $(get_running_pids | tr '\n' ' '))."
        echo "URL: http://localhost:$PORT"
        return 0
    fi

    local py
    py="$(find_python)"
    cd "$SCRIPT_DIR"

    nohup "$py" "$APP_FILE" >"$LOG_FILE" 2>&1 &
    local pid=$!
    echo "$pid" >"$PID_FILE"

    # Wait briefly for Flask to bind to the port (or fail fast)
    local attempts=0
    while [[ $attempts -lt 30 ]]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PID_FILE"
            echo "Failed to start OpusNexus AI. Recent logs:" >&2
            tail -n 30 "$LOG_FILE" >&2 || true
            exit 1
        fi
        if command -v lsof >/dev/null 2>&1 && lsof -tiTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
            echo "OpusNexus AI started (PID: $pid)."
            echo "URL:  http://localhost:$PORT"
            echo "Logs: $LOG_FILE"
            return 0
        fi
        sleep 0.5
        attempts=$((attempts + 1))
    done

    echo "OpusNexus AI started in background (PID: $pid), still initializing."
    echo "URL:  http://localhost:$PORT"
    echo "Logs: $LOG_FILE"
}

do_stop() {
    local pids
    pids="$(get_running_pids)"
    if [[ -z "$pids" ]]; then
        rm -f "$PID_FILE"
        echo "OpusNexus AI is not running."
        return 0
    fi

    echo "Stopping OpusNexus AI..."
    # Kill child processes (e.g., Flask debug reloader children) and main PIDs
    while IFS= read -r pid; do
        [[ -z "$pid" ]] && continue
        pkill -TERM -P "$pid" 2>/dev/null || true
        kill -TERM "$pid" 2>/dev/null || true
    done <<<"$pids"

    local attempts=0
    while [[ $attempts -lt 20 ]]; do
        if ! is_running; then
            rm -f "$PID_FILE"
            echo "OpusNexus AI stopped."
            return 0
        fi
        sleep 0.25
        attempts=$((attempts + 1))
    done

    # Force kill any remaining processes
    pids="$(get_running_pids)"
    while IFS= read -r pid; do
        [[ -z "$pid" ]] && continue
        pkill -KILL -P "$pid" 2>/dev/null || true
        kill -KILL "$pid" 2>/dev/null || true
    done <<<"$pids"

    rm -f "$PID_FILE"
    echo "OpusNexus AI stopped (forced)."
}

do_status() {
    local pids
    pids="$(get_running_pids)"
    if [[ -n "$pids" ]]; then
        echo "OpusNexus AI is running (PID(s): $(echo "$pids" | tr '\n' ' '))."
        echo "URL:  http://localhost:$PORT"
        echo "Logs: $LOG_FILE"
    else
        echo "OpusNexus AI is not running."
        return 1
    fi
}

do_logs() {
    if [[ ! -f "$LOG_FILE" ]]; then
        echo "No log file found at $LOG_FILE."
        exit 1
    fi
    tail -n 50 -f "$LOG_FILE"
}

usage() {
    cat <<EOF
Usage: $(basename "$0") [command]

Commands:
  start     Start the app in the background (default)
  stop      Stop the running app
  restart   Stop (if running) and start the app in the background
  run       Run the app in the foreground (Ctrl+C to stop)
  status    Show whether the app is running
  logs      Tail the background log file ($LOG_FILE)
EOF
}

CMD="${1:-start}"
case "$CMD" in
    start)
        do_start
        ;;
    stop)
        do_stop
        ;;
    restart)
        do_stop
        do_start
        ;;
    run|fg)
        do_run
        ;;
    status)
        do_status
        ;;
    logs)
        do_logs
        ;;
    -h|--help|help)
        usage
        ;;
    *)
        echo "Unknown command: $CMD" >&2
        usage >&2
        exit 1
        ;;
esac
