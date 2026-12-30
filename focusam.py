"""
FocusAM — Real-Time System Audio Amplitude Modulator (Windows / Cross-platform)
===============================================================================
Applies real-time rapid Amplitude Modulation (AM) — inspired by Braintunes
(https://braintunes.app/) and Woods et al. (2024, Communications Biology) —
to any desktop audio routed through a virtual audio cable (e.g., VB-Cable).

Quick setup (Windows):
  1. Install VB-Cable (free): https://vb-audio.com/Cable/
  2. Install dependencies:
       pixi add python numpy
       pixi add --pypi sounddevice pycaw
     (or: pip install sounddevice numpy pycaw)
  3. Run FocusAM:
       pixi run python focusam.py
  4. Select "CABLE Output" as Audio Input and your real speakers/headphones
     as Audio Output, then click Start Processing.
     With pycaw installed, FocusAM automatically switches Windows default
     output to "CABLE Input" on Start, syncs your keyboard volume keys &
     taskbar slider, and restores your original speakers on Stop or Close.
"""

from __future__ import annotations

import atexit
import ctypes
import json
import math
import os
from pathlib import Path
import queue
import sys
import time
import tkinter as tk
import warnings
from tkinter import messagebox, ttk

# Prevent OpenBLAS / MKL / OpenMP from spawning spin-waiting worker threads
# for tiny real-time audio blocks (the #1 cause of high CPU usage in NumPy DSP).
for _env_var in (
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OMP_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_env_var, "1")

try:
    import numpy as np
    import sounddevice as sd
except ImportError as exc:
    raise SystemExit(
        "Missing dependency. Install with:\n"
        "  pip install sounddevice numpy\n"
        f"Details: {exc}"
    )

# Optional Windows Core Audio integration (pycaw + comtypes):
#   1) Auto-switch Windows default playback device to CABLE Input on Start
#      and restore original speakers on Stop / Close
#   2) Sync Windows taskbar slider & keyboard volume/mute keys into FocusAM
PYCAW_AVAILABLE = False
if sys.platform == "win32":
    try:
        from ctypes import HRESULT, POINTER, c_uint, c_void_p, c_wchar_p, cast
        import comtypes
        from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown
        warnings.filterwarnings("ignore", category=UserWarning, module=r"pycaw.*")
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        CLSID_PolicyConfigClient = GUID("{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}")

        class IPolicyConfig(IUnknown):
            _iid_ = GUID("{F8679F50-850A-41CF-9C72-430F290290C8}")
            _methods_ = [
                COMMETHOD([], HRESULT, "GetMixFormat", (["in"], c_wchar_p, "pwstr"), (["out"], POINTER(c_void_p), "pp")),
                COMMETHOD([], HRESULT, "GetDeviceFormat", (["in"], c_wchar_p, "pwstr"), (["in"], c_uint, "bDefault"), (["out"], POINTER(c_void_p), "pp")),
                COMMETHOD([], HRESULT, "ResetDeviceFormat", (["in"], c_wchar_p, "pwstr")),
                COMMETHOD([], HRESULT, "SetDeviceFormat", (["in"], c_wchar_p, "pwstr"), (["in"], c_void_p, "p1"), (["in"], c_void_p, "p2")),
                COMMETHOD([], HRESULT, "GetProcessingPeriod", (["in"], c_wchar_p, "pwstr"), (["in"], c_uint, "bDefault"), (["out"], c_void_p, "p1"), (["out"], c_void_p, "p2")),
                COMMETHOD([], HRESULT, "SetProcessingPeriod", (["in"], c_wchar_p, "pwstr"), (["in"], c_void_p, "p1")),
                COMMETHOD([], HRESULT, "GetShareMode", (["in"], c_wchar_p, "pwstr"), (["out"], c_void_p, "p1")),
                COMMETHOD([], HRESULT, "SetShareMode", (["in"], c_wchar_p, "pwstr"), (["in"], c_void_p, "p1")),
                COMMETHOD([], HRESULT, "GetPropertyValue", (["in"], c_wchar_p, "pwstr"), (["in"], c_void_p, "k"), (["out"], c_void_p, "v")),
                COMMETHOD([], HRESULT, "SetPropertyValue", (["in"], c_wchar_p, "pwstr"), (["in"], c_void_p, "k"), (["in"], c_void_p, "v")),
                COMMETHOD([], HRESULT, "SetDefaultEndpoint", (["in"], c_wchar_p, "wszDeviceId"), (["in"], c_uint, "eRole")),
            ]

        PYCAW_AVAILABLE = True
    except Exception:
        PYCAW_AVAILABLE = False


# ---------------------------------------------------------------------------
# Presets matching brainwave entrainment bands (Woods et al., 2024)
# ---------------------------------------------------------------------------
MODE_PRESETS: dict[str, tuple[float, str]] = {
    "Focus (Beta)": (16.0, "12–30 Hz · Deep work & sustained attention"),
    "Relax (Alpha)": (10.0, "8–12 Hz · Calm, wakeful focus"),
    "Meditate (Theta)": (6.0, "4–8 Hz · Reflective, meditative state"),
    "Sleep (Delta)": (2.0, "0.5–4 Hz · Slow, restful drifting"),
}

INTENSITY_PRESETS: dict[str, float] = {
    "Gentle": 0.10,
    "Balanced": 0.25,
    "Deep": 0.45,
    "Intense": 0.75,
}


# ---------------------------------------------------------------------------
# Windows Core Audio Controller (Auto-Switch Default Output + Volume Sync)
# ---------------------------------------------------------------------------
class WindowsAudioController:
    """
    Handles two Windows conveniences via pycaw + IPolicyConfig:
      1. Auto-switches Windows default output to 'CABLE Input' when FocusAM starts,
         and restores the user's previous speakers on Stop / Close / exit.
      2. Mirrors CABLE Input's Windows volume & mute state into FocusAM so
         keyboard volume keys and the taskbar slider work naturally.
    """

    def __init__(self):
        self.available = PYCAW_AVAILABLE
        self._com_initialized = False
        self._saved_default_id: str | None = None
        self._saved_default_name: str = ""
        self._cached_vol = None
        self._cached_is_cable: bool = False
        self._cache_ts: float = 0.0
        self._target_name: str = ""
        self._target_vol = None
        self._last_synced_scalar: float | None = None
        self._last_synced_mute: bool | None = None
        atexit.register(self.restore_default_output)

    def invalidate_volume_cache(self) -> None:
        self._cached_vol = None
        self._target_vol = None
        self._last_synced_scalar = None
        self._last_synced_mute = None
        self._cache_ts = 0.0

    def _find_output_volume_by_name(self, target_name: str):
        """Find active IAudioEndpointVolume for the chosen physical output device."""
        if not self.available or not target_name:
            return None
        target_low = target_name.lower()
        try:
            for dev in AudioUtilities.GetAllDevices():
                name = str(getattr(dev, "FriendlyName", "") or "")
                low = name.lower()
                state = getattr(dev, "state", None)
                if state is not None and getattr(state, "value", state) != 1:
                    continue
                if any(k in low for k in ("cable input", "cable in ", "vb-audio")):
                    continue
                if low == target_low or target_low in low or low in target_low:
                    return self._get_endpoint_volume(dev)
        except Exception:
            return None
        return None

    def _ensure_com(self) -> None:
        if self.available and not self._com_initialized:
            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            self._com_initialized = True

    @staticmethod
    def _get_device_id(dev) -> str | None:
        dev_id = getattr(dev, "id", None)
        if dev_id:
            return str(dev_id)
        if hasattr(dev, "GetId"):
            try:
                return str(dev.GetId())
            except Exception:
                return None
        return None

    @staticmethod
    def _get_endpoint_volume(dev):
        if hasattr(dev, "EndpointVolume"):
            return dev.EndpointVolume
        interface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        return cast(interface, POINTER(IAudioEndpointVolume))

    def get_default_output_name(self) -> str:
        """Return FriendlyName of current Windows default playback device (or '')."""
        if not self.available:
            return ""
        self._ensure_com()
        try:
            dev = AudioUtilities.GetSpeakers()
            if dev is None:
                return ""
            name = str(getattr(dev, "FriendlyName", "") or "")
            if name:
                return name
            # Older pycaw versions return raw IMMDevice without FriendlyName attribute
            dev_id = self._get_device_id(dev)
            if dev_id:
                for d in AudioUtilities.GetAllDevices():
                    if self._get_device_id(d) == dev_id:
                        return str(getattr(d, "FriendlyName", "") or "")
            return ""
        except Exception:
            return ""

    def _set_default_endpoint(self, device_id: str) -> bool:
        if not self.available or not device_id:
            return False
        self._ensure_com()
        try:
            policy = comtypes.CoCreateInstance(
                CLSID_PolicyConfigClient,
                interface=IPolicyConfig,
                clsctx=CLSCTX_ALL,
            )
            for role in (0, 1, 2):
                policy.SetDefaultEndpoint(device_id, role)
            self.invalidate_volume_cache()
            return True
        except Exception:
            return False

    def _find_cable_input_id(self) -> str | None:
        """Find active 'CABLE Input (VB-Audio Virtual Cable)' ID (avoiding 16ch)."""
        if not self.available:
            return None
        self._ensure_com()
        try:
            fallback_id: str | None = None
            for dev in AudioUtilities.GetAllDevices():
                name = str(getattr(dev, "FriendlyName", "") or "")
                low = name.lower()
                state = getattr(dev, "state", None)
                if state is not None and getattr(state, "value", state) != 1:
                    continue
                if "cable input" in low and "16ch" not in low:
                    return self._get_device_id(dev)
                if "vb-audio" in low and "input" in low and "16ch" not in low:
                    fallback_id = self._get_device_id(dev)
            return fallback_id
        except Exception:
            return None

    def switch_to_cable_input(self) -> tuple[bool, str]:
        """Save current default output (if not already CABLE Input) and switch to CABLE Input."""
        if not self.available:
            return False, "pycaw not installed"
        self._ensure_com()

        cable_id = self._find_cable_input_id()
        if not cable_id:
            return False, "CABLE Input device not found"

        try:
            cur = AudioUtilities.GetSpeakers()
            cur_id = self._get_device_id(cur) if cur is not None else None
            cur_name = str(getattr(cur, "FriendlyName", "") or "")

            if cur_id and cur_id != cable_id:
                self._saved_default_id = cur_id
                self._saved_default_name = cur_name or "previous speakers"

                try:
                    cur_vol = self._get_endpoint_volume(cur)
                    cur_scalar = float(cur_vol.GetMasterVolumeLevelScalar())
                    cur_mute = int(cur_vol.GetMute())
                except Exception:
                    cur_scalar, cur_mute = None, None

                if self._set_default_endpoint(cable_id):
                    if cur_scalar is not None:
                        try:
                            new_dev = AudioUtilities.GetSpeakers()
                            new_vol = self._get_endpoint_volume(new_dev)
                            new_vol.SetMasterVolumeLevelScalar(cur_scalar, None)
                            new_vol.SetMute(cur_mute, None)
                        except Exception:
                            pass
                    return True, f"Switched to CABLE Input (will restore {self._saved_default_name})"
                return False, "Failed to switch default endpoint"

            return True, "Already on CABLE Input"
        except Exception as err:
            return False, str(err)

    def restore_default_output(self) -> bool:
        """Restore the user's original Windows default playback device."""
        if not self.available or not self._saved_default_id:
            return False
        target_id = self._saved_default_id
        self._saved_default_id = None
        return self._set_default_endpoint(target_id)

    def read_volume(self, target_output_name: str = "") -> tuple[float, int, bool, bool]:
        """
        Mirror CABLE Input's Windows volume & mute state directly onto the real
        hardware output device (giving true 0%-100% hardware range with zero
        double-attenuation). Falls back to software gain only if the hardware
        endpoint cannot be accessed.
        Return (software_gain, percent, is_muted, is_cable_default).
        """
        if not self.available:
            return 1.0, 100, False, False

        self._ensure_com()
        now = time.monotonic()
        try:
            target_changed = bool(target_output_name and target_output_name != self._target_name)
            # Only re-enumerate COM devices when uncached, output changed, or (if not on cable) every 5s
            needs_refresh = (
                self._cached_vol is None
                or target_changed
                or (not self._cached_is_cable and (now - self._cache_ts) >= 5.0)
            )
            if needs_refresh:
                dev = AudioUtilities.GetSpeakers()
                if dev is None:
                    self._cached_vol = None
                    self._cached_is_cable = False
                    self._cache_ts = now
                    return 1.0, 100, False, False

                name = str(getattr(dev, "FriendlyName", "") or "")
                is_cable = (not name) or any(
                    k in name.lower() for k in ("cable", "vb-audio", "voicemeeter")
                )
                self._cached_is_cable = is_cable
                self._cached_vol = self._get_endpoint_volume(dev) if is_cable else None
                if is_cable and target_output_name:
                    if target_output_name != self._target_name:
                        self._last_synced_scalar = None
                        self._last_synced_mute = None
                    self._target_name = target_output_name
                    self._target_vol = self._find_output_volume_by_name(target_output_name)
                else:
                    self._target_vol = None
                self._cache_ts = now

            if not self._cached_is_cable or self._cached_vol is None:
                return 1.0, 100, False, False

            muted = bool(self._cached_vol.GetMute())
            scalar = max(0.0, min(1.0, float(self._cached_vol.GetMasterVolumeLevelScalar())))
            pct = int(round(scalar * 100))

            # Preferred path: mirror CABLE Input volume directly onto real speakers
            if self._target_vol is not None:
                try:
                    if (
                        self._last_synced_scalar is None
                        or abs(self._last_synced_scalar - scalar) > 1e-3
                    ):
                        self._target_vol.SetMasterVolumeLevelScalar(scalar, None)
                        self._last_synced_scalar = scalar
                    if self._last_synced_mute != muted:
                        self._target_vol.SetMute(int(muted), None)
                        self._last_synced_mute = muted
                    # Hardware handles full 0%-100% volume; keep DSP at unity gain
                    return 1.0, pct, muted, True
                except Exception:
                    self._target_vol = None

            # Fallback if target hardware endpoint wasn't found: software taper
            gain = 0.0 if (muted or scalar <= 0.001) else (scalar ** 2.0)
            return gain, pct, muted, True
        except Exception:
            self.invalidate_volume_cache()
            return 1.0, 100, False, False


