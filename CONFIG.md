# VoidHalo Configuration Reference (`CONFIG.md`)

VoidHalo stores your preferences in a local `config.json` file in the application folder (created automatically from defaults on first launch). Any missing, `null`, or malformed fields safely fall back to their defaults without breaking startup—including existing v1.0, v1.0.1, and v1.1 Phase A configs.

> **Live Reload:** After editing `config.json` in a text editor, press **`R`** while VoidHalo is focused—or right-click the halo / System Tray icon and choose **Reload config.json**—to apply changes immediately without restarting.

---

## Window, Layout & Appearance

| Key | Type | Default | Valid Range / Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `window_size` | `int` | `760` | `>= 420` | Base square canvas size in pixels at `1.0x` scale. Automatically expanded if needed so glow and waves never clip. |
| `scale` | `float` | `1.0` | `0.5` – `2.5` | Proportional multiplier for the halo, waves, embers, and window size (rounded to 2 decimals on save). |
| `window_x` | `int \| null` | `null` | Virtual-desktop X coord or `null` | Saved top-left X coordinate. Auto-recentered on the primary monitor if `null` or off-screen (e.g., after disconnecting a monitor). |
| `window_y` | `int \| null` | `null` | Virtual-desktop Y coord or `null` | Saved top-left Y coordinate. Auto-recentered on the primary monitor if `null` or off-screen. |
| `fps` | `int` | `60` | `24` – `144` (presets: `30`, `60`) | Active render frame-rate cap. Toggle `30 FPS Eco Mode` in the menu/tray for ultra-low power usage. |
| `mode` | `string` | `"wave"` | `"wave"`, `"bars"` | Visual style: layered filled neon wave or batched radial gradient bars. |
| `layout_mode` | `string` | `"mirrored"` | `"mirrored"`, `"stereo_split"`, `"sweep_360"`, `"orbit"`, `"oscilloscope"` | Spatial spectrum arrangement around the ring. |
| `theme` | `string` | `"cyan_mint"` | `"cyan_mint"`, `"abyss_violet"`, `"crimson_ember"`, `"sakura_neon"`, `"amber_espresso"`, `"monochrome_ice"`, `"custom"` | Active color theme. Selecting `"custom"` uses the hex palette defined in `custom_theme` and updates both the halo and System Tray icon. |
| `transparent_center` | `bool` | `false` | `true` / `false` | Enables Hollow Halo mode (transparent center cut-out showing your wallpaper inside the ring) instead of the solid obsidian core disc. |
| `icon_path` | `string` | `""` | Path to `.png`, `.jpg`, `.jpeg`, `.webp`, `.bmp`, or `""` | Optional circular-cropped center disc artwork (also settable by dragging & dropping an image onto the halo). Ignored while `transparent_center` is `true`. |
| `base_radius` | `float` | `108` | Positive number (px at `1.0x` scale) | Base radius of the center ring before bass expansion and scaling. |
| `max_wave_height` | `float` | `135` | Positive number (px at `1.0x` scale) | Maximum outward reach of spectrum waves/bars at `1.0x` scale. |
| `shake_strength` | `float` | `6.0` | `>= 0.0` (px at `1.0x` scale) | Micro-shake amplitude on heavy sub-bass kick hits. Set to `0.0` to disable shake. |
| `particle_count` | `int` | `95` | `0` – `220` | Number of ambient neon ember particles drifting outward from the ring. Set to `0` to disable embers. |

---

## Visual Polish & Silence Fading (v1.1 Phase B)

| Key | Type | Default | Valid Range / Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `opacity` | `float` | `1.0` | `0.2` – `1.0` | Maximum overall overlay opacity (presets in menu/tray: `100%`, `80%`, `60%`, `40%`, `20%`). Composes multiplicatively with `fade_on_silence` (`effective_opacity = opacity * fade_factor`). |
| `glow_intensity` | `float` | `1.0` | `0.0` – `2.0` | Scales outer aura, wave/bar bloom, and ring rim glow (presets: `Off 0.0x`, `Subtle 0.5x`, `Normal 1.0x`, `Vibrant 1.6x`). |
| `fade_on_silence` | `bool` | `false` | `true` / `false` | When enabled, smoothly fades the halo down to `fade_min_opacity` after `fade_delay_sec` of settled silence, then re-enters low-CPU idle sleep (~0.3% CPU). Smoothly fades back up to `opacity` as soon as audio resumes. Never fights `fullscreen_auto_hide`. |
| `fade_delay_sec` | `float` | `2.5` | `0.0` – `30.0` (seconds) | Grace period of continuous settled silence before fade-out begins when `fade_on_silence` is `true`. |
| `fade_min_opacity` | `float` | `0.0` | `0.0` – `0.5` | Silence fade multiplier floor (relative to `opacity`). `0.0` fades completely invisible; e.g., `0.1` leaves a subtle dim silhouette at `10%` of your chosen `opacity`. |

---

## Audio & DSP Tuning

