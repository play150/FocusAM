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
import math
import queue
import sys
import tkinter as tk
from tkinter import messagebox, ttk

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
        atexit.register(self.restore_default_output)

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
            return str(getattr(dev, "FriendlyName", "") or "") if dev is not None else ""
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

    def read_volume(self) -> tuple[float, int, bool, bool]:
        """
        Return (gain, percent, is_muted, is_cable_default).
        gain is perceptually tapered (scalar**2) in [0.0, 1.0].
        If Windows default is NOT VB-Cable, returns (1.0, 100, False, False)
        so we never double-attenuate when using per-app routing.
        """
        if not self.available:
            return 1.0, 100, False, False

        self._ensure_com()
        try:
            dev = AudioUtilities.GetSpeakers()
            if dev is None:
                return 1.0, 100, False, False

            vol = self._get_endpoint_volume(dev)
            name = str(getattr(dev, "FriendlyName", "") or "")

            if name and not any(k in name.lower() for k in ("cable", "vb-audio", "voicemeeter")):
                return 1.0, 100, False, False

            muted = bool(vol.GetMute())
            scalar = max(0.0, min(1.0, float(vol.GetMasterVolumeLevelScalar())))
            pct = int(round(scalar * 100))
            gain = 0.0 if (muted or scalar <= 0.001) else (scalar ** 2.0)
            return gain, pct, muted, True
        except Exception:
            return 1.0, 100, False, False


# ---------------------------------------------------------------------------
# Fast Pure-NumPy 1-Pole IIR Filter (zero scipy dependency, no per-sample loop)
# ---------------------------------------------------------------------------
class FastOnePoleLP:
    """
    Exact 1-pole causal low-pass filter accelerated via chunked Toeplitz
    matrix multiplication (K=16). Mathematically identical to:
        y[n] = (1 - alpha) * y[n-1] + alpha * x[n]
    while avoiding per-sample Python loops in the audio callback.
    """

    CHUNK = 16

    def __init__(self, cutoff_hz: float, sample_rate: int, channels: int = 2):
        self.cutoff_hz = cutoff_hz
        self.sample_rate = max(sample_rate, 1)
        self.channels = channels
        self.state = np.zeros(channels, dtype=np.float32)
        self._build_matrices()

    def _build_matrices(self) -> None:
        alpha = float(1.0 - math.exp(-2.0 * math.pi * self.cutoff_hz / self.sample_rate))
        r = 1.0 - alpha
        k = self.CHUNK

        idx = np.arange(k)
        diff = idx[:, None] - idx[None, :]
        mask = diff >= 0
        mat = np.zeros((k, k), dtype=np.float32)
        mat[mask] = (alpha * (r ** diff[mask])).astype(np.float32)

        self._mat = mat
        self._decay = (r ** (idx + 1)).astype(np.float32)
        self._r_chunk = float(r ** k)
        self._alpha = alpha
        self._r = r

    def reset(self, sample_rate: int, channels: int) -> None:
        self.sample_rate = max(sample_rate, 1)
        self.channels = channels
        self.state = np.zeros(channels, dtype=np.float32)
        self._build_matrices()

    def process(self, x: np.ndarray) -> np.ndarray:
        n_frames, channels = x.shape
        if channels != self.channels:
            self.reset(self.sample_rate, channels)

        k = self.CHUNK
        n_chunks = n_frames // k
        rem = n_frames % k

        y = np.empty_like(x, dtype=np.float32)
        state = self.state.copy()

        if n_chunks > 0:
            main = x[: n_chunks * k].reshape(n_chunks, k, channels)
            zsr = np.einsum("ij,bjc->bic", self._mat, main, optimize=True)

            end_states = np.empty((n_chunks, channels), dtype=np.float32)
            r_k = self._r_chunk
            for c in range(n_chunks):
                end_states[c] = state
                state = zsr[c, -1] + r_k * state

            y[: n_chunks * k] = (
                zsr + self._decay[None, :, None] * end_states[:, None, :]
            ).reshape(n_chunks * k, channels)

        if rem > 0:
            alpha = self._alpha
            r = self._r
            start = n_chunks * k
            for i in range(start, n_frames):
                state = r * state + alpha * x[i]
                y[i] = state

        self.state = state
        return y


