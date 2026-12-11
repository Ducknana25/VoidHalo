"""VoidHalo — Borderless per-pixel-alpha Windows desktop circular audio visualizer."""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import time
from pathlib import Path
from typing import Optional

import numpy as np
from PySide6.QtCore import QPoint, QPointF, QTimer, Qt
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QDragEnterEvent,
    QDropEvent,
    QGuiApplication,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QWheelEvent,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QSystemTrayIcon, QWidget

from audio import (
    AudioFrame,
    LAYOUT_MODES,
    LoopbackAudio,
    REACTIVITY_ORDER,
    REACTIVITY_PRESETS,
    SpectrumProcessor,
    normalize_reactivity,
)
from os_integration import (
    SCALE_LERP_EPSILON,
    ScreenRect,
    StartupManager,
    compute_anchored_geometry,
    is_foreground_window_fullscreen_on_monitor,
    lerp_scale_step,
    set_window_click_through,
    validate_window_position,
)
from renderer import (
    CUSTOM_THEME_KEY,
    CircularVisualizerRenderer,
    DEFAULT_CUSTOM_THEME,
    THEMES,
    THEME_MENU_ORDER,
    THEME_ORDER,
    clamp_glow_intensity,
    clamp_opacity,
    clamp_scale,
    compute_scaled_window_size,
    get_theme_label,
    make_tray_icon,
    normalize_custom_theme,
)


APP_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = APP_DIR / "config.json"
DEFAULT_ICO_PATH = APP_DIR / "voidhalo.ico"
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
SINGLE_INSTANCE_KEY = "VoidHalo_SingleInstance"

LAYOUT_LABELS = {
    "mirrored": "Mirrored Symmetry",
    "stereo_split": "Stereo Split (L/R)",
    "sweep_360": "360° Circular Flow",
    "orbit": "Rotating Vortex",
    "oscilloscope": "Oscilloscope Ring",
}

SIZE_PRESETS = (
    ("Small (0.75x)", 0.75),
    ("Default (1.0x)", 1.0),
    ("Large (1.4x)", 1.4),
    ("XL (1.8x)", 1.8),
)

OPACITY_PRESETS = (
    ("100%", 1.0),
    ("80%", 0.8),
    ("60%", 0.6),
    ("40%", 0.4),
    ("20%", 0.2),
)

GLOW_PRESETS = (
    ("Off (0.0x)", 0.0),
    ("Subtle (0.5x)", 0.5),
    ("Normal (1.0x)", 1.0),
    ("Vibrant (1.6x)", 1.6),
)

FADE_DELAY_MIN = 0.0
FADE_DELAY_MAX = 30.0
FADE_MIN_OPACITY_MIN = 0.0
FADE_MIN_OPACITY_MAX = 0.5
FADE_OUT_RATE = 3.2
FADE_IN_RATE = 14.0
FADE_EPSILON = 0.004


def clamp_fade_delay(value: object, default: float = 2.5) -> float:
    if isinstance(value, bool) or value is None:
        return round(max(FADE_DELAY_MIN, min(FADE_DELAY_MAX, float(default))), 2)
    try:
        v = float(value)
    except (TypeError, ValueError):
        return round(max(FADE_DELAY_MIN, min(FADE_DELAY_MAX, float(default))), 2)
    if not math.isfinite(v):
        return round(max(FADE_DELAY_MIN, min(FADE_DELAY_MAX, float(default))), 2)
    return round(max(FADE_DELAY_MIN, min(FADE_DELAY_MAX, v)), 2)


