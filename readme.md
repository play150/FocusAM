# BrainTunes AM

A lightweight Windows/cross-platform desktop audio processor that applies real-time **rapid amplitude modulation (AM)** to any music or audio playing on your PC—turning any playlist into Brain.fm / Braintunes-style focus audio.

## How It Works

Instead of binaural beats (which rely on separate ear frequencies and produce weaker cortical entrainment), BrainTunes AM applies smooth rhythmic volume modulation directly to both stereo channels, inspired by [Woods et al. (2024), Communications Biology](https://www.google.com/search?q=https%3A%2F%2Fdoi.org%2F10.1038%2Fs42003-024-07026-3):

- **Focus (Beta · 16 Hz):** 12–30 Hz for deep work and sustained attention
- **Relax (Alpha · 10 Hz):** 8–12 Hz for calm, wakeful focus
- **Meditate (Theta · 6 Hz):** 4–8 Hz for reflective states
- **Sleep (Delta · 2 Hz):** 0.5–4 Hz for slow, restful drifting

### Features

- **Real-time vectorized DSP:** Pure-NumPy chunked 1-pole crossover filters (`FastOnePoleLP`) keep callback latency well under 1 ms per block with zero `scipy` dependency.
- **Band-selective modulation:** Focuses AM on the 140 Hz–3.8 kHz presence band so sub-bass stays grounded and hi-hats stay crisp.
- **Smooth controls & soft limiting:** Click-free parameter ramping, wet/dry A/B bypass crossfade, and a `tanh` soft-limiter above `0.90` to prevent harsh clipping on loud mastered tracks.
- **Optional brown noise bed:** Gently masks silence or transitions between songs.
- **Windows WASAPI support:** Filters out duplicate MME/DirectSound entries and includes a one-click **Refresh Devices** button for hot-plugging headphones.

## Windows Setup

### 1. Install VB-Cable (one-time)

1. Download the free Windows virtual audio driver from [vb-audio.com/Cable](https://vb-audio.com/Cable/).
2. Extract the ZIP, right-click `VBCABLE_Setup_x64.exe` → **Run as administrator**, click **Install Driver**, and reboot if prompted.

### 2. Install Dependencies

**Using `pixi` (recommended):**

```powershell
pixi init
pixi add python numpy
pixi add --pypi sounddevice
```

**Or using `pip`:**

```powershell
pip install sounddevice numpy
```

### 3. Route Audio & Run

1. Set your Windows output device (or just Spotify / your browser in **Settings → System → Sound → Volume mixer**) to **`CABLE Input (VB-Audio Virtual Cable)`**.
2. Launch the app:

   ```powershell
   pixi run python braintunes_am.py
   # or: python braintunes_am.py
   ```

3. Select **`CABLE Output`** as **Input** and your real headphones/speakers as **Output**, then click **Start Processing**.

## Notes

- Instrumental, steady-tempo music works best. Tracks with prominent vocals or abrupt dynamic drops will still pull attention more than purpose-built ambient soundscapes.
- When you finish a session, close the app and switch your Windows default output back to your headphones/speakers if you routed system-wide audio.

## License

MIT
