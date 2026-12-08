#!/usr/bin/env bash
# =============================================================================
# PBX Emulator (PSTN Emulator) Management Script
# =============================================================================
# Description: Manage the pbxemulator Docker Compose service
# Usage:       ./oml_manage.sh <command> [arguments]
# =============================================================================

set -euo pipefail

# -----------------------------------------------------------------------------
# Color Configuration
# -----------------------------------------------------------------------------
RED=''; GREEN=''; YELLOW=''; BLUE=''; PURPLE=''; CYAN=''; BOLD=''; NC=''

setup_colors() {
    if [[ -t 1 ]] && command -v tput &>/dev/null && [[ "$(tput colors)" -ge 8 ]]; then
        RED="$(tput setaf 1)";   GREEN="$(tput setaf 2)";  YELLOW="$(tput setaf 3)"
        BLUE="$(tput setaf 4)";  PURPLE="$(tput setaf 5)"; CYAN="$(tput setaf 6)"
        BOLD="$(tput bold)";     NC="$(tput sgr0)"
    fi
}

# -----------------------------------------------------------------------------
# Logging Helpers
# -----------------------------------------------------------------------------
log()     { echo -e "${BOLD}[$(date +'%H:%M:%S')]${NC} $1"; }
success() { echo -e "${GREEN}✔ $1${NC}"; }
warning() { echo -e "${YELLOW}⚠ $1${NC}"; }
error()   { echo -e "${RED}✖ $1${NC}"; }
info()    { echo -e "${CYAN}ℹ $1${NC}"; }

# -----------------------------------------------------------------------------
# Global Variables
# -----------------------------------------------------------------------------
COMPOSE_FILE="docker-compose.yml"
PROJECT_NAME=$(basename "$(pwd)")
SERVICE_NAME="pbxemulator"

DC_CMD=()           # Will be either `docker-compose` or `docker compose`
DEPENDENCIES=(docker)

