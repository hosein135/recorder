#!/usr/bin/env python3
"""Find a player that can decode AV2 + xHE-AAC, and open folders.

AV2 and xHE-AAC are new: a distro player usually cannot decode them. ffplay
shipped next to the FFmpeg build the recorder encodes with always matches it
bitstream-for-bit, so that build wins. Playback refuses players that cannot
decode the streams in the selected file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

FILE_MANAGERS = ("xdg-open", "pcmanfm", "thunar", "nautilus", "dolphin", "nemo", "caja")

# ffmpeg -decoders entries that can decode each stream.
AV2_DECODERS = ("libavm-av2", "av2")
# libfdk_aac (fdk-aac 3.x) decodes xHE-AAC; libmpeghdec / usac cover other builds.
XHE_AAC_DECODERS = ("libmpeghdec", "xhe-aac", "usac", "libfdk_aac")


def _ffmpeg_candidates() -> list[str]:
    found: list[str] = []
    env = os.environ.get("FFMPEG", "").strip()
    if env:
        found.append(env)
    path = shutil.which("ffmpeg")
    if path:
        found.append(path)
    return found


def find_ffplay() -> Path | None:
    """ffplay from the same build as the encoder FFmpeg, then any ffplay."""
    for ffmpeg in _ffmpeg_candidates():
        sibling = Path(ffmpeg).with_name("ffplay")
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return sibling
    found = shutil.which("ffplay")
    return Path(found) if found else None


def _decoder_exe(player: Path) -> tuple[Path, bool]:
    """The ffmpeg/ffplay binary whose decoders describe this player, and whether we can probe."""
    if player.stem.lower().startswith("ffplay"):
        sibling = player.with_name("ffmpeg")
        return (sibling if sibling.is_file() else player), True
    if player.stem.lower().startswith("ffmpeg"):
        return player, True
    return player, False


def decode_support(player: Path) -> dict[str, bool]:
    """{'av2': bool, 'xhe_aac': bool}; empty when the player cannot be probed."""
    exe, probe = _decoder_exe(Path(player))
    if not probe:
        return {}
    try:
        proc = subprocess.run(
            [str(exe), "-hide_banner", "-decoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    blob = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return {
        "av2": any(name in blob for name in AV2_DECODERS),
        "xhe_aac": any(name in blob for name in XHE_AAC_DECODERS),
    }


def _needed_codecs(media: Path | None) -> tuple[bool, bool]:
    """Return (need_av2, need_xhe_aac) for a recording path."""
    if media is None:
        return True, True
    suffix = media.suffix.lower()
    if suffix in {".ivf", ".obu"}:
        return True, False
    if suffix == ".m4a":
        return False, True
    # Muxed outputs (.mkv, …) and unknown containers carry both streams.
    return True, True


def can_play(player: Path, media: Path | None = None) -> bool:
    support = decode_support(player)
    if not support:
        return False
    need_av2, need_xhe = _needed_codecs(media)
    if need_av2 and not support.get("av2"):
        return False
    if need_xhe and not support.get("xhe_aac"):
        return False
    return True


def nix_ffplay() -> Path | None:
    """ffplay from the flake's ffmpeg-av2 package (set by ./run.sh / the dev shell)."""
    env = os.environ.get("RECORDER_FFPLAY", "").strip()
    if env and os.access(env, os.X_OK):
        return Path(env)
    sibling = find_ffplay()
    return sibling


def nix_file_manager() -> Path | None:
    """pcmanfm (or another manager) from the Nix shell, not a host binary."""
    env = os.environ.get("RECORDER_FILE_MANAGER", "").strip()
    if env and os.access(env, os.X_OK):
        return Path(env)
    for name in FILE_MANAGERS:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def find_player(media: Path | None = None) -> Path | None:
    """The Nix ffmpeg-av2 ffplay. It is built with libavm-av2 and libfdk-aac."""
    ffplay = nix_ffplay()
    if ffplay is None:
        return None
    # Trust the bundled binary even if a probe is slow; still prefer a probed match.
    if can_play(ffplay, media) or os.environ.get("RECORDER_FFPLAY"):
        return ffplay
    return ffplay


