#!/usr/bin/env python3
"""Runtime hardware + FFmpeg capability detection — never hardcodes host topology.

Live adapters, nvidia-smi, encoder *probe* (not merely listed), capture
backend, CPU thread budget for the AV2 (AVM) encoder.

AV2 / xHE-AAC: no GPU encodes AV2 and no stock FFmpeg has either encoder.
Video is encoded with libavm-av2 (AOMedia Video Model) and audio with
libfdk_xhe_aac (Fraunhofer libfdk-xhe-aac); both are probed for real before
the Record button is allowed to start.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class HardwareProfile:
    cpu_count: int
    cpu_name: str = "Unknown CPU"
    nvidia_gpus: list[str] = field(default_factory=list)
    intel_gpus: list[str] = field(default_factory=list)
    other_gpus: list[str] = field(default_factory=list)
    has_cuda: bool = False
    has_nvenc: bool = False
    has_qsv: bool = False
    has_av2: bool = False
    has_xhe_aac: bool = False
    has_x11grab: bool = False
    ffmpeg_path: str | None = None
    ffmpeg_version: str = ""
    nvidia_smi: str | None = None
    nvenc_skip_reason: str | None = None
    qsv_skip_reason: str | None = None
    av2_skip_reason: str | None = None
    xhe_aac_skip_reason: str | None = None
    capture_skip_reason: str | None = None

    def recommended_av2_cpu_used(self, fps: int) -> str:
        """Pick an AVM cpu-used level: higher is faster, lower is denser."""
        threads = max(1, self.cpu_count)
        if fps >= 30 or threads < 8:
            return "9"
        return "8"

    def recommended_av2_threads(self) -> int:
        return max(1, self.cpu_count - 1)

    def summary(self) -> str:
        nvidia = ", ".join(self.nvidia_gpus) if self.nvidia_gpus else "none"
        intel = ", ".join(self.intel_gpus) if self.intel_gpus else "none"
        return (
            f"CPU={self.cpu_name} ({self.cpu_count} threads) | "
            f"NVIDIA=[{nvidia}] IntelGPU=[{intel}] "
            f"libavm-av2={self.has_av2} libfdk_xhe_aac={self.has_xhe_aac} "
            f"x11grab={self.has_x11grab}"
        )


def _run(cmd: list[str], timeout: float = 12.0) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


def _ffmpeg_encoders(ffmpeg: str) -> set[str]:
    proc = _run([ffmpeg, "-hide_banner", "-encoders"])
    if not proc or proc.returncode != 0:
        return set()
    names: set[str] = set()
    for line in proc.stdout.splitlines():
        m = re.match(r"^\s*\S+\s+(\S+)\s+", line)
        if m:
            names.add(m.group(1))
    return names


def _ffmpeg_devices(ffmpeg: str) -> set[str]:
    proc = _run([ffmpeg, "-hide_banner", "-devices"])
    if not proc or proc.returncode != 0:
        return set()
    names: set[str] = set()
    blob = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for line in blob.splitlines():
        m = re.match(r"^\s*[DEd]+\s+(\S+)\s+", line)
        if m:
            names.add(m.group(1))
    return names


def _ffmpeg_version_line(ffmpeg: str) -> str:
    proc = _run([ffmpeg, "-version"])
    if not proc or not proc.stdout:
        return ""
    return proc.stdout.splitlines()[0].strip()


def _nvidia_gpus(nvidia_smi: str) -> list[str]:
    proc = _run([nvidia_smi, "-L"])
    if not proc or proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip().startswith("GPU ")]


def _probe_encoder(
    ffmpeg: str,
    codec: str,
    extra: list[str],
    pix_fmt: str | None = None,
    fmt: str = "matroska",
    name: str = "probe.mkv",
) -> bool:
    """True only if FFmpeg can open the encoder on this machine (not merely list it)."""
    with tempfile.TemporaryDirectory(prefix="rec_enc_probe_") as tmp:
        out = Path(tmp) / name
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=128x128:d=0.4:r=10",
            "-frames:v",
            "4",
        ]
        if pix_fmt:
            cmd += ["-pix_fmt", pix_fmt]
        cmd += ["-c:v", codec, *extra, "-f", fmt, "-y", str(out)]
        proc = _run(cmd, timeout=120.0)
        if not proc or proc.returncode != 0:
            return False
        return out.is_file() and out.stat().st_size > 0


def _probe_audio_encoder(ffmpeg: str, codec: str) -> bool:
    """Encode a short tone so a listed-but-unusable encoder is caught."""
    with tempfile.TemporaryDirectory(prefix="rec_aud_probe_") as tmp:
        out = Path(tmp) / "probe.m4a"
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.4:sample_rate=48000",
            "-c:a",
            codec,
            "-b:a",
            "32k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-y",
            str(out),
        ]
        proc = _run(cmd, timeout=60.0)
        if not proc or proc.returncode != 0:
            return False
        return out.is_file() and out.stat().st_size > 0


def _cpu_name() -> str:
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    name = line.split(":", 1)[1].strip()
                    if name:
                        return re.sub(r"\s+", " ", name)
    except OSError:
        pass
    return platform.processor() or platform.machine() or "Unknown CPU"


def _video_controllers() -> list[str]:
    """GPU names from lspci. Reporting only."""
    proc = _run(["lspci"])
    if not proc or proc.returncode != 0:
        return []
    names: list[str] = []
    for line in proc.stdout.splitlines():
        if re.search(r"(VGA compatible|3D|Display) controller", line):
            name = line.split(":", 2)[-1].strip()
            if name:
                names.append(name)
    return names


def _classify_adapters(
    names: list[str], nvidia_from_smi: list[str]
) -> tuple[list[str], list[str], list[str]]:
    nvidia: list[str] = list(nvidia_from_smi)
    intel: list[str] = []
    other: list[str] = []
    seen_nvidia = {n.lower() for n in nvidia}

    for name in names:
        low = name.lower()
        if re.search(r"(?i)nvidia|geforce|quadro|rtx |gtx ", name):
            if name.lower() not in seen_nvidia and not any(
                name.lower() in s.lower() for s in seen_nvidia
            ):
                nvidia.append(name)
                seen_nvidia.add(name.lower())
            continue
        if "intel" in low:
            intel.append(name)
            continue
        other.append(name)
    return nvidia, intel, other


def detect() -> HardwareProfile:
    cpu = os.cpu_count() or 1
    # FFMPEG points the recorder at a build that has libavm (AV2) and
    # libfdk-xhe-aac; stock builds have neither encoder.
    ffmpeg_env = os.environ.get("FFMPEG", "").strip()
    ffmpeg_path = shutil.which(ffmpeg_env) if ffmpeg_env else shutil.which("ffmpeg")
    profile = HardwareProfile(
        cpu_count=cpu,
        cpu_name=_cpu_name(),
        ffmpeg_path=ffmpeg_path or (ffmpeg_env or None),
        nvidia_smi=shutil.which("nvidia-smi"),
    )

    smi_gpus: list[str] = []
    if profile.nvidia_smi:
        smi_gpus = _nvidia_gpus(profile.nvidia_smi)
        profile.has_cuda = bool(smi_gpus)
    else:
        profile.nvenc_skip_reason = "nvidia-smi not found (NVIDIA driver not on PATH)"

    adapters = _video_controllers()
    nvidia, intel, other = _classify_adapters(adapters, smi_gpus)
    if not adapters and smi_gpus:
        nvidia = smi_gpus
    profile.nvidia_gpus = nvidia
    profile.intel_gpus = intel
    profile.other_gpus = other
    if profile.nvidia_gpus:
        profile.has_cuda = True

    if not profile.ffmpeg_path:
        profile.av2_skip_reason = "ffmpeg not found on PATH (run via ./run.sh)"
        profile.xhe_aac_skip_reason = "ffmpeg not found on PATH (run via ./run.sh)"
        profile.capture_skip_reason = "ffmpeg not found on PATH (run via ./run.sh)"
        profile.qsv_skip_reason = "ffmpeg not found on PATH"
        return profile

    profile.ffmpeg_version = _ffmpeg_version_line(profile.ffmpeg_path)
    enc = _ffmpeg_encoders(profile.ffmpeg_path)
    devices = _ffmpeg_devices(profile.ffmpeg_path)

    profile.has_x11grab = "x11grab" in devices
    if not os.environ.get("DISPLAY"):
        profile.capture_skip_reason = (
            "No DISPLAY — X11 capture needs an X session (Wayland via XWayland)"
        )
    elif not profile.has_x11grab:
        profile.capture_skip_reason = "FFmpeg build has no x11grab capture device"

    if "libavm-av2" in enc:
        profile.has_av2 = _probe_encoder(
            profile.ffmpeg_path,
            "libavm-av2",
            ["-crf", "45", "-b:v", "0", "-cpu-used", "9"],
            pix_fmt="yuv420p",
            fmt="ivf",
            name="probe.ivf",
        )
        if not profile.has_av2:
            profile.av2_skip_reason = (
                "FFmpeg lists libavm-av2 but the AV2 encode probe failed "
                "(the AV2 encoder needs the AVM reference library)"
            )
    else:
        profile.av2_skip_reason = (
            "FFmpeg build has no libavm-av2 — use ./run.sh (bundles ffmpeg-av2)"
        )

    if "libfdk_xhe_aac" in enc:
        profile.has_xhe_aac = _probe_audio_encoder(profile.ffmpeg_path, "libfdk_xhe_aac")
        if not profile.has_xhe_aac:
            profile.xhe_aac_skip_reason = (
                "FFmpeg lists libfdk_xhe_aac but the xHE-AAC encode probe failed"
            )
    else:
        profile.xhe_aac_skip_reason = (
            "FFmpeg build has no libfdk_xhe_aac — use ./run.sh (bundles ffmpeg-av2)"
        )

    if "h264_nvenc" in enc and profile.nvidia_gpus:
        profile.has_nvenc = _probe_encoder(
            profile.ffmpeg_path,
            "h264_nvenc",
            ["-preset", "p4", "-cq", "28", "-b:v", "0"],
        )
        if not profile.has_nvenc:
            profile.nvenc_skip_reason = "h264_nvenc listed but probe failed"
    elif profile.nvidia_gpus and "h264_nvenc" not in enc:
        profile.nvenc_skip_reason = "FFmpeg build has no h264_nvenc"
    elif not profile.nvidia_gpus:
        profile.nvenc_skip_reason = profile.nvenc_skip_reason or "No NVIDIA GPU detected"

    if "h264_qsv" in enc:
        profile.has_qsv = _probe_encoder(
            profile.ffmpeg_path,
            "h264_qsv",
            ["-vf", "format=nv12", "-global_quality", "28", "-look_ahead", "0"],
        )
        if not profile.has_qsv:
            profile.qsv_skip_reason = "h264_qsv listed but probe failed"
    elif profile.intel_gpus:
        profile.qsv_skip_reason = "FFmpeg build has no h264_qsv"
    else:
        profile.qsv_skip_reason = "No Intel GPU detected"

    return profile


def involvement_rows(hw: HardwareProfile, fps: int = 30) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    cpu_used = hw.recommended_av2_cpu_used(fps)

    nvidia_label = "External / discrete NVIDIA GPU"
    if not hw.nvidia_gpus:
        rows.append(
            {
                "device": nvidia_label,
                "status": "NOT involved",
                "detail": hw.nvenc_skip_reason or "No NVIDIA GPU detected",
            }
        )
    else:
        names = "; ".join(hw.nvidia_gpus)
        detail = (
            f"{names} | not used for encode. NVENC has no AV2 encoder — "
            f"encode stays on libavm-av2 (CPU)."
        )
        rows.append({"device": nvidia_label, "status": "NOT involved", "detail": detail})

    intel_label = "Internal Intel GPU (iGPU / Arc)"
    if not hw.intel_gpus:
        rows.append(
            {
                "device": intel_label,
                "status": "NOT involved",
                "detail": hw.qsv_skip_reason or "No Intel GPU adapter detected",
            }
        )
    else:
        names = "; ".join(hw.intel_gpus)
        detail = (
            f"{names} | Quick Sync does not encode AV2. "
            f"Encode is libavm-av2 on the CPU."
        )
        rows.append({"device": intel_label, "status": "NOT involved", "detail": detail})

    is_intel_cpu = "intel" in hw.cpu_name.lower()
    cpu_label = "Intel CPU" if is_intel_cpu else f"CPU ({hw.cpu_name.split()[0] if hw.cpu_name else 'host'})"
    av2 = (
        f"AV2 encode via libavm-av2 cpu-used={cpu_used} "
        f"threads≈{hw.recommended_av2_threads()}"
        if hw.has_av2
        else f"libavm-av2 UNAVAILABLE — {hw.av2_skip_reason}"
    )
    aac = (
        "xHE-AAC encode via libfdk_xhe_aac"
        if hw.has_xhe_aac
        else f"libfdk_xhe_aac UNAVAILABLE — {hw.xhe_aac_skip_reason}"
    )
    grab = "libX11 window grab" if not hw.capture_skip_reason else "no X11 display"
    cpu_roles = [
        f"{hw.cpu_name} — {hw.cpu_count} logical threads",
        "GUI orchestration",
        grab,
        "loopback / microphone mix",
        av2,
        aac,
    ]
    rows.append(
        {
            "device": cpu_label,
            "status": "INVOLVED",
            "detail": " | ".join(cpu_roles),
        }
    )

    if hw.other_gpus:
        rows.append(
            {
                "device": "Other GPU adapter(s)",
                "status": "Detected only",
                "detail": "; ".join(hw.other_gpus),
            }
        )
    return rows


def format_involvement_report(hw: HardwareProfile, fps: int = 30) -> str:
    lines = [
        "=== Hardware inventory ===",
        f"  CPU:    {hw.cpu_name} ({hw.cpu_count} threads)",
        f"  NVIDIA: {', '.join(hw.nvidia_gpus) if hw.nvidia_gpus else '(none)'}",
        f"  Intel:  {', '.join(hw.intel_gpus) if hw.intel_gpus else '(none)'}",
    ]
    if hw.other_gpus:
        lines.append(f"  Other:  {', '.join(hw.other_gpus)}")
    lines += [
        f"  FFmpeg: {hw.ffmpeg_version or hw.ffmpeg_path or '(missing)'}",
        f"  Caps:   libavm-av2={hw.has_av2} libfdk_xhe_aac={hw.has_xhe_aac} "
        f"x11grab={hw.has_x11grab} NVENC={hw.has_nvenc} QSV={hw.has_qsv}",
        f"  Plan:   capture the window; encode AV2 with libavm-av2 "
        f"(cpu-used {hw.recommended_av2_cpu_used(fps)}); audio xHE-AAC",
        "=== Involvement (this recorder) ===",
    ]
    for row in involvement_rows(hw, fps):
        lines.append(f"  [{row['status']}] {row['device']}")
        lines.append(f"           {row['detail']}")
    if hw.av2_skip_reason and not hw.has_av2:
        lines.append(f"  WARNING: {hw.av2_skip_reason}")
    if hw.xhe_aac_skip_reason and not hw.has_xhe_aac:
        lines.append(f"  WARNING: {hw.xhe_aac_skip_reason}")
    return "\n".join(lines)


def main() -> int:
    p = argparse.ArgumentParser(description="Detect GPUs/CPU/FFmpeg for the AV2 recorder")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fps", type=int, default=30)
    args = p.parse_args()
    hw = detect()
    if args.json:
        print(
            json.dumps(
                {
                    "summary": hw.summary(),
                    "cpu_name": hw.cpu_name,
                    "cpu_count": hw.cpu_count,
                    "nvidia_gpus": hw.nvidia_gpus,
                    "intel_gpus": hw.intel_gpus,
                    "other_gpus": hw.other_gpus,
                    "has_av2": hw.has_av2,
                    "has_xhe_aac": hw.has_xhe_aac,
                    "has_x11grab": hw.has_x11grab,
                    "has_nvenc": hw.has_nvenc,
                    "has_qsv": hw.has_qsv,
                    "av2_skip_reason": hw.av2_skip_reason,
                    "xhe_aac_skip_reason": hw.xhe_aac_skip_reason,
                    "capture_skip_reason": hw.capture_skip_reason,
                    "ffmpeg_path": hw.ffmpeg_path,
                    "ffmpeg_version": hw.ffmpeg_version,
                    "involvement": involvement_rows(hw, args.fps),
                    "report": format_involvement_report(hw, args.fps),
                },
                indent=2,
            )
        )
    else:
        print(format_involvement_report(hw, args.fps))
    return 0 if hw.has_av2 and hw.has_xhe_aac and not hw.capture_skip_reason else 2


if __name__ == "__main__":
    raise SystemExit(main())
