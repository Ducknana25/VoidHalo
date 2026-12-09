# VoidHalo

Transparent circular desktop audio visualizer for Windows 10/11. Captures system audio directly via WASAPI loopback (no Rainmeter, Wallpaper Engine, or virtual audio cables).

| Hollow Halo (Wave) | Hollow Halo (Bars) |
| :---: | :---: |
| ![Wave Halo](assets/preview_wave.png) | ![Bars Halo](assets/preview_bars.png) |

## Features

- **Hollow Halo / Solid Core (`H`):** Frame your wallpaper inside a transparent neon ring, or drop any image onto the center disc.
- **Styles & Layouts (`M` / `L`):** Filled Wave or Gradient Bars across 5 layouts (Mirrored, L/R Stereo Split, 360 Flow, Orbit, Oscilloscope).
- **6 Color Themes (`C`):** Cyan-Mint, Abyss Violet, Crimson Ember, Sakura Neon, Amber Espresso, Monochrome Ice.
- **Low CPU:** Sleeps automatically when audio stops (<1% idle CPU), plus a 30 FPS Eco Mode and System Tray controls.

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

Settings auto-save to a local `config.json` (created on first run from `config.example.json`).

Hope you guys enjoy my little project inspired by cava and NCS's visualizer