| Key | Type | Default | Valid Range / Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `reactivity` | `string` | `"balanced"` | `"snappy"`, `"balanced"`, `"smooth"` | Temporal response preset controlling spectrum attack/decay, bass punch, waveform smoothing, and auto-gain EMA speed. |
| `sensitivity` | `float` | `1.0` | `0.2` – `4.0` (hotkeys: `0.2` – `3.5`) | Global gain multiplier applied to spectrum and waveform amplitude. |
| `num_half_bins` | `int` | `64` | `>= 16` | Number of logarithmic frequency bands per half-circle (`full_bins = num_half_bins * 2`). |
| `fft_size` | `int` | `2048` | Power of 2 (e.g., `1024`, `2048`, `4096`) | FFT window size in samples for WASAPI loopback analysis. |
| `min_freq` | `float` | `35.0` | Hz (`> 0`) | Lowest frequency mapped onto the spectrum ring. |
| `max_freq` | `float` | `14000.0` | Hz (auto-clamped to `<= 0.48 * sample_rate`) | Highest frequency mapped onto the spectrum ring. Automatically re-clamped on low-rate Bluetooth endpoints. |
| `treble_tilt` | `float` | `0.48` | Float (typically `0.0` – `0.8`) | Pink-noise frequency tilt exponent boosting mids/highs so vocals and hi-hats match bass height. |
| `monstercat_smoothing` | `float` | `1.55` | `>= 1.0` | Neighbor-lift spatial smoothing factor (`1.0` disables Monstercat lift; higher values sharpen peaks). |

### Reactivity Presets

| Preset | Feel | Best For |
| :--- | :--- | :--- |
| `"snappy"` | Fast attack, crisp drop-off, tight bass transients | EDM, drum & bass, rhythm games, punchy percussion |
| `"balanced"` *(default)* | Classic VoidHalo punch with clean anti-jitter polish | All-around music, streams, desktop ambience |
| `"smooth"` | Liquid attack and long, dreamy decay tails | Lo-fi, ambient, piano, orchestral, chill study sessions |

---

## Windows Desktop Integration (v1.1 Phase A)

| Key | Type | Default | Valid Range / Options | Description |
| :--- | :--- | :--- | :--- | :--- |
| `always_on_top` | `bool` | `true` | `true` / `false` | Keeps the halo floating above normal windows (`T` hotkey). |
| `lock_position` | `bool` | `false` | `true` / `false` | Prevents accidental mouse dragging of the center disc. |
| `click_through` | `bool` | `false` | `true` / `false` | Enables OS-level Win32 `WS_EX_TRANSPARENT` Ghost Mode so mouse clicks pass straight through the halo. Automatically forced `false` if no System Tray is available. |
| `fullscreen_auto_hide` | `bool` | `true` | `true` / `false` | Automatically hides the halo and pauses rendering whenever a fullscreen game or video is active on the **same monitor**, restoring cleanly without stealing focus on exit. Ignores Windows Desktop, Taskbar, and standard maximized apps. |
| `start_with_windows` | `bool` | `false` | `true` / `false` | Syncs with Windows `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\VoidHalo` to launch silently on login. Toggle via the System Tray menu. |

---

## Custom Hex Theme (`custom_theme`) & Legacy `palette`

Set `"theme": "custom"` to render VoidHalo (and its dynamic System Tray icon and menus) using your own hex colors. Your `custom_theme` block is **preserved in `config.json`** even when you switch back and forth between built-in themes.

- Accepted formats: `#RRGGBB` or shorthand `#RGB` (case-insensitive, e.g. `#0f8` expands to `#00FF88`).
- Per-field validation: if any single hex string is missing or invalid, only that field falls back to its safe default—your other valid colors remain intact.

| Field | Default | Role in Renderer & Tray |
| :--- | :--- | :--- |
| `custom_theme.base` | `"#1B1035"` | Deepest inner spectrum stop (`spec[0]`). |
| `custom_theme.primary` | `"#7C3AED"` | Low-mid body color (`spec[1]`), menu border, and tray ring base. |
| `custom_theme.glow` | `"#06B6D4"` | Mid spectrum (`spec[2]`), outer neon aura glow, and bar/oscilloscope bloom. |
| `custom_theme.secondary` | `"#38BDF8"` | Upper spectrum body (`spec[3]`) and tray ring mid-gradient. |
| `custom_theme.accent` | `"#F0ABFC"` | Bright peak highlights (`spec[4]`), wave crest, tray bar tips, and menu hover text. |
| `custom_theme.core` | `"#090B10"` | Center solid disc fill color (when `transparent_center` is `false`). |

### Copy-Pasteable Custom Hex Theme Example

Add or edit these keys in your `config.json`, save, and press **`R`** (or choose **Reload config.json** from the tray):

```json
{
  "theme": "custom",
  "opacity": 0.9,
  "glow_intensity": 1.4,
  "reactivity": "snappy",
  "fade_on_silence": true,
  "fade_delay_sec": 2.5,
  "fade_min_opacity": 0.0,
  "custom_theme": {
    "base": "#1A0B2E",
    "primary": "#FF2E93",
    "glow": "#FF6B35",
    "secondary": "#FFD166",
    "accent": "#FFF3B0",
    "core": "#0B0712"
  }
}
```

### Legacy `palette` Object

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `palette.core_obsidian` | `string` (hex) | `"#090B10"` | Center disc fill color used with built-in themes. |
| `palette.spectrum` | `string[5]` | Cyan-Mint stops | Mirror of the active built-in theme spectrum (retained for v1.0 backward compatibility). For custom colors, prefer `custom_theme` with `"theme": "custom"`. |
