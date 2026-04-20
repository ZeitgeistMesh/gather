#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STACK_ENV="${STACK_ENV:-$ROOT_DIR/stack.env}"

STACK_ID="${GIA_STACK_ID:-${STACK_ID:-}}"
STACK_ID="$(echo "$STACK_ID" | tr -cs 'a-zA-Z0-9._-' '-' | sed 's/^-*//; s/-*$//')"

name_with_stack() {
  local base="$1"
  if [[ -n "$STACK_ID" ]]; then
    echo "${base}_${STACK_ID}"
  else
    echo "$base"
  fi
}

POD_NAME="$(name_with_stack "gather")"

REDIS_CONTAINER="$(name_with_stack "redis-gather")"
SIGNAL_CONTAINER="$(name_with_stack "signal-gather")"
MANTICORE_CONTAINER="$(name_with_stack "manticore-gather")"
MIGRATION_CONTAINER="$(name_with_stack "migration-gather")"
COLLECTSTATIC_CONTAINER="$(name_with_stack "collectstatic-gather")"
APP_CONTAINER="$(name_with_stack "asgi-gather")"
UR_CONTAINER="$(name_with_stack "ur-gather")"
SCHED_CONTAINER="$(name_with_stack "scheduling-gather")"
PROSODY_CONTAINER="$(name_with_stack "prosody-gather")"

REDIS_DATA_DIR="${QUADLET_REDIS_DATA_DIR:-$ROOT_DIR/.podman/gia_redis_data}"
MANTICORE_DATA_DIR="${QUADLET_MANTICORE_DATA_DIR:-$ROOT_DIR/.podman/gia_manticore_data}"
MANTICORE_RUN_DIR="${QUADLET_MANTICORE_RUN_DIR:-$ROOT_DIR/.podman/gia_manticore_run}"
WHATSAPP_DATA_DIR="${QUADLET_WHATSAPP_DATA_DIR:-$ROOT_DIR/.podman/gia_whatsapp_data}"
SQLITE_DATA_DIR="${QUADLET_SQLITE_DATA_DIR:-$ROOT_DIR/.podman/gia_sqlite_data}"
PROSODY_CONFIG_FILE=""  # resolved after load_env in start_stack
PROSODY_CERTS_DIR="${QUADLET_PROSODY_CERTS_DIR:-$ROOT_DIR/.podman/gia_prosody_certs}"
PROSODY_DATA_DIR="${QUADLET_PROSODY_DATA_DIR:-$ROOT_DIR/.podman/gia_prosody_data}"
PROSODY_LOGS_DIR="${QUADLET_PROSODY_LOGS_DIR:-$ROOT_DIR/.podman/gia_prosody_logs}"
PROSODY_IMAGE="${PROSODY_IMAGE:-docker.io/prosody/prosody:latest}"
SIGNAL_IMAGE="${SIGNAL_IMAGE:-docker.io/bbernhard/signal-cli-rest-api:0.98}"
SIGNAL_ENABLED="${SIGNAL_ENABLED:-true}"
SIGNAL_MODE="${SIGNAL_MODE:-json-rpc}"
if id code >/dev/null 2>&1; then
  PROSODY_RUN_USER_DEFAULT="$(id -u code):$(id -g code)"
else
  PROSODY_RUN_USER_DEFAULT="$(id -u):$(id -g)"
fi
PROSODY_RUN_USER="${PROSODY_RUN_USER:-$PROSODY_RUN_USER_DEFAULT}"
PROSODY_ENABLED="${PROSODY_ENABLED:-false}"
ENSURE_XMPP_SECRET_SCRIPT="$ROOT_DIR/utilities/prosody/ensure_xmpp_secret.sh"
GLOBAL_ADD_HOSTS=(
  "share.zm.is:${SHARE_HOST_IP:-100.75.12.34}"
  "c.zm.is:100.75.12.34"
)
GLOBAL_DNS_SERVERS=(
  "100.75.12.34"
)
if [[ -n "${STACK_ID}" ]]; then
  VRUN_DIR="/code/run/${STACK_ID}"
else
  VRUN_DIR="/code/run"
fi

is_true() {
  case "${1:-}" in
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn])
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

load_env() {
  set -a
  . "$STACK_ENV"
  set +a
  SIGNAL_ENABLED="${SIGNAL_ENABLED:-true}"
  PROSODY_ENABLED="${PROSODY_ENABLED:-false}"
  if [[ -x "$ENSURE_XMPP_SECRET_SCRIPT" ]]; then
    XMPP_SECRET="$("$ENSURE_XMPP_SECRET_SCRIPT" "$STACK_ENV")"
    export XMPP_SECRET
  fi
}

is_remote() {
  [[ -n "${CONTAINER_HOST:-}" ]] || [[ -n "${PODMAN_HOST:-}" ]] || [[ -n "${DOCKER_HOST:-}" ]]
}