def player_codec_report(player: Path) -> str:
    """One log line saying whether this player can decode what the recorder writes."""
    support = decode_support(player)
    if not support:
        return f"{player.name}: decoder list unavailable (cannot verify AV2 / xHE-AAC)"
    av2 = "yes" if support["av2"] else "NO"
    aac = "yes" if support["xhe_aac"] else "NO"
    if support["av2"] and support["xhe_aac"]:
        return f"{player.name}: decodes AV2={av2} xHE-AAC={aac} — recordings play here"
    return (
        f"{player.name}: decodes AV2={av2} xHE-AAC={aac} — run ./run.sh so the "
        "bundled ffmpeg-av2 / ffplay is on PATH"
    )


def _spawn_ffplay(cmd: list[str]) -> None:
    """Start ffplay and raise if it dies immediately with an error.

    Nix SDL follows WAYLAND_DISPLAY and exits without a window. Force the X
    display (XWayland on a Wayland desktop), which the host session shows.
    A clean exit (code 0) is a short clip that finished, not a failure.
    """
    env = os.environ.copy()
    env["SDL_VIDEODRIVER"] = "x11"
    env.pop("WAYLAND_DISPLAY", None)
    err_f = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_f,
            start_new_session=True,
        )
        time.sleep(0.7)
        code = proc.poll()
        err_f.seek(0)
        text = err_f.read().decode("utf-8", "replace").strip()
    finally:
        err_f.close()
    if code is None or code == 0:
        return
    raise RuntimeError(
        "ffplay exited immediately"
        + (f":\n{text}" if text else f" (code {code}).")
        + f"\nCommand: {' '.join(cmd)}"
    )


def play_recording(media: Path) -> None:
    """Open a recording in the Nix ffmpeg-av2 ffplay (AV2 + xHE-AAC)."""
    media = Path(media)
    exe = nix_ffplay()
    if exe is None:
        raise FileNotFoundError(
            "Nix ffplay is not available. Start the recorder with ./run.sh "
            "(it sets RECORDER_FFPLAY to the ffmpeg-av2 build)."
        )
    if not media.is_file():
        raise FileNotFoundError(f"Recording is gone: {media}")

    base = [
        str(exe),
        "-autoexit",
        "-loglevel",
        "warning",
        "-window_title",
        media.name,
    ]
    visible = base + ["-alwaysontop", "-x", "960", "-y", "540", str(media)]
    plain = base + [str(media)]
    try:
        _spawn_ffplay(visible)
    except RuntimeError as exc:
        if "Unrecognized option" not in str(exc) and "Invalid argument" not in str(exc):
            raise
        _spawn_ffplay(plain)


def open_folder(folder: Path) -> None:
    """Show a folder in the Nix file manager (pcmanfm from the dev shell)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    exe = nix_file_manager()
    if exe is None:
        raise FileNotFoundError(
            "Nix file manager is not available. Start with ./run.sh "
            "(it sets RECORDER_FILE_MANAGER to pcmanfm)."
        )
    subprocess.Popen(
        [str(exe), str(folder)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def list_recordings(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    skip_bits = (".tmp.", ".gitkeep", ".video.", ".audio.")
    # .ivf/.obu hold a bare AV2 bitstream; .m4a holds the xHE-AAC audio that
    # could not be muxed with it yet.
    exts = {".mkv", ".mp4", ".webm", ".avi", ".ivf", ".obu", ".m4a"}
    out: list[Path] = []
    for path in folder.iterdir():
        if not path.is_file():
            continue
        name = path.name.lower()
        if any(bit in name for bit in skip_bits):
            continue
        if path.suffix.lower() not in exts:
            continue
        out.append(path)
    out.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return out


def format_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f" {n / 1024:.1f} KB".strip()
    return f"{n / (1024 * 1024):.1f} MB"