# ---------------------------------------------------------------------------
# Fast Zero-BLAS 1-Pole IIR Filter (O(log N) parallel prefix scan in NumPy)
# ---------------------------------------------------------------------------
class FastOnePoleLP:
    """
    Exact 1-pole causal low-pass filter using a pure elementwise O(log N)
    associative prefix scan (10-11 NumPy slice ops per block).
    Avoids BLAS/OpenBLAS/MKL matrix multiplications completely so worker
    thread pools never spin up inside the real-time audio callback.
    """

    def __init__(self, cutoff_hz: float, sample_rate: int, channels: int = 2):
        self.cutoff_hz = cutoff_hz
        self.sample_rate = max(sample_rate, 1)
        self.channels = channels
        self.state = np.zeros(channels, dtype=np.float32)
        self._update_coeff()

    def _update_coeff(self) -> None:
        self._alpha = np.float32(1.0 - math.exp(-2.0 * math.pi * self.cutoff_hz / self.sample_rate))
        self._r = np.float32(1.0 - float(self._alpha))

    def reset(self, sample_rate: int, channels: int) -> None:
        self.sample_rate = max(sample_rate, 1)
        self.channels = channels
        self.state = np.zeros(channels, dtype=np.float32)
        self._update_coeff()

    def process(self, x: np.ndarray) -> np.ndarray:
        n_frames, channels = x.shape
        if channels != self.channels:
            self.reset(self.sample_rate, channels)
        if n_frames == 0:
            return x.copy()

        y = (x * self._alpha).astype(np.float32, copy=True)
        y[0] += self._r * self.state
        r_pow = self._r
        step = 1
        while step < n_frames:
            y[step:] += r_pow * y[:-step]
            r_pow = np.float32(r_pow * r_pow)
            step <<= 1
        self.state = y[-1].copy()
        return y


# ---------------------------------------------------------------------------
# Real-time DSP Engine
# ---------------------------------------------------------------------------
class AmplitudeModulationEngine:
    """Real-time AM processor with smooth ramping, wet/dry mix, volume, and soft limiting."""

    def __init__(self, sample_rate: int = 48000, block_size: int = 2048):
        self.sample_rate = sample_rate
        self.block_size = block_size
        self.channels = 2

        # Target parameters (updated from GUI thread)
        self.target_freq_hz: float = 16.0
        self.target_depth: float = 0.25       # 0.0 to 0.90
        self.target_wet_mix: float = 1.0      # 0.0 (Dry) to 1.0 (Wet)
        self.target_noise_level: float = 0.0  # 0.0 to 0.18
        self.target_gain: float = 1.0         # 0.0 to 1.25 (In-app Output Volume)
        self.system_volume: float = 1.0       # 0.0 to 1.0 (Synced from Windows CABLE Input)
        self.bypass: bool = False
        self.band_selective: bool = True      # Protect sub-bass & hi-hats
        self.waveform: str = "sine"           # "sine" or "soft_pulse"

        # Smoothed live state (DSP thread only)
        self._current_freq_hz: float = 16.0
        self._current_depth: float = 0.25
        self._current_noise_level: float = 0.0
        self._current_wet: float = 1.0
        self._current_gain: float = 1.0
        self._phase: float = 0.0

        # Fast vectorized crossover filters (140 Hz & 3800 Hz) and brown noise filter (~40 Hz)
        self._lp_low = FastOnePoleLP(140.0, sample_rate, 2)
        self._lp_high = FastOnePoleLP(3800.0, sample_rate, 2)
        self._lp_brown = FastOnePoleLP(40.0, sample_rate, 2)

        # Metering (DSP -> GUI)
        self.input_rms: float = 0.0
        self.output_rms: float = 0.0
        self.current_mod_value: float = 1.0
        self.xrun_count: int = 0

        # Stream handle
        self._stream: sd.Stream | None = None
        self.running: bool = False
        self.status_queue: queue.Queue[str] = queue.Queue(maxsize=32)

    def _generate_envelope(self, n_frames: int) -> np.ndarray:
        """Return per-sample AM multiplier centered cleanly below 1.0 (pure float32)."""
        if self._current_freq_hz == self.target_freq_hz:
            step = np.float32(2.0 * math.pi * self.target_freq_hz / self.sample_rate)
            phases = np.float32(self._phase) + step * np.arange(1, n_frames + 1, dtype=np.float32)
        else:
            freqs = np.linspace(self._current_freq_hz, self.target_freq_hz, n_frames, dtype=np.float32)
            self._current_freq_hz = self.target_freq_hz
            phase_inc = np.float32(2.0 * math.pi / self.sample_rate) * freqs
            phases = np.float32(self._phase) + np.cumsum(phase_inc, dtype=np.float32)

        self._phase = float(phases[-1] % (2.0 * math.pi))

        lfo = np.float32(0.5) * (np.float32(1.0) + np.cos(phases))
        if self.waveform == "soft_pulse":
            lfo = lfo ** np.float32(1.6)

        if self._current_depth == self.target_depth:
            env = np.float32(1.0) - np.float32(self.target_depth) * (np.float32(1.0) - lfo)
        else:
            depths = np.linspace(self._current_depth, self.target_depth, n_frames, dtype=np.float32)
            self._current_depth = self.target_depth
            env = np.float32(1.0) - depths * (np.float32(1.0) - lfo)

        self.current_mod_value = float(env[-1])
        return env[:, None]

    def _generate_brown_noise(self, n_frames: int, channels: int) -> np.ndarray:
        """Generate smooth stereo brown noise using the vectorized 1-pole LP."""
        noise_level = np.linspace(
            self._current_noise_level, self.target_noise_level, n_frames, dtype=np.float32
        )
        self._current_noise_level = self.target_noise_level
        if float(np.max(noise_level)) < 1e-4:
            return np.zeros((n_frames, channels), dtype=np.float32)

        white = np.random.uniform(-1.0, 1.0, size=(n_frames, channels)).astype(np.float32)
        brown = self._lp_brown.process(white)
        return brown * (noise_level[:, None] * 6.0)

    @staticmethod
    def _soft_limit(y: np.ndarray, threshold: float = 0.90) -> np.ndarray:
        """Smooth tanh soft-limiter above threshold to prevent harsh digital clipping."""
        mag = np.abs(y)
        over = mag > threshold
        if not np.any(over):
            return y
        headroom = 1.0 - threshold
        y_out = y.copy()
        excess = (mag[over] - threshold) / headroom
        y_out[over] = np.sign(y[over]) * (threshold + headroom * np.tanh(excess))
        return y_out

    def process_block(self, indata: np.ndarray) -> np.ndarray:
        """Pure DSP block processor (offline-testable)."""
        n_frames, channels = indata.shape
        x = indata.astype(np.float32, copy=True)

        self.input_rms = float(np.sqrt(np.mean(x * x) + 1e-12))

        # Fast-path: skip all DSP math when input is silent and brown noise is off
        if (
            self.input_rms < 1e-5
            and self.target_noise_level <= 1e-4
            and self._current_noise_level <= 1e-4
        ):
            self.output_rms = 0.0
            self.current_mod_value = 1.0
            return np.zeros_like(x)

        total_target_gain = float(self.target_gain * self.system_volume)
        gains = np.linspace(self._current_gain, total_target_gain, n_frames, dtype=np.float32)[:, None]
        self._current_gain = total_target_gain

        effective_wet = 0.0 if self.bypass else float(self.target_wet_mix)
        if self._current_wet <= 1e-4 and effective_wet <= 1e-4:
            self._current_wet = 0.0
            y = self._soft_limit(x * gains)
            self.output_rms = float(np.sqrt(np.mean(y * y) + 1e-12))
            self.current_mod_value = 1.0
            return y

        env = self._generate_envelope(n_frames)

        if self.band_selective:
            low = self._lp_low.process(x)
            low_mid = self._lp_high.process(x)
            mid = low_mid - low
            high = x - low_mid
            wet = low + (mid * env) + high * (0.65 + 0.35 * env)
        else:
            wet = x * env

        if self.target_noise_level > 1e-4 or self._current_noise_level > 1e-4:
            brown = self._generate_brown_noise(n_frames, channels)
            wet = wet + brown * (0.5 + 0.5 * env)

        makeup = 1.0 / max(1.0 - 0.30 * self._current_depth, 0.55)
        wet = wet * makeup

        if abs(self._current_wet - effective_wet) > 1e-4:
            mix = np.linspace(self._current_wet, effective_wet, n_frames, dtype=np.float32)[:, None]
            self._current_wet = effective_wet
            y = x * (1.0 - mix) + wet * mix
        elif effective_wet < 0.9999:
            y = x * (1.0 - effective_wet) + wet * effective_wet
        else:
            y = wet

        y = self._soft_limit(y * gains)
        self.output_rms = float(np.sqrt(np.mean(y * y) + 1e-12))
        return y

    def _audio_callback(self, indata, outdata, frames, time_info, status):
        if status:
            self.xrun_count += 1
            try:
                self.status_queue.put_nowait(str(status))
            except queue.Full:
                pass
        outdata[:] = self.process_block(indata)

    def start(self, input_device: int, output_device: int) -> None:
        if self.running:
            self.stop()

        in_info = sd.query_devices(input_device)
        out_info = sd.query_devices(output_device)
        if in_info["hostapi"] != out_info["hostapi"]:
            raise RuntimeError(
                "Input and output devices use different audio drivers (Host APIs). "
                "Please select both devices from the same driver group."
            )

        self.channels = max(
            1,
            min(2, int(in_info["max_input_channels"]), int(out_info["max_output_channels"])),
        )
        self.xrun_count = 0

        candidate_rates = [48000, int(out_info["default_samplerate"]), 44100]
        last_err: Exception | None = None
        for sr in dict.fromkeys(candidate_rates):
            try:
                self.sample_rate = sr
                self._lp_low.reset(sr, self.channels)
                self._lp_high.reset(sr, self.channels)
                self._lp_brown.reset(sr, self.channels)
                self._stream = sd.Stream(
                    device=(input_device, output_device),
                    samplerate=sr,
                    blocksize=self.block_size,
                    channels=self.channels,
                    dtype="float32",
                    latency="high",
                    callback=self._audio_callback,
                )
                self._stream.start()
                self.running = True
                return
            except Exception as err:
                last_err = err
                self._stream = None

        raise RuntimeError(f"Could not open audio stream: {last_err}")

    def stop(self) -> None:
        self.running = False
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