def clamp_fade_min_opacity(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return round(max(FADE_MIN_OPACITY_MIN, min(FADE_MIN_OPACITY_MAX, float(default))), 2)
    try:
        v = float(value)
    except (TypeError, ValueError):
        return round(max(FADE_MIN_OPACITY_MIN, min(FADE_MIN_OPACITY_MAX, float(default))), 2)
    if not math.isfinite(v):
        return round(max(FADE_MIN_OPACITY_MIN, min(FADE_MIN_OPACITY_MAX, float(default))), 2)
    return round(max(FADE_MIN_OPACITY_MIN, min(FADE_MIN_OPACITY_MAX, v)), 2)


def compute_effective_opacity(user_opacity: float, fade_factor: float) -> float:
    """Compose user base opacity multiplicatively with silence fade factor."""
    base = clamp_opacity(user_opacity)
    factor = max(0.0, min(1.0, float(fade_factor)))
    return max(0.0, min(1.0, base * factor))


def step_silence_fade(
    fade_factor: float,
    silence_elapsed: float,
    dt: float,
    is_silent: bool,
    enabled: bool,
    delay_sec: float = 2.5,
    min_opacity: float = 0.0,
) -> tuple[float, float, bool]:
    """Advance silence fade-out/fade-in state smoothly.

    Returns `(next_fade_factor, next_silence_elapsed, settled)`.
    When `settled` is True, no opacity animation is in progress so idle-sleep can engage.
    """
    if not enabled:
        return 1.0, 0.0, True

    safe_dt = max(0.0, min(0.5, float(dt)))
    floor = clamp_fade_min_opacity(min_opacity, 0.0)
    delay = clamp_fade_delay(delay_sec, 2.5)
    cur = max(floor, min(1.0, float(fade_factor)))

    if not is_silent:
        if abs(1.0 - cur) <= FADE_EPSILON:
            return 1.0, 0.0, True
        nxt = cur + (1.0 - cur) * (1.0 - math.exp(-safe_dt * FADE_IN_RATE))
        if abs(1.0 - nxt) <= FADE_EPSILON:
            return 1.0, 0.0, True
        return nxt, 0.0, False

    new_elapsed = min(delay + 1.0, max(0.0, float(silence_elapsed)) + safe_dt)
    if new_elapsed < delay:
        return cur, new_elapsed, True

    if abs(cur - floor) <= FADE_EPSILON:
        return floor, new_elapsed, True
    nxt = cur + (floor - cur) * (1.0 - math.exp(-safe_dt * FADE_OUT_RATE))
    if abs(nxt - floor) <= FADE_EPSILON:
        return floor, new_elapsed, True
    return nxt, new_elapsed, False


DEFAULT_CONFIG: dict = {
    "window_size": 760,
    "scale": 1.0,
    "window_x": None,
    "window_y": None,
    "fps": 60,
    "mode": "wave",
    "layout_mode": "mirrored",
    "theme": "cyan_mint",
    "always_on_top": True,
    "lock_position": False,
    "transparent_center": False,
    "click_through": False,
    "fullscreen_auto_hide": True,
    "start_with_windows": False,
    "opacity": 1.0,
    "glow_intensity": 1.0,
    "fade_on_silence": False,
    "fade_delay_sec": 2.5,
    "fade_min_opacity": 0.0,
    "reactivity": "balanced",
    "sensitivity": 1.0,
    "base_radius": 108,
    "max_wave_height": 135,
    "num_half_bins": 64,
    "fft_size": 2048,
    "min_freq": 35.0,
    "max_freq": 14000.0,
    "treble_tilt": 0.48,
    "monstercat_smoothing": 1.55,
    "shake_strength": 6.0,
    "particle_count": 95,
    "icon_path": "",
    "custom_theme": dict(DEFAULT_CUSTOM_THEME),
    "palette": {
        "core_obsidian": "#090B10",
        "spectrum": ["#005F73", "#00B4D8", "#00F0FF", "#2EE6A6", "#A8FFE0"],
    },
}

def build_menu_stylesheet(
    theme_name: str = "cyan_mint",
    spectrum: Optional[list[str] | tuple[str, ...]] = None,
) -> str:
    if spectrum is not None and len(spectrum) >= 5:
        spec = spectrum
    else:
        spec = THEMES.get(theme_name, THEMES["cyan_mint"])["spectrum"]
    border_hex = spec[1]
    peak_hex = spec[4]
    return f"""
QMenu {{
    background-color: #090B10;
    color: #E0FBFC;
    border: 1px solid {border_hex};
    border-radius: 8px;
    padding: 6px;
    font-family: "Segoe UI";
    font-size: 9.5pt;
}}
QMenu::item {{
    padding: 6px 22px 6px 14px;
    border-radius: 5px;
}}
QMenu::item:selected {{
    background-color: rgba(255, 255, 255, 26);
    color: {peak_hex};
}}
QMenu::item:disabled {{
    color: rgba(224, 251, 252, 85);
}}
QMenu::separator {{
    height: 1px;
    background: rgba(255, 255, 255, 36);
    margin: 5px 8px;
}}
"""


def _safe_err(msg: str) -> None:
    if sys.stderr is not None:
        try:
            print(msg, file=sys.stderr)
        except Exception:
            pass


def _safe_out(msg: str) -> None:
    if sys.stdout is not None:
        try:
            print(msg)
        except Exception:
            pass


def load_config(path: Path) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.is_file():
        try:
            with path.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                bool_keys = (
                    "always_on_top",
                    "lock_position",
                    "transparent_center",
                    "click_through",
                    "fullscreen_auto_hide",
                    "start_with_windows",
                    "fade_on_silence",
                )
                for key, val in loaded.items():
                    if key == "palette" and isinstance(val, dict):
                        cfg["palette"].update(val)
                    elif key == "custom_theme":
                        cfg["custom_theme"] = normalize_custom_theme(val)
                    elif key in bool_keys:
                        if val is not None:
                            cfg[key] = bool(val)
                    elif key == "opacity":
                        cfg["opacity"] = clamp_opacity(val, DEFAULT_CONFIG["opacity"])
                    elif key == "glow_intensity":
                        cfg["glow_intensity"] = clamp_glow_intensity(val, DEFAULT_CONFIG["glow_intensity"])
                    elif key == "fade_delay_sec":
                        cfg["fade_delay_sec"] = clamp_fade_delay(val, DEFAULT_CONFIG["fade_delay_sec"])
                    elif key == "fade_min_opacity":
                        cfg["fade_min_opacity"] = clamp_fade_min_opacity(val, DEFAULT_CONFIG["fade_min_opacity"])
                    elif key == "reactivity":
                        cfg["reactivity"] = normalize_reactivity(val, DEFAULT_CONFIG["reactivity"])
                    elif key == "theme":
                        if isinstance(val, str) and val.strip().lower() in THEME_MENU_ORDER:
                            cfg["theme"] = val.strip().lower()
                        else:
                            cfg["theme"] = DEFAULT_CONFIG["theme"]
                    else:
                        cfg[key] = val

                if cfg["theme"] == CUSTOM_THEME_KEY and "custom_theme" not in loaded:
                    cfg["custom_theme"] = normalize_custom_theme(None, fallback_palette=cfg["palette"])
        except Exception as exc:
            _safe_err(f"[config] Failed to parse {path}: {exc}. Using defaults.")
    else:
        save_config(path, cfg)
    return cfg


def save_config(path: Path, cfg: dict) -> None:
    try:
        with path.open("w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
            fh.write("\n")
    except Exception as exc:
        _safe_err(f"[config] Failed to save {path}: {exc}")


class SingleInstanceGuard:
    """Lightweight QLocalServer single-instance guard that wakes/focuses the live overlay."""

    def __init__(self, key: str = SINGLE_INSTANCE_KEY) -> None:
        self.key = key
        self._server: Optional[QLocalServer] = None

    def try_notify_existing(self) -> bool:
        """Return True if another instance is already running and was signaled to raise."""
        sock = QLocalSocket()
        sock.connectToServer(self.key)
        if sock.waitForConnected(180):
            sock.write(b"RAISE\n")
            sock.flush()
            sock.waitForBytesWritten(180)
            sock.disconnectFromServer()
            return True
        return False

    def listen(self, on_raise_callback) -> bool:
        QLocalServer.removeServer(self.key)
        server = QLocalServer()
        if not server.listen(self.key):
            return False

        def _handle_conn() -> None:
            while server.hasPendingConnections():
                conn = server.nextPendingConnection()
                if conn is None:
                    continue
                conn.waitForReadyRead(100)
                conn.readAll()
                conn.disconnectFromServer()
                conn.deleteLater()
                on_raise_callback()

        server.newConnection.connect(_handle_conn)
        self._server = server
        return True

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.close()
            except Exception:
                pass
            self._server = None
        try:
            QLocalServer.removeServer(self.key)
        except Exception:
            pass


class SyntheticAudioSource:
    """True stereo-panned EDM beat + synth generator used for `--demo` and `--benchmark`."""

    def __init__(self, config: dict, silent: bool = False) -> None:
        self.rate = 48000
        self.fft_size = int(config.get("fft_size", 2048))
        self.device_name = "Synthetic Silent Source" if silent else "Synthetic Stereo Demo"
        self._silent = silent
        self._t = 0.0
        self._rng = np.random.default_rng(7)
        self.processor = SpectrumProcessor(
            sample_rate=self.rate,
            fft_size=self.fft_size,
            num_half_bins=int(config.get("num_half_bins", 64)),
            min_freq=float(config.get("min_freq", 35.0)),
            max_freq=float(config.get("max_freq", 14000.0)),
            treble_tilt=float(config.get("treble_tilt", 0.48)),
            monstercat_smoothing=float(config.get("monstercat_smoothing", 1.55)),
            sensitivity=float(config.get("sensitivity", 1.0)),
            reactivity=normalize_reactivity(config.get("reactivity", "balanced")),
        )

    def has_recent_audio(self) -> bool:
        return not self._silent

    def update_params(
        self,
        sensitivity: Optional[float] = None,
        treble_tilt: Optional[float] = None,
        monstercat_smoothing: Optional[float] = None,
        reactivity: Optional[str] = None,
    ) -> None:
        self.processor.update_params(
            sensitivity=sensitivity,
            treble_tilt=treble_tilt,
            monstercat_smoothing=monstercat_smoothing,
            reactivity=reactivity,
        )

    def get_frame(self, dt: float, layout_mode: str = "mirrored") -> AudioFrame:
        self._t += dt
        if self._silent:
            zeros = np.zeros(self.fft_size, dtype=np.float32)
            return self.processor.process(zeros, dt=dt, packet_stale=True, layout_mode=layout_mode)

        t_arr = self._t + np.arange(self.fft_size, dtype=np.float32) / self.rate
        beat_phase = (self._t * 2.15) % 1.0  # ~129 BPM
        kick_env = math.exp(-beat_phase * 9.5)
        snare_phase = ((self._t * 2.15) + 0.5) % 1.0
        snare_env = math.exp(-snare_phase * 14.0)

        # Centered sub-bass kick + smoothly panned stereo synths & hi-hats
        pan = 0.5 + 0.5 * math.sin(self._t * 1.4)  # sweeps L <-> R
        l_gain = math.sqrt(1.0 - pan * 0.85)
        r_gain = math.sqrt(0.15 + pan * 0.85)

        kick = 0.62 * kick_env * np.sin(math.tau * (58.0 + 42.0 * kick_env) * t_arr)
        synth_l = 0.26 * np.sin(math.tau * 440.0 * t_arr) + 0.18 * np.sin(math.tau * 1760.0 * t_arr)
        synth_r = 0.24 * np.sin(math.tau * 660.0 * t_arr) + 0.16 * np.sin(math.tau * 4200.0 * t_arr)
        air = 0.12 * snare_env * self._rng.standard_normal(self.fft_size)

        left = (kick + l_gain * synth_l + 0.8 * air).astype(np.float32)
        right = (kick + r_gain * synth_r + 1.1 * air).astype(np.float32)
        mono = (0.5 * (left + right)).astype(np.float32)

        return self.processor.process(
            mono,
            dt=dt,
            packet_stale=False,
            left_samples=left,
            right_samples=right,
            layout_mode=layout_mode,
        )

    def close(self) -> None:
        pass

    def reconnect(self) -> None:
        pass


class DesktopVisualizerWidget(QWidget):
    """Frameless, translucent per-pixel-alpha desktop audio visualizer with idle sleep."""

    IDLE_POLL_MS = 180  # ~5.5 Hz coarse wake poll when silent & settled (~0% CPU)
    FULLSCREEN_POLL_MS = 500  # 2 Hz coarse foreground fullscreen check (<0.005% CPU)

    def __init__(
        self,
        config_path: Path = DEFAULT_CONFIG_PATH,
        demo_mode: bool = False,
        silent_demo: bool = False,
        benchmark_seconds: float = 0.0,
        override_layout: Optional[str] = None,
        override_mode: Optional[str] = None,
        override_fps: Optional[int] = None,
        override_scale: Optional[float] = None,
        override_halo: Optional[bool] = None,
        override_theme: Optional[str] = None,
        enable_tray: bool = True,
        startup_manager: Optional[StartupManager] = None,
        enable_fullscreen_monitor: Optional[bool] = None,
    ) -> None:
        super().__init__()
        self.config_path = config_path
        self.config = load_config(config_path)
        self.config["scale"] = clamp_scale(
            override_scale if override_scale is not None else self.config.get("scale", 1.0)
        )
        if override_halo is not None:
            self.config["transparent_center"] = bool(override_halo)
        if override_theme and override_theme in THEME_MENU_ORDER:
            self.config["theme"] = override_theme
        if override_layout and override_layout in LAYOUT_MODES:
            self.config["layout_mode"] = override_layout
        if override_mode in ("wave", "bars"):
            self.config["mode"] = override_mode
        if override_fps in (30, 60):
            self.config["fps"] = override_fps

        self._demo_mode = demo_mode or silent_demo
        self._benchmark_seconds = max(0.0, float(benchmark_seconds))
        self._closed = False
        self._sleeping = False
        self._user_hidden = False
        self._fullscreen_hidden = False
        self._click_through = False
        self._fullscreen_auto_hide = bool(self.config.get("fullscreen_auto_hide", True))

        # Phase B visual opacity & silence fade state
        self._user_opacity: float = clamp_opacity(self.config.get("opacity", 1.0))
        self.config["opacity"] = self._user_opacity
        self._fade_on_silence: bool = bool(self.config.get("fade_on_silence", False))
        self.config["fade_on_silence"] = self._fade_on_silence
        self._fade_delay_sec: float = clamp_fade_delay(self.config.get("fade_delay_sec", 2.5))
        self.config["fade_delay_sec"] = self._fade_delay_sec
        self._fade_min_opacity: float = clamp_fade_min_opacity(self.config.get("fade_min_opacity", 0.0))
        self.config["fade_min_opacity"] = self._fade_min_opacity
        self._silence_elapsed: float = 0.0
        self._fade_factor: float = 1.0
        self._effective_opacity: float = compute_effective_opacity(self._user_opacity, self._fade_factor)
        self._applied_window_opacity: float = -1.0
        self._startup_manager = (
            startup_manager if startup_manager is not None else StartupManager(app_dir=APP_DIR)
        )
        self._enable_fullscreen_monitor = (
            (self._benchmark_seconds <= 0.0)
            if enable_fullscreen_monitor is None
            else bool(enable_fullscreen_monitor)
        )
        self._connected_screens: list = []

        # Reflect real Windows startup registry state on launch (read-only)
        self.config["start_with_windows"] = self._startup_manager.is_enabled()

        # Drag state
        self._dragging = False
        self._drag_offset = QPoint(0, 0)

        # Frame & benchmark counters
        self._last_tick = time.perf_counter()
        self._start_time: Optional[float] = None
        self._frame_count = 0
        self._paint_ms_total = 0.0
        self._cpu_start = time.process_time()

        n_half = int(self.config["num_half_bins"])
        self._last_frame = AudioFrame(
            half_bins=np.zeros(n_half, dtype=np.float32),
            full_bins=np.zeros(n_half * 2, dtype=np.float32),
            left_bins=np.zeros(n_half, dtype=np.float32),
            right_bins=np.zeros(n_half, dtype=np.float32),
            waveform=np.zeros(SpectrumProcessor.WAVEFORM_POINTS, dtype=np.float32),
            bass_energy=0.0,
            kick_hit=0.0,
            overall_energy=0.0,
            is_silent=True,
            is_settled=True,
        )

        # Window setup: borderless + true per-pixel alpha transparency
        self.setWindowTitle("VoidHalo")
        if DEFAULT_ICO_PATH.is_file():
            self.setWindowIcon(QIcon(str(DEFAULT_ICO_PATH)))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._apply_window_flags(bool(self.config.get("always_on_top", True)), initial=True)
        # Keep OS layered windowOpacity at 1.0; apply visual opacity inside QPainter so
        # Win32 per-pixel hit-testing stays reliable down to 20% opacity.
        self.setWindowOpacity(1.0)
        self._apply_effective_opacity(force=True)

        # Renderer (initialized first so scaled window size guarantees zero bloom clipping)
        self.renderer = CircularVisualizerRenderer(self.config)
        self._current_scale: float = float(self.renderer.scale)
        self._target_scale: float = float(self.renderer.scale)
        self._pending_immediate_save: bool = False

        # Single atomic setGeometry() with Off-Screen Monitor Guard + floating-point center anchor
        size = self.renderer.window_size
        saved_x = self.config.get("window_x")
        saved_y = self.config.get("window_y")
        init_x, init_y, was_recentered = self._validate_and_guard_position(saved_x, saved_y, size)
        self.setGeometry(init_x, init_y, size, size)
        self._anchor_cx: float = init_x + size * 0.5
        self._anchor_cy: float = init_y + size * 0.5
        if was_recentered and (saved_x is not None or saved_y is not None):
            self.config["window_x"] = init_x
            self.config["window_y"] = init_y
            save_config(self.config_path, self.config)

        # Audio engine
        if self._demo_mode:
            self.audio = SyntheticAudioSource(self.config, silent=silent_demo)
        else:
            self.audio = LoopbackAudio(
                fft_size=int(self.config.get("fft_size", 2048)),
                num_half_bins=n_half,
                min_freq=float(self.config.get("min_freq", 35.0)),
                max_freq=float(self.config.get("max_freq", 14000.0)),
                treble_tilt=float(self.config.get("treble_tilt", 0.48)),
                monstercat_smoothing=float(self.config.get("monstercat_smoothing", 1.55)),
                sensitivity=float(self.config.get("sensitivity", 1.0)),
                reactivity=normalize_reactivity(self.config.get("reactivity", "balanced")),
            )

        # Debounced timers for smooth scrolling (prevent pixmap thrash & disk spam)
        self._scale_cache_timer = QTimer(self)
        self._scale_cache_timer.setSingleShot(True)
        self._scale_cache_timer.setInterval(150)
        self._scale_cache_timer.timeout.connect(self._on_scale_cache_rebuild)

        self._scale_save_timer = QTimer(self)
        self._scale_save_timer.setSingleShot(True)
        self._scale_save_timer.setInterval(500)
        self._scale_save_timer.timeout.connect(self._flush_scale_save)

        # Frame timer (dynamically throttled to coarse 180ms poll during idle sleep)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_tick)
        self._apply_active_timer()
        self._timer.start()

        # System Tray icon for zero-terminal control
        self._tray: Optional[QSystemTrayIcon] = None
        self._tray_menu: Optional[QMenu] = None
        self._tray_submenus: list[QMenu] = []
        self._tray_opacity_menu: Optional[QMenu] = None
        self._tray_glow_menu: Optional[QMenu] = None
        self._tray_theme_actions: dict[str, QAction] = {}
        self._tray_reactivity_actions: dict[str, QAction] = {}
        self._tray_opacity_actions: list[tuple[float, QAction]] = []
        self._tray_glow_actions: list[tuple[float, QAction]] = []
        self._tray_act_toggle_vis: Optional[QAction] = None
        self._tray_act_fade_silence: Optional[QAction] = None
        self._tray_act_eco: Optional[QAction] = None
        self._tray_act_ghost: Optional[QAction] = None
        self._tray_act_fullscreen: Optional[QAction] = None
        self._tray_act_startup: Optional[QAction] = None
        if enable_tray and QSystemTrayIcon.isSystemTrayAvailable():
            self._init_system_tray()

        # Ghost Mode (Click-Through): never trap user without a System Tray toggle
        desired_ghost = bool(self.config.get("click_through", False))
        if desired_ghost and self._tray is None:
            desired_ghost = False
            self.config["click_through"] = False
        self._apply_click_through(desired_ghost)
        self._sync_tray_state()

        # Fullscreen Auto-Hide / Pause coarse monitor
        self._fullscreen_timer = QTimer(self)
        self._fullscreen_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._fullscreen_timer.setInterval(self.FULLSCREEN_POLL_MS)
        self._fullscreen_timer.timeout.connect(self._check_fullscreen_state)
        if self._enable_fullscreen_monitor and self._fullscreen_auto_hide:
            self._fullscreen_timer.start()

        # Monitor disconnect / resolution change guard
        self._connect_screen_signals()

    def _active_menu_stylesheet(self) -> str:
        return build_menu_stylesheet(
            self.renderer.theme_name,
            spectrum=self.renderer.get_active_spectrum_hex(),
        )

    def _make_active_tray_icon(self) -> QIcon:
        return make_tray_icon(
            self.renderer.theme_name,
            spectrum=self.renderer.get_active_spectrum_hex(),
            core_color=self.renderer.get_core_color_hex(),
        )

    def _init_system_tray(self) -> None:
        stylesheet = self._active_menu_stylesheet()
        tray = QSystemTrayIcon(self._make_active_tray_icon(), self)
        tray.setToolTip(f"VoidHalo — {get_theme_label(self.renderer.theme_name)}")

        menu = QMenu()
        menu.setStyleSheet(stylesheet)
        self._tray_submenus = []
        self._tray_theme_actions = {}
        self._tray_reactivity_actions = {}
        self._tray_opacity_actions = []
        self._tray_glow_actions = []

        act_vis = QAction("Hide VoidHalo", menu)
        act_vis.triggered.connect(self.toggle_visibility)
        menu.addAction(act_vis)

        # Theme submenu (6 built-in + Custom)
        theme_menu = QMenu("Theme  [C]", menu)
        theme_menu.setStyleSheet(stylesheet)
        theme_group = QActionGroup(theme_menu)
        theme_group.setExclusive(True)
        for key in THEME_MENU_ORDER:
            act = QAction(get_theme_label(key), theme_menu)
            act.setCheckable(True)
            act.setChecked(self.renderer.theme_name == key)
            act.triggered.connect(lambda checked=False, k=key: self.set_theme(k))
            theme_group.addAction(act)
            theme_menu.addAction(act)
            self._tray_theme_actions[key] = act
        menu.addMenu(theme_menu)
        self._tray_submenus.append(theme_menu)

        # Reactivity presets submenu
        react_menu = QMenu("Reactivity", menu)
        react_menu.setStyleSheet(stylesheet)
        react_group = QActionGroup(react_menu)
        react_group.setExclusive(True)
        cur_react = normalize_reactivity(self.config.get("reactivity", "balanced"))
        for key in REACTIVITY_ORDER:
            act = QAction(str(REACTIVITY_PRESETS[key]["label"]), react_menu)
            act.setCheckable(True)
            act.setChecked(cur_react == key)
            act.triggered.connect(lambda checked=False, k=key: self.set_reactivity(k))
            react_group.addAction(act)
            react_menu.addAction(act)
            self._tray_reactivity_actions[key] = act
        menu.addMenu(react_menu)
        self._tray_submenus.append(react_menu)

        # Opacity submenu
        opacity_menu = QMenu(f"Opacity ({int(round(self._user_opacity * 100))}%)", menu)
        opacity_menu.setStyleSheet(stylesheet)
        opacity_group = QActionGroup(opacity_menu)
        opacity_group.setExclusive(True)
        for label, preset in OPACITY_PRESETS:
            act = QAction(label, opacity_menu)
            act.setCheckable(True)
            act.setChecked(abs(self._user_opacity - preset) < 0.015)
            act.triggered.connect(lambda checked=False, val=preset: self.set_opacity(val))
            opacity_group.addAction(act)
            opacity_menu.addAction(act)
            self._tray_opacity_actions.append((preset, act))
        menu.addMenu(opacity_menu)
        self._tray_opacity_menu = opacity_menu
        self._tray_submenus.append(opacity_menu)

        # Glow Intensity submenu
        glow_menu = QMenu(f"Glow Intensity ({self.renderer.glow_intensity:.1f}x)", menu)
        glow_menu.setStyleSheet(stylesheet)
        glow_group = QActionGroup(glow_menu)
        glow_group.setExclusive(True)
        for label, preset in GLOW_PRESETS:
            act = QAction(label, glow_menu)
            act.setCheckable(True)
            act.setChecked(abs(self.renderer.glow_intensity - preset) < 0.015)
            act.triggered.connect(lambda checked=False, val=preset: self.set_glow_intensity(val))
            glow_group.addAction(act)
            glow_menu.addAction(act)
            self._tray_glow_actions.append((preset, act))
        menu.addMenu(glow_menu)
        self._tray_glow_menu = glow_menu
        self._tray_submenus.append(glow_menu)

        act_fade_silence = QAction("Fade Out on Silence", menu)
        act_fade_silence.setCheckable(True)
        act_fade_silence.setChecked(self._fade_on_silence)
        act_fade_silence.triggered.connect(self.toggle_fade_on_silence)
        menu.addAction(act_fade_silence)

        act_eco = QAction("30 FPS Eco Mode", menu)
        act_eco.setCheckable(True)
        act_eco.setChecked(int(self.config.get("fps", 60)) <= 35)
        act_eco.triggered.connect(self.toggle_eco_fps)
        menu.addAction(act_eco)

        menu.addSeparator()

        act_ghost = QAction("Ghost Mode (Click-Through)", menu)
        act_ghost.setCheckable(True)
        act_ghost.setChecked(bool(self.config.get("click_through", False)))
        act_ghost.triggered.connect(self.toggle_click_through)
        menu.addAction(act_ghost)

        act_fullscreen = QAction("Auto-Hide on Fullscreen", menu)
        act_fullscreen.setCheckable(True)
        act_fullscreen.setChecked(self._fullscreen_auto_hide)
        act_fullscreen.triggered.connect(self.toggle_fullscreen_auto_hide)
        menu.addAction(act_fullscreen)

        act_startup = QAction("Start with Windows", menu)
        act_startup.setCheckable(True)
        act_startup.setChecked(bool(self.config.get("start_with_windows", False)))
        act_startup.triggered.connect(self.toggle_start_with_windows)
        menu.addAction(act_startup)

        menu.addSeparator()

        act_reload = QAction("Reload config.json  [R]", menu)
        act_reload.triggered.connect(self.reload_config)
        menu.addAction(act_reload)

        act_quit = QAction("Quit VoidHalo", menu)
        act_quit.triggered.connect(self.close)
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()

        self._tray = tray
        self._tray_menu = menu
        self._tray_act_toggle_vis = act_vis
        self._tray_act_fade_silence = act_fade_silence
        self._tray_act_eco = act_eco
        self._tray_act_ghost = act_ghost
        self._tray_act_fullscreen = act_fullscreen
        self._tray_act_startup = act_startup

    def _sync_tray_state(self) -> None:
        if self._tray is None:
            return
        label = get_theme_label(self.renderer.theme_name)
        status_tags = []
        if self._click_through:
            status_tags.append("Ghost Mode")
        if self._fullscreen_hidden:
            status_tags.append("Fullscreen Paused")
        suffix = f" ({', '.join(status_tags)})" if status_tags else ""
        stylesheet = self._active_menu_stylesheet()
        self._tray.setIcon(self._make_active_tray_icon())
        self._tray.setToolTip(f"VoidHalo — {label}{suffix}")
        if self._tray_menu is not None:
            self._tray_menu.setStyleSheet(stylesheet)
        for sub in self._tray_submenus:
            sub.setStyleSheet(stylesheet)
        for key, act in self._tray_theme_actions.items():
            act.setChecked(self.renderer.theme_name == key)
        cur_react = normalize_reactivity(self.config.get("reactivity", "balanced"))
        for key, act in self._tray_reactivity_actions.items():
            act.setChecked(cur_react == key)
        if self._tray_opacity_menu is not None:
            self._tray_opacity_menu.setTitle(f"Opacity ({int(round(self._user_opacity * 100))}%)")
        for preset, act in self._tray_opacity_actions:
            act.setChecked(abs(self._user_opacity - preset) < 0.015)
        if self._tray_glow_menu is not None:
            self._tray_glow_menu.setTitle(f"Glow Intensity ({self.renderer.glow_intensity:.1f}x)")
        for preset, act in self._tray_glow_actions:
            act.setChecked(abs(self.renderer.glow_intensity - preset) < 0.015)
        if self._tray_act_toggle_vis is not None:
            if self._user_hidden:
                self._tray_act_toggle_vis.setText("Show VoidHalo")
            elif self._fullscreen_hidden:
                self._tray_act_toggle_vis.setText("Hide VoidHalo (Paused: Fullscreen)")
            else:
                self._tray_act_toggle_vis.setText("Hide VoidHalo" if self.isVisible() else "Show VoidHalo")
        if self._tray_act_fade_silence is not None:
            self._tray_act_fade_silence.setChecked(self._fade_on_silence)
        if self._tray_act_eco is not None:
            self._tray_act_eco.setChecked(int(self.config.get("fps", 60)) <= 35)
        if self._tray_act_ghost is not None:
            self._tray_act_ghost.setChecked(self._click_through)
        if self._tray_act_fullscreen is not None:
            self._tray_act_fullscreen.setChecked(self._fullscreen_auto_hide)
        if self._tray_act_startup is not None:
            self._tray_act_startup.setChecked(bool(self.config.get("start_with_windows", False)))

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.raise_and_focus()

    def raise_and_focus(self) -> None:
        self._user_hidden = False
        self._fullscreen_hidden = False
        self._silence_elapsed = 0.0
        self._fade_factor = 1.0
        self._apply_effective_opacity()
        if not self.isVisible():
            self.show()
        self._apply_click_through_native()
        self.raise_()
        if not self._click_through:
            self.activateWindow()
        self._wake_from_sleep()
        self.update()
        self._sync_tray_state()

    def toggle_visibility(self) -> None:
        if not self._user_hidden and (self.isVisible() or self._fullscreen_hidden):
            self._user_hidden = True
            self.hide()
            self._enter_idle_sleep()
            self._timer.stop()
        else:
            self._user_hidden = False
            if not self._fullscreen_hidden:
                self.raise_and_focus()
        self._sync_tray_state()

    def _apply_window_flags(self, always_on_top: bool, initial: bool = False) -> None:
        flags = Qt.WindowType.FramelessWindowHint
        if always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        geom = self.geometry()
        self.setWindowFlags(flags)
        if not initial:
            self.setGeometry(geom)
            if not self._user_hidden and not self._fullscreen_hidden:
                self.show()
                if not self._click_through:
                    self.activateWindow()
            self._apply_click_through_native()

    def _collect_monitor_rects(self) -> tuple[list[ScreenRect], Optional[ScreenRect]]:
        monitors: list[ScreenRect] = []
        for screen in QGuiApplication.screens():
            g = screen.geometry()
            monitors.append(ScreenRect(g.x(), g.y(), g.width(), g.height()))
        primary = QGuiApplication.primaryScreen()
        primary_avail: Optional[ScreenRect] = None
        if primary is not None:
            ag = primary.availableGeometry()
            primary_avail = ScreenRect(ag.x(), ag.y(), ag.width(), ag.height())
        return monitors, primary_avail

    def _validate_and_guard_position(
        self,
        wx: Optional[float],
        wy: Optional[float],
        size: int,
    ) -> tuple[int, int, bool]:
        monitors, primary_avail = self._collect_monitor_rects()
        return validate_window_position(wx, wy, size, monitors, primary_avail)

    def _connect_screen_signals(self) -> None:
        app = QGuiApplication.instance()
        if app is None:
            return
        try:
            app.screenAdded.connect(self._on_screens_changed)
            app.screenRemoved.connect(self._on_screens_changed)
            app.primaryScreenChanged.connect(self._on_screens_changed)
        except Exception:
            pass
        self._attach_individual_screen_signals()

    def _attach_individual_screen_signals(self) -> None:
        for screen in QGuiApplication.screens():
            if screen in self._connected_screens:
                continue
            try:
                screen.geometryChanged.connect(self._on_screens_changed)
                screen.availableGeometryChanged.connect(self._on_screens_changed)
                self._connected_screens.append(screen)
            except Exception:
                pass

    def _disconnect_screen_signals(self) -> None:
        app = QGuiApplication.instance()
        if app is not None:
            for sig in (app.screenAdded, app.screenRemoved, app.primaryScreenChanged):
                try:
                    sig.disconnect(self._on_screens_changed)
                except Exception:
                    pass
        for screen in list(self._connected_screens):
            for sig_name in ("geometryChanged", "availableGeometryChanged"):
                try:
                    getattr(screen, sig_name).disconnect(self._on_screens_changed)
                except Exception:
                    pass
        self._connected_screens.clear()

    def _on_screens_changed(self, *_args) -> None:
        if self._closed:
            return
        self._attach_individual_screen_signals()
        self._enforce_monitor_bounds(save_if_moved=True, show_toast=True)

    def _enforce_monitor_bounds(self, save_if_moved: bool = True, show_toast: bool = False) -> bool:
        """Ensure the halo's center anchor stays on a connected monitor; recenter on primary if off-screen."""
        size = max(1, self.width())
        cur_x, cur_y, _, _ = compute_anchored_geometry(self._anchor_cx, self._anchor_cy, size)
        new_x, new_y, was_recentered = self._validate_and_guard_position(cur_x, cur_y, size)
        if not was_recentered:
            return False
        self.setGeometry(new_x, new_y, size, size)
        self._anchor_cx = new_x + size * 0.5
        self._anchor_cy = new_y + size * 0.5
        self.config["window_x"] = new_x
        self.config["window_y"] = new_y
        if save_if_moved:
            save_config(self.config_path, self.config)
        if show_toast:
            self.renderer.show_toast("Recentered on Primary Monitor")
            if self.isVisible() and not self._fullscreen_hidden and not self._user_hidden:
                self._wake_from_sleep()
                self.update()
        return True

    def _apply_click_through_native(self) -> None:
        if self.testAttribute(Qt.WidgetAttribute.WA_WState_Created) or self.isVisible():
            set_window_click_through(int(self.winId()), self._click_through)

    def _apply_click_through(self, enabled: bool) -> None:
        self._click_through = bool(enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._click_through)
        self._apply_click_through_native()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_click_through_native()

    def _apply_active_timer(self) -> None:
        fps = max(24, min(144, int(self.config.get("fps", 60))))
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(max(6, int(round(1000.0 / fps))))
        self._sleeping = False
        if not self._timer.isActive() and not self._closed:
            self._timer.start()

    def _enter_idle_sleep(self) -> None:
        if self._sleeping:
            return
        self._sleeping = True
        self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._timer.setInterval(self.IDLE_POLL_MS)

    def _wake_from_sleep(self) -> None:
        if self._fullscreen_hidden or self._user_hidden or self._closed:
            return
        if not self._sleeping and self._timer.isActive():
            return
        self._last_tick = time.perf_counter()
        self._apply_active_timer()
        self.update()

    def _is_point_on_disc(self, pt: QPointF) -> bool:
        cx = self.width() * 0.5
        cy = self.height() * 0.5
        dx = pt.x() - cx
        dy = pt.y() - cy
        hit_r = self.renderer.current_radius + 14.0 * self.renderer.scale
        return (dx * dx + dy * dy) <= (hit_r * hit_r)

    def _on_scale_cache_rebuild(self) -> None:
        self.renderer.rebuild_scale_caches()
        self.update()

    def _flush_scale_save(self) -> None:
        self._scale_save_timer.stop()
        if self._is_scale_animating():
            target_size = compute_scaled_window_size(
                self.renderer._raw_window_size,
                self.renderer._raw_base_radius,
                self.renderer._raw_max_wave_height,
                self.renderer._raw_shake_strength,
                self._target_scale,
                quantize=True,
            )
            tx, ty, _, _ = compute_anchored_geometry(self._anchor_cx, self._anchor_cy, target_size)
            self.config["window_x"] = tx
            self.config["window_y"] = ty
        self.config["scale"] = self._target_scale
        save_config(self.config_path, self.config)

    def _is_scale_animating(self) -> bool:
        return abs(self._target_scale - self._current_scale) > SCALE_LERP_EPSILON

    def _apply_scale_geometry(
        self,
        scale_value: float,
        rebuild_caches: bool = False,
        quantize: bool = False,
    ) -> None:
        """Apply renderer scale and a single atomic setGeometry() locked to floating-point center anchor."""
        new_size = self.renderer.set_scale(
            scale_value,
            rebuild_caches=rebuild_caches,
            quantize=quantize,
        )
        self._current_scale = float(self.renderer.scale)
        new_x, new_y, new_w, new_h = compute_anchored_geometry(
            self._anchor_cx,
            self._anchor_cy,
            new_size,
        )
        if (
            self.x() != new_x
            or self.y() != new_y
            or self.width() != new_w
            or self.height() != new_h
        ):
            self.setGeometry(new_x, new_y, new_w, new_h)
        self.config["window_x"] = new_x
        self.config["window_y"] = new_y

    def _step_scale_animation(self, dt: float) -> bool:
        """Advance smooth lerped scale transition; return True if a transition step ran."""
        if not self._is_scale_animating():
            return False
        next_scale, settled = lerp_scale_step(self._current_scale, self._target_scale, dt)
        if settled:
            self._apply_scale_geometry(self._target_scale, rebuild_caches=False, quantize=True)
            self._scale_cache_timer.start()
            if self._pending_immediate_save:
                self._pending_immediate_save = False
                self._flush_scale_save()
            else:
                self._scale_save_timer.start()
        else:
            self._apply_scale_geometry(next_scale, rebuild_caches=False, quantize=False)
        return True

    def set_scale(
        self,
        new_scale: float,
        immediate_cache: bool = False,
        immediate_save: bool = False,
        immediate: bool = False,
    ) -> None:
        """Smoothly (or immediately) resize widget around its fixed floating-point screen center anchor."""
        clamped = clamp_scale(new_scale)
        self._target_scale = clamped
        self.config["scale"] = clamped
        self.renderer.show_toast(f"Size: {clamped:.2f}x")

        if immediate or abs(self._target_scale - self._current_scale) <= SCALE_LERP_EPSILON:
            self._pending_immediate_save = False
            self._apply_scale_geometry(clamped, rebuild_caches=immediate_cache, quantize=True)
            if immediate_cache:
                self._scale_cache_timer.stop()
            else:
                self._scale_cache_timer.start()
            if immediate_save:
                self._flush_scale_save()
            else:
                self._scale_save_timer.start()
        else:
            # Keep smooth lerp active across ticks; defer native-res cache rebuild until settled
            self._scale_cache_timer.stop()
            self._pending_immediate_save = bool(immediate_save)
            if immediate_save:
                self._scale_save_timer.stop()
            else:
                self._scale_save_timer.start()

        self._wake_from_sleep()
        self.update()

    def _detect_fullscreen_on_monitor(self) -> bool:
        if not self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            return False
        return is_foreground_window_fullscreen_on_monitor(int(self.winId()))

    def _enter_fullscreen_pause(self) -> None:
        if self._fullscreen_hidden:
            return
        self._fullscreen_hidden = True
        self._dragging = False
        self._sleeping = True
        self._timer.stop()
        if self.isVisible():
            self.hide()
        self._sync_tray_state()

    def _exit_fullscreen_pause(self) -> None:
        if not self._fullscreen_hidden:
            return
        self._fullscreen_hidden = False
        if not self._user_hidden and not self._closed:
            prev_no_act = self.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.show()
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, prev_no_act)
            self._apply_click_through_native()
            self._last_tick = time.perf_counter()
            self._apply_active_timer()
            self.update()
        self._sync_tray_state()

    def _check_fullscreen_state(self) -> None:
        if self._closed or not self._fullscreen_auto_hide:
            return
        is_fs = self._detect_fullscreen_on_monitor()
        if is_fs and not self._fullscreen_hidden:
            self._enter_fullscreen_pause()
        elif not is_fs and self._fullscreen_hidden:
            self._exit_fullscreen_pause()

    def _finish_benchmark_if_due(self, now: float) -> bool:
        if self._benchmark_seconds > 0.0 and self._start_time is not None and (now - self._start_time) >= self._benchmark_seconds:
            elapsed = max(1e-6, now - self._start_time)
            cpu_used = max(0.0, time.process_time() - self._cpu_start)
            n_cores = max(1, os.cpu_count() or 1)
            cpu_pct_total = (cpu_used / elapsed) * 100.0 / n_cores
            avg_fps = self._frame_count / elapsed
            avg_paint = self._paint_ms_total / max(1, self._frame_count)
            _safe_out(
                f"[benchmark] mode={self.renderer.mode} layout={self.renderer.layout_mode} "
                f"theme={self.renderer.theme_name} fps_cap={self.config.get('fps')} "
                f"sleeping={self._sleeping} frames={self._frame_count} elapsed={elapsed:.2f}s "
                f"fps={avg_fps:.1f} avg_paint_ms={avg_paint:.2f} cpu_pct={cpu_pct_total:.2f}% "
                f"device={self.audio.device_name}"
            )
            self.close()
            return True
        return False

    def _apply_effective_opacity(self, force: bool = False) -> float:
        eff = compute_effective_opacity(self._user_opacity, self._fade_factor)
        self._effective_opacity = eff
        if force or abs(eff - self._applied_window_opacity) > 0.002:
            self._applied_window_opacity = eff
            if self.isVisible():
                self.update()
        return eff

    def _step_silence_fade_state(self, dt: float) -> bool:
        """Advance silence fade-out / fade-in and apply composed window opacity. Return True if settled."""
        is_interactive = (
            self._dragging
            or self._is_scale_animating()
            or self.renderer._drop_hover
            or self.renderer._toast_timer > 0.0
        )
        is_truly_silent = self._last_frame.is_silent and self._last_frame.is_settled and not is_interactive
        next_factor, next_elapsed, fade_settled = step_silence_fade(
            self._fade_factor,
            self._silence_elapsed,
            dt,
            is_silent=is_truly_silent,
            enabled=self._fade_on_silence,
            delay_sec=self._fade_delay_sec,
            min_opacity=self._fade_min_opacity,
        )
        self._fade_factor = next_factor
        self._silence_elapsed = next_elapsed
        self._apply_effective_opacity()
        return fade_settled

    def _on_tick(self) -> None:
        now = time.perf_counter()
        if self._start_time is None:
            self._start_time = now
            self._cpu_start = time.process_time()
            dt = 1.0 / max(24.0, float(self.config.get("fps", 60)))
        else:
            dt = now - self._last_tick
        self._last_tick = now

        # Idle sleep / fullscreen pause fast-path: skip FFT + particle math + QPainter (~0% CPU)
        if self._fullscreen_hidden or self._user_hidden or not self.isVisible():
            self._enter_idle_sleep()
            self._finish_benchmark_if_due(now)
            return

        if self._sleeping:
            if (
                self.audio.has_recent_audio()
                or not self.renderer.is_idle_ready()
                or self._is_scale_animating()
            ):
                self._wake_from_sleep()
            elif self._fade_on_silence:
                next_factor, next_elapsed, fade_settled = step_silence_fade(
                    self._fade_factor,
                    self._silence_elapsed,
                    dt,
                    is_silent=True,
                    enabled=True,
                    delay_sec=self._fade_delay_sec,
                    min_opacity=self._fade_min_opacity,
                )
                self._silence_elapsed = next_elapsed
                if not fade_settled or abs(next_factor - self._fade_factor) > 1e-4:
                    self._fade_factor = next_factor
                    self._apply_effective_opacity()
                    if not fade_settled:
                        self._wake_from_sleep()
                self._finish_benchmark_if_due(now)
                return
            else:
                self._finish_benchmark_if_due(now)
                return

        scale_animating = self._step_scale_animation(dt)
        self._last_frame = self.audio.get_frame(dt, layout_mode=self.renderer.layout_mode)
        self.renderer.update(self._last_frame, dt)
        fade_settled = self._step_silence_fade_state(dt)
        self.update()

        if (
            self._last_frame.is_settled
            and self.renderer.is_idle_ready()
            and fade_settled
            and not self._dragging
            and not scale_animating
            and not self._is_scale_animating()
        ):
            self._enter_idle_sleep()

        self._finish_benchmark_if_due(now)

    def paintEvent(self, event) -> None:
        t0 = time.perf_counter()
        painter = QPainter(self)
        self.renderer.render(
            painter,
            self.width(),
            self.height(),
            self._last_frame,
            effective_opacity=self._effective_opacity,
            click_through=self._click_through,
        )
        painter.end()
        self._paint_ms_total += (time.perf_counter() - t0) * 1000.0
        self._frame_count += 1

    # --- Controls & Actions ---

    def toggle_mode(self) -> None:
        new_mode = "bars" if self.renderer.mode == "wave" else "wave"
        self.config["mode"] = new_mode
        self.renderer.mode = new_mode
        label = "Style: Filled Wave" if new_mode == "wave" else "Style: Gradient Bars"
        self.renderer.show_toast(label)
        self._wake_from_sleep()
        self.update()
        save_config(self.config_path, self.config)

    def set_layout_mode(self, layout: str) -> None:
        if layout not in LAYOUT_MODES:
            return
        self.config["layout_mode"] = layout
        self.renderer.layout_mode = layout
        self.renderer.show_toast(f"Layout: {LAYOUT_LABELS.get(layout, layout)}")
        self._wake_from_sleep()
        self.update()
        save_config(self.config_path, self.config)

    def cycle_layout_mode(self) -> None:
        cur = self.renderer.layout_mode
        idx = LAYOUT_MODES.index(cur) if cur in LAYOUT_MODES else 0
        self.set_layout_mode(LAYOUT_MODES[(idx + 1) % len(LAYOUT_MODES)])

    def set_theme(self, theme_name: str) -> None:
        key = str(theme_name or "").strip().lower()
        if key not in THEME_MENU_ORDER:
            return
        if key == CUSTOM_THEME_KEY:
            self.config["custom_theme"] = normalize_custom_theme(self.config.get("custom_theme"))
            if not self.renderer.set_theme(CUSTOM_THEME_KEY, custom_theme=self.config["custom_theme"]):
                return
            self.config["theme"] = CUSTOM_THEME_KEY
        else:
            if not self.renderer.set_theme(key):
                return
            self.config["theme"] = key
            self.config.setdefault("palette", {})["spectrum"] = list(THEMES[key]["spectrum"])
        save_config(self.config_path, self.config)
        self.renderer.show_toast(f"Theme: {get_theme_label(key)}")
        self._sync_tray_state()
        self._wake_from_sleep()
        self.repaint()

    def set_custom_theme(self, custom_theme: dict) -> dict[str, str]:
        """Validate, persist, and activate a custom hex theme without losing palette fields."""
        normalized = self.renderer.set_custom_theme(custom_theme, activate=True)
        self.config["custom_theme"] = dict(normalized)
        self.config["theme"] = CUSTOM_THEME_KEY
        save_config(self.config_path, self.config)
        self.renderer.show_toast("Theme: Custom")
        self._sync_tray_state()
        self._wake_from_sleep()
        self.repaint()
        return normalized

    def cycle_theme(self) -> None:
        cur = self.renderer.theme_name
        idx = THEME_MENU_ORDER.index(cur) if cur in THEME_MENU_ORDER else 0
        self.set_theme(THEME_MENU_ORDER[(idx + 1) % len(THEME_MENU_ORDER)])

    def set_opacity(self, value: float) -> None:
        clamped = clamp_opacity(value, self._user_opacity)
        self._user_opacity = clamped
        self.config["opacity"] = clamped
        self._apply_effective_opacity(force=True)
        save_config(self.config_path, self.config)
        self.renderer.show_toast(f"Opacity: {int(round(clamped * 100))}%")
        self._sync_tray_state()
        self._wake_from_sleep()
        if self.isVisible():
            self.update()

    def set_glow_intensity(self, value: float) -> None:
        clamped = self.renderer.set_glow_intensity(value)
        self.config["glow_intensity"] = clamped
        save_config(self.config_path, self.config)
        label = "Glow: Off" if clamped < 0.01 else f"Glow: {clamped:.1f}x"
        self.renderer.show_toast(label)
        self._sync_tray_state()
        self._wake_from_sleep()
        if self.isVisible():
            self.repaint()

    def set_reactivity(self, preset: str) -> None:
        key = normalize_reactivity(preset)
        self.config["reactivity"] = key
        self.audio.update_params(reactivity=key)
        save_config(self.config_path, self.config)
        self.renderer.show_toast(f"Reactivity: {REACTIVITY_PRESETS[key]['label']}")
        self._sync_tray_state()
        self._wake_from_sleep()
        if self.isVisible():
            self.update()

    def toggle_fade_on_silence(self, checked: Optional[bool] = None) -> None:
        new_val = (not self._fade_on_silence) if checked is None else bool(checked)
        self._fade_on_silence = new_val
        self.config["fade_on_silence"] = new_val
        self._silence_elapsed = 0.0
        if not new_val:
            self._fade_factor = 1.0
            self._apply_effective_opacity(force=True)
        save_config(self.config_path, self.config)
        self.renderer.show_toast("Fade on Silence: ON" if new_val else "Fade on Silence: OFF")
        self._sync_tray_state()
        self._wake_from_sleep()
        if self.isVisible():
            self.update()

    def toggle_eco_fps(self) -> None:
        cur_fps = int(self.config.get("fps", 60))
        new_fps = 30 if cur_fps > 35 else 60
        self.config["fps"] = new_fps
        if not self._sleeping:
            self._apply_active_timer()
        self.renderer.show_toast("30 FPS Eco Mode" if new_fps == 30 else "60 FPS Smooth Mode")
        self._sync_tray_state()
        self._wake_from_sleep()
        self.update()
        save_config(self.config_path, self.config)

    def toggle_always_on_top(self) -> None:
        new_val = not bool(self.config.get("always_on_top", True))
        self.config["always_on_top"] = new_val
        self._apply_window_flags(new_val)
        self.renderer.show_toast("Always on Top: ON" if new_val else "Always on Top: OFF")
        self._wake_from_sleep()
        save_config(self.config_path, self.config)

    def toggle_lock_position(self) -> None:
        new_val = not bool(self.config.get("lock_position", False))
        self.config["lock_position"] = new_val
        if new_val:
            self._dragging = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
        self.renderer.show_toast("Position Locked" if new_val else "Position Unlocked")
        self._wake_from_sleep()
        self.repaint()
        save_config(self.config_path, self.config)

    def toggle_click_through(self, checked: Optional[bool] = None) -> None:
        new_val = (not self._click_through) if checked is None else bool(checked)
        if new_val and self._tray is None:
            self.renderer.show_toast("Ghost Mode requires System Tray")
            self._sync_tray_state()
            self._wake_from_sleep()
            self.update()
            return
        self._apply_click_through(new_val)
        if self._click_through:
            self._dragging = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
        self.config["click_through"] = self._click_through
        save_config(self.config_path, self.config)
        self.renderer.show_toast(
            "Ghost Mode: ON (Tray to disable)" if self._click_through else "Ghost Mode: OFF"
        )
        self._sync_tray_state()
        self._wake_from_sleep()
        if self.isVisible():
            self.repaint()

    def toggle_fullscreen_auto_hide(self, checked: Optional[bool] = None) -> None:
        new_val = (not self._fullscreen_auto_hide) if checked is None else bool(checked)
        self._fullscreen_auto_hide = new_val
        self.config["fullscreen_auto_hide"] = new_val
        save_config(self.config_path, self.config)
        if new_val:
            if self._enable_fullscreen_monitor:
                self._fullscreen_timer.start()
                self._check_fullscreen_state()
        else:
            self._fullscreen_timer.stop()
            if self._fullscreen_hidden:
                self._exit_fullscreen_pause()
        self.renderer.show_toast(
            "Fullscreen Auto-Hide: ON" if new_val else "Fullscreen Auto-Hide: OFF"
        )
        self._sync_tray_state()
        self._wake_from_sleep()
        if self.isVisible():
            self.update()

    def toggle_start_with_windows(self, checked: Optional[bool] = None) -> None:
        current = self._startup_manager.is_enabled()
        desired = (not current) if checked is None else bool(checked)
        ok = self._startup_manager.set_enabled(desired)
        actual = self._startup_manager.is_enabled()
        self.config["start_with_windows"] = actual
        save_config(self.config_path, self.config)
        if ok and actual == desired:
            self.renderer.show_toast(
                "Start with Windows: ON" if actual else "Start with Windows: OFF"
            )
        else:
            self.renderer.show_toast("Start with Windows failed")
        self._sync_tray_state()
        self._wake_from_sleep()
        if self.isVisible():
            self.update()

    def toggle_transparent_center(self) -> None:
        new_val = not bool(self.config.get("transparent_center", False))
        self.config["transparent_center"] = new_val
        self.renderer.set_transparent_center(new_val)
        save_config(self.config_path, self.config)
        self.renderer.show_toast("Center: Transparent Halo" if new_val else "Center: Obsidian Disc")
        self._wake_from_sleep()
        self.repaint()

    def adjust_sensitivity(self, delta: float) -> None:
        cur = float(self.config.get("sensitivity", 1.0))
        new_val = round(max(0.2, min(3.5, cur + delta)), 2)
        self.config["sensitivity"] = new_val
        self.audio.update_params(sensitivity=new_val)
        self.renderer.show_toast(f"Sensitivity: {new_val:.2f}x")
        self._wake_from_sleep()
        save_config(self.config_path, self.config)

    def set_icon_file(self, path: str) -> None:
        if path and self.renderer.set_icon(path):
            self.config["icon_path"] = path
            save_config(self.config_path, self.config)
            self.renderer.show_toast(f"Icon: {Path(path).name}")
        else:
            self.renderer.show_toast("Invalid image file")
        self._wake_from_sleep()
        self.update()

    def clear_icon_file(self) -> None:
        self.renderer.clear_icon()
        self.config["icon_path"] = ""
        save_config(self.config_path, self.config)
        self.renderer.show_toast("Icon Cleared")
        self._wake_from_sleep()
        self.repaint()

    def choose_icon_dialog(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Center Disc Icon",
            str(APP_DIR),
            "Images (*.png *.jpg *.jpeg *.webp *.bmp)",
        )
        if file_path:
            self.set_icon_file(file_path)

    def reconnect_audio_device(self) -> None:
        self.audio.reconnect()
        self.renderer.show_toast("Reconnecting Audio...")
        self._wake_from_sleep()
        self.repaint()

    def reload_config(self) -> None:
        prev_top = bool(self.config.get("always_on_top", True))
        self._scale_cache_timer.stop()
        self._scale_save_timer.stop()
        self._pending_immediate_save = False
        self.config = load_config(self.config_path)
        self.config["scale"] = clamp_scale(self.config.get("scale", 1.0))
        self.config["start_with_windows"] = self._startup_manager.is_enabled()

        self.audio.update_params(
            sensitivity=float(self.config.get("sensitivity", 1.0)),
            treble_tilt=float(self.config.get("treble_tilt", 0.48)),
            monstercat_smoothing=float(self.config.get("monstercat_smoothing", 1.55)),
            reactivity=normalize_reactivity(self.config.get("reactivity", "balanced")),
        )
        self.renderer.apply_config(self.config)
        self._current_scale = float(self.renderer.scale)
        self._target_scale = float(self.renderer.scale)

        self._user_opacity = clamp_opacity(self.config.get("opacity", 1.0))
        self.config["opacity"] = self._user_opacity
        self._fade_on_silence = bool(self.config.get("fade_on_silence", False))
        self.config["fade_on_silence"] = self._fade_on_silence
        self._fade_delay_sec = clamp_fade_delay(self.config.get("fade_delay_sec", 2.5))
        self.config["fade_delay_sec"] = self._fade_delay_sec
        self._fade_min_opacity = clamp_fade_min_opacity(self.config.get("fade_min_opacity", 0.0))
        self.config["fade_min_opacity"] = self._fade_min_opacity
        if not self._fade_on_silence:
            self._fade_factor = 1.0
            self._silence_elapsed = 0.0
        self._apply_effective_opacity(force=True)

        new_size = self.renderer.window_size
        cfg_x = self.config.get("window_x")
        cfg_y = self.config.get("window_y")
        if isinstance(cfg_x, (int, float)) and isinstance(cfg_y, (int, float)):
            new_x, new_y, _ = self._validate_and_guard_position(cfg_x, cfg_y, new_size)
            self.setGeometry(new_x, new_y, new_size, new_size)
            self._anchor_cx = new_x + new_size * 0.5
            self._anchor_cy = new_y + new_size * 0.5
        elif new_size != self.width():
            new_x, new_y, new_w, new_h = compute_anchored_geometry(
                self._anchor_cx,
                self._anchor_cy,
                new_size,
            )
            self.setGeometry(new_x, new_y, new_w, new_h)

        desired_ghost = bool(self.config.get("click_through", False))
        if desired_ghost and self._tray is None:
            desired_ghost = False
            self.config["click_through"] = False
        self._apply_click_through(desired_ghost)

        self._fullscreen_auto_hide = bool(self.config.get("fullscreen_auto_hide", True))
        if self._fullscreen_auto_hide and self._enable_fullscreen_monitor:
            self._fullscreen_timer.start()
        else:
            self._fullscreen_timer.stop()
            if self._fullscreen_hidden:
                self._exit_fullscreen_pause()

        new_top = bool(self.config.get("always_on_top", True))
        if new_top != prev_top:
            self._apply_window_flags(new_top)

        if not self._fullscreen_hidden and not self._user_hidden:
            self._apply_active_timer()
        self._sync_tray_state()
        self.renderer.show_toast("Config Reloaded")
        self.update()

    # --- Input Events ---

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key == Qt.Key.Key_M:
            self.toggle_mode()
        elif key == Qt.Key.Key_L:
            self.cycle_layout_mode()
        elif key == Qt.Key.Key_C:
            self.cycle_theme()
        elif key == Qt.Key.Key_H:
            self.toggle_transparent_center()
        elif key == Qt.Key.Key_T:
            self.toggle_always_on_top()
        elif key == Qt.Key.Key_Up:
            self.adjust_sensitivity(+0.1)
        elif key == Qt.Key.Key_Down:
            self.adjust_sensitivity(-0.1)
        elif key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.set_scale(self._target_scale + 0.10, immediate_cache=False, immediate_save=False)
        elif key == Qt.Key.Key_Minus:
            self.set_scale(self._target_scale - 0.10, immediate_cache=False, immediate_save=False)
        elif key == Qt.Key.Key_0:
            self.set_scale(1.0, immediate_cache=False, immediate_save=True)
        elif key == Qt.Key.Key_R:
            self.reload_config()
        elif key == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.pixelDelta().y()
        if delta == 0:
            event.ignore()
            return
        steps = int(round(delta / 120.0)) if abs(delta) >= 120 else (1 if delta > 0 else -1)
        self.set_scale(self._target_scale + steps * 0.05, immediate_cache=False, immediate_save=False)
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if not bool(self.config.get("lock_position", False)) and self._is_point_on_disc(event.position()):
                self._dragging = True
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
        elif event.button() == Qt.MouseButton.RightButton:
            self._open_context_menu(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            pos = event.globalPosition().toPoint() - self._drag_offset
            self.setGeometry(pos.x(), pos.y(), self.width(), self.height())
            self._anchor_cx = pos.x() + self.width() * 0.5
            self._anchor_cy = pos.y() + self.height() * 0.5
            event.accept()
            return
        if not bool(self.config.get("lock_position", False)) and self._is_point_on_disc(event.position()):
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self.setCursor(
                Qt.CursorShape.OpenHandCursor
                if self._is_point_on_disc(event.position())
                else Qt.CursorShape.ArrowCursor
            )
            self.config["window_x"] = self.x()
            self.config["window_y"] = self.y()
            self._anchor_cx = self.x() + self.width() * 0.5
            self._anchor_cy = self.y() + self.height() * 0.5
            save_config(self.config_path, self.config)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _extract_dropped_image(self, urls) -> Optional[str]:
        for url in urls:
            if url.isLocalFile():
                local = url.toLocalFile()
                if Path(local).suffix.lower() in IMAGE_EXTENSIONS and os.path.isfile(local):
                    return local
        return None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime.hasUrls() and self._extract_dropped_image(mime.urls()) is not None:
            self.renderer.set_drop_hover(True)
            self._wake_from_sleep()
            self.update()
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self.renderer.set_drop_hover(False)
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self.renderer.set_drop_hover(False)
        mime = event.mimeData()
        if mime.hasUrls():
            img = self._extract_dropped_image(mime.urls())
            if img is not None:
                self.set_icon_file(img)
                event.acceptProposedAction()
                return
        self.update()
        event.ignore()

    def _open_context_menu(self, global_pos: QPoint) -> None:
        stylesheet = self._active_menu_stylesheet()
        menu = QMenu(self)
        menu.setStyleSheet(stylesheet)

        mode_label = (
            "Switch to Gradient Bars  [M]"
            if self.renderer.mode == "wave"
            else "Switch to Filled Wave  [M]"
        )
        act_mode = QAction(mode_label, menu)
        act_mode.triggered.connect(self.toggle_mode)
        menu.addAction(act_mode)

        # Layout Mode submenu (all 5 modes)
        layout_menu = QMenu("Layout Mode  [L]", menu)
        layout_menu.setStyleSheet(stylesheet)
        layout_group = QActionGroup(layout_menu)
        layout_group.setExclusive(True)
        for key in LAYOUT_MODES:
            act = QAction(LAYOUT_LABELS[key], layout_menu)
            act.setCheckable(True)
            act.setChecked(self.renderer.layout_mode == key)
            act.triggered.connect(lambda checked=False, k=key: self.set_layout_mode(k))
            layout_group.addAction(act)
            layout_menu.addAction(act)
        menu.addMenu(layout_menu)

        # Theme presets submenu (6 curated neon palettes + Custom)
        theme_menu = QMenu("Theme  [C]", menu)
        theme_menu.setStyleSheet(stylesheet)
        theme_group = QActionGroup(theme_menu)
        theme_group.setExclusive(True)
        for key in THEME_MENU_ORDER:
            act = QAction(get_theme_label(key), theme_menu)
            act.setCheckable(True)
            act.setChecked(self.renderer.theme_name == key)
            act.triggered.connect(lambda checked=False, k=key: self.set_theme(k))
            theme_group.addAction(act)
            theme_menu.addAction(act)
        menu.addMenu(theme_menu)

        # Size presets submenu (smooth center-anchored scale)
        size_menu = QMenu(f"Size ({self._target_scale:.2f}x)  [Wheel / +/-]", menu)
        size_menu.setStyleSheet(stylesheet)
        size_group = QActionGroup(size_menu)
        size_group.setExclusive(True)
        for label, preset in SIZE_PRESETS:
            act = QAction(label, size_menu)
            act.setCheckable(True)
            act.setChecked(abs(self._target_scale - preset) < 0.015)
            act.triggered.connect(
                lambda checked=False, val=preset: self.set_scale(val, immediate_cache=False, immediate_save=True)
            )
            size_group.addAction(act)
            size_menu.addAction(act)
        menu.addMenu(size_menu)

        menu.addSeparator()

        # Reactivity presets submenu
        react_menu = QMenu("Reactivity", menu)
        react_menu.setStyleSheet(stylesheet)
        react_group = QActionGroup(react_menu)
        react_group.setExclusive(True)
        cur_react = normalize_reactivity(self.config.get("reactivity", "balanced"))
        for key in REACTIVITY_ORDER:
            act = QAction(str(REACTIVITY_PRESETS[key]["label"]), react_menu)
            act.setCheckable(True)
            act.setChecked(cur_react == key)
            act.triggered.connect(lambda checked=False, k=key: self.set_reactivity(k))
            react_group.addAction(act)
            react_menu.addAction(act)
        menu.addMenu(react_menu)

        # Opacity presets submenu
        opacity_menu = QMenu(f"Opacity ({int(round(self._user_opacity * 100))}%)", menu)
        opacity_menu.setStyleSheet(stylesheet)
        opacity_group = QActionGroup(opacity_menu)
        opacity_group.setExclusive(True)
        for label, preset in OPACITY_PRESETS:
            act = QAction(label, opacity_menu)
            act.setCheckable(True)
            act.setChecked(abs(self._user_opacity - preset) < 0.015)
            act.triggered.connect(lambda checked=False, val=preset: self.set_opacity(val))
            opacity_group.addAction(act)
            opacity_menu.addAction(act)
        menu.addMenu(opacity_menu)

        # Glow Intensity presets submenu
        glow_menu = QMenu(f"Glow Intensity ({self.renderer.glow_intensity:.1f}x)", menu)
        glow_menu.setStyleSheet(stylesheet)
        glow_group = QActionGroup(glow_menu)
        glow_group.setExclusive(True)
        for label, preset in GLOW_PRESETS:
            act = QAction(label, glow_menu)
            act.setCheckable(True)
            act.setChecked(abs(self.renderer.glow_intensity - preset) < 0.015)
            act.triggered.connect(lambda checked=False, val=preset: self.set_glow_intensity(val))
            glow_group.addAction(act)
            glow_menu.addAction(act)
        menu.addMenu(glow_menu)

        act_fade_silence = QAction("Fade Out on Silence", menu)
        act_fade_silence.setCheckable(True)
        act_fade_silence.setChecked(self._fade_on_silence)
        act_fade_silence.triggered.connect(self.toggle_fade_on_silence)
        menu.addAction(act_fade_silence)

        menu.addSeparator()

        act_eco = QAction("30 FPS Eco Mode", menu)
        act_eco.setCheckable(True)
        act_eco.setChecked(int(self.config.get("fps", 60)) <= 35)
        act_eco.triggered.connect(self.toggle_eco_fps)
        menu.addAction(act_eco)

        act_top = QAction("Always on Top  [T]", menu)
        act_top.setCheckable(True)
        act_top.setChecked(bool(self.config.get("always_on_top", True)))
        act_top.triggered.connect(self.toggle_always_on_top)
        menu.addAction(act_top)

        act_lock = QAction("Lock Position", menu)
        act_lock.setCheckable(True)
        act_lock.setChecked(bool(self.config.get("lock_position", False)))
        act_lock.triggered.connect(self.toggle_lock_position)
        menu.addAction(act_lock)

        act_ghost = QAction("Ghost Mode (Click-Through)", menu)
        act_ghost.setCheckable(True)
        act_ghost.setChecked(self._click_through)
        act_ghost.setEnabled(self._tray is not None)
        act_ghost.triggered.connect(self.toggle_click_through)
        menu.addAction(act_ghost)

        act_fullscreen = QAction("Auto-Hide on Fullscreen", menu)
        act_fullscreen.setCheckable(True)
        act_fullscreen.setChecked(self._fullscreen_auto_hide)
        act_fullscreen.triggered.connect(self.toggle_fullscreen_auto_hide)
        menu.addAction(act_fullscreen)

        menu.addSeparator()

        sens_val = float(self.config.get("sensitivity", 1.0))
        act_up = QAction(f"Sensitivity +0.1 ({sens_val:.2f}x)  [Up]", menu)
        act_up.triggered.connect(lambda: self.adjust_sensitivity(+0.1))
        menu.addAction(act_up)

        act_down = QAction("Sensitivity -0.1  [Down]", menu)
        act_down.triggered.connect(lambda: self.adjust_sensitivity(-0.1))
        menu.addAction(act_down)

        menu.addSeparator()

        act_halo = QAction("Transparent Center (Halo)  [H]", menu)
        act_halo.setCheckable(True)
        act_halo.setChecked(bool(self.config.get("transparent_center", False)))
        act_halo.triggered.connect(self.toggle_transparent_center)
        menu.addAction(act_halo)

        act_icon = QAction("Choose Center Icon...", menu)
        act_icon.triggered.connect(self.choose_icon_dialog)
        menu.addAction(act_icon)

        act_clear = QAction("Clear Center Icon", menu)
        act_clear.setEnabled(bool(self.config.get("icon_path")) or self.renderer.has_custom_icon())
        act_clear.triggered.connect(self.clear_icon_file)
        menu.addAction(act_clear)

        act_reconnect = QAction("Reconnect Audio Device", menu)
        act_reconnect.triggered.connect(self.reconnect_audio_device)
        menu.addAction(act_reconnect)

        act_reload = QAction("Reload config.json  [R]", menu)
        act_reload.triggered.connect(self.reload_config)
        menu.addAction(act_reload)

        menu.addSeparator()

        act_quit = QAction("Quit  [Esc]", menu)
        act_quit.triggered.connect(self.close)
        menu.addAction(act_quit)

        menu.exec(global_pos)

    # --- Clean Teardown ---

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._disconnect_screen_signals()
        except Exception:
            pass
        try:
            self._fullscreen_timer.stop()
        except Exception:
            pass
        try:
            self._scale_cache_timer.stop()
            if self._scale_save_timer.isActive() or self._is_scale_animating() or self._pending_immediate_save:
                self._pending_immediate_save = False
                self._flush_scale_save()
        except Exception:
            pass
        try:
            self._timer.stop()
        except Exception:
            pass
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass
        try:
            self.audio.close()
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        self.shutdown()
        super().closeEvent(event)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="VoidHalo — Real-Time Circular Desktop Audio Visualizer")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--demo", action="store_true", help="Run with synthetic stereo EDM signal")
    parser.add_argument("--silent-demo", action="store_true", help="Run with silent synthetic source to test idle sleep")
    parser.add_argument("--layout", choices=LAYOUT_MODES, default=None, help="Override layout_mode for this run")
    parser.add_argument("--mode", choices=("wave", "bars"), default=None, help="Override visual mode for this run")
    parser.add_argument("--fps", type=int, choices=(30, 60), default=None, help="Override FPS cap for this run")
    parser.add_argument("--scale", type=float, default=None, help="Override scale (0.5..2.5) for this run")
    parser.add_argument("--halo", action="store_true", default=None, help="Enable transparent hollow halo mode for this run")
    parser.add_argument("--theme", choices=THEME_MENU_ORDER, default=None, help="Override theme preset for this run")
    parser.add_argument("--allow-multiple", action="store_true", help="Bypass single-instance guard (for tests/benchmarks)")
    parser.add_argument("--instance-key", type=str, default=SINGLE_INSTANCE_KEY, help="Custom single-instance IPC key")
    parser.add_argument("--benchmark", type=float, default=0.0, help="Run for N seconds, print FPS/CPU metrics, then exit")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    # Guard against pythonw.exe where stdout/stderr handles are None
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    args = parse_args(sys.argv[1:] if argv is None else argv)

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("VoidHalo")
    app.setQuitOnLastWindowClosed(False)

    use_guard = (args.benchmark <= 0.0) and (not args.allow_multiple)
    guard = SingleInstanceGuard(args.instance_key) if use_guard else None
    if guard is not None and guard.try_notify_existing():
        return 0

    widget = DesktopVisualizerWidget(
        config_path=args.config,
        demo_mode=args.demo,
        silent_demo=args.silent_demo,
        benchmark_seconds=args.benchmark,
        override_layout=args.layout,
        override_mode=args.mode,
        override_fps=args.fps,
        override_scale=args.scale,
        override_halo=args.halo,
        override_theme=args.theme,
        enable_tray=(args.benchmark <= 0.0),
    )

    if guard is not None:
        guard.listen(widget.raise_and_focus)

    def _cleanup() -> None:
        widget.shutdown()
        if guard is not None:
            guard.close()

    app.aboutToQuit.connect(_cleanup)

    # Quit event loop cleanly when widget itself is closed (Esc / Quit)
    orig_close = widget.closeEvent

    def _close_and_quit(ev) -> None:
        orig_close(ev)
        app.quit()

    widget.closeEvent = _close_and_quit

    signal.signal(signal.SIGINT, lambda *_: app.quit())
    sig_pump = QTimer()
    sig_pump.setTimerType(Qt.TimerType.CoarseTimer)
    sig_pump.start(500)
    sig_pump.timeout.connect(lambda: None)

    widget.show()
    try:
        return app.exec()
    finally:
        _cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