# -----------------------------------------------------------------------------
# Dependency and File Checks
# -----------------------------------------------------------------------------
check_dependencies() {
    local missing=()
    for dep in "${DEPENDENCIES[@]}"; do
        if ! command -v "$dep" &>/dev/null; then
            missing+=("$dep")
        fi
    done
    if (( ${#missing[@]} )); then
        error "Missing dependencies: ${missing[*]}"
        exit 1
    fi

    if command -v docker-compose &>/dev/null; then
        DC_CMD=(docker-compose)
    else
        DC_CMD=(docker compose)
    fi
}

check_required_files() {
    [[ -f "$COMPOSE_FILE" ]] || { error "Cannot find $COMPOSE_FILE"; exit 1; }
}

docker_compose() {
    "${DC_CMD[@]}" --project-name "$PROJECT_NAME" "$@"
}

require_pbxemulator_running() {
    local cid state
    cid=$(docker_compose ps -q "$SERVICE_NAME" 2>/dev/null || true)
    if [[ -z "$cid" ]]; then
        error "PBX Emulator service ('$SERVICE_NAME') is not running. Please start it first."
        exit 1
    fi
    state=$(docker inspect --format '{{.State.Status}}' "$cid" 2>/dev/null || echo "")
    if [[ "$state" != "running" ]]; then
        error "PBX Emulator service ('$SERVICE_NAME') is not running (status: ${state:-unknown})."
        exit 1
    fi
}

# -----------------------------------------------------------------------------
# Show Service Status & Stats
# -----------------------------------------------------------------------------
show_status() {
    echo
    info "Container Status:"
    docker_compose ps --format table || docker_compose ps

    local cid
    cid=$(docker_compose ps -q "$SERVICE_NAME" 2>/dev/null || true)
    if [[ -z "$cid" ]]; then
        echo
        error "SYSTEM DOWN: Container '$SERVICE_NAME' not found for project '$PROJECT_NAME'."
        return 1
    fi

    local state health c_name
    c_name=$(docker inspect --format '{{.Name}}' "$cid" | sed 's/^\///')
    state=$(docker inspect --format '{{.State.Status}}' "$cid")
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid")

    if [[ "$state" == "running" ]]; then
        echo
        info "Resource Usage:"
        docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.NetIO}}" "$cid"
    fi

    echo
    if [[ "$state" != "running" ]]; then
        error "Container '$c_name' is NOT running (status: $state)."
        return 1
    elif [[ "$health" == "unhealthy" ]]; then
        error "Container '$c_name' is UNHEALTHY."
        return 1
    elif [[ "$health" == "starting" ]]; then
        warning "Container '$c_name' is still STARTING."
        return 0
    else
        success "Service '$c_name' is running."
        return 0
    fi
}

# -----------------------------------------------------------------------------
# Send Inbound Test Call via SIPp
# -----------------------------------------------------------------------------
send_call() {
    local telephone="${1:-}"
    local count="${2:-1}"
    local interval="${3:-}"
    local duration="${4:-full}"
    local usage="Usage: ./oml_manage.sh inbound-call <telephone> [count] [interval_seconds] [duration]"
    local example="Example: ./oml_manage.sh inbound-call 01177660010 2 5 27"

    if [[ -z "$telephone" ]]; then
        error "Missing telephone argument."
        info "$usage"
        info "duration: 15 | 27 | full (default: full)"
        info "$example"
        exit 1
    fi
    if ! [[ "$count" =~ ^[1-9][0-9]*$ ]]; then
        error "Call count must be a positive integer (got: ${count})."
        info "$usage"
        info "$example"
        exit 1
    fi
    if [[ -n "$interval" ]] && ! [[ "$interval" =~ ^[0-9]+$ ]]; then
        error "Interval must be a non-negative integer in seconds (got: ${interval})."
        info "$usage"
        info "$example"
        exit 1
    fi
    case "$duration" in
        15|27|full) ;;
        *)
            error "Duration must be 15, 27, or full (got: ${duration})."
            info "$usage"
            info "$example"
            exit 1
            ;;
    esac

    require_pbxemulator_running

    local sipp_exten
    case "$duration" in
        15) sipp_exten="99915${telephone}" ;;
        27) sipp_exten="99927${telephone}" ;;
        *)  sipp_exten="999${telephone}" ;;
    esac

    local sipp_target="${SIPP_TARGET:-127.0.0.1:5070}"
    local sipp_local_port="${SIPP_LOCAL_PORT:-5065}"
    local -a sipp_net_args=(-p "$sipp_local_port")
    if [[ -n "${SIPP_LOCAL_IP:-}" ]]; then
        sipp_net_args+=(-i "$SIPP_LOCAL_IP")
    elif [[ "$sipp_target" == 127.0.0.1:* || "$sipp_target" == localhost:* ]]; then
        sipp_net_args+=(-i 127.0.0.1)
    fi

    # Sin intervalo (o 0): todas en el mismo segundo. Con intervalo: 1 llamada por periodo.
    local -a sipp_rate=(-r "$count")
    if [[ -n "$interval" && "$interval" -gt 0 ]]; then
        sipp_rate=(-r 1 -rp "$((interval * 1000))")
        log "Sending ${count} call(s) to ${telephone} (duration=${duration}), one every ${interval}s..."
    else
        log "Sending ${count} call(s) to ${telephone} (duration=${duration})..."
    fi

    local -a exec_args=()
    if [[ ! -t 1 ]]; then
        exec_args=(-T)
    fi

    # -m total, -r llamadas por periodo, -rp periodo en ms, -l simultáneas, -d duración ms
    docker_compose exec "${exec_args[@]}" "$SERVICE_NAME" \
        sipp -sn uac "$sipp_target" "${sipp_net_args[@]}" -s "$sipp_exten" -m "$count" "${sipp_rate[@]}" -d 60000 -l "$count" || {
        error "Failed to send call"
        exit 1
    }
}

# -----------------------------------------------------------------------------
# Hangup All Active PSTN Emulator Calls
# -----------------------------------------------------------------------------
hangup_all_pstn_emulator_calls() {
    require_pbxemulator_running
    docker_compose exec -T "$SERVICE_NAME" asterisk -rx "channel request hangup all" || {
        error "Failed to hangup PSTN calls"
        exit 1
    }
}