# ---------------------------------------------------------------------------
# Host-API-aware Device Helpers (accurately matches WASAPI default speaker)
# ---------------------------------------------------------------------------
def _pick_preferred_hostapi() -> int | None:
    """Prefer Windows WASAPI (lowest latency & cleanest names), else default host API."""
    hostapis = sd.query_hostapis()
    if not hostapis:
        return None
    for idx, api in enumerate(hostapis):
        if "wasapi" in api["name"].lower():
            return idx
    return sd.default.hostapi


def list_audio_devices() -> tuple[list[tuple[int, str]], list[tuple[int, str]], str, int | None]:
    preferred_api = _pick_preferred_hostapi()
    hostapis = sd.query_hostapis()
    api_name = hostapis[preferred_api]["name"] if preferred_api is not None and hostapis else "Default"
    api_default_out = (
        hostapis[preferred_api].get("default_output_device")
        if preferred_api is not None and hostapis
        else sd.default.device[1]
    )

    inputs: list[tuple[int, str]] = []
    outputs: list[tuple[int, str]] = []
    for idx, dev in enumerate(sd.query_devices()):
        if preferred_api is not None and dev["hostapi"] != preferred_api:
            continue
        name = dev["name"]
        if dev["max_input_channels"] > 0:
            inputs.append((idx, name))
        if dev["max_output_channels"] > 0:
            outputs.append((idx, name))

    if not inputs or not outputs:
        inputs, outputs = [], []
        api_name = "All Drivers"
        api_default_out = sd.default.device[1]
        for idx, dev in enumerate(sd.query_devices()):
            tag = hostapis[dev["hostapi"]]["name"] if hostapis else ""
            label = f"{dev['name']} [{tag}]"
            if dev["max_input_channels"] > 0:
                inputs.append((idx, label))
            if dev["max_output_channels"] > 0:
                outputs.append((idx, label))

    return inputs, outputs, api_name, api_default_out


def _get_config_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / "FocusAM" / "config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "FocusAM" / "config.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "focusam" / "config.json"


CONFIG_PATH = _get_config_path()


def _load_config() -> dict:
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_config(updates: dict) -> None:
    try:
        cfg = _load_config()
        cfg.update(updates)
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


def guess_default_devices(
    inputs: list[tuple[int, str]],
    outputs: list[tuple[int, str]],
    api_default_out_id: int | None = None,
    win_default_name: str = "",
    saved_output_name: str = "",
) -> tuple[int, int]:
    """
    Prefer VB-Cable Output for Input and the user's true Windows default speaker
    (or last-selected speaker from user app config) for Output.
    """
    in_idx = 0
    for i, (_, name) in enumerate(inputs):
        low = name.lower()
        if "cable output" in low or "vb-audio" in low or "voicemeeter" in low or "blackhole" in low:
            in_idx = i
            break

    def _is_virtual_cable(name: str) -> bool:
        low = name.lower()
        return "cable input" in low or "cable in " in low or "vb-audio" in low

    def _match_output_name(target: str) -> int | None:
        if not target or _is_virtual_cable(target):
            return None
        t_low = target.lower().strip()
        for i, (_, name) in enumerate(outputs):
            n_low = name.lower().strip()
            if n_low == t_low or t_low in n_low or n_low in t_low:
                return i
        return None

    out_idx = None

    # 1. Active Windows Core Audio default speaker (if not currently on CABLE Input)
    out_idx = _match_output_name(win_default_name)

    # 2. Active WASAPI Host API default_output_device index (if not on CABLE Input)
    if out_idx is None and api_default_out_id is not None:
        for i, (dev_id, name) in enumerate(outputs):
            if dev_id == api_default_out_id and not _is_virtual_cable(name):
                out_idx = i
                break

    # 3. Last-selected real speaker remembered in user app config
    if out_idx is None:
        out_idx = _match_output_name(saved_output_name)

    # 4. Final fallback: first non-virtual-cable output device
    if out_idx is None:
        out_idx = 0
        for i, (_, name) in enumerate(outputs):
            if not _is_virtual_cable(name):
                out_idx = i
                break

    return in_idx, out_idx


# ---------------------------------------------------------------------------
# Lightweight Dark Hover Tooltip
# ---------------------------------------------------------------------------
class ToolTip:
    """Hover tooltip for any Tkinter widget with a short delay."""

    def __init__(self, widget: tk.Widget, text: str, delay_ms: int = 350):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._after_id: str | None = None
        self._tip_win: tk.Toplevel | None = None

        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel(self):
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        if self._tip_win is not None:
            return
        x = self.widget.winfo_rootx() + 14
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        win = tk.Toplevel(self.widget)
        win.wm_overrideredirect(True)
        win.wm_attributes("-topmost", True)
        win.configure(bg="#2e374d")

        lbl = tk.Label(
            win,
            text=self.text,
            bg="#1b2232",
            fg="#e8ecf4",
            font=("Segoe UI", 8),
            justify="left",
            wraplength=290,
            padx=9,
            pady=6,
        )
        lbl.pack(padx=1, pady=1)

        win.update_idletasks()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        tw = win.winfo_reqwidth()
        th = win.winfo_reqheight()
        if x + tw > sw - 12:
            x = max(12, sw - tw - 12)
        if y + th > sh - 12:
            y = max(12, self.widget.winfo_rooty() - th - 6)
        win.wm_geometry(f"+{x}+{y}")
        self._tip_win = win

    def _hide(self, _event=None):
        self._cancel()
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except Exception:
                pass
            self._tip_win = None


# ---------------------------------------------------------------------------
# Modern Dark Tkinter GUI (Simple / Advanced Toggle + HiDPI + Scrollable)
# ---------------------------------------------------------------------------
def _enable_windows_dpi_awareness() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def _apply_windows_dark_titlebar(window: tk.Tk, bg_hex: str = "#10131a") -> None:
    """Enable native Windows 10/11 dark title bar and blend caption color with app BG."""
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        use_dark = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE (20 on Win11/20H1+, 19 on older Win10)
        for attr in (20, 19):
            dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(use_dark), ctypes.sizeof(use_dark)
            )
        # DWMWA_CAPTION_COLOR (35 on Windows 11) expects 0x00BBGGRR
        h = bg_hex.lstrip("#")
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        colorref = ctypes.c_int((b << 16) | (g << 8) | r)
        dwmapi.DwmSetWindowAttribute(
            hwnd, 35, ctypes.byref(colorref), ctypes.sizeof(colorref)
        )
    except Exception:
        pass