resolve_path() {
  local path="$1"
  if [[ "$path" = /* ]]; then
    echo "$path"
  else
    echo "$ROOT_DIR/$path"
  fi
}

require_podman() {
  if ! command -v podman >/dev/null 2>&1; then
    echo "podman not found" >&2
    exit 1
  fi
}

ensure_dirs() {
  mkdir -p "$REDIS_DATA_DIR" "$MANTICORE_DATA_DIR" "$MANTICORE_RUN_DIR" "$WHATSAPP_DATA_DIR" "$SQLITE_DATA_DIR" "$VRUN_DIR" "$ROOT_DIR/signal-cli-config" "$PROSODY_CERTS_DIR" "$PROSODY_DATA_DIR" "$PROSODY_LOGS_DIR"
  chmod 0777 "$SQLITE_DATA_DIR" "$REDIS_DATA_DIR" "$MANTICORE_DATA_DIR" "$MANTICORE_RUN_DIR" "$WHATSAPP_DATA_DIR" 2>/dev/null || true
  chmod 0770 "$PROSODY_CERTS_DIR" "$PROSODY_DATA_DIR" "$PROSODY_LOGS_DIR" 2>/dev/null || true
  chmod 0770 "$VRUN_DIR" 2>/dev/null || true
}

rm_if_exists() {
  podman rm -f "$1" >/dev/null 2>&1 || true
}

wait_for_redis_socket() {
  local sock="$VRUN_DIR/redis-gather.sock"
  local i
  for i in $(seq 1 60); do
    if [[ -S "$sock" ]] && command -v redis-cli >/dev/null 2>&1; then
      if redis-cli -s "$sock" ping >/dev/null 2>&1; then
        return 0
      fi
    fi
    sleep 1
  done
  echo "redis did not become ready at $sock" >&2
  return 1
}

wait_for_socket() {
  local sock="$1"
  local i
  for i in $(seq 1 60); do
    [[ -S "$sock" ]] && return 0
    sleep 1
  done
  echo "socket did not appear at $sock" >&2
  return 1
}

run_worker_container() {
  local name="$1"
  local cmd="$2"
  local with_whatsapp="${3:-0}"
  local cpu_limit="${4:-0.5}"

  rm_if_exists "$name"
  local args=(
    --replace
    --name "$name"
    --pod "$POD_NAME"
    --cpus "$cpu_limit"
    --user "$(id -u):$(id -g)"
    --env-file "$STACK_ENV"
    --env "SIGNAL_HTTP_URL=http://127.0.0.1:8080"
    --env "APP_DATABASE_PATH=$APP_DATABASE_PATH"
    -v "$REPO_DIR:/code"
    -v "$SQLITE_DATA_DIR:/conf"
    -v "$VRUN_DIR:/var/run"
  )
  if [[ "$with_whatsapp" == "1" ]]; then
    args+=( -v "$WHATSAPP_DATA_DIR:${WHATSAPP_DB_DIR:-/var/tmp/whatsapp}" )
  fi
  podman run -d "${args[@]}" localhost/xf/python-base:latest sh -c "$cmd" >/dev/null
}

run_oneshot_container() {
  local name="$1"
  local cmd="$2"
  local with_whatsapp="${3:-0}"

  rm_if_exists "$name"
  local args=(
    --replace
    --name "$name"
    --pod "$POD_NAME"
    --cpus "0.5"
    --user "$(id -u):$(id -g)"
    --env-file "$STACK_ENV"
    --env "SIGNAL_HTTP_URL=http://127.0.0.1:8080"
    --env "APP_DATABASE_PATH=$APP_DATABASE_PATH"
    -v "$REPO_DIR:/code"
    -v "$SQLITE_DATA_DIR:/conf"
    -v "$VRUN_DIR:/var/run"
  )
  if [[ "$with_whatsapp" == "1" ]]; then
    args+=( -v "$WHATSAPP_DATA_DIR:${WHATSAPP_DB_DIR:-/var/tmp/whatsapp}" )
  fi
  podman run "${args[@]}" localhost/xf/python-base:latest sh -c "$cmd" >/dev/null
}

down_stack() {
  podman pod rm -f "$POD_NAME" >/dev/null 2>&1 || true
  rm_if_exists "$REDIS_CONTAINER"
  rm_if_exists "$SIGNAL_CONTAINER"
  rm_if_exists "$MANTICORE_CONTAINER"
  rm_if_exists "$MIGRATION_CONTAINER"
  rm_if_exists "$COLLECTSTATIC_CONTAINER"
  rm_if_exists "$APP_CONTAINER"
  rm_if_exists "$UR_CONTAINER"
  rm_if_exists "$SCHED_CONTAINER"
  rm_if_exists "$PROSODY_CONTAINER"
}

start_stack() {
  require_podman
  load_env
  PROSODY_CONFIG_FILE="${QUADLET_PROSODY_CONFIG_FILE:-$ROOT_DIR/utilities/prosody/prosody.cfg.lua}"
  REPO_DIR="$(resolve_path "$REPO_DIR")"
  APP_DATABASE_FILE="$(resolve_path "$APP_DATABASE_FILE")"
  APP_DATABASE_BASENAME="$(basename "$APP_DATABASE_FILE")"
  APP_DATABASE_PATH="/conf/$APP_DATABASE_BASENAME"
  HOST_DATABASE_FILE="$SQLITE_DATA_DIR/$APP_DATABASE_BASENAME"
  APP_LOCAL_SETTINGS="$(resolve_path "$APP_LOCAL_SETTINGS")"
  ensure_dirs
  if [[ "$APP_DATABASE_FILE" != "$HOST_DATABASE_FILE" ]] && [[ -f "$APP_DATABASE_FILE" ]] && [[ ! -f "$HOST_DATABASE_FILE" ]]; then
    cp "$APP_DATABASE_FILE" "$HOST_DATABASE_FILE"
  fi
  touch "$HOST_DATABASE_FILE"
  chmod 0666 "$HOST_DATABASE_FILE" 2>/dev/null || true
  down_stack
  # Brief pause so the OS releases port bindings from the previous Prosody
  # process before new containers try to bind them.
  sleep 2

  local port_offset="${GIA_STACK_PORT_OFFSET:-}"
  if [[ -z "$port_offset" && -n "$STACK_ID" ]]; then
    port_offset="$(( $(printf '%s' "$STACK_ID" | cksum | awk '{print $1}') % 500 + 1 ))"
  fi
  port_offset="${port_offset:-0}"
  local signal_port="${SIGNAL_PUBLIC_PORT:-$((8080 + port_offset))}"
  local prosody_c2s_port="${PROSODY_PUBLIC_C2S_PORT:-5222}"
  local prosody_s2s_port="${PROSODY_PUBLIC_S2S_PORT:-5269}"
  local prosody_component_port="${PROSODY_PUBLIC_COMPONENT_PORT:-8888}"
  local prosody_http_port="${PROSODY_PUBLIC_HTTP_PORT:-5280}"

  local pod_args=(--name "$POD_NAME")
  if is_true "$SIGNAL_ENABLED"; then
    pod_args+=( -p "${signal_port}:8080" )
  fi
  for dns_server in "${GLOBAL_DNS_SERVERS[@]}"; do
    pod_args+=( --dns "$dns_server" )
  done
  for host_entry in "${GLOBAL_ADD_HOSTS[@]}"; do
    pod_args+=( --add-host "$host_entry" )
  done
  if [[ "$PROSODY_ENABLED" == "true" ]]; then
    pod_args+=(
      -p "${prosody_c2s_port}:5222"
      -p "${prosody_s2s_port}:5269"
      -p "${prosody_component_port}:8888"
      -p "${prosody_http_port}:5280"
    )
  fi
  podman pod create --userns keep-id "${pod_args[@]}" >/dev/null

  podman run -d \
    --replace \
    --name "$REDIS_CONTAINER" \
    --pod "$POD_NAME" \
    --cpus "0.1" \
    --user "$(id -u):$(id -g)" \
    -v "$REPO_DIR/docker/redis.conf:/etc/redis.conf:ro" \
    -v "$REDIS_DATA_DIR:/data" \
    -v "$VRUN_DIR:/var/run" \
    docker.io/library/redis:latest \
    redis-server /etc/redis.conf >/dev/null

  podman run -d \
    --replace \
    --name "$MANTICORE_CONTAINER" \
    --pod "$POD_NAME" \
    --cpus "0.3" \
    --user "0:0" \
    -v "$MANTICORE_DATA_DIR:/var/lib/manticore" \
    -v "$MANTICORE_RUN_DIR:/run/manticore" \
    -v "$MANTICORE_RUN_DIR:/var/run/mysqld" \
    docker.io/manticoresearch/manticore:latest >/dev/null

  if [[ "$PROSODY_ENABLED" == "true" ]]; then
    podman run -d \
      --replace \
      --name "$PROSODY_CONTAINER" \
      --pod "$POD_NAME" \
      --cpus "0.2" \
      --env-file "$STACK_ENV" \
      --user "$PROSODY_RUN_USER" \
      --entrypoint prosody \
      -v "$PROSODY_CONFIG_FILE:/etc/prosody/prosody.cfg.lua:ro" \
      -v "$PROSODY_CERTS_DIR:/etc/prosody/certs" \
      -v "$PROSODY_DATA_DIR:/var/lib/prosody" \
      -v "$PROSODY_LOGS_DIR:/var/log/prosody" \
      -v "$VRUN_DIR:/var/run" \
      -v "$REPO_DIR:/code" \
      "$PROSODY_IMAGE" \
      -F >/dev/null
  fi

  wait_for_redis_socket

  run_oneshot_container "$MIGRATION_CONTAINER" ". /venv/bin/activate && python manage.py migrate --noinput"
  run_oneshot_container "$COLLECTSTATIC_CONTAINER" ". /venv/bin/activate && python manage.py collectstatic --noinput"

  run_worker_container "$APP_CONTAINER" "rm -f /var/run/asgi-gather.sock && umask 007 && . /venv/bin/activate && exec python -m hypercorn app.asgi:application --bind unix:/var/run/asgi-gather.sock --workers 1" 1 0.5
  run_worker_container "$UR_CONTAINER" ". /venv/bin/activate && python manage.py ur" 1 0.5
  run_worker_container "$SCHED_CONTAINER" ". /venv/bin/activate && python manage.py scheduling" 0 0.3
  if is_true "$SIGNAL_ENABLED"; then
    podman run -d \
      --replace \
      --name "$SIGNAL_CONTAINER" \
      --pod "$POD_NAME" \
      --cpus "0.2" \
      --user "0:0" \
      -e "MODE=$SIGNAL_MODE" \
      -e "RECEIVE_WEBHOOK_URL=$SIGNAL_RECEIVE_WEBHOOK_URL" \
      -e SIGNAL_CLI_UID="$(id -u)" \
      -e SIGNAL_CLI_GID="$(id -g)" \
      -e SIGNAL_CLI_CHOWN_ON_STARTUP=false \
      -v "$ROOT_DIR/signal-cli-config:/home/.local/share/signal-cli" \
      "$SIGNAL_IMAGE" >/dev/null
  fi
  wait_for_socket "$VRUN_DIR/asgi-gather.sock"
}

render_units() {
  python3 "$ROOT_DIR/scripts/quadlet/render_units.py" --stack-env "$STACK_ENV"
}

case "${1:-}" in
  install)
    render_units
    ;;
  up)
    start_stack
    WATCHDOG_LOG="$ROOT_DIR/.podman/watchdog.log"
    WATCHDOG_PID_FILE="$ROOT_DIR/.podman/watchdog.pid"
    if [[ -f "$WATCHDOG_PID_FILE" ]]; then
      old_pid="$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)"
      if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
        kill "$old_pid" 2>/dev/null || true
      fi
      rm -f "$WATCHDOG_PID_FILE"
    fi
    nohup bash "$ROOT_DIR/scripts/quadlet/watchdog.sh" >> "$WATCHDOG_LOG" 2>&1 &
    echo $! > "$WATCHDOG_PID_FILE"
    echo "Gather stack started (watchdog PID $(cat "$WATCHDOG_PID_FILE")). Use 'make log' to follow logs."
    ;;
  down)
    require_podman
    WATCHDOG_PID_FILE="$ROOT_DIR/.podman/watchdog.pid"
    if [[ -f "$WATCHDOG_PID_FILE" ]]; then
      old_pid="$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)"
      if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
        kill "$old_pid" 2>/dev/null || true
      fi
      rm -f "$WATCHDOG_PID_FILE"
    fi
    down_stack
    ;;
  restart)
    start_stack
    ;;
  status)
    require_podman
    load_env
    podman pod ps --format "table {{.Name}}\t{{.Status}}" | grep -E "^$POD_NAME\b" || true
    podman ps --format "table {{.Names}}\t{{.Status}}" | grep -E "^($APP_CONTAINER|$UR_CONTAINER|$SCHED_CONTAINER|$REDIS_CONTAINER|$SIGNAL_CONTAINER|$MANTICORE_CONTAINER|$PROSODY_CONTAINER)\b" || true
    ;;
  logs)
    require_podman
    load_env
    if is_remote; then
      podman logs -f "$APP_CONTAINER"
    else
      log_targets=("$APP_CONTAINER" "$UR_CONTAINER" "$SCHED_CONTAINER" "$REDIS_CONTAINER" "$MANTICORE_CONTAINER")
      if is_true "$SIGNAL_ENABLED"; then
        log_targets+=("$SIGNAL_CONTAINER")
      fi
      if [[ "$PROSODY_ENABLED" == "true" ]]; then
        log_targets+=("$PROSODY_CONTAINER")
      fi
      podman logs -f "${log_targets[@]}"
    fi
    ;;
  watch)
    require_podman
    load_env
    exec "$ROOT_DIR/scripts/quadlet/watchdog.sh"
    ;;
  *)
    echo "Usage: $0 {install|up|down|restart|status|logs|watch}" >&2
    exit 2
    ;;
esac
