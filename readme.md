# FocusAM

A lightweight desktop audio processor that applies real-time **rapid amplitude modulation (AM)** to any music or audio playing on your PC, turning any instrumental playlist into focus, relaxation, meditation, or sleep audio.

Watch the 1 minute demo here:
<p></p>
<a href="https://www.youtube.com/watch?v=MdUbPxP6Nj8">
<img src="https://img.youtube.com/vi/MdUbPxP6Nj8/maxresdefault.jpg" alt="Watch the FocusAM Demo" width="640" />
</a>

## How It Works

Instead of binaural beats (which rely on separate ear frequencies and produce weaker cortical entrainment), FocusAM applies smooth rhythmic volume modulation directly to both stereo channels, based on [Woods et al. (2024), Communications Biology](https://www.google.com/search?q=https%3A%2F%2Fdoi.org%2F10.1038%2Fs42003-024-07026-3):

- **Focus (Beta · 16 Hz):** 12 to 30 Hz for deep work and sustained attention
- **Relax (Alpha · 10 Hz):** 8 to 12 Hz for calm, wakeful focus
- **Meditate (Theta · 6 Hz):** 4 to 8 Hz for reflective states
- **Sleep (Delta · 2 Hz):** 0.5 to 4 Hz for slow, restful drifting

### Features

- **Simple & Advanced UI modes:** Launches in a compact **Simple** view (Audio Input/Output, Entrainment Mode, Intensity presets, and a live animated AM wave) and expands with one click to **Advanced** mode for fine-grained control over Hz, Depth, Wet/Dry Mix, Output Volume, Brown Noise Bed, Band-selective filtering, Soft pulse waveform, Windows audio toggles, and live signal meters.
- **Automatic Windows audio switching & hardware volume sync (`pycaw`):** On Windows, clicking **Start Processing** automatically switches the Windows default playback device to `CABLE Input`, mirrors your keyboard volume/mute keys and taskbar slider directly onto your real speakers (giving full 0% to 100% hardware range), and restores your original speakers automatically when you stop or close the app.
- **Ultra-lightweight DSP (<0.5% CPU):** Pure-NumPy zero-BLAS $O(\log N)$ prefix-scan crossover filters (`FastOnePoleLP`) process audio blocks in ~0.15 ms with zero `scipy` dependency and a silence fast-path when music is paused.
- **Band-selective modulation:** Focuses AM on the 140 Hz to 3.8 kHz presence band so sub-bass stays grounded and hi-hats stay crisp.
- **Flexible intensity, mix & volume:** Gentle (10%), Balanced (25%), Deep (45%), and Intense (75%) presets, continuous Depth slider (up to 90%), **Soft pulse** waveform option, continuous **Wet / Dry Mix** slider, in-app **Output Volume** slider (0 to 125%), and click-free A/B **Bypass**.
- **Soft limiting & brown noise bed:** Smooth `tanh` soft-limiter above `0.90` prevents harsh clipping on loud tracks, and an optional modulated brown noise bed masks gaps between songs.
- **Smart Windows WASAPI detection:** Filters out duplicate MME/DirectSound entries, remembers your chosen speaker in your OS's native config directory, supports hot-plugging via **Refresh Devices**, and includes hover tooltips on all controls.

## Windows Setup

### 1. Install VB-Cable (one-time)

1. Download the free Windows virtual audio driver from [vb-audio.com/Cable](https://vb-audio.com/Cable/).
2. Extract the ZIP, right-click `VBCABLE_Setup_x64.exe` → **Run as administrator**, click **Install Driver**, and reboot if prompted.

### 2. Install Dependencies

**Using `pixi` (recommended):**

```powershell
pixi init
pixi add python numpy
pixi add --pypi sounddevice pycaw
```

**Or using `pip`:**

```powershell
pip install sounddevice numpy pycaw
```

> `pycaw` is optional (Windows only). Without it, FocusAM still runs normally, but you'll need to route audio to `CABLE Input` manually in Windows Sound settings.

### 3. Run FocusAM

```powershell
pixi run python focusam.py
# or: python focusam.py
```

1. **System-wide automatic mode (default with `pycaw`):**
   - Keep your real speakers/headphones as your normal Windows default playback device.
   - Launch FocusAM. It automatically selects **`CABLE Output (VB-Audio Virtual Cable)`** as **Audio Input** and your active Windows default speakers/headphones as **Audio Output**.
   - Click **Start Processing**. FocusAM switches Windows output to `CABLE Input`, keeps your keyboard volume keys and taskbar slider working, and switches back to your original speakers when you click **Stop** or close the window.
2. **Per-app routing (optional, if you only want one app modulated):**
   - Switch to **Advanced** mode and uncheck **Auto-switch Windows output to CABLE Input**.
   - Start playing music in your chosen app (Spotify, browser, etc.), right-click the taskbar speaker icon → **Open volume mixer** → expand that app under **Apps** → change its **Output device** to **`CABLE Input (VB-Audio Virtual Cable)`** *(speaker icon; ignore `CABLE In 16ch`)*.

## Notes

- Instrumental, steady-tempo music works best. Tracks with prominent vocals or abrupt dynamic drops will still pull attention more than purpose-built ambient soundscapes.
- If you see both `CABLE Input` and `CABLE In 16ch` in Windows sound settings, always use **`CABLE Input`** (standard stereo); `CABLE In 16ch` is VB-Cable's 16-channel multichannel endpoint and can safely be disabled in Windows Sound settings.

## Acknowledgments

- **[Brain.fm](https://www.google.com/search?q=https%3A%2F%2Fwww.brain.fm%2F):** Thank you to Brain.fm for pioneering science-backed amplitude-modulated focus music and inspiring this project.
- **[Braintunes](https://braintunes.app/):** Thank you to Braintunes for clearly educating on how amplitude modulation (AM) drives stronger neural entrainment than binaural beats.
- **Woods, K. J. P. et al. (2024):** *"Rapid modulation in music supports attention in listeners with attentional difficulties,"* *Communications Biology*, 7, 1376 ([doi:10.1038/s42003-024-07026-3](https://www.google.com/search?q=https%3A%2F%2Fdoi.org%2F10.1038%2Fs42003-024-07026-3)).

## License

GNU General Public License v3.0 (see [LICENSE](https://www.google.com/search?q=LICENSE) for details).
