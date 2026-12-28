"""
BrainTunes-style System Audio Amplitude Modulator (Windows / Cross-platform)
==========================================================================
Applies real-time rapid Amplitude Modulation (AM) — inspired by Braintunes
and Brain.fm (Woods et al., 2024, Communications Biology) — to all desktop
audio routed through a virtual audio cable (e.g., VB-Cable on Windows).

Quick setup (Windows):
  1. Install VB-Cable (free): https://vb-audio.com/Cable/
  2. Install dependencies:
       pip install sounddevice numpy
     (or with pixi: pixi add sounddevice numpy)
  3. Set Windows default playback device (or per-app output in Sound Mixer)
     to "CABLE Input (VB-Audio Virtual Cable)".
  4. Run this script (or build BrainTunesAM.exe using build_exe.bat):
       python braintunes_am.py
  5. Select "CABLE Output" as Input and your real headphones/speakers as Output,
     then click Start Processing.
"""

from __future__ import annotations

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


# ---------------------------------------------------------------------------
# Presets matching Braintunes / Brain.fm bands (Woods et al., 2024)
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
}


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

        # Lower-triangular Toeplitz matrix M[i, j] = alpha * r^(i - j) for j <= i
        idx = np.arange(k)
        diff = idx[:, None] - idx[None, :]
        mask = diff >= 0
        mat = np.zeros((k, k), dtype=np.float32)
        mat[mask] = (alpha * (r ** diff[mask])).astype(np.float32)

        self._mat = mat
        self._decay = (r ** (idx + 1)).astype(np.float32)  # shape (k,)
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
            # Zero-state response for all chunks in one BLAS call
            zsr = np.einsum("ij,bjc->bic", self._mat, main, optimize=True)

            # Propagate state across chunk boundaries (only n_chunks iterations)
            end_states = np.empty((n_chunks, channels), dtype=np.float32)
            r_k = self._r_chunk
            for c in range(n_chunks):
                end_states[c] = state
                state = zsr[c, -1] + r_k * state

            # Add decayed initial states to every chunk in one vectorized op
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
    """Real-time AM processor with smooth ramping, soft limiting, and WASAPI support."""

    def __init__(self, sample_rate: int = 48000, block_size: int = 1024):
        self.sample_rate = sample_rate
        self.block_size = block_size
        self.channels = 2

        # Target parameters (updated from GUI thread)
        self.target_freq_hz: float = 16.0
        self.target_depth: float = 0.25  # 0.0 to 0.80
        self.target_noise_level: float = 0.0  # 0.0 to 0.18
        self.target_gain: float = 1.0
        self.bypass: bool = False
        self.band_selective: bool = True  # Protect sub-bass & hi-hats
        self.waveform: str = "sine"  # "sine" or "soft_pulse"

        # Smoothed live state (DSP thread only)
        self._current_freq_hz: float = 16.0
        self._current_depth: float = 0.25
        self._current_noise_level: float = 0.0
        self._current_wet: float = 1.0  # Smooth bypass crossfade (1=wet, 0=dry)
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

        target_wet = 0.0 if self.bypass else 1.0
        if self._current_wet == 0.0 and target_wet == 0.0:
            self.output_rms = self.input_rms
            self.current_mod_value = 1.0
            return x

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

        # Gentle makeup gain + soft limiter (avoids harsh clipping on loud Spotify tracks)
        makeup = 1.0 / max(1.0 - 0.30 * self._current_depth, 0.55)
        wet = self._soft_limit(wet * (self.target_gain * makeup))

        # Smooth wet/dry crossfade when toggling Bypass
        if self._current_wet != target_wet:
            mix = np.linspace(self._current_wet, target_wet, n_frames, dtype=np.float32)[:, None]
            self._current_wet = target_wet
            y = x * (1.0 - mix) + wet * mix
        else:
            y = wet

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
# Host-API-aware Device Helpers (eliminates duplicate MME/DirectSound/WASAPI rows)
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


def list_audio_devices() -> tuple[list[tuple[int, str]], list[tuple[int, str]], str]:
    preferred_api = _pick_preferred_hostapi()
    hostapis = sd.query_hostapis()
    api_name = hostapis[preferred_api]["name"] if preferred_api is not None and hostapis else "Default"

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

    # Fallback: if preferred API had no devices, list all with host API tags
    if not inputs or not outputs:
        inputs, outputs = [], []
        api_name = "All Drivers"
        for idx, dev in enumerate(sd.query_devices()):
            tag = hostapis[dev["hostapi"]]["name"] if hostapis else ""
            label = f"{dev['name']} [{tag}]"
            if dev["max_input_channels"] > 0:
                inputs.append((idx, label))
            if dev["max_output_channels"] > 0:
                outputs.append((idx, label))

    return inputs, outputs, api_name