# ---------------------------------------------------------------------------
# Real-time DSP Engine
# ---------------------------------------------------------------------------
class AmplitudeModulationEngine:
    """Real-time AM processor with smooth ramping, wet/dry mix, volume, and soft limiting."""

    def __init__(self, sample_rate: int = 48000, block_size: int = 1024):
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
        """Return per-sample AM multiplier centered cleanly below 1.0."""
        freqs = np.linspace(self._current_freq_hz, self.target_freq_hz, n_frames)
        depths = np.linspace(self._current_depth, self.target_depth, n_frames)
        self._current_freq_hz = self.target_freq_hz
        self._current_depth = self.target_depth

        phase_inc = 2.0 * math.pi * freqs / self.sample_rate
        phases = self._phase + np.cumsum(phase_inc)
        self._phase = float(phases[-1] % (2.0 * math.pi))

        if self.waveform == "soft_pulse":
            lfo = (0.5 * (1.0 + np.cos(phases))) ** 1.6
        else:
            lfo = 0.5 * (1.0 + np.cos(phases))

        env = 1.0 - depths * (1.0 - lfo)
        self.current_mod_value = float(env[-1])
        return env.astype(np.float32)[:, None]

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
                    latency="low",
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


def guess_default_devices(
    inputs: list[tuple[int, str]],
    outputs: list[tuple[int, str]],
    api_default_out_id: int | None = None,
    win_default_name: str = "",
) -> tuple[int, int]:
    """
    Prefer VB-Cable Output for Input and the user's true Windows default speaker
    for Output (matching both WASAPI default_output_device and Windows FriendlyName).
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

    out_idx = None

    # 1. Exact match against Windows Core Audio default speaker name (most reliable)
    if win_default_name and not _is_virtual_cable(win_default_name):
        target_low = win_default_name.lower()
        for i, (_, name) in enumerate(outputs):
            if name.lower() == target_low or target_low in name.lower():
                out_idx = i
                break

    # 2. Match against the active Host API's default_output_device index (WASAPI)
    if out_idx is None and api_default_out_id is not None:
        for i, (dev_id, name) in enumerate(outputs):
            if dev_id == api_default_out_id and not _is_virtual_cable(name):
                out_idx = i
                break

    # 3. Fallback: first non-virtual-cable output device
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


class FocusAMGUI(tk.Tk):
    BG = "#10131a"
    CARD = "#181d27"
    FIELD = "#11151f"
    ACCENT = "#4f8cff"
    ACCENT_ACTIVE = "#3a73e0"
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

        self._setup_styles()
        self._build_ui()
        self._apply_ui_mode(resize=True)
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
        if self.canvas.yview() != (0.0, 1.0):
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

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
        ToolTip(pill, "Switch between compact Simple view and full Advanced DSP controls.")

        self.status_badge = tk.Label(
            right_hdr, text="STOPPED", bg="#2a2f3d", fg=self.MUTED, font=("Segoe UI", 8, "bold"), padx=9, pady=3
        )
        self.status_badge.pack(side="right")

        self.subtitle_lbl = tk.Label(
            self.header_frame,
            text=f"Real-time amplitude modulation for desktop audio · Driver: {self.api_name}",
            bg=self.BG,
            fg=self.MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
        )
        self.subtitle_lbl.pack(fill="x", padx=18, pady=(0, 6))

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

        self.bypass_btn = tk.Button(
            action_row,
            text="Bypass: OFF (A/B)",
            bg="#222836",
            fg=self.TEXT,
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            pady=10,
            padx=16,
            command=self._toggle_bypass,
        )
        self.bypass_btn.pack(side="right")
        ToolTip(
            self.bypass_btn,
            "Quick A/B toggle: temporarily switches to 100% Dry (original audio) "
            "with a click-free crossfade, then restores your Wet/Dry Mix when turned off.",
        )

        # --- Scrollable Middle Container ---
        mid_container = tk.Frame(self, bg=self.BG)
        mid_container.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(mid_container, bg=self.BG, highlightthickness=0)
        self.scrollbar = ttk.Scrollbar(
            mid_container, orient="vertical", command=self.canvas.yview, style="Dark.Vertical.TScrollbar"
        )
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.scroll_inner = tk.Frame(self.canvas, bg=self.BG)
        self._canvas_win = self.canvas.create_window((0, 0), window=self.scroll_inner, anchor="nw")

        self.scroll_inner.bind(
            "<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )
        self.canvas.bind(
            "<Configure>", lambda e: self.canvas.itemconfig(self._canvas_win, width=e.width)
        )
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

    def _populate_device_combos(self):
        self.in_combo["values"] = [n for _, n in self.inputs]
        self.out_combo["values"] = [n for _, n in self.outputs]
        if self.inputs and self.outputs:
            win_default_name = self.win_audio.get_default_output_name()
            in_i, out_i = guess_default_devices(
                self.inputs,
                self.outputs,
                api_default_out_id=self.api_default_out,
                win_default_name=win_default_name,
            )
            self.in_combo.current(in_i)
            self.out_combo.current(out_i)

    def _on_device_changed(self, _event=None):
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
        self.subtitle_lbl.config(
            text=f"Real-time amplitude modulation for desktop audio · Driver: {self.api_name}"
        )
        self._populate_device_combos()

    def _select_mode(self, mode_name: str):
        freq, desc = MODE_PRESETS[mode_name]
        self.freq_var.set(freq)
        self.engine.target_freq_hz = freq
        self.freq_label.config(text=f"{freq:.1f} Hz")
        self.mode_desc.config(text=desc)
        for name, btn in self.mode_buttons.items():
            btn.config(bg=self.ACCENT if name == mode_name else "#222836")

    def _select_intensity(self, level_name: str, depth: float):
        self.depth_var.set(depth)
        self.engine.target_depth = depth
        self.depth_label.config(text=f"{int(depth * 100)}%")
        for name, btn in self.int_buttons.items():
            btn.config(bg=self.ACCENT if name == level_name else "#222836")

    def _on_freq_change(self, _val):
        f = float(self.freq_var.get())
        self.engine.target_freq_hz = f
        self.freq_label.config(text=f"{f:.1f} Hz")
        for btn in self.mode_buttons.values():
            btn.config(bg="#222836")
        self.mode_desc.config(text="Custom modulation rate")

    def _on_depth_change(self, _val):
        d = float(self.depth_var.get())
        self.engine.target_depth = d
        self.depth_label.config(text=f"{int(d * 100)}%")
        for btn in self.int_buttons.values():
            btn.config(bg="#222836")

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

    def _start_stream(self):
        if not self.inputs or not self.outputs:
            messagebox.showerror("No Audio Devices", "No input/output audio devices were found.")
            return

        in_id = self.inputs[self.in_combo.current()][0]
        out_id = self.outputs[self.out_combo.current()][0]

        if in_id == out_id:
            messagebox.showwarning("Same Device", "Please choose different input and output devices to avoid feedback.")
            return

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
        if self.win_audio.available and self.sync_win_var.get():
            gain, pct, muted, is_cable = self.win_audio.read_volume()
            self.engine.system_volume = gain
            if is_cable:
                if muted:
                    self.win_vol_badge.config(text="Win: MUTED", fg=self.AMBER)
                else:
                    self.win_vol_badge.config(text=f"Win: {pct}%", fg=self.GREEN)
            else:
                self.win_vol_badge.config(text="Win: Direct", fg=self.MUTED)

        if self.engine.running:
            level = min(100.0, self.engine.output_rms * 280.0)
            self.in_meter["value"] = level
            self.pulse_meter["value"] = self.engine.current_mod_value * 100.0

            while not self.engine.status_queue.empty():
                try:
                    self.engine.status_queue.get_nowait()
                except queue.Empty:
                    break

            if self.engine.xrun_count > 0:
                self.meter_note.config(
                    text=f"Top: Output Level · Bottom: Pulse · Audio glitches: {self.engine.xrun_count}",
                    fg=self.AMBER,
                )
        else:
            self.in_meter["value"] = 0
            self.pulse_meter["value"] = 0
        self.after(35, self._update_meters)

    def _on_close(self):
        self._stop_stream()
        self.destroy()


def main():
    _enable_windows_dpi_awareness()
    app = FocusAMGUI()
    app.mainloop()


if __name__ == "__main__":
    main()