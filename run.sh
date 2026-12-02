#!/usr/bin/env bash
# =============================================================================
# run.sh — setup-or-start for the window recorder on Linux, through Nix + tack.
#
#   ./run.sh            # nix develop -> Tk GUI (AV2 video, xHE-AAC audio)
#   ./run.sh --check    # print the hardware/encoder report, then exit
#   ./run.sh --files    # open recordings/ in pcmanfm (Nix file manager)
#   ./run.sh --play F   # play a recording with the bundled AV2/xHE-AAC ffplay
#   ./run.sh --shell    # drop into the Nix shell
#   ./run.sh --help
#
# Nothing is installed into the host: python, tkinter, numpy, soundcard,
# FFmpeg (AV2 + xHE-AAC), libX11 and libpulse all come from the flake.
# nixpkgs is pinned in .tack/pins.lock.json; flake.lock has no inputs so
# `nix flake update` cannot move the toolchain.
#
# Capture backend: libX11 (scripts/x11.py). An X11 session, or the XWayland
# server of a Wayland desktop, is required — see the DISPLAY check below.
# =============================================================================
set -euo pipefail

RED='\033[0;31m'
YELLOW='\033[1;33m'
GREEN='\033[0;32m'
CYAN='\033[0;36m'
NC='\033[0m'
info() { echo -e "${GREEN}[recorder]${NC}  $*"; }
warn() { echo -e "${YELLOW}[recorder]${NC}  $*"; }
error() { echo -e "${RED}[recorder]${NC} $*" >&2; }
step() { echo -e "${CYAN}[recorder]${NC}  $*"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}"

# shellcheck source=nix/host-linux.sh
. "${SCRIPT_DIR}/nix/host-linux.sh"

usage() {
    cat <<'EOF'
Window recorder (Linux / Nix): AV2 video + xHE-AAC audio.

  ./run.sh            enter the Nix shell and open the recorder GUI
  ./run.sh --check    print the hardware + encoder report and exit
  ./run.sh --files    open the recordings folder in pcmanfm
  ./run.sh --play F   play recording F with the bundled ffplay
  ./run.sh --shell    open the Nix shell instead of the GUI
  ./run.sh --help

Nix is required. Package versions are pinned with tack
(.tack/pins.toml / .tack/pins.lock.json). The flake builds FFmpeg with
libavm-av2 and libfdk_xhe_aac and sets FFMPEG for you — no manual export.
EOF
}

MODE="gui"
MODE_ARGS=()
for arg in "$@"; do
    case "${arg}" in
        --help|-h) usage; exit 0 ;;
        --check)   MODE="check" ;;
        --files)   MODE="files" ;;
        --play)    MODE="player" ;;
        --shell)   MODE="shell" ;;
        -*)        warn "Unknown argument: ${arg}" ;;
        *)         MODE_ARGS+=("${arg}") ;;
    esac
done

check_display() {
    if recorder_host_x_ok; then
        info "Using host X DISPLAY=${DISPLAY}"
        return 0
    fi
    if [ -n "${DISPLAY:-}" ]; then
        warn "DISPLAY=${DISPLAY} is set but /tmp/.X11-unix socket was not found."
        warn "Continuing anyway; capture may fail until a local X server is available."
        return 0
    fi
    error "DISPLAY is not set (or no local X11 Unix socket)."
    error "Window capture uses libX11: log in to an X11 session, or run inside one"
    error "(Wayland desktops expose X11 apps through XWayland, which needs DISPLAY)."
    error "To inspect the environment without a display:  ./run.sh --check"
    return 1
}

nix_cmd() {
    "${NIX_BIN}" --extra-experimental-features "nix-command flakes" --accept-flake-config "$@"
}

# `exec` cannot run a shell function — hand the real nix binary to exec.
exec_nix() {
    exec "${NIX_BIN}" --extra-experimental-features "nix-command flakes" --accept-flake-config "$@"
}

# Resolve the flake's ffmpeg-av2 into FFMPEG before entering the GUI/check/play
# paths. `nix develop` also sets this via shellHook; exporting here covers
# `nix run` and makes the value visible in run.sh logs.
ensure_ffmpeg_env() {
    if [ -n "${FFMPEG:-}" ] && [ -x "${FFMPEG}" ]; then
        info "FFMPEG=${FFMPEG}"
        return 0
    fi
    step "Resolving bundled FFmpeg (AV2 + xHE-AAC) ..."
    local out
    out="$(nix_cmd build --no-link --print-out-paths "${SCRIPT_DIR}#ffmpeg-av2")"
    if [ -z "${out}" ] || [ ! -x "${out}/bin/ffmpeg" ]; then
        error "Could not build flake package ffmpeg-av2."
        return 1
    fi
    export FFMPEG="${out}/bin/ffmpeg"
    export PATH="${out}/bin:${PATH}"
    info "FFMPEG=${FFMPEG}"
}

main() {
    recorder_check_linux_host || exit 1
    recorder_ensure_nix || exit 1
    recorder_enable_flakes
    recorder_check_tack_lock || exit 1
    recorder_bridge_host_session
    command -v nix >/dev/null 2>&1 || { error "nix is still not on PATH."; exit 1; }
    info "Nix $(nix --version 2>/dev/null | awk '{print $3}')"
    info "nixpkgs pinned by tack (.tack/pins.lock.json)"

    # Pass host session sockets into nix develop without wiping its PATH.
    # (A plain `env PATH=...` replaced the Nix python/soundcard PATH with the host's.)
    local -a pass_env=(
        "FFMPEG=${FFMPEG:-}"
        "DISPLAY=${DISPLAY:-}"
        "XAUTHORITY=${XAUTHORITY:-}"
        "XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-}"
        "PULSE_SERVER=${PULSE_SERVER:-}"
        "DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS:-}"
        "WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-}"
    )

    case "${MODE}" in
        shell)
            step "Entering the recorder Nix shell (exit to leave) ..."
            exec_nix develop "${SCRIPT_DIR}" --command env "${pass_env[@]}" "${SHELL:-bash}"
            ;;
        files)
            step "Opening the recordings folder in pcmanfm ..."
            exec_nix run "${SCRIPT_DIR}#files" -- "${MODE_ARGS[@]}"
            ;;
        player)
            if [ "${#MODE_ARGS[@]}" -eq 0 ]; then
                error "--play needs a file, e.g. ./run.sh --play recordings/desktop_20261201.mkv"
                exit 2
            fi
            ensure_ffmpeg_env || exit 1
            pass_env[0]="FFMPEG=${FFMPEG}"
            step "Playing: ${MODE_ARGS[*]}"
            exec_nix run "${SCRIPT_DIR}#player" -- "${MODE_ARGS[@]}"
            ;;
        check)
            ensure_ffmpeg_env || exit 1
            pass_env[0]="FFMPEG=${FFMPEG}"
            step "Hardware + encoder report ..."
            if [ -z "${DISPLAY:-}" ]; then
                warn "No DISPLAY: the window list will be empty; encoders are still checked."
            fi
            exec_nix develop "${SCRIPT_DIR}" --command env "${pass_env[@]}" python3 scripts/hw_detect.py "${MODE_ARGS[@]}"
            ;;
        *)
            check_display || exit 1
            ensure_ffmpeg_env || exit 1
            pass_env[0]="FFMPEG=${FFMPEG}"
            step "Starting the recorder in the Nix shell ..."
            exec_nix develop "${SCRIPT_DIR}" --command env "${pass_env[@]}" python3 scripts/gui.py "${MODE_ARGS[@]}"
            ;;
    esac
}

main