def guess_default_devices(
    inputs: list[tuple[int, str]], outputs: list[tuple[int, str]]
) -> tuple[int, int]:
    """Prefer VB-Cable Output for input and system default real device for output."""
    in_idx = 0
    for i, (_, name) in enumerate(inputs):
        low = name.lower()
        if "cable output" in low or "vb-audio" in low or "voicemeeter" in low or "blackhole" in low:
            in_idx = i
            break

    default_out_id = sd.default.device[1]
    out_idx = 0
    for i, (dev_id, name) in enumerate(outputs):
        low = name.lower()
        if dev_id == default_out_id and "cable input" not in low:
            out_idx = i
            break
    else:
        for i, (_, name) in enumerate(outputs):
            if "cable input" not in name.lower():
                out_idx = i
                break

    return in_idx, out_idx


# ---------------------------------------------------------------------------
# Modern Dark Tkinter GUI (Windows HiDPI aware)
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


class BrainTunesGUI(tk.Tk):
    BG = "#10131a"
    CARD = "#181d27"
    ACCENT = "#4f8cff"
    ACCENT_ACTIVE = "#3a73e0"
    TEXT = "#e8ecf4"
    MUTED = "#909ab0"
    GREEN = "#39d98a"
    AMBER = "#f5b041"
    BORDER = "#262d3d"

    def __init__(self):
        super().__init__()
        self.title("BrainTunes AM — System Audio Focus Processor")
        self.geometry("570x690")
        self.minsize(510, 650)
        self.configure(bg=self.BG)

        self.engine = AmplitudeModulationEngine()
        self.inputs, self.outputs, self.api_name = list_audio_devices()

        self._setup_styles()
        self._build_ui()
        self._update_meters()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _setup_styles(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(
            "TCombobox",
            fieldbackground="#11151f",
            background=self.CARD,
            foreground=self.TEXT,
        )
        style.configure("Horizontal.TScale", background=self.CARD, troughcolor="#0d1017")
        style.configure(
            "Meter.Horizontal.TProgressbar",
            troughcolor="#0d1017",
            background=self.ACCENT,
            thickness=10,
        )

    def _card(self, parent, title: str, right_widget_cb=None) -> tk.Frame:
        outer = tk.Frame(parent, bg=self.CARD, highlightbackground=self.BORDER, highlightthickness=1)
        outer.pack(fill="x", padx=18, pady=7)
        top = tk.Frame(outer, bg=self.CARD)
        top.pack(fill="x", padx=14, pady=(10, 4))
        tk.Label(top, text=title.upper(), bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 8, "bold")).pack(side="left")
        if right_widget_cb is not None:
            right_widget_cb(top)
        body = tk.Frame(outer, bg=self.CARD)
        body.pack(fill="x", padx=14, pady=(0, 12))
        return body

    def _build_ui(self):
        # Header
        header = tk.Frame(self, bg=self.BG)
        header.pack(fill="x", padx=18, pady=(16, 6))
        tk.Label(
            header, text="BrainTunes AM", bg=self.BG, fg=self.TEXT, font=("Segoe UI", 17, "bold")
        ).pack(side="left")
        self.status_badge = tk.Label(
            header, text="STOPPED", bg="#2a2f3d", fg=self.MUTED, font=("Segoe UI", 8, "bold"), padx=9, pady=3
        )
        self.status_badge.pack(side="right", pady=4)

        tk.Label(
            self,
            text=f"Real-time amplitude modulation for any desktop music · Driver: {self.api_name}",
            bg=self.BG,
            fg=self.MUTED,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=18, pady=(0, 6))

        # Audio Routing card
        def _add_refresh_btn(top_frame):
            tk.Button(
                top_frame,
                text="Refresh Devices",
                bg="#222836",
                fg=self.TEXT,
                relief="flat",
                font=("Segoe UI", 8),
                padx=8,
                pady=1,
                command=self._refresh_devices,
            ).pack(side="right")

        routing = self._card(self, "Audio Routing (VB-Cable → Headphones/Speakers)", _add_refresh_btn)
        tk.Label(routing, text="Input (set Windows output to CABLE Input):", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(anchor="w")
        self.in_combo = ttk.Combobox(routing, state="readonly")
        self.in_combo.pack(fill="x", pady=(2, 8))

        tk.Label(routing, text="Output (your real headphones / speakers):", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(anchor="w")
        self.out_combo = ttk.Combobox(routing, state="readonly")
        self.out_combo.pack(fill="x", pady=(2, 4))
        self._populate_device_combos()

        # Mode Presets card
        mode_card = self._card(self, "Entrainment Mode")
        btn_row = tk.Frame(mode_card, bg=self.CARD)
        btn_row.pack(fill="x", pady=(2, 8))
        self.mode_buttons: dict[str, tk.Button] = {}
        for mode_name in MODE_PRESETS:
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

        self.mode_desc = tk.Label(
            mode_card, text=MODE_PRESETS["Focus (Beta)"][1], bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 9)
        )
        self.mode_desc.pack(anchor="w", pady=(0, 6))

        freq_row = tk.Frame(mode_card, bg=self.CARD)
        freq_row.pack(fill="x")
        tk.Label(freq_row, text="Modulation Rate", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(side="left")
        self.freq_label = tk.Label(freq_row, text="16.0 Hz", bg=self.CARD, fg=self.ACCENT, font=("Segoe UI", 9, "bold"))
        self.freq_label.pack(side="right")

        self.freq_var = tk.DoubleVar(value=16.0)
        ttk.Scale(mode_card, from_=0.5, to=40.0, variable=self.freq_var, command=self._on_freq_change).pack(fill="x", pady=(2, 4))

        # Intensity card
        int_card = self._card(self, "Modulation Intensity & Shape")
        preset_row = tk.Frame(int_card, bg=self.CARD)
        preset_row.pack(fill="x", pady=(2, 8))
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

        depth_row = tk.Frame(int_card, bg=self.CARD)
        depth_row.pack(fill="x")
        tk.Label(depth_row, text="Depth", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(side="left")
        self.depth_label = tk.Label(depth_row, text="25%", bg=self.CARD, fg=self.ACCENT, font=("Segoe UI", 9, "bold"))
        self.depth_label.pack(side="right")

        self.depth_var = tk.DoubleVar(value=0.25)
        ttk.Scale(int_card, from_=0.0, to=0.80, variable=self.depth_var, command=self._on_depth_change).pack(fill="x", pady=(2, 8))

        noise_row = tk.Frame(int_card, bg=self.CARD)
        noise_row.pack(fill="x")
        tk.Label(noise_row, text="Brown Noise Bed (masks song gaps)", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 9)).pack(side="left")
        self.noise_label = tk.Label(noise_row, text="0%", bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 9, "bold"))
        self.noise_label.pack(side="right")

        self.noise_var = tk.DoubleVar(value=0.0)
        ttk.Scale(int_card, from_=0.0, to=0.18, variable=self.noise_var, command=self._on_noise_change).pack(fill="x", pady=(2, 8))

        opts_row = tk.Frame(int_card, bg=self.CARD)
        opts_row.pack(fill="x")
        self.band_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            opts_row,
            text="Band-selective (keep bass & hi-hats clean)",
            variable=self.band_var,
            bg=self.CARD,
            fg=self.TEXT,
            selectcolor="#10131a",
            activebackground=self.CARD,
            activeforeground=self.TEXT,
            command=self._on_options_change,
        ).pack(side="left")

        self.wave_var = tk.StringVar(value="sine")
        tk.Checkbutton(
            opts_row,
            text="Soft pulse",
            variable=self.wave_var,
            onvalue="soft_pulse",
            offvalue="sine",
            bg=self.CARD,
            fg=self.TEXT,
            selectcolor="#10131a",
            activebackground=self.CARD,
            activeforeground=self.TEXT,
            command=self._on_options_change,
        ).pack(side="right")

        # Live Meters card
        meter_card = self._card(self, "Live Signal & Entrainment Pulse")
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

        # Action buttons
        action_row = tk.Frame(self, bg=self.BG)
        action_row.pack(fill="x", padx=18, pady=(10, 14))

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

        self._select_mode("Focus (Beta)")
        self._select_intensity("Balanced", 0.25)

    def _populate_device_combos(self):
        self.in_combo["values"] = [n for _, n in self.inputs]
        self.out_combo["values"] = [n for _, n in self.outputs]
        if self.inputs and self.outputs:
            in_i, out_i = guess_default_devices(self.inputs, self.outputs)
            self.in_combo.current(in_i)
            self.out_combo.current(out_i)

    def _refresh_devices(self):
        was_running = self.engine.running
        if was_running:
            self._toggle_stream()
        # Re-initialize PortAudio device list so newly plugged headphones appear
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass
        self.inputs, self.outputs, self.api_name = list_audio_devices()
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
        # Clear preset highlight when user customizes rate
        for btn in self.mode_buttons.values():
            btn.config(bg="#222836")
        self.mode_desc.config(text="Custom modulation rate")

    def _on_depth_change(self, _val):
        d = float(self.depth_var.get())
        self.engine.target_depth = d
        self.depth_label.config(text=f"{int(d * 100)}%")
        for btn in self.int_buttons.values():
            btn.config(bg="#222836")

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

    def _toggle_stream(self):
        if self.engine.running:
            self.engine.stop()
            self.start_btn.config(text="Start Processing", bg=self.ACCENT)
            self.status_badge.config(text="STOPPED", bg="#2a2f3d", fg=self.MUTED)
            return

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
            self.start_btn.config(text="Stop Processing", bg="#c0392b")
            self.status_badge.config(text=f"LIVE · {self.engine.sample_rate // 1000} kHz", bg="#163b2a", fg=self.GREEN)
        except Exception as err:
            messagebox.showerror("Audio Error", str(err))

    def _update_meters(self):
        if self.engine.running:
            level = min(100.0, self.engine.output_rms * 280.0)
            self.in_meter["value"] = level
            self.pulse_meter["value"] = self.engine.current_mod_value * 100.0

            # Drain any PortAudio xrun/status notifications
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
        self.engine.stop()
        self.destroy()


def main():
    _enable_windows_dpi_awareness()
    app = BrainTunesGUI()
    app.mainloop()


if __name__ == "__main__":
    main()