# -----------------------------------------------------------------------------
# Open sngrep in pbxemulator (SIP debugging)
# -----------------------------------------------------------------------------
run_sngrep() {
    require_pbxemulator_running
    log "Opening sngrep in '$SERVICE_NAME'..."
    docker_compose exec "$SERVICE_NAME" sngrep -c
}

# -----------------------------------------------------------------------------
# Open Asterisk CLI in pbxemulator (interactive console)
# -----------------------------------------------------------------------------
run_asterisk_cli() {
    require_pbxemulator_running
    log "Opening Asterisk CLI in '$SERVICE_NAME'..."
    docker_compose exec "$SERVICE_NAME" asterisk -rvvvvv
}

# -----------------------------------------------------------------------------
# Open Interactive Terminal in pbxemulator
# -----------------------------------------------------------------------------
open_terminal() {
    require_pbxemulator_running
    log "Opening interactive shell in '$SERVICE_NAME'..."
    docker_compose exec "$SERVICE_NAME" bash 2>/dev/null || {
        warning "'bash' not found inside container. Falling back to 'sh'..."
        docker_compose exec "$SERVICE_NAME" sh
    }
}

# -----------------------------------------------------------------------------
# Compose Version Helper
# -----------------------------------------------------------------------------
compose_version() {
    if command -v docker-compose &>/dev/null; then
        docker-compose version
    else
        docker compose version
    fi
}

# -----------------------------------------------------------------------------
# Display Help
# -----------------------------------------------------------------------------
show_help() {
    cat <<-EOF

    PBX Emulator Management Script

    Usage: ./oml_manage.sh <command> [arguments]

    Commands:
      up [-d]             Start pbxemulator (use -d for detached)
      down                Stop and remove pbxemulator container
      pull                Pull pbxemulator image
      restart             Restart pbxemulator
      stop                Stop pbxemulator
      start               Start pbxemulator
      force-recreate      Force-recreate pbxemulator container
      logs [-f]           Show or follow pbxemulator logs
      status              Show pbxemulator status and resource usage
      inbound-call <tel> [n] [interval_s] [duration]
                          Send n test inbound calls; duration: 15|27|full (default: full)
      hangup-pstn         Hangup all active calls in pbxemulator
      sngrep              Open sngrep in pbxemulator (SIP debugging)
      asterisk_cli        Open Asterisk CLI in pbxemulator (asterisk -rvvvvv)
      terminal            Open interactive shell in pbxemulator
      version             Show Docker & Compose versions
      help                Display this help message

EOF
}

# -----------------------------------------------------------------------------
# Main Control Flow
# -----------------------------------------------------------------------------
main() {
    setup_colors
    check_dependencies
    check_required_files

    case "${1:-}" in
        up)             shift; log "Starting $SERVICE_NAME..."; docker_compose up "$@" ;;
        down)           shift; log "Stopping $SERVICE_NAME..."; docker_compose down "$@" ;;
        pull)           shift; log "Pulling $SERVICE_NAME image..."; docker_compose pull "$@" ;;
        restart)        shift; log "Restarting $SERVICE_NAME..."; docker_compose restart "$@" ;;
        stop)           shift; log "Stopping $SERVICE_NAME..."; docker_compose stop "$@" ;;
        start)          shift; log "Starting $SERVICE_NAME..."; docker_compose start "$@" ;;
        force-recreate) shift; log "Force-recreating $SERVICE_NAME..."; docker_compose up -d --force-recreate "$@" ;;
        logs)           shift; docker_compose logs "$@" ;;
        status)         show_status ;;
        inbound-call)   shift; send_call "${1:-}" "${2:-1}" "${3:-}" "${4:-full}" ;;
        hangup-pstn)    hangup_all_pstn_emulator_calls ;;
        sngrep)         run_sngrep ;;
        asterisk_cli)   run_asterisk_cli ;;
        terminal)       open_terminal ;;
        version)        printf "Docker: %s\n" "$(docker --version)"; printf "Compose: %s\n" "$(compose_version)" ;;
        help|--help|"") show_help ;;
        *)              error "Unknown command: $1"; show_help; exit 1 ;;
    esac
}

# -----------------------------------------------------------------------------
# Trap for Interrupt
# -----------------------------------------------------------------------------
trap 'echo; warning "Operation interrupted"; exit 130' INT

# Execute Main
main "$@"
