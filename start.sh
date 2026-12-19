#!/usr/bin/env bash

set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PIDFILE="$PROJECT_DIR/.visual_driver.pid"
TASKFILE="$PROJECT_DIR/.visual_driver.task"
LOGFILE="$PROJECT_DIR/visual_driver.log"
PYTHON="$PROJECT_DIR/.venv/bin/python"

if [[ ! -f "$PROJECT_DIR/.env" ]]; then
    export OPENAI_BASE_URL="${OPENAI_BASE_URL:-https://generativelanguage.googleapis.com/v1beta/openai/}"
    export MODEL_NAME="${MODEL_NAME:-gemini-3.5-flash-lite}"
fi

if [[ ! -x "$PYTHON" ]]; then
    PYTHON="$(command -v python3 || true)"
fi

usage() {
    printf 'Usage: %s {start <task>|stop|status|restart [task]|server|node|migrate|bot|mcp-config|docker-up|docker-down|docker-logs}\n' "$0"
}

ensure_env_value() {
    local key="$1" value="$2"
    if [[ -s "$PROJECT_DIR/.env" && "$(tail -c 1 "$PROJECT_DIR/.env" | wc -l)" -eq 0 ]]; then
        printf '\n' >> "$PROJECT_DIR/.env"
    fi
    if ! grep -qE "^[[:space:]]*${key}=.+$" "$PROJECT_DIR/.env"; then
        sed -i "/^[[:space:]]*${key}=/d" "$PROJECT_DIR/.env"
        printf '%s=%s\n' "$key" "$value" >> "$PROJECT_DIR/.env"
    fi
}

docker_up() {
    if [[ ! -f "$PROJECT_DIR/api.key" ]]; then
        : > "$PROJECT_DIR/api.key"
        chmod 600 "$PROJECT_DIR/api.key"
    fi
    if [[ ! -f "$PROJECT_DIR/.env" ]]; then
        cp "$PROJECT_DIR/.env.central.example" "$PROJECT_DIR/.env"
        sed -i 's/^DATABASE_URL=.*/DATABASE_URL=postgresql+psycopg:\/\/visual_driver_app:generated-by-docker-up@db:5432\/visual_driver/' "$PROJECT_DIR/.env"
        sed -i 's/^ADMIN_PASSWORD=.*/ADMIN_PASSWORD=/' "$PROJECT_DIR/.env"
    fi
    local postgres_password admin_password
    postgres_password="$(openssl rand -hex 12)"
    admin_password="$(openssl rand -hex 12)"
    ensure_env_value POSTGRES_USER visual_driver
    ensure_env_value POSTGRES_PASSWORD "$postgres_password"
    ensure_env_value POSTGRES_DB visual_driver
    ensure_env_value ADMIN_USERNAME admin
    ensure_env_value ADMIN_PASSWORD "$admin_password"
    ensure_env_value WEB_PORT 8080
    ensure_env_value ARTIFACTS_DIR /app/data/artifacts

    cd "$PROJECT_DIR"
    docker compose up -d --build
    local port ready=false
    port="$(sed -n 's/^WEB_PORT=//p' "$PROJECT_DIR/.env" | tail -n 1)"
    port="${port:-8080}"
    printf 'Waiting for web panel on port %s' "$port"
    for _ in {1..60}; do
        if command -v curl >/dev/null 2>&1; then
            if curl --silent --output /dev/null "http://127.0.0.1:${port}/api/health"; then ready=true; break; fi
        elif (echo > "/dev/tcp/127.0.0.1/$port") >/dev/null 2>&1; then
            ready=true
            break
        fi
        printf '.'
        sleep 1
    done
    printf '\n'
    if [[ "$ready" != true ]]; then
        printf 'Web panel did not become ready. Inspect logs with: ./start.sh docker-logs\n' >&2
        return 1
    fi
    printf 'Web panel: http://%s:%s\n' "$(hostname -I 2>/dev/null | awk '{print $1}')" "$port"
    printf 'ADMIN_USERNAME: %s\n' "$(sed -n 's/^ADMIN_USERNAME=//p' "$PROJECT_DIR/.env" | tail -n 1)"
    printf 'ADMIN_PASSWORD: %s\n' "$(sed -n 's/^ADMIN_PASSWORD=//p' "$PROJECT_DIR/.env" | tail -n 1)"
    printf 'Start the local desktop node with: ./start.sh node\n'
}

