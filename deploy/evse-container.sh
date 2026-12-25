#!/usr/bin/env bash
#
# One-command container management for EVSE Controller.
#
#   ./deploy/evse-container.sh install [options]
#   ./deploy/evse-container.sh up|down|restart|status|logs|pull|build
#   ./deploy/evse-container.sh update
#   ./deploy/evse-container.sh backup [file.tar.gz]
#   ./deploy/evse-container.sh restore file.tar.gz
#
# Works with Docker Compose, docker-compose and Podman's compose providers.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

ENV_FILE="$ROOT/.env"
COMPOSE=()
ENGINE=docker

die() {
    echo "error: $*" >&2
    exit 1
}

detect_compose() {
    local requested="${EVSE_CONTAINER_ENGINE:-}"
    case "$requested" in
        ""|docker|podman) ;;
        *) die "EVSE_CONTAINER_ENGINE must be docker or podman" ;;
    esac

    if [ "$requested" != "podman" ] && command -v docker >/dev/null 2>&1; then
        if docker info >/dev/null 2>&1; then
            if docker compose version >/dev/null 2>&1; then
                COMPOSE=(docker compose)
                ENGINE=docker
                return 0
            fi
            if command -v docker-compose >/dev/null 2>&1; then
                COMPOSE=(docker-compose)
                ENGINE=docker
                return 0
            fi
        elif [ -z "$requested" ] && command -v podman >/dev/null 2>&1; then
            echo "Docker CLI found but its daemon is not running; trying Podman." >&2
        fi
    fi

    if [ "$requested" != "docker" ] && command -v podman >/dev/null 2>&1; then
        if podman info >/dev/null 2>&1; then
            # Prefer podman-compose.  The `podman compose` wrapper talks to
            # the Podman API socket, which is often not enabled on a fresh
            # rootless install; podman-compose drives the Podman CLI and
            # works without that socket.
            if command -v podman-compose >/dev/null 2>&1; then
                COMPOSE=(podman-compose)
                ENGINE=podman
                return 0
            fi
            if podman compose version >/dev/null 2>&1; then
                COMPOSE=(podman compose)
                ENGINE=podman
                return 0
            fi
        fi
    fi
    return 1
}

compose() {
    "${COMPOSE[@]}" "$@"
}

# Run a one-off command against the controller data mount.  This deliberately
# avoids `compose run`: podman-compose 1.0.6 mangles the compose healthcheck
# command when constructing that one-off `podman run`, which broke backup and
# restore.  A direct engine run is simpler and works for a named volume or a
# bind-mounted path.
run_data_container_on() {
    local source="$1" image
    shift
    image="$(get_env EVSE_IMAGE ghcr.io/robynrox/evse-controller:latest)"
    "$ENGINE" run --rm -i -v "${source}:/c/data" \
        --entrypoint sh "$image" "$@"
}

run_data_container() {
    local source
    source="$(get_env EVSE_DATA_VOLUME evse-data)"
    if [ "$source" = "evse-data" ]; then
        # The compose file gives the logical volume this explicit name.
        source="evse-controller_data"
    fi
    run_data_container_on "$source" "$@"
}

get_env() {
    local key="$1" default="$2" value=""
    if [ -f "$ENV_FILE" ]; then
        value="$(sed -n "s/^${key}=//p" "$ENV_FILE" | tail -n 1)"
        value="${value%\"}"
        value="${value#\"}"
    fi
    printf '%s' "${value:-$default}"
}

set_env() {
    local key="$1" value="$2" tmp
    touch "$ENV_FILE"
    tmp="$(mktemp "${ENV_FILE}.XXXXXX")"
    grep -v "^${key}=" "$ENV_FILE" > "$tmp" || true
    printf '%s="%s"\n' "$key" "$value" >> "$tmp"
    mv "$tmp" "$ENV_FILE"
}

