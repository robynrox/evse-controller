#!/usr/bin/env bash
#
# One-command container management for EVSE Controller.
#
#   ./deploy/evse-container.sh install    # build, start and wait for health
#   ./deploy/evse-container.sh up|down|restart|status|logs
#   ./deploy/evse-container.sh backup [file.tar.gz]
#   ./deploy/evse-container.sh restore file.tar.gz
#
# Works with Docker Compose, docker-compose and Podman's compose providers.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

COMPOSE=()
# docker compose and docker-compose support -T.  podman-compose does not.
RUN_TTY=(-T)

die() {
    echo "error: $*" >&2
    exit 1
}

detect_compose() {
    if command -v docker >/dev/null 2>&1; then
        if docker compose version >/dev/null 2>&1; then
            COMPOSE=(docker compose)
            return 0
        fi
        if command -v docker-compose >/dev/null 2>&1; then
            COMPOSE=(docker-compose)
            return 0
        fi
    fi
    if command -v podman >/dev/null 2>&1; then
        if podman compose version >/dev/null 2>&1; then
            COMPOSE=(podman compose)
            return 0
        fi
        if command -v podman-compose >/dev/null 2>&1; then
            COMPOSE=(podman-compose)
            RUN_TTY=()
            return 0
        fi
    fi
    return 1
}

compose() {
    "${COMPOSE[@]}" "$@"
}

# Run a one-off command in the controller image, without a TTY when the
# provider supports disabling it (so archives are not corrupted).
compose_run() {
    if [ "${#RUN_TTY[@]}" -gt 0 ]; then
        compose run "${RUN_TTY[@]}" "$@"
    else
        compose run "$@"
    fi
}

wait_for_health() {
    local url="http://127.0.0.1:5000/healthz"
    local attempt

    if ! command -v curl >/dev/null 2>&1; then
        echo "curl is not installed; skipping the health wait."
        return 0
    fi

    printf 'Waiting for the controller to become healthy'
    for attempt in $(seq 1 60); do
        if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
            printf ' ok\n'
            return 0
        fi
        printf '.'
        sleep 2
    done
    printf '\n'
    echo "Controller did not report healthy at $url." >&2
    compose logs --tail 80 controller >&2 || true
    return 1
}

install_cmd() {
    compose build
    compose up -d
    wait_for_health
    cat <<EOF

EVSE Controller is running.

  Configure it:  http://localhost:5000/config
  Status API:    http://localhost:5000/api/status
  Logs:          ./deploy/evse-container.sh logs
  Stop:          ./deploy/evse-container.sh down

The data volume is persistent and survives upgrades and restarts.
Back it up with: ./deploy/evse-container.sh backup
EOF
}

backup_cmd() {
    local output="${1:-backups/evse-controller-$(date +%Y%m%d-%H%M%S).tar.gz}"
    local dir
    dir="$(dirname "$output")"
    mkdir -p "$dir"

    echo "Backing up the controller data volume to $output"
    # Run tar inside a throwaway container so the volume name and mount are
    # exactly the ones compose uses, without needing the service to be up.
    if ! compose_run --rm --no-deps --entrypoint sh controller \
        -c 'tar czf - -C /c/data .' > "$output"; then
        rm -f "$output"
        die "backup failed"
    fi
    if [ ! -s "$output" ]; then
        rm -f "$output"
        die "backup produced an empty archive"
    fi
    chmod 600 "$output"
    echo "Backup complete: $output"
}

restore_cmd() {
    local input="${1:-}"
    [ -n "$input" ] || die "usage: $0 restore <backup.tar.gz>"
    [ -f "$input" ] || die "backup not found: $input"

    echo "Stopping the controller before restoring $input"
    compose stop controller || true
    echo "Restoring the data volume"
    compose_run --rm --no-deps --entrypoint sh controller \
        -c 'tar xzf - -C /c/data' < "$input"
    echo "Starting the controller"
    compose up -d controller
    wait_for_health
    echo "Restore complete."
}

usage() {
    cat <<EOF
Usage: $0 <command> [args]

Commands:
  install              Build the image, start the service and wait for health
  up                   Start the service in the background
  down                 Stop and remove the service (the data volume is kept)
  restart              Restart the service
  status               Show container status
  logs                 Follow the controller logs
  build                Rebuild the image
  backup [file]        Archive the data volume (default: backups/<timestamp>.tar.gz)
  restore <file>       Stop, restore the data volume and start the service

Runtime: Docker Compose, docker-compose, podman compose or podman-compose.
EOF
}

main() {
    local command="${1:-}"
    shift || true

    if ! detect_compose; then
        die "no container compose runtime found (install Docker or Podman with Compose support)"
    fi

    case "$command" in
        install) install_cmd ;;
        up) compose up -d ;;
        down) compose down ;;
        restart) compose restart ;;
        status) compose ps ;;
        logs) compose logs -f --tail 200 controller ;;
        build) compose build ;;
        backup) backup_cmd "$@" ;;
        restore) restore_cmd "$@" ;;
        ""|-h|--help|help) usage ;;
        *) usage; die "unknown command: $command" ;;
    esac
}

main "$@"
