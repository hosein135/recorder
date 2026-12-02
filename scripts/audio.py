#!/usr/bin/env python3
"""Loopback (internal) + microphone capture via SoundCard, then xHE-AAC muxed.

SoundCard talks to PulseAudio/PipeWire on Linux through libpulse. The Nix
build supplies libpulse; the daemon socket lives on the host under
XDG_RUNTIME_DIR (bridged by ./run.sh). FFmpeg has no portable loopback
demuxer, so audio is captured here and muxed after the video encode stops.
"""

from __future__ import annotations

import os
import queue
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np

try:
    import soundcard as sc
except ImportError:  # pragma: no cover - bootstrap installs this
    sc = None  # type: ignore[assignment]


AudioMode = Literal["internal", "external", "both"]
SAMPLE_RATE = 48000
CHUNK = 1024


@dataclass
class AudioDevice:
    id: str
    name: str
    is_loopback: bool

    def label(self) -> str:
        kind = "loopback" if self.is_loopback else "microphone"
        return f"{self.name}  ({kind})"


def pulse_status() -> str:
    """One-line diagnosis of host Pulse/PipeWire visibility from this process."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    server = os.environ.get("PULSE_SERVER", "")
    sock = ""
    if runtime:
        cand = os.path.join(runtime, "pulse", "native")
        if os.path.exists(cand):
            sock = cand
    bits = [
        f"XDG_RUNTIME_DIR={runtime or 'unset'}",
        f"PULSE_SERVER={server or 'unset'}",
        f"pulse_sock={sock or 'missing'}",
    ]
    return " | ".join(bits)


def _require_soundcard() -> None:
    if sc is None:
        raise RuntimeError(
            "Python package 'soundcard' is missing (or its audio library did not "
            "load). Run ./run.sh, which enters the Nix shell that provides "
            f"python, soundcard and libpulse. ({pulse_status()})"
        )


def _is_loopback_mic(mic: object) -> bool:
    if getattr(mic, "isloopback", False):
        return True
    mic_id = str(getattr(mic, "id", "")).lower()
    name = str(getattr(mic, "name", "")).lower()
    return ".monitor" in mic_id or name.endswith("monitor")


def list_microphones() -> list[AudioDevice]:
    _require_soundcard()
    try:
        raw = list(sc.all_microphones(include_loopback=False))
    except Exception as exc:
        raise RuntimeError(
            f"Cannot list microphones via Pulse/PipeWire: {exc}. ({pulse_status()})"
        ) from exc
    out: list[AudioDevice] = []
    for mic in raw:
        if _is_loopback_mic(mic):
            continue
        out.append(AudioDevice(id=str(mic.id), name=str(mic.name), is_loopback=False))
    return out


def list_loopbacks() -> list[AudioDevice]:
    _require_soundcard()
    try:
        raw = list(sc.all_microphones(include_loopback=True))
    except Exception as exc:
        raise RuntimeError(
            f"Cannot list loopback (monitor) sources via Pulse/PipeWire: {exc}. "
            f"({pulse_status()})"
        ) from exc
    out: list[AudioDevice] = []
    for mic in raw:
        if not _is_loopback_mic(mic):
            continue
        out.append(AudioDevice(id=str(mic.id), name=str(mic.name), is_loopback=True))
    return out


def default_microphone() -> AudioDevice | None:
    _require_soundcard()
    try:
        mic = sc.default_microphone()
    except Exception:
        mic = None
    if mic is None or _is_loopback_mic(mic):
        mics = list_microphones()
        return mics[0] if mics else None
    return AudioDevice(id=str(mic.id), name=str(mic.name), is_loopback=False)


def default_loopback() -> AudioDevice | None:
    _require_soundcard()
    speaker = None
    try:
        speaker = sc.default_speaker()
    except Exception:
        pass
    loopbacks = list_loopbacks()
    if speaker is not None:
        spk_id = str(speaker.id)
        spk_name = str(speaker.name)
        for lb in loopbacks:
            if spk_id and (spk_id in lb.id or lb.id.startswith(spk_id)):
                return lb
            if spk_name and spk_name in lb.name:
                return lb
    return loopbacks[0] if loopbacks else None


def _open_mic(device: AudioDevice):
    _require_soundcard()
    for mic in sc.all_microphones(include_loopback=device.is_loopback):
        if str(mic.id) == device.id:
            return mic
        if str(mic.name) == device.name:
            return mic
    raise RuntimeError(f"Audio device disappeared: {device.name}")


def _to_stereo(frames: np.ndarray) -> np.ndarray:
    if frames.ndim == 1:
        frames = frames.reshape(-1, 1)
    if frames.shape[1] == 1:
        return np.repeat(frames, 2, axis=1)
    if frames.shape[1] > 2:
        return frames[:, :2]
    return frames


def _pcm16(frames: np.ndarray) -> bytes:
    clipped = np.clip(_to_stereo(frames), -1.0, 1.0)
    return (clipped * 32767.0).astype(np.int16).tobytes()


def _snap_wav_rate(n: int) -> int:
    allowed = (8000, 12000, 16000, 24000, 48000)
    n = max(8000, min(48000, int(n)))
    return min(allowed, key=lambda rate: abs(rate - n))


class AudioRecorder:
    def __init__(
        self,
        mode: AudioMode,
        wav_path: Path,
        microphone: AudioDevice | None = None,
        loopback: AudioDevice | None = None,
        sample_rate: int = SAMPLE_RATE,
    ) -> None:
        self.mode = mode
        self.wav_path = wav_path
        self.microphone = microphone
        self.loopback = loopback
        self.sample_rate = _snap_wav_rate(sample_rate)
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: str | None = None

    def start(self) -> None:
        self.wav_path.parent.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._run, name="pulse-capture", daemon=True)
        self._thread.start()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._pause.set()
        else:
            self._pause.clear()

    def stop(self, timeout: float = 8.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        if self._error:
            raise RuntimeError(self._error)

    def _run(self) -> None:
        try:
            use_internal = self.mode in ("internal", "both")
            use_mic = self.mode in ("external", "both")
            lb = self.loopback or (default_loopback() if use_internal else None)
            mic = self.microphone or (default_microphone() if use_mic else None)
            if use_internal and lb is None:
                raise RuntimeError(
                    "No loopback device for internal audio. Need a Pulse/PipeWire "
                    f"monitor source. ({pulse_status()})"
                )
            if use_mic and mic is None:
                raise RuntimeError(f"No microphone found. ({pulse_status()})")

            sources: list[AudioDevice] = []
            if use_internal and lb is not None:
                sources.append(lb)
            if use_mic and mic is not None:
                sources.append(mic)

            queues = [queue.Queue(maxsize=32) for _ in sources]
            workers: list[threading.Thread] = []

            def _pump(device: AudioDevice, q: queue.Queue) -> None:
                try:
                    with _open_mic(device).recorder(
                        samplerate=self.sample_rate, channels=2, blocksize=CHUNK
                    ) as rec:
                        while not self._stop.is_set():
                            frames = _to_stereo(
                                np.asarray(rec.record(numframes=CHUNK), dtype=np.float32)
                            )
                            try:
                                q.put(frames, timeout=0.5)
                            except queue.Full:
                                continue
                except Exception as exc:
                    self._error = str(exc)
                    self._stop.set()

            for device, q in zip(sources, queues):
                t = threading.Thread(target=_pump, args=(device, q), daemon=True)
                workers.append(t)
                t.start()

            with wave.open(str(self.wav_path), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(self.sample_rate)
                while not self._stop.is_set() or any(not q.empty() for q in queues):
                    chunks: list[np.ndarray] = []
                    timed_out = False
                    for q in queues:
                        try:
                            chunks.append(q.get(timeout=0.4))
                        except queue.Empty:
                            timed_out = True
                            break
                    if timed_out:
                        if self._stop.is_set():
                            break
                        continue
                    if self._pause.is_set():
                        continue
                    n = min(c.shape[0] for c in chunks)
                    mixed = chunks[0][:n].copy()
                    for extra in chunks[1:]:
                        mixed += extra[:n]
                    if len(chunks) > 1:
                        mixed *= 0.7
                    wf.writeframes(_pcm16(mixed))

            for t in workers:
                t.join(timeout=2.0)
        except Exception as exc:
            self._error = str(exc)