absolute_path() {
    case "$1" in
        /*) printf '%s' "$1" ;;
        *) printf '%s/%s' "$ROOT" "$1" ;;
    esac
}

port_in_use() {
    local port="$1"
    if command -v lsof >/dev/null 2>&1; then
        lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 \
            && return 0
    fi
    if command -v ss >/dev/null 2>&1; then
        ss -ltn "sport = :$port" 2>/dev/null \
            | tail -n +2 | grep -q . && return 0
    fi
    if command -v netstat >/dev/null 2>&1; then
        netstat -ltn 2>/dev/null \
            | awk -v port=":$port" '$4 ~ port"$" { found=1 } END { exit !found }' \
            && return 0
    fi
    # Last resort for minimal hosts.  This only checks IPv4 localhost, but
    # lsof/ss/netstat are available on the supported platforms.
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
        exec 3>&- 3<&-
        return 0
    fi
    return 1
}

next_free_port() {
    local start="$1" exclude="${2:-}" candidate="$1" attempt
    for attempt in $(seq 1 50); do
        if [ "$candidate" != "$exclude" ] && ! port_in_use "$candidate"; then
            printf '%s' "$candidate"
            return 0
        fi
        candidate=$((candidate + 1))
    done
    return 1
}

ensure_ports() {
    local port fallback auto_port=0 auto_fallback=0
    port="$(get_env EVSE_HTTP_PORT '')"
    fallback="$(get_env EVSE_HTTP_FALLBACK_PORT '')"

    if [ -z "$port" ]; then
        port="$(next_free_port 5000 "")" \
            || die "could not find a free HTTP port starting at 5000"
        set_env EVSE_HTTP_PORT "$port"
        auto_port=1
    fi
    if [ -z "$fallback" ]; then
        fallback="$(next_free_port $((port + 1)) "$port")" \
            || die "could not find a free fallback HTTP port"
        set_env EVSE_HTTP_FALLBACK_PORT "$fallback"
        auto_fallback=1
    fi
    if [ "$fallback" = "$port" ]; then
        die "primary and fallback HTTP ports must differ"
    fi
    if [ "$auto_port" = "1" ] || [ "$auto_fallback" = "1" ]; then
        echo "Using host ports ${port} (primary) and ${fallback} (fallback)."
    fi
}

health_ports() {
    local configured_port configured_fallback port seen=""
    if [ "$(get_env EVSE_NETWORK_MODE bridge)" = "host" ]; then
        printf '5000\n5001\n'
        return
    fi
    configured_port="$(get_env EVSE_HTTP_PORT 5000)"
    configured_fallback="$(get_env EVSE_HTTP_FALLBACK_PORT 5001)"
    for port in "$configured_port" "$configured_fallback"; do
        case " $seen " in
            *" $port "*) ;;
            *) printf '%s\n' "$port"; seen="$seen $port" ;;
        esac
    done
}

wait_for_health() {
    local attempt port
    local ports
    ports="$(health_ports)"

    if ! command -v curl >/dev/null 2>&1; then
        echo "curl is not installed; skipping the host health wait."
        echo "The container's own healthcheck still runs."
        return 0
    fi

    printf 'Waiting for the controller to become healthy'
    for attempt in $(seq 1 60); do
        for port in $ports; do
            if curl -fsS --max-time 2 "http://127.0.0.1:${port}/healthz" \
                >/dev/null 2>&1; then
                printf ' ok\n'
                return 0
            fi
        done
        printf '.'
        sleep 2
    done
    printf '\n'
    echo "Controller did not report healthy on ports: $(echo $ports)" >&2
    compose logs --tail 80 controller >&2 || true
    return 1
}

set_build_env() {
    EVSE_BUILD_COMMIT="$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || true)"
    EVSE_BUILD_REF="$(git -C "$ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    EVSE_BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    if [ -n "$EVSE_BUILD_COMMIT" ]; then
        if [ -n "$(git -C "$ROOT" status --porcelain --untracked-files=no 2>/dev/null || true)" ]; then
            EVSE_BUILD_DIRTY=true
        else
            EVSE_BUILD_DIRTY=false
        fi
    else
        EVSE_BUILD_DIRTY=""
    fi
    export EVSE_BUILD_COMMIT EVSE_BUILD_REF EVSE_BUILD_TIME EVSE_BUILD_DIRTY
}

pull_or_build() {
    set_build_env
    local force_build="${1:-0}"
    if [ "$force_build" = "1" ]; then
        echo "Building the image from source."
        compose build
        set_env EVSE_IMAGE_MODE build
        return
    fi
    echo "Pulling the published image (falls back to a local build)."
    if compose pull controller; then
        set_env EVSE_IMAGE_MODE pull
    else
        echo "Prebuilt image unavailable; building from source."
        compose build
        set_env EVSE_IMAGE_MODE build
    fi
}

install_cmd() {
    local data_volume="" network_mode="" port="" fallback_port=""
    local tag="" timezone="" force_build=0

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --data-dir)
                [ "$#" -ge 2 ] || die "--data-dir needs a path"
                data_volume="$2"
                shift 2
                ;;
            --host-network)
                network_mode=host
                shift
                ;;
            --port)
                [ "$#" -ge 2 ] || die "--port needs a number"
                port="$2"
                shift 2
                ;;
            --fallback-port)
                [ "$#" -ge 2 ] || die "--fallback-port needs a number"
                fallback_port="$2"
                shift 2
                ;;
            --tag)
                [ "$#" -ge 2 ] || die "--tag needs an image tag"
                tag="$2"
                shift 2
                ;;
            --timezone)
                [ "$#" -ge 2 ] || die "--timezone needs a value"
                timezone="$2"
                shift 2
                ;;
            --build)
                force_build=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                die "unknown install option: $1"
                ;;
        esac
    done

    if { [ "$network_mode" = "host" ] || [ "$(get_env EVSE_NETWORK_MODE bridge)" = "host" ]; } \
        && { [ -n "$port" ] || [ -n "$fallback_port" ]; }; then
        echo "Host networking uses the app's own ports; port options are ignored." >&2
        port=""
        fallback_port=""
    fi

    if [ -n "$data_volume" ]; then
        data_volume="$(absolute_path "$data_volume")"
        mkdir -p "$data_volume"
        set_env EVSE_DATA_VOLUME "$data_volume"
    fi
    if [ -n "$network_mode" ]; then
        set_env EVSE_NETWORK_MODE "$network_mode"
    fi
    if [ -n "$port" ]; then
        case "$port" in
            ''|*[!0-9]*) die "--port must be a number" ;;
        esac
        set_env EVSE_HTTP_PORT "$port"
    fi
    if [ -n "$fallback_port" ]; then
        case "$fallback_port" in
            ''|*[!0-9]*) die "--fallback-port must be a number" ;;
        esac
        set_env EVSE_HTTP_FALLBACK_PORT "$fallback_port"
    fi
    if [ "$(get_env EVSE_NETWORK_MODE bridge)" != "host" ]; then
        ensure_ports
    fi
    if [ -n "$tag" ]; then
        set_env EVSE_IMAGE "ghcr.io/robynrox/evse-controller:${tag}"
    fi
    if [ -n "$timezone" ]; then
        set_env TZ "$timezone"
    fi

    pull_or_build "$force_build"
    compose up -d
    wait_for_health

    local url_port data_location
    if [ "$(get_env EVSE_NETWORK_MODE bridge)" = "host" ]; then
        # The app binds 5000, or 5001 if 5000 is already in use on the host.
        url_port=5000
    else
        url_port="$(get_env EVSE_HTTP_PORT 5000)"
    fi
    data_location="$(get_env EVSE_DATA_VOLUME evse-data)"
    cat <<EOF

EVSE Controller is running.

  Configure it:  http://localhost:${url_port}/config
  Status API:    http://localhost:${url_port}/api/status
  Logs:          ./deploy/evse-container.sh logs
  Stop:          ./deploy/evse-container.sh down

  Data:          ${data_location}
  Backups:       ./deploy/evse-container.sh backup

The data location is persistent and survives upgrades and restarts.
EOF
}

build_cmd() {
    set_build_env
    echo "Building the image from source."
    compose build
    # Subsequent updates must rebuild from this checkout instead of pulling
    # the published image and silently replacing the local build.
    set_env EVSE_IMAGE_MODE build
    echo "Image built. Run './deploy/evse-container.sh update' (or recreate" >&2
    echo "the container) to use it; 'restart' keeps the existing image." >&2
}

update_cmd() {
    local old_image="" mode
    set_build_env
    # Do not choose new host ports here.  The old container may still be
    # holding 5000/5001, and an update must recreate the existing mapping
    # rather than quietly moving the UI somewhere else.
    old_image="$(compose images -q controller 2>/dev/null | head -n 1 || true)"
    mode="$(get_env EVSE_IMAGE_MODE pull)"

    backup_cmd

    if [ "$mode" = "build" ]; then
        echo "Rebuilding the local image."
        compose build || die "could not rebuild the image"
    else
        echo "Pulling the configured image."
        compose pull controller || die "could not pull the updated image"
    fi

    compose up -d --force-recreate
    if wait_for_health; then
        echo "Update complete."
        return
    fi

    echo "The updated controller did not become healthy." >&2
    if [ -n "$old_image" ]; then
        echo "Rolling back to the previous image." >&2
        "$ENGINE" tag "$old_image" "evse-controller:rollback" || true
        EVSE_IMAGE="evse-controller:rollback" compose up -d --force-recreate
        if wait_for_health; then
            echo "Rolled back to the previous image." >&2
            echo "The pre-update backup is in ./backups/." >&2
            exit 1
        fi
        echo "Rollback also failed to become healthy; see the logs." >&2
    fi
    die "update failed; the pre-update backup is in ./backups/"
}

backup_cmd() {
    local output="${1:-backups/evse-controller-$(date +%Y%m%d-%H%M%S).tar.gz}"
    local dir
    dir="$(dirname "$output")"
    mkdir -p "$dir"

    echo "Backing up the controller data volume to $output"
    # Run tar inside a throwaway container so the volume name and mount are
    # exactly the ones compose uses, without needing the service to be up.
    # The live log is excluded because it is constantly being written; tar
    # exit status 1 means another file changed while reading, which is safe to
    # keep for a running-controller backup.
    local status=0
    if run_data_container -c '
        tar czf - --exclude=./logs/evse.log -C /c/data .
    ' > "$output"; then
        status=0
    else
        status=$?
    fi
    if [ "$status" -ne 0 ]; then
        if [ "$status" -eq 1 ] && [ -s "$output" ]; then
            echo "Backup completed with warnings; the archive was kept." >&2
        else
            rm -f "$output"
            die "backup failed (tar exit ${status})"
        fi
    fi
    if [ ! -s "$output" ]; then
        rm -f "$output"
        die "backup produced an empty archive"
    fi
    chmod 600 "$output"
    echo "Backup complete: $output"
}

restore_cmd() {
    local input="" target=""
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --target)
                [ "$#" -ge 2 ] || die "--target needs a directory"
                target="$2"
                shift 2
                ;;
            *)
                [ -z "$input" ] || die "usage: $0 restore [--target DIR] <backup.tar.gz>"
                input="$1"
                shift
                ;;
        esac
    done
    [ -n "$input" ] || die "usage: $0 restore [--target DIR] <backup.tar.gz>"
    [ -f "$input" ] || die "backup not found: $input"

    if [ -n "$target" ]; then
        target="$(absolute_path "$target")"
        mkdir -p "$target"
        echo "Restoring $input into $target without touching the live controller"
        run_data_container_on "$target" -c '
            set -e
            cat > /tmp/evse-restore.tar.gz
            tar tzf /tmp/evse-restore.tar.gz >/dev/null
            find /c/data -mindepth 1 -delete
            tar xzf /tmp/evse-restore.tar.gz -C /c/data
            rm -f /tmp/evse-restore.tar.gz
        ' < "$input"
        echo "Scratch restore complete: $target"
        return
    fi

    echo "Stopping the controller before restoring $input"
    compose stop controller || true
    echo "Restoring the data volume"
    # Save the stream, validate it, then replace the old contents.  Overlaying
    # an archive would leave files that did not exist when the backup was made.
    run_data_container -c '
        set -e
        cat > /tmp/evse-restore.tar.gz
        tar tzf /tmp/evse-restore.tar.gz >/dev/null
        find /c/data -mindepth 1 -delete
        tar xzf /tmp/evse-restore.tar.gz -C /c/data
        rm -f /tmp/evse-restore.tar.gz
    ' < "$input"
    echo "Starting the controller"
    compose up -d controller
    wait_for_health
    echo "Restore complete."
}

usage() {
    cat <<EOF
Usage: $0 <command> [args]

Commands:
  install [options]    Pull (or build) and start the service, then wait for health
  update               Back up, pull the configured image and roll back if unhealthy
  up                   Start the service in the background
  down                 Stop and remove the service (the data volume is kept)
  restart              Restart the existing container (does not apply a rebuilt image)
  status               Show container status
  logs                 Follow the controller logs
  pull                 Pull the configured image
  build                Build the image from this source tree (run update afterwards to use it)
  backup [file]        Archive the data volume (default: backups/<timestamp>.tar.gz)
  restore [--target DIR] <file>
                       Restore to the live volume, or extract into DIR for a
                       non-destructive scratch test without stopping the service

Install options:
  --data-dir PATH      Use a bind-mounted data directory instead of the named volume
  --host-network       Use host networking (recommended on a dedicated Pi or laptop)
  --port PORT          Publish the web UI on PORT (default: first free from 5000)
  --fallback-port PORT Publish the fallback web port (default: next free after PORT)
  --tag TAG            Pull a specific image tag (default latest)
  --timezone TZ        Set the container time zone (default Europe/London)
  --build              Build locally instead of pulling the published image

Runtime: Docker Compose, docker-compose, podman compose or podman-compose.
Set EVSE_CONTAINER_ENGINE=docker or podman to force one engine when both
are installed.
EOF
}

main() {
    local command="${1:-}"
    shift || true

    case "$command" in
        ""|-h|--help|help)
            usage
            exit 0
            ;;
    esac

    if ! detect_compose; then
        die "no container compose runtime found (install Docker or Podman with Compose support)"
    fi

    case "$command" in
        install) install_cmd "$@" ;;
        update) update_cmd ;;
        up) compose up -d ;;
        down) compose down ;;
        restart) compose restart ;;
        status) compose ps ;;
        logs) compose logs -f --tail 200 controller ;;
        pull) compose pull controller ;;
        build) build_cmd ;;
        backup) backup_cmd "$@" ;;
        restore) restore_cmd "$@" ;;
        *) usage; die "unknown command: $command" ;;
    esac
}

main "$@"