is_running() {
    [[ -f "$PIDFILE" ]] || return 1
    local pid
    pid="$(<"$PIDFILE")"
    [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null
}

start_agent() {
    local task="$1"
    if is_running; then
        printf 'Visual Driver already running (PID %s).\n' "$(<"$PIDFILE")"
        return 0
    fi
    if [[ -z "$PYTHON" || ! -x "$PYTHON" ]]; then
        printf 'Python 3 not found. Install dependencies with: python3 -m pip install -r requirements.txt\n' >&2
        return 1
    fi
    if [[ ! -f "$PROJECT_DIR/.env" && ! -s "$PROJECT_DIR/api.key" ]]; then
        printf 'Missing API configuration. Add api.key or create %s/.env from .env.example.\n' "$PROJECT_DIR" >&2
        return 1
    fi
    if ! command -v start-stop-daemon >/dev/null 2>&1; then
        printf 'start-stop-daemon is required (install the dpkg package).\n' >&2
        return 1
    fi

    printf '%s\n' "$task" > "$TASKFILE"
    cd "$PROJECT_DIR"
    start-stop-daemon --start --background --make-pidfile --pidfile "$PIDFILE" \
        --chdir "$PROJECT_DIR" --output /dev/null --startas "$PYTHON" -- \
        -m visual_driver.agent_loop "$task" >> "$LOGFILE" 2>&1
    printf 'Visual Driver started (PID %s). Log: %s\n' "$(<"$PIDFILE")" "$LOGFILE"
}

stop_agent() {
    if ! is_running; then
        rm -f "$PIDFILE"
        printf 'Visual Driver is not running.\n'
        return 0
    fi
    local pid
    pid="$(<"$PIDFILE")"
    kill -TERM "$pid"
    for _ in {1..10}; do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PIDFILE"
            printf 'Visual Driver stopped.\n'
            return 0
        fi
        sleep 1
    done
    printf 'Process %s did not stop after SIGTERM; sending SIGKILL.\n' "$pid" >&2
    kill -KILL "$pid" 2>/dev/null || true
    rm -f "$PIDFILE"
}

status_agent() {
    if is_running; then
        printf 'Visual Driver is running (PID %s). Log: %s\n' "$(<"$PIDFILE")" "$LOGFILE"
        return 0
    fi
    rm -f "$PIDFILE"
    printf 'Visual Driver is not running.\n'
    return 1
}

stream_logs() {
    local tail_pid
    printf 'Streaming %s (press Ctrl+C to stop the agent).\n' "$LOGFILE"
    tail -n 0 -F "$LOGFILE" &
    tail_pid=$!
    trap 'kill "$tail_pid" 2>/dev/null || true; stop_agent; exit 130' INT TERM
    while is_running; do
        sleep 1
    done
    kill "$tail_pid" 2>/dev/null || true
    wait "$tail_pid" 2>/dev/null || true
    trap - INT TERM
    printf 'Agent process exited.\n'
}

case "${1:-}" in
    start)
        if [[ $# -lt 2 ]]; then usage >&2; exit 2; fi
        shift
        start_agent "$*"
        stream_logs
        ;;
    bot)
        cd "$PROJECT_DIR"
        printf 'Starting Telegram bot. Logs: %s/telegram_bot.log\n' "$PROJECT_DIR"
        "$PYTHON" -u -m visual_driver.telegram_bot 2>&1 | tee -a "$PROJECT_DIR/telegram_bot.log"
        ;;
    server)
        cd "$PROJECT_DIR"
        export PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}"
        host="${SERVER_BIND_HOST:-0.0.0.0}"
        port="${SERVER_PORT:-8080}"
        printf 'Starting control plane on http://%s:%s (LAN IPs: %s). Logs: %s/web_panel.log\n' \
            "$host" "$port" "$(hostname -I 2>/dev/null || true)" "$PROJECT_DIR"
        "$PYTHON" -u -m uvicorn visual_driver.web_panel:app --host "$host" --port "$port" --no-access-log 2>&1 | tee -a "$PROJECT_DIR/web_panel.log"
        ;;
    node)
        cd "$PROJECT_DIR"
        export PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}"
        printf 'Starting agent node %s -> %s. Logs: %s/agent_worker.log\n' \
            "${AGENT_NODE_NAME:-${NODE_NAME:-$(hostname)}}" "${SERVER_URL:-${CONTROL_PLANE_URL:-unset}}" "$PROJECT_DIR"
        "$PYTHON" -u -m visual_driver.agent_worker 2>&1 | tee -a "$PROJECT_DIR/agent_worker.log"
        ;;
    migrate)
        cd "$PROJECT_DIR"
        "$PYTHON" -m alembic -c "$PROJECT_DIR/alembic.ini" upgrade head
        ;;
    mcp-config)
        cd "$PROJECT_DIR"
        "$PYTHON" -c 'import json, os, sys; root=os.path.abspath(os.getcwd()); preferred=os.path.join(root, ".venv", "bin", "python3"); interpreter=preferred if os.path.isfile(preferred) else sys.executable; config={"mcpServers":{"ubuntu-visual-driver":{"command":interpreter,"args":["-m","visual_driver.mcp_server"],"env":{"PYTHONPATH":root,"DISPLAY":os.environ.get("DISPLAY", ":1"),"XAUTHORITY":os.environ.get("XAUTHORITY", os.path.expanduser("~/.Xauthority"))},"disabled":False,"alwaysAllow":[]}}}; print(json.dumps(config, indent=2))'
        ;;
    docker-up)
        docker_up
        ;;
    docker-down)
        cd "$PROJECT_DIR"
        docker compose down
        ;;
    docker-logs)
        cd "$PROJECT_DIR"
        docker compose logs -f server
        ;;
    stop)
        stop_agent
        ;;
    status)
        status_agent
        ;;
    restart)
        shift
        if [[ $# -gt 0 ]]; then
            task="$*"
        elif [[ -f "$TASKFILE" ]]; then
            task="$(<"$TASKFILE")"
        else
            printf 'No saved task. Usage: %s restart <task>\n' "$0" >&2
            exit 2
        fi
        stop_agent
        start_agent "$task"
        stream_logs
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac
