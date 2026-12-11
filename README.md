# VoidHalo

Transparent circular desktop audio visualizer for Windows 10/11. Captures system audio directly via WASAPI loopback (no Rainmeter, Wallpaper Engine, or virtual audio cables).

| Hollow Halo (Wave) | Hollow Halo (Bars) |
| :---: | :---: |
| ![Wave Halo](assets/preview_wave.png) | ![Bars Halo](assets/preview_bars.png) |

## Features

- **Hollow Halo / Solid Core (`H`):** Frame your wallpaper inside a transparent neon ring, or drop any image onto the center disc.
- **Styles & Layouts (`M` / `L`):** Filled Wave or Gradient Bars across 5 layouts (Mirrored, L/R Stereo Split, 360 Flow, Orbit, Oscilloscope).
- **6 Curated Themes + Custom Hex (`C`):** Cyan-Mint, Abyss Violet, Crimson Ember, Sakura Neon, Amber Espresso, Monochrome Ice, plus `"theme": "custom"` hex palettes (syncs with the System Tray icon).
- **Visual & Audio Feel Tuning:** Adjustable Opacity (`20%`–`100%`), Glow Intensity (`Off` / `Subtle` / `Normal` / `Vibrant`), Reactivity presets (`Snappy` / `Balanced` / `Smooth`), and optional Fade-Out on Silence.
- **Windows Integration & Low CPU:** Sleeps automatically when audio stops (<1% idle CPU), 30 FPS Eco Mode, Ghost Mode (Click-Through), Fullscreen Auto-Hide / Pause, Start with Windows, and Off-Screen Monitor Guard.

<details>
<summary><strong>Preview all 6 color themes</strong></summary>
<br>
<img src="assets/themes.png" alt="VoidHalo Themes" width="100%">
</details>

<details>
<summary><strong>Preview visual styles & layouts</strong></summary>
<br>
<img src="assets/modes.png" alt="VoidHalo Modes" width="100%">
</details>

## Setup (Windows 10/11)

Requires **Python 3.10+**.

1. Clone or download this repo.
2. Double-click `setup_and_run.bat` to set up `.venv`, install dependencies, and launch silently.
3. *(Optional)* Right-click `create_shortcut.ps1` -> **Run with PowerShell** to add a Desktop shortcut.

## Controls

| Input | Action |
| :--- | :--- |
| `M` | Wave / Bars |
| `L` | Cycle layout |
| `C` | Cycle theme |
| `H` | Hollow Halo / Solid Disc |
| `T` | Always on Top |
| Scroll Wheel / `+` `-` `0` | Resize (0.5x to 2.5x, `0` resets) |
| `Up` / `Down` | Audio sensitivity |
| Drag Center | Move (lock via right-click menu) |
| Drag & Drop Image | Set custom center icon |
| Right-Click / Tray | Full menu, Eco Mode, Hide/Show, Quit |
| `R` / `Esc` | Reload `config.json` / Quit |

Settings auto-save to a local `config.json` (created on first run from `config.example.json`). See **[CONFIG.md](CONFIG.md)** for the full configuration reference, reactivity presets, and copy-pasteable custom hex theme examples.

Hope you guys enjoy my little project inspired by cava and NCS's visualizer
