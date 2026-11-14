#!/bin/zsh
set -euo pipefail

# Always run from the project root where docker-compose.yml lives
cd "${0:A:h}"

usage() {
  cat <<EOF
Usage: ./docker.zsh <command> [options]

Commands:
  start [--build|-b]     Start the app container in the background (optionally rebuild)
  stop                   Stop and remove the app container
  restart [--build|-b]   Restart the app container (optionally rebuild)
  status                 Show container status
  logs                   Follow container logs
  -h, --help             Show this help message
EOF
}

ensure_docker() {
  if ! docker info > /dev/null 2>&1; then
    echo "Docker is not running. Starting Docker Desktop..."
    open -a Docker
    local retries=60
    while ! docker info > /dev/null 2>&1; do
      (( retries-- )) || {
        echo "Error: Timed out waiting for Docker Desktop to start." >&2
        exit 1
      }
      sleep 1
    done
    echo "Docker is ready."
  fi
}

parse_build_flag() {
  local flag="${1:-}"
  case "$flag" in
    "")
      return 1
      ;;
    --build|-b)
      return 0
      ;;
    *)
      echo "Unknown option: $flag" >&2
      usage
      exit 1
      ;;
  esac
}

cmd="${1:-}"
shift || true

case "$cmd" in
  start)
    ensure_docker
    if parse_build_flag "${1:-}"; then
      docker compose up -d --build
    else
      docker compose up -d
    fi
    echo "App is running at http://localhost:8080"
    ;;
  stop)
    if ! docker info > /dev/null 2>&1; then
      echo "Docker is not running; nothing to stop."
      exit 0
    fi
    docker compose down
    ;;
  restart)
    ensure_docker
    docker compose down
    if parse_build_flag "${1:-}"; then
      docker compose up -d --build
    else
      docker compose up -d
    fi
    echo "App is running at http://localhost:8080"
    ;;
  status)
    ensure_docker
    docker compose ps
    ;;
  logs)
    ensure_docker
    docker compose logs -f
    ;;
  -h|--help|"")
    usage
    [[ -n "$cmd" ]] && exit 0 || exit 1
    ;;
  *)
    echo "Unknown command: $cmd" >&2
    usage
    exit 1
    ;;
esac