def _create_wave_icon(size: int = 32) -> tk.PhotoImage:
    """Generate a crisp inline FocusAM wave icon (zero external .ico dependency)."""
    img = tk.PhotoImage(width=size, height=size)
    bg = "#181d27"
    border = "#2e394f"
    wave = "#4f8cff"
    glow = "#264680"
    dot = "#39d98a"

    # Fill rounded square background
    radius = 6
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            dx = max(radius - x, 0, x - (size - 1 - radius))
            dy = max(radius - y, 0, y - (size - 1 - radius))
            dist2 = dx * dx + dy * dy
            if dist2 > radius * radius:
                row.append("#10131a")
            elif dist2 >= (radius - 1) * (radius - 1) and (x < radius or x >= size - radius or y < radius or y >= size - radius):
                row.append(border)
            elif x in (0, size - 1) or y in (0, size - 1):
                row.append(border)
            else:
                row.append(bg)
        rows.append(row)

    # Draw modulated wave across center
    mid = size / 2.0
    for x in range(4, size - 4):
        t = (x - 4) / max(1, (size - 9))
        env = math.sin(math.pi * t)
        wy = mid - math.sin(t * 3.0 * 2.0 * math.pi) * (size * 0.27) * env
        iy = int(round(wy))
        for dy in (-2, -1, 0, 1, 2):
            yy = iy + dy
            if 2 <= yy < size - 2:
                if abs(dy) <= 1:
                    rows[yy][x] = wave
                elif rows[yy][x] == bg:
                    rows[yy][x] = glow

    # Accent dot in top-right corner
    for yy in range(6, 9):
        for xx in range(size - 9, size - 6):
            rows[yy][xx] = dot

    for y, row in enumerate(rows):
        img.put("{" + " ".join(row) + "}", to=(0, y))
    return img



class _WindowsTaskbarBypassButton:
    """Windows 10/11 Taskbar Thumbnail Toolbar button for toggling Bypass without opening the window."""

    BYPASS_BTN_ID = 1001
    THB_ICON = 0x0002
    THB_TOOLTIP = 0x0004
    THB_FLAGS = 0x0008
    THBF_ENABLED = 0x0000
    THBN_CLICKED = 0x1800
    WM_COMMAND = 0x0111
    SUBCLASS_ID = 42101

    def __init__(self, window: tk.Tk, on_toggle_bypass):
        self.window = window
        self.on_toggle_bypass = on_toggle_bypass
        self._hwnd = None
        self._taskbar_ptr = None
        self._vtable = None
        self._subclass_proc = None
        self._subclassed = False
        self._buttons_added = False
        self._msg_taskbar_created = 0
        self._icon_active = None
        self._icon_bypass = None
        self._bypass_state = False
        self._comctl32 = None
        self._user32 = None
        self._gdi32 = None
        self._THUMBBUTTON = None

    @staticmethod
    def _build_icon_pixels(size: int, bypassed: bool) -> bytes:
        """Build a minimalist 32-bit BGRA icon with no background box for crisp 16px readability.

        Active: 3 bold green soundwave bars (short-tall-short).
        Bypassed: 2 bold amber pause bars.
        """
        buf = bytearray(size * size * 4)

        def fill_pill(x0: float, y0: float, x1: float, y1: float, color: tuple[int, int, int]):
            r, g, b = color
            cx = (x0 + x1) * 0.5
            rad = (x1 - x0) * 0.5
            top_cy = y0 + rad
            bot_cy = y1 - rad
            for y in range(max(0, int(y0) - 1), min(size, int(y1) + 2)):
                for x in range(max(0, int(x0) - 1), min(size, int(x1) + 2)):
                    px = x + 0.5
                    py = y + 0.5
                    if py < top_cy:
                        dist = math.hypot(px - cx, py - top_cy)
                    elif py > bot_cy:
                        dist = math.hypot(px - cx, py - bot_cy)
                    else:
                        dist = abs(px - cx)
                    cov = max(0.0, min(1.0, rad + 0.5 - dist))
                    if cov > 0.0:
                        a = int(round(cov * 255))
                        idx = (y * size + x) * 4
                        if a > buf[idx + 3]:
                            # Premultiplied BGRA for clean Windows DWM alpha blending
                            buf[idx] = int(round(b * cov))
                            buf[idx + 1] = int(round(g * cov))
                            buf[idx + 2] = int(round(r * cov))
                            buf[idx + 3] = a

        s = size / 32.0
        if bypassed:
            amber = (245, 176, 65)
            # Two crisp pause bars
            fill_pill(6 * s, 5 * s, 13 * s, 27 * s, amber)
            fill_pill(19 * s, 5 * s, 26 * s, 27 * s, amber)
        else:
            green = (57, 217, 138)
            # Three crisp audio pulse bars (short - tall - short)
            fill_pill(4 * s, 10 * s, 10 * s, 22 * s, green)
            fill_pill(13 * s, 4 * s, 19 * s, 28 * s, green)
            fill_pill(22 * s, 10 * s, 28 * s, 22 * s, green)

        return bytes(buf)

    def _create_hicon(self, bypassed: bool, size: int = 32):
        """Create a Win32 HICON from an in-memory 32-bit BGRA pixel buffer."""
        from ctypes import wintypes

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        class ICONINFO(ctypes.Structure):
            _fields_ = [
                ("fIcon", wintypes.BOOL),
                ("xHotspot", wintypes.DWORD),
                ("yHotspot", wintypes.DWORD),
                ("hbmMask", wintypes.HBITMAP),
                ("hbmColor", wintypes.HBITMAP),
            ]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = size
        bmi.biHeight = -size  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        bits_ptr = ctypes.c_void_p()
        hcolor = self._gdi32.CreateDIBSection(
            None, ctypes.byref(bmi), 0, ctypes.byref(bits_ptr), None, 0
        )
        if not hcolor or not bits_ptr.value:
            return None

        pixels = self._build_icon_pixels(size, bypassed)
        ctypes.memmove(bits_ptr.value, pixels, len(pixels))
        hmask = self._gdi32.CreateBitmap(size, size, 1, 1, None)

        info = ICONINFO()
        info.fIcon = True
        info.xHotspot = 0
        info.yHotspot = 0
        info.hbmMask = hmask
        info.hbmColor = hcolor

        hicon = self._user32.CreateIconIndirect(ctypes.byref(info))
        self._gdi32.DeleteObject(hcolor)
        if hmask:
            self._gdi32.DeleteObject(hmask)
        return hicon or None

    def setup(self, initial_bypass: bool = False) -> None:
        if sys.platform != "win32":
            return
        self._bypass_state = bool(initial_bypass)
        try:
            from ctypes import wintypes

            self._user32 = ctypes.windll.user32
            self._gdi32 = ctypes.windll.gdi32
            self._comctl32 = ctypes.windll.comctl32
            ole32 = ctypes.windll.ole32

            # Explicit argtypes/restype to prevent 64-bit pointer truncation
            self._user32.GetParent.argtypes = [wintypes.HWND]
            self._user32.GetParent.restype = wintypes.HWND
            self._user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
            self._user32.RegisterWindowMessageW.restype = wintypes.UINT
            self._user32.CreateIconIndirect.argtypes = [ctypes.c_void_p]
            self._user32.CreateIconIndirect.restype = wintypes.HICON
            self._user32.DestroyIcon.argtypes = [wintypes.HICON]
            self._user32.DestroyIcon.restype = wintypes.BOOL

            self._gdi32.CreateDIBSection.argtypes = [
                wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
            ]
            self._gdi32.CreateDIBSection.restype = wintypes.HBITMAP
            self._gdi32.CreateBitmap.argtypes = [
                ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
            ]
            self._gdi32.CreateBitmap.restype = wintypes.HBITMAP
            self._gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
            self._gdi32.DeleteObject.restype = wintypes.BOOL

            SUBCLASSPROC = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t,
                wintypes.HWND,
                wintypes.UINT,
                ctypes.c_size_t,
                ctypes.c_ssize_t,
                ctypes.c_size_t,
                ctypes.c_size_t,
            )
            self._comctl32.SetWindowSubclass.argtypes = [
                wintypes.HWND, SUBCLASSPROC, ctypes.c_size_t, ctypes.c_size_t,
            ]
            self._comctl32.SetWindowSubclass.restype = wintypes.BOOL
            self._comctl32.RemoveWindowSubclass.argtypes = [
                wintypes.HWND, SUBCLASSPROC, ctypes.c_size_t,
            ]
            self._comctl32.RemoveWindowSubclass.restype = wintypes.BOOL
            self._comctl32.DefSubclassProc.argtypes = [
                wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t,
            ]
            self._comctl32.DefSubclassProc.restype = ctypes.c_ssize_t

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            class THUMBBUTTON(ctypes.Structure):
                _pack_ = 8
                _fields_ = [
                    ("dwMask", wintypes.UINT),
                    ("iId", wintypes.UINT),
                    ("iBitmap", wintypes.UINT),
                    ("hIcon", wintypes.HICON),
                    ("szTip", wintypes.WCHAR * 260),
                    ("dwFlags", wintypes.UINT),
                ]

            self._THUMBBUTTON = THUMBBUTTON

            self.window.update_idletasks()
            hwnd = self._user32.GetParent(self.window.winfo_id())
            if not hwnd:
                hwnd = self.window.winfo_id()
            self._hwnd = hwnd

            # Initialize COM (STA) and instantiate ITaskbarList3
            ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
            ole32.CoInitializeEx.restype = ctypes.c_long
            ole32.CoInitializeEx(None, 0x2)

            clsid_taskbar = GUID(
                0x56FDF344, 0xFD6D, 0x11D0,
                (ctypes.c_ubyte * 8)(0x95, 0x8A, 0x00, 0x60, 0x97, 0xC9, 0xA0, 0x90),
            )
            iid_taskbar3 = GUID(
                0xEA1AFB91, 0x9E28, 0x4B86,
                (ctypes.c_ubyte * 8)(0x90, 0xE9, 0x9E, 0x9F, 0x8A, 0x5E, 0xEF, 0xAF),
            )
            ole32.CoCreateInstance.argtypes = [
                ctypes.POINTER(GUID), ctypes.c_void_p, wintypes.DWORD,
                ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
            ]
            ole32.CoCreateInstance.restype = ctypes.c_long

            ptr = ctypes.c_void_p()
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid_taskbar), None, 0x1,
                ctypes.byref(iid_taskbar3), ctypes.byref(ptr),
            )
            if hr != 0 or not ptr.value:
                return

            self._taskbar_ptr = ptr
            self._vtable = ctypes.cast(
                ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
            ).contents

            # ITaskbarList::HrInit (vtable index 3)
            hr_init = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(self._vtable[3])
            if hr_init(self._taskbar_ptr) != 0:
                return

            self._icon_active = self._create_hicon(bypassed=False, size=32)
            self._icon_bypass = self._create_hicon(bypassed=True, size=32)
            self._msg_taskbar_created = self._user32.RegisterWindowMessageW("TaskbarButtonCreated")

            def _wnd_proc(h, msg, wp, lp, _uid, _ref):
                if msg == self.WM_COMMAND:
                    hiword = (wp >> 16) & 0xFFFF
                    loword = wp & 0xFFFF
                    if hiword == self.THBN_CLICKED and loword == self.BYPASS_BTN_ID:
                        try:
                            self.window.after(0, self.on_toggle_bypass)
                        except Exception:
                            pass
                        return 0
                elif self._msg_taskbar_created and msg == self._msg_taskbar_created:
                    self._buttons_added = False
                    try:
                        self.window.after(50, self._add_or_update_button)
                    except Exception:
                        pass
                return self._comctl32.DefSubclassProc(h, msg, wp, lp)

            self._subclass_proc = SUBCLASSPROC(_wnd_proc)
            if self._comctl32.SetWindowSubclass(self._hwnd, self._subclass_proc, self.SUBCLASS_ID, 0):
                self._subclassed = True

            self._add_or_update_button()
        except Exception:
            pass

    def _make_button(self, bypassed: bool):
        btn = self._THUMBBUTTON()
        btn.dwMask = self.THB_ICON | self.THB_TOOLTIP | self.THB_FLAGS
        btn.iId = self.BYPASS_BTN_ID
        btn.iBitmap = 0
        btn.hIcon = self._icon_bypass if bypassed else self._icon_active
        btn.szTip = (
            "FocusAM: Bypassed (Click to Resume AM)"
            if bypassed
            else "FocusAM: Active (Click to Bypass)"
        )
        btn.dwFlags = self.THBF_ENABLED
        return btn

    def _add_or_update_button(self) -> None:
        if not self._taskbar_ptr or not self._hwnd or not self._THUMBBUTTON:
            return
        try:
            from ctypes import wintypes

            btn = self._make_button(self._bypass_state)
            fn_type = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                wintypes.HWND,
                wintypes.UINT,
                ctypes.POINTER(self._THUMBBUTTON),
            )
            if not self._buttons_added:
                # ITaskbarList3::ThumbBarAddButtons (vtable index 15)
                hr = fn_type(self._vtable[15])(
                    self._taskbar_ptr, self._hwnd, 1, ctypes.byref(btn)
                )
                if hr == 0:
                    self._buttons_added = True
            else:
                # ITaskbarList3::ThumbBarUpdateButtons (vtable index 16)
                fn_type(self._vtable[16])(
                    self._taskbar_ptr, self._hwnd, 1, ctypes.byref(btn)
                )
        except Exception:
            pass

    def update(self, bypassed: bool) -> None:
        self._bypass_state = bool(bypassed)
        self._add_or_update_button()

    def cleanup(self) -> None:
        if sys.platform != "win32":
            return
        try:
            if self._subclassed and self._comctl32 and self._hwnd and self._subclass_proc:
                self._comctl32.RemoveWindowSubclass(
                    self._hwnd, self._subclass_proc, self.SUBCLASS_ID
                )
                self._subclassed = False
        except Exception:
            pass
        try:
            if self._taskbar_ptr and self._vtable:
                release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(self._vtable[2])
                release_fn(self._taskbar_ptr)
                self._taskbar_ptr = None
        except Exception:
            pass
        for attr in ("_icon_active", "_icon_bypass"):
            hicon = getattr(self, attr, None)
            if hicon and self._user32:
                try:
                    self._user32.DestroyIcon(hicon)
                except Exception:
                    pass
                setattr(self, attr, None)


