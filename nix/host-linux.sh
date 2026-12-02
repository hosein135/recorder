#!/usr/bin/env bash
# Linux preflight for the window recorder (bare metal, VM, or WSL2).
# Sourced from run.sh. Expects info/warn/error and SCRIPT_DIR.

RECORDER_NIX_PIN_VERSION="2.28.5"

recorder_is_wsl() {
  if [ -n "${WSL_DISTRO_NAME:-}" ] || [ -n "${WSL_INTEROP:-}" ]; then
    return 0
  fi
  [ -f /proc/sys/fs/binfmt_misc/WSLInterop ] && return 0
  grep -qi microsoft /proc/version 2>/dev/null && return 0
  grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null && return 0
  return 1
}

recorder_is_wsl2() {
  [ -d /run/WSL ] && return 0
  uname -r | grep -qiE 'microsoft-standard|WSL2' && return 0
  grep -qiE 'microsoft-standard|WSL2' /proc/version 2>/dev/null && return 0
  return 1
}

# True if this Linux install has a GUI desktop (session files, DM, or live X/Wayland).
recorder_has_gui_desktop() {
  local f unit
  [ -n "${WAYLAND_DISPLAY:-}" ] && return 0
  [ -n "${DISPLAY:-}" ] && return 0
  [ -n "${XDG_CURRENT_DESKTOP:-}" ] && return 0
  [ -n "${DESKTOP_SESSION:-}" ] && return 0

  for f in \
    /usr/share/xsessions/*.desktop \
    /usr/share/wayland-sessions/*.desktop \
    /usr/local/share/xsessions/*.desktop \
    /usr/local/share/wayland-sessions/*.desktop \
    /run/current-system/sw/share/xsessions/*.desktop \
    /run/current-system/sw/share/wayland-sessions/*.desktop
  do
    [ -f "$f" ] && return 0
  done

  for f in /tmp/.X11-unix/X[0-9]*; do
    [ -S "$f" ] && return 0
  done

  if command -v systemctl >/dev/null 2>&1; then
    for unit in display-manager gdm gdm3 sddm lightdm lxdm xdm greetd; do
      systemctl is-active --quiet "$unit" 2>/dev/null && return 0
    done
  fi

  return 1
}

# Host X is usable when DISPLAY points at a local Unix socket that exists.
recorder_host_x_ok() {
  local display n sock
  display="${DISPLAY:-}"
  case "${display}" in
    :[0-9]*|unix:[0-9]*) ;;
    *) return 1 ;;
  esac
  n="${display#:}"
  n="${n#unix:}"
  n="${n%%.*}"
  n="${n%%:*}"
  case "${n}" in
    ''|*[!0-9]*) return 1 ;;
  esac
  sock="/tmp/.X11-unix/X${n}"
  [ -S "${sock}" ]
}

recorder_check_linux_host() {
  local os arch
  os="$(uname -s)"
  arch="$(uname -m)"

  case "${os}" in
    Linux) ;;
    *)
      error "Need Linux (bare metal, VM, or WSL2). This OS is ${os}."
      return 1
      ;;
  esac

  case "${arch}" in
    x86_64|amd64|aarch64|arm64) ;;
    *)
      error "Unsupported CPU architecture: ${arch}."
      return 1
      ;;
  esac

  if recorder_is_wsl && ! recorder_is_wsl2; then
    error "WSL1 is not supported (kernel $(uname -r)). Use WSL2."
    return 1
  fi

  if recorder_is_wsl2; then
    info "Host: WSL2 ${arch}"
  elif recorder_has_gui_desktop; then
    info "Host: Linux ${arch} with GUI desktop"
  else
    warn "No GUI desktop detected. Capture and the Tk GUI need an X11 session"
    warn "(or Wayland with XWayland). ./run.sh --check still works headless."
  fi

  if [ ! -w /tmp ]; then
    error "/tmp is not writable. The X11 socket and Nix builds need it."
    return 1
  fi

  return 0
}

recorder_source_nix_profile() {
  if [ -f /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh ]; then
    # shellcheck source=/dev/null
    . /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh
  elif [ -f "${HOME}/.nix-profile/etc/profile.d/nix.sh" ]; then
    # shellcheck source=/dev/null
    . "${HOME}/.nix-profile/etc/profile.d/nix.sh"
  elif [ -f /etc/profile.d/nix.sh ]; then
    # shellcheck source=/dev/null
    . /etc/profile.d/nix.sh
  fi
}

recorder_ensure_nix() {
  recorder_source_nix_profile || true
  if command -v nix >/dev/null 2>&1; then
    NIX_BIN="$(command -v nix)"
    export NIX_BIN
    return 0
  fi
  for cand in \
    /nix/var/nix/profiles/default/bin/nix \
    "${HOME}/.nix-profile/bin/nix" \
    /run/current-system/sw/bin/nix
  do
    if [ -x "${cand}" ]; then
      export PATH="$(dirname "${cand}"):${PATH}"
      NIX_BIN="${cand}"
      export NIX_BIN
      return 0
    fi
  done
  error "Nix was not found."
  error "Install Nix ${RECORDER_NIX_PIN_VERSION}+ from https://nixos.org/download then re-run ./run.sh."
  return 1
}

recorder_check_tack_lock() {
  if [ ! -f "${SCRIPT_DIR}/.tack/pins.lock.json" ]; then
    error "tack pin lock missing: ${SCRIPT_DIR}/.tack/pins.lock.json"
    error "Package versions are pinned with tack; restore .tack/ from git."
    return 1
  fi
  if [ ! -f "${SCRIPT_DIR}/.tack/default.nix" ]; then
    error "tack resolver missing: ${SCRIPT_DIR}/.tack/default.nix"
    return 1
  fi
  if [ ! -f "${SCRIPT_DIR}/flake.lock" ]; then
    error "flake.lock is missing. This repository ships an empty-input lock so"
    error "nixpkgs stays pinned only by .tack/pins.lock.json."
    return 1
  fi
  return 0
}

recorder_enable_flakes() {
  export NIX_PATH=""
  export NIX_CONFIG="${NIX_CONFIG:-}
experimental-features = nix-command flakes
warn-dirty = false
"
}

# Point Nix-built clients (libpulse, libX11, Tk) at the host desktop session.
# Without this, soundcard sees no mic/loopback and X may miss client windows
# even though DISPLAY is set — the Pulse/PipeWire + D-Bus sockets live under
# XDG_RUNTIME_DIR on the host, not inside the Nix store.
recorder_bridge_host_session() {
  local uid runtime pulse_sock bus
  uid="$(id -u)"

  if [ -z "${XDG_RUNTIME_DIR:-}" ] || [ ! -d "${XDG_RUNTIME_DIR}" ]; then
    if [ -d "/run/user/${uid}" ]; then
      export XDG_RUNTIME_DIR="/run/user/${uid}"
    fi
  fi
  runtime="${XDG_RUNTIME_DIR:-}"

  if [ -z "${XAUTHORITY:-}" ]; then
    if [ -n "${runtime}" ] && [ -f "${runtime}/gdm/Xauthority" ]; then
      export XAUTHORITY="${runtime}/gdm/Xauthority"
    elif [ -f "${HOME}/.Xauthority" ]; then
      export XAUTHORITY="${HOME}/.Xauthority"
    fi
  fi

  if [ -z "${DISPLAY:-}" ] && [ -S /tmp/.X11-unix/X0 ]; then
    export DISPLAY=:0
  fi

  if [ -n "${runtime}" ]; then
    pulse_sock="${runtime}/pulse/native"
    if [ -z "${PULSE_SERVER:-}" ] && [ -S "${pulse_sock}" ]; then
      export PULSE_SERVER="unix:${pulse_sock}"
    fi
    if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "${runtime}/bus" ]; then
      export DBUS_SESSION_BUS_ADDRESS="unix:path=${runtime}/bus"
    fi
  fi

  info "Session bridge: DISPLAY=${DISPLAY:-unset} XDG_RUNTIME_DIR=${runtime:-unset}"
  if [ -n "${PULSE_SERVER:-}" ]; then
    info "Pulse/PipeWire: PULSE_SERVER=${PULSE_SERVER}"
  elif [ -n "${runtime}" ] && [ ! -S "${runtime}/pulse/native" ]; then
    warn "No Pulse/PipeWire socket at ${runtime}/pulse/native"
    warn "Start the desktop audio service (pipewire-pulse or pulseaudio), then retry."
  fi
}