class FocusAMGUI(tk.Tk):
    BG = "#10131a"
    CARD = "#181d27"
    FIELD = "#11151f"
    ACCENT = "#4f8cff"
    ACCENT_ACTIVE = "#3a73e0"
    ACCENT_HOVER = "#639bff"
    BTN_BG = "#222836"
    BTN_HOVER = "#2d3548"
    DANGER = "#c0392b"
    DANGER_HOVER = "#d64536"
    TEXT = "#e8ecf4"
    MUTED = "#909ab0"
    GREEN = "#39d98a"
    AMBER = "#f5b041"
    BORDER = "#262d3d"

    def __init__(self):
        super().__init__()
        self.title("FocusAM — System Audio Amplitude Modulator")
        self.configure(bg=self.BG)

        self.engine = AmplitudeModulationEngine()
        self.win_audio = WindowsAudioController()
        self.inputs, self.outputs, self.api_name, self.api_default_out = list_audio_devices()
        self.advanced_mode: bool = False  # Start in clean Simple mode
        self._wave_phase: float = 0.0
        self._scrollbar_visible: bool = False

        try:
            self._app_icon = _create_wave_icon(32)
            self.iconphoto(True, self._app_icon)
        except Exception:
            self._app_icon = None

        self._setup_styles()
        self._build_ui()
        self._apply_ui_mode(resize=True)
        _apply_windows_dark_titlebar(self, self.BG)
        self.after(25, lambda: _apply_windows_dark_titlebar(self, self.BG))
        self._taskbar_bypass = _WindowsTaskbarBypassButton(self, self._toggle_bypass)
        self.after(150, lambda: self._taskbar_bypass.setup(self.engine.bypass))
        self._update_meters()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _fit_window_to_dpi(self):
        """Auto-size to fit DPI-scaled content, capped safely to 85% of screen height."""
        self.update_idletasks()
        content_w = max(self.scroll_inner.winfo_reqwidth() + 24, 600)
        content_h = (
            self.header_frame.winfo_reqheight()
            + self.scroll_inner.winfo_reqheight()
            + self.footer_frame.winfo_reqheight()
            + 20
        )
        max_h = int(self.winfo_screenheight() * 0.85)
        init_h = min(content_h, max_h)
        self.geometry(f"{content_w}x{init_h}")
        self.minsize(500, 360)

    def _setup_styles(self):
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure(
            "Dark.TCombobox",
            fieldbackground=self.FIELD,
            background="#222836",
            foreground=self.TEXT,
            arrowcolor=self.TEXT,
            bordercolor=self.BORDER,
            lightcolor=self.BORDER,
            darkcolor=self.BORDER,
            padding=5,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", self.FIELD), ("disabled", self.CARD)],
            foreground=[("readonly", self.TEXT), ("disabled", self.MUTED)],
            selectbackground=[("readonly", self.FIELD)],
            selectforeground=[("readonly", self.TEXT)],
            background=[("active", "#2c3448"), ("readonly", "#222836")],
        )
        self.option_add("*TCombobox*Listbox.background", self.FIELD)
        self.option_add("*TCombobox*Listbox.foreground", self.TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", self.ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

        style.configure("Horizontal.TScale", background=self.CARD, troughcolor="#0d1017")
        style.configure(
            "Meter.Horizontal.TProgressbar",
            troughcolor="#0d1017",
            background=self.ACCENT,
            thickness=10,
        )
        style.configure(
            "Dark.Vertical.TScrollbar",
            background="#222836",
            troughcolor=self.BG,
            bordercolor=self.BG,
            arrowcolor=self.MUTED,
        )

    def _card(self, parent, title: str, right_widget_cb=None) -> tuple[tk.Frame, tk.Frame]:
        outer = tk.Frame(parent, bg=self.CARD, highlightbackground=self.BORDER, highlightthickness=1)
        outer.pack(fill="x", padx=18, pady=6)
        top = tk.Frame(outer, bg=self.CARD)
        top.pack(fill="x", padx=14, pady=(10, 4))
        lbl = tk.Label(top, text=title.upper(), bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 8, "bold"))
        lbl.pack(side="left")
        outer._title_lbl = lbl  # type: ignore[attr-defined]
        if right_widget_cb is not None:
            right_widget_cb(top)
        body = tk.Frame(outer, bg=self.CARD)
        body.pack(fill="x", padx=14, pady=(0, 12))
        return outer, body

    def _on_mousewheel(self, event):
        if self._scrollbar_visible and self.canvas.yview() != (0.0, 1.0):
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _bind_hover(self, btn: tk.Button, get_colors) -> None:
        """Apply pointer cursor and smooth state-aware hover tint to a flat Button."""
        btn.configure(cursor="hand2")

        def _enter(_e=None):
            _, hover_bg = get_colors()
            btn.configure(bg=hover_bg)

        def _leave(_e=None):
            normal_bg, _ = get_colors()
            btn.configure(bg=normal_bg)

        btn.bind("<Enter>", _enter, add="+")
        btn.bind("<Leave>", _leave, add="+")

    def _update_scrollbar_visibility(self, _event=None) -> None:
        """Show vertical scrollbar only when content actually overflows the viewport."""
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        req_h = self.scroll_inner.winfo_reqheight()
        vis_h = self.canvas.winfo_height()
        needs_scroll = vis_h > 10 and req_h > vis_h + 2
        if needs_scroll and not self._scrollbar_visible:
            self.scrollbar.pack(side="right", fill="y")
            self._scrollbar_visible = True
        elif not needs_scroll and self._scrollbar_visible:
            self.scrollbar.pack_forget()
            self.canvas.yview_moveto(0.0)
            self._scrollbar_visible = False

    def _build_ui(self):
        # --- Pinned Top Header ---
        self.header_frame = tk.Frame(self, bg=self.BG)
        self.header_frame.pack(fill="x", side="top")

        header = tk.Frame(self.header_frame, bg=self.BG)
        header.pack(fill="x", padx=18, pady=(14, 2))
        tk.Label(
            header, text="FocusAM", bg=self.BG, fg=self.TEXT, font=("Segoe UI", 16, "bold")
        ).pack(side="left")

        right_hdr = tk.Frame(header, bg=self.BG)
        right_hdr.pack(side="right", pady=4)

        # Simple / Advanced pill toggle
        pill = tk.Frame(right_hdr, bg="#181d27", highlightbackground=self.BORDER, highlightthickness=1)
        pill.pack(side="left", padx=(0, 8))
        self.simple_mode_btn = tk.Button(
            pill,
            text="Simple",
            bg=self.ACCENT,
            fg="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
            command=lambda: self._set_advanced_mode(False),
        )
        self.simple_mode_btn.pack(side="left")
        self._bind_hover(
            self.simple_mode_btn,
            lambda: (self.ACCENT, self.ACCENT_HOVER) if not self.advanced_mode else (self.CARD, self.BTN_HOVER),
        )

        self.adv_mode_btn = tk.Button(
            pill,
            text="Advanced",
            bg="#181d27",
            fg=self.MUTED,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
            command=lambda: self._set_advanced_mode(True),
        )
        self.adv_mode_btn.pack(side="left")
        self._bind_hover(
            self.adv_mode_btn,
            lambda: (self.ACCENT, self.ACCENT_HOVER) if self.advanced_mode else (self.CARD, self.BTN_HOVER),
        )
        ToolTip(pill, "Switch between compact Simple view and full Advanced DSP controls.")

        self.status_badge = tk.Label(
            right_hdr, text="STOPPED", bg="#2a2f3d", fg=self.MUTED, font=("Segoe UI", 8, "bold"), padx=9, pady=3
        )
        self.status_badge.pack(side="right")

        self.subtitle_lbl = tk.Label(
            self.header_frame,
            text="Real-time amplitude modulation for desktop audio",
            bg=self.BG,
            fg=self.MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
        )
        self.subtitle_lbl.pack(fill="x", padx=18, pady=(0, 8))

        # Sleek animated AM waveform strip (visible in both Simple & Advanced modes)
        wave_wrap = tk.Frame(
            self.header_frame, bg="#0c1018", highlightbackground=self.BORDER, highlightthickness=1
        )
        wave_wrap.pack(fill="x", padx=18, pady=(0, 6))
        self.wave_canvas = tk.Canvas(
            wave_wrap, height=48, bg="#0c1018", highlightthickness=0, bd=0
        )
        self.wave_canvas.pack(fill="x", expand=True)
        ToolTip(
            self.wave_canvas,
            "Live visualization of the amplitude modulation envelope (flattens when Bypass is ON).",
        )

        # --- Pinned Bottom Action Footer ---
        self.footer_frame = tk.Frame(self, bg=self.BG)
        self.footer_frame.pack(fill="x", side="bottom")
        tk.Frame(self.footer_frame, bg=self.BORDER, height=1).pack(fill="x")

        action_row = tk.Frame(self.footer_frame, bg=self.BG)
        action_row.pack(fill="x", padx=18, pady=12)

        self.start_btn = tk.Button(
            action_row,
            text="Start Processing",
            bg=self.ACCENT,
            fg="#ffffff",
            activebackground=self.ACCENT_ACTIVE,
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            pady=10,
            command=self._toggle_stream,
        )
        self.start_btn.pack(side="left", expand=True, fill="x", padx=(0, 6))
        self._bind_hover(
            self.start_btn,
            lambda: (self.DANGER, self.DANGER_HOVER) if self.engine.running else (self.ACCENT, self.ACCENT_HOVER),
        )

        self.bypass_btn = tk.Button(
            action_row,
            text="Bypass: OFF (A/B)",
            bg=self.BTN_BG,
            fg=self.TEXT,
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            pady=10,
            padx=16,
            command=self._toggle_bypass,
        )
        self.bypass_btn.pack(side="right")
        self._bind_hover(
            self.bypass_btn,
            lambda: (self.AMBER, "#f7be5e") if self.engine.bypass else (self.BTN_BG, self.BTN_HOVER),
        )
        ToolTip(
            self.bypass_btn,
            "Quick A/B toggle: temporarily switches to 100% Dry (original audio) "
            "with a click-free crossfade, then restores your Wet/Dry Mix when turned off.",
        )

        # --- Scrollable Middle Container (scrollbar auto-hides when not needed) ---
        mid_container = tk.Frame(self, bg=self.BG)
        mid_container.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(mid_container, bg=self.BG, highlightthickness=0)
        self.scrollbar = ttk.Scrollbar(
            mid_container, orient="vertical", command=self.canvas.yview, style="Dark.Vertical.TScrollbar"
        )
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)

        self.scroll_inner = tk.Frame(self.canvas, bg=self.BG)
        self._canvas_win = self.canvas.create_window((0, 0), window=self.scroll_inner, anchor="nw")

        self.scroll_inner.bind("<Configure>", self._update_scrollbar_visibility)

        def _on_canvas_configure(e):
            self.canvas.itemconfig(self._canvas_win, width=e.width)
            self._update_scrollbar_visibility()

        self.canvas.bind("<Configure>", _on_canvas_configure)
        self.bind_all("<MouseWheel>", self._on_mousewheel)

        # --- Card 1: Audio Routing ---
        def _add_refresh_btn(top_frame):
            rb = tk.Button(
                top_frame,
                text="Refresh Devices",
                bg="#222836",
                fg=self.TEXT,
                relief="flat",
                font=("Segoe UI", 8),
                padx=8,
                pady=2,
                command=self._refresh_devices,
            )
            rb.pack(side="right")
            self._bind_hover(rb, lambda: (self.BTN_BG, self.BTN_HOVER))
            ToolTip(rb, "Rescan Windows audio devices (useful after plugging in headphones).")

        _, routing = self._card(self.scroll_inner, "Audio Routing", _add_refresh_btn)

        in_lbl = tk.Label(
            routing,
            text='Audio Input — select "CABLE Output" (from VB-Cable):',
            bg=self.CARD,
            fg=self.TEXT,
            font=("Segoe UI", 9),
        )
        in_lbl.pack(anchor="w")
        ToolTip(
            in_lbl,
            'Windows sends audio into "CABLE Input" and VB-Cable loops it out of '
            '"CABLE Output", which FocusAM captures here.',
        )
        self.in_combo = ttk.Combobox(routing, style="Dark.TCombobox", state="readonly", width=48)
        self.in_combo.pack(fill="x", pady=(3, 8))
        self.in_combo.bind("<<ComboboxSelected>>", self._on_device_changed)
        ToolTip(self.in_combo, 'Pick "CABLE Output (VB-Audio Virtual Cable)".')

        out_lbl = tk.Label(
            routing,
            text="Audio Output — select your real speakers or headphones:",
            bg=self.CARD,
            fg=self.TEXT,
            font=("Segoe UI", 9),
        )
        out_lbl.pack(anchor="w")
        self.out_combo = ttk.Combobox(routing, style="Dark.TCombobox", state="readonly", width=48)
        self.out_combo.pack(fill="x", pady=(3, 2))
        self.out_combo.bind("<<ComboboxSelected>>", self._on_device_changed)
        ToolTip(self.out_combo, "The physical speakers or headphones you want to listen on.")
        self._populate_device_combos()

        # Advanced routing option (stays enabled in Simple mode, shown in Advanced)
        self.adv_routing_frame = tk.Frame(routing, bg=self.CARD)
        self.auto_switch_var = tk.BooleanVar(value=self.win_audio.available)
        auto_sw_text = (
            "Auto-switch Windows output to CABLE Input on Start (restores speakers on Stop/Close)"
            if self.win_audio.available
            else "Auto-switch Windows output (install pycaw to enable)"
        )
        self.auto_switch_chk = tk.Checkbutton(
            self.adv_routing_frame,
            text=auto_sw_text,
            variable=self.auto_switch_var,
            state="normal" if self.win_audio.available else "disabled",
            bg=self.CARD,
            fg=self.TEXT if self.win_audio.available else self.MUTED,
            disabledforeground=self.MUTED,
            selectcolor=self.BG,
            activebackground=self.CARD,
            activeforeground=self.TEXT,
        )
        self.auto_switch_chk.pack(anchor="w", pady=(6, 0))
        ToolTip(
            self.auto_switch_chk,
            "When checked, clicking Start automatically switches Windows's default output to "
            "CABLE Input (so all system audio gets AM), and clicking Stop or closing FocusAM "
            "automatically switches Windows back to your original speakers.",
        )

        # --- Card 2: Entrainment Mode ---
        _, mode_card = self._card(self.scroll_inner, "Entrainment Mode")
        btn_row = tk.Frame(mode_card, bg=self.CARD)
        btn_row.pack(fill="x", pady=(2, 6))
        self.mode_buttons: dict[str, tk.Button] = {}
        for mode_name, (hz, desc) in MODE_PRESETS.items():
            b = tk.Button(
                btn_row,
                text=mode_name.split(" ")[0],
                bg="#222836",
                fg=self.TEXT,
                activebackground=self.ACCENT,
                activeforeground="#ffffff",
                relief="flat",
                font=("Segoe UI", 9, "bold"),
                padx=10,
                pady=6,
                command=lambda m=mode_name: self._select_mode(m),
            )
            b.pack(side="left", expand=True, fill="x", padx=3)
            self.mode_buttons[mode_name] = b
            self._bind_hover(
                b,
                lambda m=mode_name: (self.ACCENT, self.ACCENT_HOVER)
                if getattr(self, "_active_mode", None) == m
                else (self.BTN_BG, self.BTN_HOVER),
            )
            ToolTip(b, f"{mode_name} — sets modulation rate to {hz:.0f} Hz ({desc}).")

        self.mode_desc = tk.Label(
            mode_card, text=MODE_PRESETS["Focus (Beta)"][1], bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 9)
        )
        self.mode_desc.pack(anchor="w")

        # Advanced Hz slider (hidden in Simple mode)
        self.adv_freq_frame = tk.Frame(mode_card, bg=self.CARD)
        freq_row = tk.Frame(self.adv_freq_frame, bg=self.CARD)
        freq_row.pack(fill="x", pady=(8, 0))
        tk.Label(freq_row, text="Modulation Rate", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(side="left")
        self.freq_label = tk.Label(freq_row, text="16.0 Hz", bg=self.CARD, fg=self.ACCENT, font=("Segoe UI", 9, "bold"))
        self.freq_label.pack(side="right")

        self.freq_var = tk.DoubleVar(value=16.0)
        freq_scale = ttk.Scale(self.adv_freq_frame, from_=0.5, to=40.0, variable=self.freq_var, command=self._on_freq_change)
        freq_scale.pack(fill="x", pady=(2, 2))
        ToolTip(
            freq_scale,
            "How many times per second the audio gently pulses (Hz). "
            "16 Hz (Beta) was the primary focus rate tested in Woods et al. (2024).",
        )

        # --- Card 3: Intensity (Simple) / Intensity, Mix, Volume & Shape (Advanced) ---
        self.int_card_outer, int_card = self._card(self.scroll_inner, "Intensity")
        preset_row = tk.Frame(int_card, bg=self.CARD)
        preset_row.pack(fill="x", pady=(2, 2))
        self.int_buttons: dict[str, tk.Button] = {}
        for name, val in INTENSITY_PRESETS.items():
            b = tk.Button(
                preset_row,
                text=f"{name} ({int(val*100)}%)",
                bg="#222836",
                fg=self.TEXT,
                relief="flat",
                font=("Segoe UI", 9),
                pady=5,
                command=lambda n=name, v=val: self._select_intensity(n, v),
            )
            b.pack(side="left", expand=True, fill="x", padx=3)
            self.int_buttons[name] = b
            self._bind_hover(
                b,
                lambda n=name: (self.ACCENT, self.ACCENT_HOVER)
                if getattr(self, "_active_intensity", None) == n
                else (self.BTN_BG, self.BTN_HOVER),
            )
            ToolTip(b, f"Set modulation depth to {int(val*100)}%.")

        # Advanced Intensity / Mix / Volume / Noise / Shape controls (hidden in Simple mode)
        self.adv_int_frame = tk.Frame(int_card, bg=self.CARD)

        depth_row = tk.Frame(self.adv_int_frame, bg=self.CARD)
        depth_row.pack(fill="x", pady=(8, 0))
        tk.Label(depth_row, text="Modulation Depth", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(side="left")
        self.depth_label = tk.Label(depth_row, text="25%", bg=self.CARD, fg=self.ACCENT, font=("Segoe UI", 9, "bold"))
        self.depth_label.pack(side="right")

        self.depth_var = tk.DoubleVar(value=0.25)
        depth_scale = ttk.Scale(self.adv_int_frame, from_=0.0, to=0.90, variable=self.depth_var, command=self._on_depth_change)
        depth_scale.pack(fill="x", pady=(2, 8))
        ToolTip(
            depth_scale,
            "How deeply the volume dips on each pulse cycle. "
            "Lower (10–25%) feels subtle; higher (45–75%) gives a strong rhythmic pulse.",
        )

        # Wet / Dry Mix slider
        mix_row = tk.Frame(self.adv_int_frame, bg=self.CARD)
        mix_row.pack(fill="x")
        tk.Label(mix_row, text="Wet / Dry Mix", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(side="left")
        self.mix_label = tk.Label(mix_row, text="100% Wet", bg=self.CARD, fg=self.ACCENT, font=("Segoe UI", 9, "bold"))
        self.mix_label.pack(side="right")

        self.mix_var = tk.DoubleVar(value=1.0)
        mix_scale = ttk.Scale(self.adv_int_frame, from_=0.0, to=1.0, variable=self.mix_var, command=self._on_mix_change)
        mix_scale.pack(fill="x", pady=(2, 8))
        ToolTip(
            mix_scale,
            "Blends your original untouched audio (0% Dry) with the processed modulated signal "
            "(100% Wet). Great for dialing in a subtle mix even at high Depth.",
        )

        # Output Volume slider + Windows Volume Sync toggle
        vol_row = tk.Frame(self.adv_int_frame, bg=self.CARD)
        vol_row.pack(fill="x")
        tk.Label(vol_row, text="Output Volume", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(side="left")
        self.vol_label = tk.Label(vol_row, text="100%", bg=self.CARD, fg=self.ACCENT, font=("Segoe UI", 9, "bold"))
        self.vol_label.pack(side="right")

        self.vol_var = tk.DoubleVar(value=1.0)
        vol_scale = ttk.Scale(self.adv_int_frame, from_=0.0, to=1.25, variable=self.vol_var, command=self._on_vol_change)
        vol_scale.pack(fill="x", pady=(2, 4))
        ToolTip(
            vol_scale,
            "Master output gain inside FocusAM (0%–125%, soft-limited). "
            "Works alongside Windows Volume Sync.",
        )

        win_vol_row = tk.Frame(self.adv_int_frame, bg=self.CARD)
        win_vol_row.pack(fill="x", pady=(0, 8))
        self.sync_win_var = tk.BooleanVar(value=self.win_audio.available)
        sync_text = (
            "Sync with Windows volume keys & taskbar slider"
            if self.win_audio.available
            else "Sync with Windows volume keys (install pycaw to enable)"
        )
        self.sync_chk = tk.Checkbutton(
            win_vol_row,
            text=sync_text,
            variable=self.sync_win_var,
            state="normal" if self.win_audio.available else "disabled",
            bg=self.CARD,
            fg=self.TEXT if self.win_audio.available else self.MUTED,
            disabledforeground=self.MUTED,
            selectcolor=self.BG,
            activebackground=self.CARD,
            activeforeground=self.TEXT,
            command=self._on_sync_toggle,
        )
        self.sync_chk.pack(side="left")
        ToolTip(
            self.sync_chk,
            "Reads Windows's CABLE Input volume & mute state so your keyboard volume keys "
            "and taskbar slider work seamlessly when all system audio is routed through VB-Cable.\n"
            "Install with: pixi add --pypi pycaw",
        )
        self.win_vol_badge = tk.Label(
            win_vol_row, text="", bg=self.CARD, fg=self.GREEN, font=("Segoe UI", 8, "bold")
        )
        self.win_vol_badge.pack(side="right")

        # Brown Noise Bed slider
        noise_row = tk.Frame(self.adv_int_frame, bg=self.CARD)
        noise_row.pack(fill="x")
        tk.Label(noise_row, text="Brown Noise Bed (masks song gaps)", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(side="left")
        self.noise_label = tk.Label(noise_row, text="0%", bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 9, "bold"))
        self.noise_label.pack(side="right")

        self.noise_var = tk.DoubleVar(value=0.0)
        noise_scale = ttk.Scale(self.adv_int_frame, from_=0.0, to=0.18, variable=self.noise_var, command=self._on_noise_change)
        noise_scale.pack(fill="x", pady=(2, 8))
        ToolTip(
            noise_scale,
            "Adds a soft, warm low-frequency noise bed (modulated at half depth) "
            "to smooth over silent gaps between tracks.",
        )

        # Checkboxes
        opts_row = tk.Frame(self.adv_int_frame, bg=self.CARD)
        opts_row.pack(fill="x")
        self.band_var = tk.BooleanVar(value=True)
        band_chk = tk.Checkbutton(
            opts_row,
            text="Band-selective (keep bass & hi-hats clean)",
            variable=self.band_var,
            bg=self.CARD,
            fg=self.TEXT,
            selectcolor=self.BG,
            activebackground=self.CARD,
            activeforeground=self.TEXT,
            command=self._on_options_change,
        )
        band_chk.pack(side="left")
        ToolTip(
            band_chk,
            "Applies full modulation mainly to the mid-range (140 Hz–3.8 kHz) so sub-bass "
            "stays solid and cymbals/hi-hats don't sound choppy. Uncheck for full-band tremolo.",
        )

        self.wave_var = tk.StringVar(value="sine")
        pulse_chk = tk.Checkbutton(
            opts_row,
            text="Soft pulse",
            variable=self.wave_var,
            onvalue="soft_pulse",
            offvalue="sine",
            bg=self.CARD,
            fg=self.TEXT,
            selectcolor=self.BG,
            activebackground=self.CARD,
            activeforeground=self.TEXT,
            command=self._on_options_change,
        )
        pulse_chk.pack(side="right")
        ToolTip(
            pulse_chk,
            "Shapes the wave from a smooth sine into a slightly crisper raised-cosine pulse "
            "(wider dips, firmer rhythmic beat) without harsh square-wave clicking.",
        )

        # --- Card 4: Live Meters (Advanced only) ---
        self.meter_card_outer, meter_card = self._card(self.scroll_inner, "Live Signal & Entrainment Pulse")
        self.in_meter = ttk.Progressbar(meter_card, style="Meter.Horizontal.TProgressbar", maximum=100)
        self.in_meter.pack(fill="x", pady=(2, 6))
        self.pulse_meter = ttk.Progressbar(meter_card, style="Meter.Horizontal.TProgressbar", maximum=100)
        self.pulse_meter.pack(fill="x", pady=(0, 4))
        self.meter_note = tk.Label(
            meter_card,
            text="Top: Output Level   ·   Bottom: Live Modulation Envelope",
            bg=self.CARD,
            fg=self.MUTED,
            font=("Segoe UI", 8),
        )
        self.meter_note.pack(anchor="w")

        self._select_mode("Focus (Beta)")
        self._select_intensity("Balanced", 0.25)

    def _set_advanced_mode(self, enabled: bool):
        if self.advanced_mode == enabled:
            return
        self.advanced_mode = enabled
        self._apply_ui_mode(resize=True)

    def _apply_ui_mode(self, resize: bool = False):
        if self.advanced_mode:
            self.simple_mode_btn.config(bg="#181d27", fg=self.MUTED)
            self.adv_mode_btn.config(bg=self.ACCENT, fg="#ffffff")
            self.adv_routing_frame.pack(fill="x")
            self.adv_freq_frame.pack(fill="x")
            self.int_card_outer._title_lbl.config(text="INTENSITY, MIX, VOLUME & SHAPE")  # type: ignore[attr-defined]
            self.adv_int_frame.pack(fill="x")
            self.meter_card_outer.pack(fill="x", padx=18, pady=6)
        else:
            self.simple_mode_btn.config(bg=self.ACCENT, fg="#ffffff")
            self.adv_mode_btn.config(bg="#181d27", fg=self.MUTED)
            self.adv_routing_frame.pack_forget()
            self.adv_freq_frame.pack_forget()
            self.int_card_outer._title_lbl.config(text="INTENSITY")  # type: ignore[attr-defined]
            self.adv_int_frame.pack_forget()
            self.meter_card_outer.pack_forget()

        self.canvas.yview_moveto(0.0)
        if resize:
            self._fit_window_to_dpi()
        self.after_idle(self._update_scrollbar_visibility)

    def _populate_device_combos(self):
        self.in_combo["values"] = [n for _, n in self.inputs]
        self.out_combo["values"] = [n for _, n in self.outputs]
        if self.inputs and self.outputs:
            cfg = _load_config()
            win_default_name = self.win_audio.get_default_output_name()
            in_i, out_i = guess_default_devices(
                self.inputs,
                self.outputs,
                api_default_out_id=self.api_default_out,
                win_default_name=win_default_name,
                saved_output_name=str(cfg.get("last_output_device", "")),
            )
            self.in_combo.current(in_i)
            self.out_combo.current(out_i)

    def _on_device_changed(self, _event=None):
        out_name = self.out_combo.get()
        if out_name and "cable" not in out_name.lower() and "vb-audio" not in out_name.lower():
            _save_config({"last_output_device": out_name})
        if self.engine.running:
            self._start_stream()

    def _refresh_devices(self):
        was_running = self.engine.running
        if was_running:
            self._stop_stream()
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass
        self.inputs, self.outputs, self.api_name, self.api_default_out = list_audio_devices()
        self._populate_device_combos()

    def _select_mode(self, mode_name: str):
        self._active_mode = mode_name
        freq, desc = MODE_PRESETS[mode_name]
        self.freq_var.set(freq)
        self.engine.target_freq_hz = freq
        self.freq_label.config(text=f"{freq:.1f} Hz")
        self.mode_desc.config(text=desc)
        for name, btn in self.mode_buttons.items():
            btn.config(bg=self.ACCENT if name == mode_name else self.BTN_BG)

    def _select_intensity(self, level_name: str, depth: float):
        self._active_intensity = level_name
        self.depth_var.set(depth)
        self.engine.target_depth = depth
        self.depth_label.config(text=f"{int(depth * 100)}%")
        for name, btn in self.int_buttons.items():
            btn.config(bg=self.ACCENT if name == level_name else self.BTN_BG)

    def _on_freq_change(self, _val):
        self._active_mode = None
        f = float(self.freq_var.get())
        self.engine.target_freq_hz = f
        self.freq_label.config(text=f"{f:.1f} Hz")
        for btn in self.mode_buttons.values():
            btn.config(bg=self.BTN_BG)
        self.mode_desc.config(text="Custom modulation rate")

    def _on_depth_change(self, _val):
        self._active_intensity = None
        d = float(self.depth_var.get())
        self.engine.target_depth = d
        self.depth_label.config(text=f"{int(d * 100)}%")
        for btn in self.int_buttons.values():
            btn.config(bg=self.BTN_BG)

    def _on_mix_change(self, _val):
        m = float(self.mix_var.get())
        self.engine.target_wet_mix = m
        pct = int(round(m * 100))
        if pct == 0:
            self.mix_label.config(text="0% (Dry)", fg=self.AMBER)
        elif pct == 100:
            self.mix_label.config(text="100% Wet", fg=self.ACCENT)
        else:
            self.mix_label.config(text=f"{pct}% Wet / {100 - pct}% Dry", fg=self.ACCENT)

    def _on_vol_change(self, _val):
        v = float(self.vol_var.get())
        self.engine.target_gain = v
        pct = int(round(v * 100))
        color = self.AMBER if pct == 0 else self.ACCENT
        self.vol_label.config(text=f"{pct}%", fg=color)

    def _on_sync_toggle(self):
        if not self.sync_win_var.get():
            self.engine.system_volume = 1.0
            self.win_vol_badge.config(text="")

    def _on_noise_change(self, _val):
        n = float(self.noise_var.get())
        self.engine.target_noise_level = n
        self.noise_label.config(text=f"{int(round(n / 0.18 * 100))}%")

    def _on_options_change(self):
        self.engine.band_selective = bool(self.band_var.get())
        self.engine.waveform = self.wave_var.get()

    def _toggle_bypass(self):
        self.engine.bypass = not self.engine.bypass
        if self.engine.bypass:
            self.bypass_btn.config(text="Bypass: ON (Dry)", bg=self.AMBER, fg="#10131a")
        else:
            self.bypass_btn.config(text="Bypass: OFF (A/B)", bg="#222836", fg=self.TEXT)
        if hasattr(self, "_taskbar_bypass"):
            self._taskbar_bypass.update(self.engine.bypass)

    def _start_stream(self):
        if not self.inputs or not self.outputs:
            messagebox.showerror("No Audio Devices", "No input/output audio devices were found.")
            return

        in_id = self.inputs[self.in_combo.current()][0]
        out_id = self.outputs[self.out_combo.current()][0]

        if in_id == out_id:
            messagebox.showwarning("Same Device", "Please choose different input and output devices to avoid feedback.")
            return

        out_name = self.out_combo.get()
        if out_name and "cable" not in out_name.lower() and "vb-audio" not in out_name.lower():
            _save_config({"last_output_device": out_name})

        try:
            self.engine.start(in_id, out_id)
            if self.win_audio.available and self.auto_switch_var.get():
                self.win_audio.switch_to_cable_input()
            self.start_btn.config(text="Stop Processing", bg="#c0392b")
            self.status_badge.config(text=f"LIVE · {self.engine.sample_rate // 1000} kHz", bg="#163b2a", fg=self.GREEN)
        except Exception as err:
            self._stop_stream()
            messagebox.showerror("Audio Error", str(err))

    def _stop_stream(self):
        self.engine.stop()
        if self.win_audio.available and self.auto_switch_var.get():
            self.win_audio.restore_default_output()
        self.start_btn.config(text="Start Processing", bg=self.ACCENT)
        self.status_badge.config(text="STOPPED", bg="#2a2f3d", fg=self.MUTED)

    def _toggle_stream(self):
        if self.engine.running:
            self._stop_stream()
        else:
            self._start_stream()

    def _update_meters(self):
        tick = getattr(self, "_ui_tick", 0) + 1
        self._ui_tick = tick

        # Poll cached Windows volume every ~100ms (still instant for volume keys, near-zero CPU)
        if tick % 2 == 1 and self.win_audio.available and self.sync_win_var.get():
            target_out_name = self.out_combo.get() if hasattr(self, "out_combo") else ""
            gain, pct, muted, is_cable = self.win_audio.read_volume(target_out_name)
            self.engine.system_volume = gain
            if self.advanced_mode:
                if is_cable:
                    if muted:
                        self.win_vol_badge.config(text="Win: MUTED", fg=self.AMBER)
                    else:
                        self.win_vol_badge.config(text=f"Win: {pct}%", fg=self.GREEN)
                else:
                    self.win_vol_badge.config(text="Win: Direct", fg=self.MUTED)

        minimized = False
        try:
            minimized = (self.state() == "iconic")
        except Exception:
            pass

        if self.engine.running:
            while not self.engine.status_queue.empty():
                try:
                    self.engine.status_queue.get_nowait()
                except queue.Empty:
                    break

            if not minimized and self.advanced_mode:
                level = min(100.0, self.engine.output_rms * 280.0)
                self.in_meter["value"] = level
                self.pulse_meter["value"] = self.engine.current_mod_value * 100.0
                if self.engine.xrun_count > 0:
                    self.meter_note.config(
                        text=f"Top: Output Level · Bottom: Pulse · Audio glitches: {self.engine.xrun_count}",
                        fg=self.AMBER,
                    )
        elif not minimized and self.advanced_mode:
            self.in_meter["value"] = 0
            self.pulse_meter["value"] = 0

        if not minimized:
            self._draw_waveform()
            self.after(55, self._update_meters)
        else:
            # While minimized, skip all canvas drawing and poll volume lightly
            self.after(120, self._update_meters)

    def _ensure_wave_items(self) -> None:
        if getattr(self, "_wave_items_ready", False):
            return
        c = self.wave_canvas
        self._wave_mid_id = c.create_line(0, 0, 0, 0, fill="#192030", width=1)
        self._wave_glow_id = c.create_line(0, 0, 0, 0, fill="#1c386e", width=5, smooth=True)
        self._wave_line_id = c.create_line(0, 0, 0, 0, fill=self.ACCENT, width=2, smooth=True)
        self._wave_left_id = c.create_text(14, 11, text="", anchor="w", fill="#5f6b84", font=("Segoe UI", 7, "bold"))
        self._wave_right_id = c.create_text(0, 11, text="", anchor="e", fill="#5f6b84", font=("Segoe UI", 7))
        self._wave_items_ready = True

    def _draw_waveform(self) -> None:
        """In-place animated AM envelope visualizer (zero delete/recreate churn)."""
        c = self.wave_canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 40 or h < 20:
            return

        self._ensure_wave_items()
        mid = h / 2.0
        pad_x = 10
        span_x = w - 2 * pad_x
        running = self.engine.running

        if not running:
            if getattr(self, "_idle_drawn_w", None) == w:
                return
            self._idle_drawn_w = w
            c.coords(self._wave_mid_id, 10, mid, w - 10, mid)
            c.coords(self._wave_glow_id, pad_x, mid, w - pad_x, mid)
            c.coords(self._wave_line_id, pad_x, mid, w - pad_x, mid)
            c.itemconfig(self._wave_glow_id, fill="#0c1018")
            c.itemconfig(self._wave_line_id, fill="#2b3448")
            c.itemconfig(self._wave_left_id, text="IDLE", fill="#5f6b84")
            c.coords(self._wave_right_id, w - 14, 11)
            c.itemconfig(self._wave_right_id, text="Click Start Processing")
            return

        if getattr(self, "_idle_drawn_w", None) is not None or getattr(self, "_last_w", None) != w:
            self._idle_drawn_w = None
            self._last_w = w
            c.coords(self._wave_mid_id, 10, mid, w - 10, mid)
            c.itemconfig(self._wave_right_id, text="")

        bypass = self.engine.bypass
        freq = self.engine.target_freq_hz
        eff_depth = 0.0 if bypass else (self.engine.target_depth * self.engine.target_wet_mix)

        speed = 0.08 + min(freq, 30.0) * 0.018
        self._wave_phase = (self._wave_phase + speed) % (2.0 * math.pi * 100.0)

        n_pts = 48
        rms_boost = min(1.0, self.engine.output_rms * 3.8)
        base_amp = (h * 0.34) * (0.45 + 0.55 * rms_boost)
        mod_cycles = 1.5 + (min(freq, 32.0) / 32.0) * 5.5
        carrier_cycles = 12.0

        pts: list[float] = []
        for i in range(n_pts):
            t = i / (n_pts - 1)
            x = pad_x + t * span_x
            edge_taper = math.sin(math.pi * t) ** 0.45
            if bypass or eff_depth <= 0.005:
                y = mid + math.sin(t * carrier_cycles * math.pi + self._wave_phase) * (base_amp * 0.55) * edge_taper
            else:
                lfo = 0.5 * (1.0 + math.cos(t * mod_cycles * 2.0 * math.pi - self._wave_phase))
                if self.engine.waveform == "soft_pulse":
                    lfo = lfo ** 1.6
                env = 1.0 - eff_depth * (1.0 - lfo)
                carrier = math.sin(t * carrier_cycles * 2.0 * math.pi + self._wave_phase * 1.6)
                y = mid + carrier * base_amp * env * edge_taper
            pts.extend((x, y))

        if bypass:
            glow_col, line_col = "#4a3818", self.AMBER
            left_txt = "BYPASS · DRY SIGNAL"
            left_col = self.AMBER
        else:
            glow_col, line_col = "#1c386e", self.ACCENT
            left_txt = f"AM ACTIVE · {freq:.0f} Hz · {int(round(eff_depth * 100))}%"
            left_col = self.GREEN

        c.coords(self._wave_glow_id, *pts)
        c.coords(self._wave_line_id, *pts)
        c.itemconfig(self._wave_glow_id, fill=glow_col)
        c.itemconfig(self._wave_line_id, fill=line_col)
        c.itemconfig(self._wave_left_id, text=left_txt, fill=left_col)

    def _on_close(self):
        if hasattr(self, "_taskbar_bypass"):
            self._taskbar_bypass.cleanup()
        self._stop_stream()
        self.destroy()


def main():
    _enable_windows_dpi_awareness()
    app = FocusAMGUI()
    app.mainloop()


if __name__ == "__main__":
    main()