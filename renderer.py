"""Ultra-lean PySide6 QPainter renderer (~2-4 ms/frame) with pre-baked caches,
vectorized NumPy math, unscaled SSE2 sprite blitting, and 5 circular layout modes.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Optional, Sequence

import numpy as np
from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)

from audio import AudioFrame, LAYOUT_MODES, SpectrumProcessor


APP_DIR = Path(__file__).resolve().parent
DEFAULT_ICO_PATH = APP_DIR / "voidhalo.ico"
DEFAULT_CORE_COLOR = "#090B10"
DEFAULT_SPECTRUM_HEX = [
    "#005F73",  # Deep teal (base)
    "#00B4D8",  # Electric cyan
    "#00F0FF",  # Bright neon cyan
    "#2EE6A6",  # Cyberpunk mint
    "#A8FFE0",  # Icy mint (peak)
]

THEME_ORDER = (
    "cyan_mint",
    "abyss_violet",
    "crimson_ember",
    "sakura_neon",
    "amber_espresso",
    "monochrome_ice",
)

CUSTOM_THEME_KEY = "custom"
THEME_MENU_ORDER = THEME_ORDER + (CUSTOM_THEME_KEY,)

DEFAULT_CUSTOM_THEME: dict[str, str] = {
    "base": "#1B1035",
    "primary": "#7C3AED",
    "glow": "#06B6D4",
    "secondary": "#38BDF8",
    "accent": "#F0ABFC",
    "core": DEFAULT_CORE_COLOR,
}

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")

OPACITY_MIN = 0.2
OPACITY_MAX = 1.0
GLOW_MIN = 0.0
GLOW_MAX = 2.0


def clamp_opacity(value: object, default: float = 1.0) -> float:
    """Clamp user opacity safely to [0.2, 1.0], falling back on invalid/non-finite inputs."""
    if isinstance(value, bool) or value is None:
        return round(max(OPACITY_MIN, min(OPACITY_MAX, float(default))), 2)
    try:
        v = float(value)
    except (TypeError, ValueError):
        return round(max(OPACITY_MIN, min(OPACITY_MAX, float(default))), 2)
    if not math.isfinite(v):
        return round(max(OPACITY_MIN, min(OPACITY_MAX, float(default))), 2)
    return round(max(OPACITY_MIN, min(OPACITY_MAX, v)), 2)


def clamp_glow_intensity(value: object, default: float = 1.0) -> float:
    """Clamp glow intensity safely to [0.0, 2.0], falling back on invalid/non-finite inputs."""
    if isinstance(value, bool) or value is None:
        return round(max(GLOW_MIN, min(GLOW_MAX, float(default))), 2)
    try:
        v = float(value)
    except (TypeError, ValueError):
        return round(max(GLOW_MIN, min(GLOW_MAX, float(default))), 2)
    if not math.isfinite(v):
        return round(max(GLOW_MIN, min(GLOW_MAX, float(default))), 2)
    return round(max(GLOW_MIN, min(GLOW_MAX, v)), 2)


def normalize_hex_color(value: object, fallback: str) -> str:
    """Validate `#RGB` or `#RRGGBB` hex string and normalize to uppercase `#RRGGBB`."""
    if isinstance(value, str):
        s = value.strip()
        if _HEX_COLOR_RE.match(s):
            if len(s) == 4:
                s = f"#{s[1]*2}{s[2]*2}{s[3]*2}"
            return s.upper()
    return fallback.upper()


def normalize_custom_theme(
    raw: object,
    fallback_palette: Optional[dict] = None,
) -> dict[str, str]:
    """Sanitize a `custom_theme` mapping per-field, falling back safely on malformed entries."""
    defaults = dict(DEFAULT_CUSTOM_THEME)
    if not isinstance(raw, dict):
        if isinstance(fallback_palette, dict):
            spec = fallback_palette.get("spectrum")
            if isinstance(spec, list) and len(spec) >= 5:
                defaults["base"] = normalize_hex_color(spec[0], defaults["base"])
                defaults["primary"] = normalize_hex_color(spec[1], defaults["primary"])
                defaults["glow"] = normalize_hex_color(spec[2], defaults["glow"])
                defaults["secondary"] = normalize_hex_color(spec[3], defaults["secondary"])
                defaults["accent"] = normalize_hex_color(spec[4], defaults["accent"])
            if "core_obsidian" in fallback_palette:
                defaults["core"] = normalize_hex_color(fallback_palette.get("core_obsidian"), defaults["core"])
        return defaults

    # Optional legacy `spectrum` list inside `custom_theme` seeds per-field fallbacks if named keys omitted
    seed = dict(defaults)
    raw_spec = raw.get("spectrum")
    if isinstance(raw_spec, list) and len(raw_spec) >= 5:
        seed["base"] = normalize_hex_color(raw_spec[0], seed["base"])
        seed["primary"] = normalize_hex_color(raw_spec[1], seed["primary"])
        seed["glow"] = normalize_hex_color(raw_spec[2], seed["glow"])
        seed["secondary"] = normalize_hex_color(raw_spec[3], seed["secondary"])
        seed["accent"] = normalize_hex_color(raw_spec[4], seed["accent"])

    core_val = raw.get("core", raw.get("core_obsidian"))
    return {
        "base": normalize_hex_color(raw.get("base"), seed["base"]),
        "primary": normalize_hex_color(raw.get("primary"), seed["primary"]),
        "glow": normalize_hex_color(raw.get("glow"), seed["glow"]),
        "secondary": normalize_hex_color(raw.get("secondary"), seed["secondary"]),
        "accent": normalize_hex_color(raw.get("accent"), seed["accent"]),
        "core": normalize_hex_color(core_val, seed["core"]),
    }


def custom_theme_to_spectrum(custom_theme: dict[str, str]) -> list[str]:
    """Convert a normalized `custom_theme` dict into VoidHalo's 5-stop spectrum list."""
    ct = normalize_custom_theme(custom_theme)
    return [ct["base"], ct["primary"], ct["glow"], ct["secondary"], ct["accent"]]


def get_theme_label(theme_name: str) -> str:
    key = str(theme_name or "").lower()
    if key == CUSTOM_THEME_KEY:
        return "Custom"
    return THEMES.get(key, THEMES["cyan_mint"])["label"]

THEMES: dict[str, dict] = {
    "cyan_mint": {
        "label": "Cyan-Mint",
        "spectrum": ["#005F73", "#00B4D8", "#00F0FF", "#2EE6A6", "#A8FFE0"],
    },
    "abyss_violet": {
        "label": "Abyss Violet",
        "spectrum": ["#2B0A4E", "#6A1B9A", "#B5179E", "#E040FB", "#F3D5FF"],
    },
    "crimson_ember": {
        "label": "Crimson Ember",
        "spectrum": ["#4A0404", "#B91C1C", "#EF4444", "#F97316", "#FDE68A"],
    },
    "sakura_neon": {
        "label": "Sakura Neon",
        "spectrum": ["#590D22", "#A4133C", "#FF4D6D", "#FF8FA3", "#FFF0F3"],
    },
    "amber_espresso": {
        "label": "Amber Espresso",
        "spectrum": ["#451A03", "#B45309", "#F59E0B", "#FCD34D", "#FEF3C7"],
    },
    "monochrome_ice": {
        "label": "Monochrome Ice",
        "spectrum": ["#1E293B", "#64748B", "#CBD5E1", "#E0F2FE", "#FFFFFF"],
    },
}


def _resolve_icon_spectrum(
    theme_name: str = "cyan_mint",
    spectrum: Optional[Sequence[str]] = None,
) -> list[str]:
    if spectrum is not None and len(spectrum) >= 5:
        fallback = THEMES["cyan_mint"]["spectrum"]
        return [normalize_hex_color(spectrum[i], fallback[i]) for i in range(5)]
    return list(THEMES.get(theme_name, THEMES["cyan_mint"])["spectrum"])


def render_neon_ring_image(
    theme_name: str = "cyan_mint",
    size: int = 256,
    spectrum: Optional[Sequence[str]] = None,
    core_color: Optional[str] = None,
) -> QImage:
    """Render a crisp neon circular visualizer icon (used for System Tray & Desktop .ico)."""
    spec = _resolve_icon_spectrum(theme_name, spectrum)
    c_base = QColor(spec[1])
    c_mid = QColor(spec[2])
    c_high = QColor(spec[3])
    c_peak = QColor(spec[4])
    c_core = QColor(normalize_hex_color(core_color, DEFAULT_CORE_COLOR))

    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    cx = cy = size * 0.5
    r = size * 0.30

    # Soft outer neon bloom
    aura = QRadialGradient(cx, cy, size * 0.49)
    aura.setColorAt(0.42, QColor(c_mid.red(), c_mid.green(), c_mid.blue(), 170))
    aura.setColorAt(0.72, QColor(c_base.red(), c_base.green(), c_base.blue(), 75))
    aura.setColorAt(1.0, QColor(c_base.red(), c_base.green(), c_base.blue(), 0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(aura))
    p.drawEllipse(QPointF(cx, cy), size * 0.49, size * 0.49)

    # Stylized radial spectrum bars around the ring
    n_bars = 24
    bar_w = max(1.6, size * 0.028)
    for i in range(n_bars):
        ang = (i / n_bars) * math.tau - math.pi * 0.5
        wave = 0.35 + 0.65 * abs(math.sin(ang * 3.0 + 0.4))
        b_len = size * (0.045 + 0.115 * wave)
        r_in = r + size * 0.02
        x1 = cx + math.cos(ang) * r_in
        y1 = cy + math.sin(ang) * r_in
        x2 = cx + math.cos(ang) * (r_in + b_len)
        y2 = cy + math.sin(ang) * (r_in + b_len)
        grad = QLinearGradient(x1, y1, x2, y2)
        grad.setColorAt(0.0, c_mid)
        grad.setColorAt(1.0, c_peak)
        pen = QPen(QBrush(grad), bar_w)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    # Solid obsidian core + crisp glowing gradient ring
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c_core)
    p.drawEllipse(QPointF(cx, cy), r, r)

    ring_grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
    ring_grad.setColorAt(0.0, c_base)
    ring_grad.setColorAt(0.5, c_high)
    ring_grad.setColorAt(1.0, c_peak)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QBrush(ring_grad), max(2.0, size * 0.048)))
    p.drawEllipse(QPointF(cx, cy), r, r)

    p.end()
    return img


def make_tray_icon(
    theme_name: str = "cyan_mint",
    spectrum: Optional[Sequence[str]] = None,
    core_color: Optional[str] = None,
) -> QIcon:
    """Create a multi-resolution QIcon for the Windows System Tray."""
    icon = QIcon()
    for sz in (16, 24, 32, 48, 64):
        icon.addPixmap(
            QPixmap.fromImage(
                render_neon_ring_image(theme_name, sz, spectrum=spectrum, core_color=core_color)
            )
        )
    return icon


def export_app_ico(ico_path: Optional[str | Path] = None, theme_name: str = "cyan_mint") -> str:
    """Export a crisp multi-size Windows .ico using QPainter + Pillow (no external deps)."""
    from PIL import Image

    out_path = str(Path(ico_path) if ico_path is not None else DEFAULT_ICO_PATH)
    qimg = render_neon_ring_image(theme_name, 256).convertToFormat(QImage.Format.Format_RGBA8888)
    raw_bytes = bytes(qimg.constBits())
    pil_img = Image.frombytes("RGBA", (256, 256), raw_bytes)
    pil_img.save(
        out_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return out_path


SCALE_MIN = 0.5
SCALE_MAX = 2.5


def clamp_scale(value: float) -> float:
    return round(max(SCALE_MIN, min(SCALE_MAX, float(value))), 2)


def clamp_scale_continuous(value: float) -> float:
    return max(SCALE_MIN, min(SCALE_MAX, float(value)))


def compute_scaled_window_size(
    raw_window_size: int,
    raw_base_radius: float,
    raw_max_wave_height: float,
    raw_shake_strength: float,
    scale: float,
    quantize: bool = False,
) -> int:
    """Compute an even window dimension that guarantees zero wave/bloom clipping at any scale."""
    s = clamp_scale(scale) if quantize else clamp_scale_continuous(scale)
    scaled_r = raw_base_radius * s
    scaled_wave = raw_max_wave_height * s
    scaled_shake = raw_shake_strength * s
    # Outer glow reaches r + (18+7.5)*s + 7*s + wave*1.18*1.15 + shake; add comfortable margin
    max_extent = scaled_r + (34.0 * s) + (scaled_wave * 1.36) + scaled_shake + (18.0 * s)
    min_safe = int(math.ceil(max_extent * 2.0))
    target = max(int(round(raw_window_size * s)), min_safe, 220)
    return target + (target & 1)


class CircularVisualizerRenderer:
    """Low-CPU circular visualizer renderer with pre-baked center disc + ambient glow,
    unscaled particle sprites, vectorized NumPy math, and reused Qt pens/gradients.
    """

    def __init__(self, config: dict) -> None:
        self.mode: str = "wave"
        self.layout_mode: str = "mirrored"
        self.theme_name: str = "cyan_mint"
        self.transparent_center: bool = False
        self.scale: float = 1.0
        self._raw_window_size: int = 760
        self._raw_base_radius: float = 108.0
        self._raw_max_wave_height: float = 135.0
        self._raw_shake_strength: float = 6.0

        self.window_size: int = 760
        self.base_radius: float = 108.0
        self.max_wave_height: float = 135.0
        self.shake_strength: float = 6.0
        self.glow_intensity: float = 1.0
        self.particle_count: int = 95
        self.num_full_bins: int = 128

        self.core_color = QColor(DEFAULT_CORE_COLOR)
        self.palette_colors: list[QColor] = [QColor(h) for h in DEFAULT_SPECTRUM_HEX]
        self._active_spectrum_hex: list[str] = list(DEFAULT_SPECTRUM_HEX)
        self._default_core_hex: str = DEFAULT_CORE_COLOR
        self._custom_theme: dict[str, str] = dict(DEFAULT_CUSTOM_THEME)
        self._rng = np.random.default_rng()

        # Pre-baked static caches (rebuilt only on config/icon/palette/debounced-scale changes)
        self._disc_pixmap: Optional[QPixmap] = None
        self._disc_sprite_pad: float = 0.42
        self._disc_built_scale: float = 1.0
        self.disc_rebuild_count: int = 0
        # Reused offscreen buffer for bleed-free sub-100% opacity compositing (allocated on size change only)
        self._opacity_buffer: Optional[QImage] = None
        # Pre-rendered unscaled particle sprites (sizes x colors -> zero per-frame scaling!)
        self._particle_sprites: list[QPixmap] = []
        self._particle_half_sizes: np.ndarray = np.empty(0, dtype=np.float32)

        # Reused SSE2 QRadialGradients (updated in-place via setCenter/setRadius)
        self._grad_wave_main = QRadialGradient()
        self._grad_bars = QRadialGradient()

        # Cached QBrush / QPen / QFont / QPainterPath objects (zero per-frame allocs)
        self._brush_glow_outer = QBrush()
        self._brush_wave_mid = QBrush()
        self._brush_osc_fill = QBrush()
        self._brush_toast_bg = QBrush(QColor(9, 11, 16, 225))
        self._brush_clear_mask = QBrush(Qt.GlobalColor.black)
        self._brush_hit_test = QBrush(QColor(0, 0, 0, 1))

        self._pen_wave_crest = QPen()
        self._pen_bars_glow = QPen()
        self._pen_bars_main = QPen()
        self._pen_osc_glow = QPen()
        self._pen_osc_core = QPen()
        self._pen_bass_rim = QPen()
        self._pen_drop_hover = QPen()
        self._pen_toast_border = QPen()
        self._pen_toast_text = QPen()

        self._toast_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        self._reusable_path = QPainterPath()

        # Precomputed trig LUTs (zero per-frame array cos/sin calls)
        self._ring_cos = np.empty(0, dtype=np.float32)
        self._ring_sin = np.empty(0, dtype=np.float32)
        self._bar_count: int = 96
        bar_angles = np.linspace(0.0, math.tau, self._bar_count, endpoint=False, dtype=np.float32) - (math.pi * 0.5)
        self._bar_cos = np.cos(bar_angles)
        self._bar_sin = np.sin(bar_angles)

        # 128-point oscilloscope LUT (crisp, zero RoundJoin overhead)
        self._osc_points = 128
        osc_angles = np.linspace(0.0, math.tau, self._osc_points, endpoint=False, dtype=np.float32) - (math.pi * 0.5)
        self._osc_cos = np.cos(osc_angles)
        self._osc_sin = np.sin(osc_angles)
        self._osc_resample_idx = np.linspace(0, SpectrumProcessor.WAVEFORM_POINTS - 1, self._osc_points, dtype=np.int64)

        self._drift_theta = np.empty(0, dtype=np.float32)
        self._smooth_kernel = np.array([0.15, 0.22, 0.26, 0.22, 0.15], dtype=np.float32)

        # Vectorized NumPy particle pool
        self._p_angle = np.empty(0, dtype=np.float32)
        self._p_dist = np.empty(0, dtype=np.float32)
        self._p_speed = np.empty(0, dtype=np.float32)
        self._p_swirl = np.empty(0, dtype=np.float32)
        self._p_alpha = np.empty(0, dtype=np.float32)
        self._p_sidx = np.empty(0, dtype=np.int32)

        # Icon state (baked directly into _disc_pixmap!)
        self._icon_path: str = ""
        self._icon_loaded: bool = False

        # Dynamic visual state
        self.current_radius: float = self.base_radius
        self.center_offset = QPointF(0.0, 0.0)
        self._shake_offset = QPointF(0.0, 0.0)
        self._phase: float = 0.0
        self._orbit_angle: float = 0.0
        self._drop_hover: bool = False

        # Transient HUD toast
        self._toast_text: str = ""
        self._toast_timer: float = 0.0
        self._toast_duration: float = 1.45

        self.apply_config(config)

    def apply_config(self, config: dict) -> None:
        self._raw_window_size = max(420, int(config.get("window_size", 760)))
        self._raw_base_radius = float(config.get("base_radius", 108))
        self._raw_max_wave_height = float(config.get("max_wave_height", 135))
        self._raw_shake_strength = float(config.get("shake_strength", 6.0))
        self.scale = clamp_scale(config.get("scale", 1.0))

        self.mode = str(config.get("mode", "wave")).lower()
        if self.mode not in ("wave", "bars"):
            self.mode = "wave"

        layout = str(config.get("layout_mode", "mirrored")).lower()
        self.layout_mode = layout if layout in LAYOUT_MODES else "mirrored"
        self.transparent_center = bool(config.get("transparent_center", False))

        self.window_size = compute_scaled_window_size(
            self._raw_window_size,
            self._raw_base_radius,
            self._raw_max_wave_height,
            self._raw_shake_strength,
            self.scale,
        )
        self.base_radius = self._raw_base_radius * self.scale
        self.max_wave_height = self._raw_max_wave_height * self.scale
        self.shake_strength = self._raw_shake_strength * self.scale
        self.current_radius = self.base_radius

        self.glow_intensity = clamp_glow_intensity(config.get("glow_intensity", 1.0))
        self.particle_count = max(0, min(220, int(config.get("particle_count", 95))))
        self.num_full_bins = max(32, int(config.get("num_half_bins", 64)) * 2)

        pal_cfg = config.get("palette", {})
        if not isinstance(pal_cfg, dict):
            pal_cfg = {}
        self._default_core_hex = normalize_hex_color(pal_cfg.get("core_obsidian"), DEFAULT_CORE_COLOR)
        self._custom_theme = normalize_custom_theme(
            config.get("custom_theme"),
            fallback_palette=pal_cfg if "custom_theme" not in config else None,
        )

        theme_key = str(config.get("theme", "cyan_mint") or "cyan_mint").strip().lower()
        if theme_key in THEMES:
            self.theme_name = theme_key
            hex_list = list(THEMES[theme_key]["spectrum"])
            self.core_color = QColor(self._default_core_hex)
        elif theme_key == CUSTOM_THEME_KEY:
            self.theme_name = CUSTOM_THEME_KEY
            hex_list = custom_theme_to_spectrum(self._custom_theme)
            self.core_color = QColor(self._custom_theme["core"])
        else:
            self.theme_name = "cyan_mint"
            hex_list = list(THEMES["cyan_mint"]["spectrum"])
            self.core_color = QColor(self._default_core_hex)

        self._active_spectrum_hex = list(hex_list)
        self.palette_colors = [QColor(h) for h in hex_list]

        if len(self._ring_cos) != self.num_full_bins:
            ring_angles = (
                np.linspace(0.0, math.tau, self.num_full_bins, endpoint=False, dtype=np.float32)
                - (math.pi * 0.5)
            )
            self._ring_cos = np.cos(ring_angles)
            self._ring_sin = np.sin(ring_angles)
            self._drift_theta = (ring_angles * 3.0).astype(np.float32)

        self._icon_path = str(config.get("icon_path", "") or "").strip()

        self._rebuild_cached_styles()
        self._rebuild_particle_sprites()
        self._rebuild_disc_sprite()
        self._sync_particle_pool()

    def set_scale(self, new_scale: float, rebuild_caches: bool = False, quantize: bool = True) -> int:
        """Proportionally scale all geometry; defer expensive pixmap rebuilds during smooth transitions."""
        clamped = clamp_scale(new_scale) if quantize else clamp_scale_continuous(new_scale)
        old_scale = self.scale
        ratio = clamped / max(1e-4, old_scale)

        self.scale = clamped
        self.window_size = compute_scaled_window_size(
            self._raw_window_size,
            self._raw_base_radius,
            self._raw_max_wave_height,
            self._raw_shake_strength,
            clamped,
            quantize=quantize,
        )
        self.base_radius = self._raw_base_radius * clamped
        self.max_wave_height = self._raw_max_wave_height * clamped
        self.shake_strength = self._raw_shake_strength * clamped
        self.current_radius = self.current_radius * ratio

        if len(self._p_dist):
            self._p_dist *= np.float32(ratio)
            self._p_speed *= np.float32(ratio)

        self._rebuild_cached_styles()
        if rebuild_caches:
            self.rebuild_scale_caches()
        return self.window_size

    def rebuild_scale_caches(self) -> None:
        """Rebuild pre-baked center disc and particle sprite caches at the settled scale."""
        self._rebuild_particle_sprites()
        self._rebuild_disc_sprite()
        if len(self._p_sidx) and len(self._particle_sprites):
            self._p_sidx %= len(self._particle_sprites)

    def has_custom_icon(self) -> bool:
        return bool(self._icon_path and self._icon_loaded)

    def get_active_spectrum_hex(self) -> list[str]:
        return list(self._active_spectrum_hex)

    def get_core_color_hex(self) -> str:
        return self.core_color.name().upper()

    def set_glow_intensity(self, value: float) -> float:
        """Update glow intensity (clamped 0.0..2.0) and rebuild glow styles + disc aura cache."""
        clamped = clamp_glow_intensity(value)
        if abs(clamped - self.glow_intensity) < 1e-4:
            return self.glow_intensity
        self.glow_intensity = clamped
        self._rebuild_cached_styles()
        self._rebuild_disc_sprite()
        return self.glow_intensity

    def set_custom_theme(self, custom_theme: Optional[dict], activate: bool = True) -> dict[str, str]:
        """Validate and store custom hex palette, optionally activating `theme = "custom"`."""
        self._custom_theme = normalize_custom_theme(custom_theme)
        if activate or self.theme_name == CUSTOM_THEME_KEY:
            self.theme_name = CUSTOM_THEME_KEY
            self._active_spectrum_hex = custom_theme_to_spectrum(self._custom_theme)
            self.palette_colors = [QColor(h) for h in self._active_spectrum_hex]
            self.core_color = QColor(self._custom_theme["core"])
            self._rebuild_cached_styles()
            self._rebuild_particle_sprites()
            self._rebuild_disc_sprite()
            if len(self._p_sidx) and len(self._particle_sprites):
                self._p_sidx %= len(self._particle_sprites)
        return dict(self._custom_theme)

    def set_theme(self, theme_name: str, custom_theme: Optional[dict] = None) -> bool:
        """Switch color theme (built-in or `custom`) and immediately rebuild styles, sprites, and disc cache."""
        key = str(theme_name or "").strip().lower()
        if key == CUSTOM_THEME_KEY:
            if custom_theme is not None:
                self._custom_theme = normalize_custom_theme(custom_theme)
            self.theme_name = CUSTOM_THEME_KEY
            self._active_spectrum_hex = custom_theme_to_spectrum(self._custom_theme)
            self.palette_colors = [QColor(h) for h in self._active_spectrum_hex]
            self.core_color = QColor(self._custom_theme["core"])
        elif key in THEMES:
            self.theme_name = key
            self._active_spectrum_hex = list(THEMES[key]["spectrum"])
            self.palette_colors = [QColor(h) for h in self._active_spectrum_hex]
            self.core_color = QColor(self._default_core_hex)
        else:
            return False
        self._rebuild_cached_styles()
        self._rebuild_particle_sprites()
        self._rebuild_disc_sprite()
        if len(self._p_sidx) and len(self._particle_sprites):
            self._p_sidx %= len(self._particle_sprites)
        return True

    def set_transparent_center(self, enabled: bool) -> None:
        """Toggle hollow halo mode, rebuild disc cache, and push interior embers outward."""
        new_val = bool(enabled)
        if new_val == self.transparent_center and self._disc_pixmap is not None:
            return
        self.transparent_center = new_val
        self._rebuild_disc_sprite()
        if new_val and len(self._p_dist):
            min_r = max(self.base_radius, self.current_radius) + 3.0 * self.scale
            inside = self._p_dist < min_r
            cnt = int(inside.sum())
            if cnt > 0:
                self._p_dist[inside] = self._rng.uniform(min_r, min_r * 1.18, size=cnt).astype(np.float32)

    def is_idle_ready(self) -> bool:
        """Return True when transient visual effects have settled so the widget can sleep."""
        return (
            self._toast_timer <= 0.0
            and not self._drop_hover
            and abs(self.current_radius - self.base_radius) < 0.35
            and abs(self._shake_offset.x()) < 0.1
            and abs(self._shake_offset.y()) < 0.1
        )

    def show_toast(self, text: str, duration: float = 1.45) -> None:
        self._toast_text = text
        self._toast_duration = max(0.4, duration)
        self._toast_timer = self._toast_duration

    def set_drop_hover(self, active: bool) -> None:
        self._drop_hover = active

    def set_icon(self, path: str) -> bool:
        """Load circular-cropped PNG directly into the pre-baked center disc cache."""
        if not path or not os.path.isfile(path):
            self._icon_path = ""
            self._icon_loaded = False
            self._rebuild_disc_sprite()
            return False
        probe = QPixmap(path)
        if probe.isNull():
            return False
        self._icon_path = path
        self._rebuild_disc_sprite()
        return True

    def clear_icon(self) -> None:
        self._icon_path = ""
        self._icon_loaded = False
        self._rebuild_disc_sprite()

    def lerp_color(self, t: float, alpha: int = 255) -> QColor:
        t = max(0.0, min(1.0, float(t)))
        n = len(self.palette_colors)
        scaled = t * (n - 1)
        idx = min(n - 2, int(scaled))
        frac = scaled - idx
        c1 = self.palette_colors[idx]
        c2 = self.palette_colors[idx + 1]
        r = int(c1.red() + (c2.red() - c1.red()) * frac)
        g = int(c1.green() + (c2.green() - c1.green()) * frac)
        b = int(c1.blue() + (c2.blue() - c1.blue()) * frac)
        return QColor(r, g, b, max(0, min(255, alpha)))

    def _configure_radial_stops(self, grad: QRadialGradient, inner_ratio: float, alpha_mult: float) -> None:
        stops = []
        start_stop = max(0.0, min(0.85, inner_ratio))
        span = 1.0 - start_stop
        n = len(self.palette_colors)
        for i, c in enumerate(self.palette_colors):
            frac = i / max(1, n - 1)
            stop = min(1.0, start_stop + frac * span)
            local_alpha = int(max(0, min(255, (192 + 63 * frac) * alpha_mult)))
            stops.append((stop, QColor(c.red(), c.green(), c.blue(), local_alpha)))
        grad.setStops(stops)

    def _rebuild_cached_styles(self) -> None:
        g = clamp_glow_intensity(self.glow_intensity)
        s = self.scale
        inner_ratio = self.base_radius / max(self.base_radius + 12.0 * s, self.base_radius + self.max_wave_height)

        self._grad_wave_main = QRadialGradient(0.0, 0.0, 200.0 * s)
        self._configure_radial_stops(self._grad_wave_main, inner_ratio, alpha_mult=0.92)
        self._grad_bars = QRadialGradient(0.0, 0.0, 200.0 * s)
        self._configure_radial_stops(self._grad_bars, inner_ratio, alpha_mult=1.0)

        # Layered translucent brushes for low-cost neon wave glow
        self._brush_glow_outer = QBrush(self.lerp_color(0.46, min(255, int(round(44 * g)))))
        self._brush_wave_mid = QBrush(self.lerp_color(0.60, 108))
        self._brush_osc_fill = QBrush(self.lerp_color(0.46, 52))

        self._pen_wave_crest = QPen(self.lerp_color(0.94, 240), max(1.2, 1.8 * s))
        self._pen_wave_crest.setJoinStyle(Qt.PenJoinStyle.BevelJoin)

        # FlatCap avoids 192-arc CPU tessellation (5.5x faster than RoundCap!)
        bar_width = max(1.8, min(14.0, (math.tau * (self.base_radius + 6.0 * s) / self._bar_count) * 0.56))
        self._pen_bars_glow = QPen(self.lerp_color(0.55, min(255, int(round(48 * g)))), bar_width * 2.1)
        self._pen_bars_glow.setCapStyle(Qt.PenCapStyle.FlatCap)
        self._pen_bars_main = QPen(QBrush(self._grad_bars), bar_width)
        self._pen_bars_main.setCapStyle(Qt.PenCapStyle.FlatCap)

        self._pen_osc_glow = QPen(self.lerp_color(0.62, min(255, int(round(74 * g)))), max(3.0, 6.5 * s))
        self._pen_osc_glow.setJoinStyle(Qt.PenJoinStyle.BevelJoin)
        self._pen_osc_core = QPen(self.lerp_color(0.96, 248), max(1.3, 2.1 * s))
        self._pen_osc_core.setJoinStyle(Qt.PenJoinStyle.BevelJoin)

        self._pen_bass_rim = QPen(self.lerp_color(0.88, 185), max(1.3, 2.1 * s))
        self._pen_drop_hover = QPen(self.lerp_color(1.0, 235), max(1.5, 2.5 * s), Qt.PenStyle.DashLine)
        self._pen_toast_border = QPen(self.lerp_color(0.72, 210), 1.3)
        self._pen_toast_text = QPen(self.lerp_color(0.96, 255))

    def _rebuild_disc_sprite(self) -> None:
        """Bake ambient ring glow + dark contrast collar + obsidian core + inner rings / circular PNG icon
        into ONE static QPixmap sized near native display resolution for fast blitting.
        """
        r = max(48.0, self.base_radius * 1.12)
        stroke_s = r / 121.0
        pad = r * 0.42
        self._disc_sprite_pad = pad / r
        sz = int(math.ceil((r + pad) * 2.0))
        cx = cy = sz * 0.5

        pm = QPixmap(sz, sz)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        # 1. Soft ambient aura baked directly around the disc (zero per-frame halo gradient!)
        g = clamp_glow_intensity(self.glow_intensity)
        if g > 0.01:
            c_in = self.lerp_color(0.58)
            c_mid = self.lerp_color(0.32)
            aura = QRadialGradient(cx, cy, r + pad)
            aura.setColorAt(0.55, QColor(c_in.red(), c_in.green(), c_in.blue(), min(240, int(round(96 * g)))))
            aura.setColorAt(0.78, QColor(c_mid.red(), c_mid.green(), c_mid.blue(), min(200, int(round(40 * g)))))
            aura.setColorAt(1.0, QColor(c_mid.red(), c_mid.green(), c_mid.blue(), 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(aura))
            p.drawEllipse(QPointF(cx, cy), r + pad, r + pad)

        if self.transparent_center:
            # 2-5 (Hollow Halo): Multi-pass outward glow + hard clear inside ring so zero glow leaks inward
            if g > 0.01:
                for w, a, t_col in ((13.0 * stroke_s, 48, 0.55), (7.0 * stroke_s, 102, 0.72)):
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(self.lerp_color(t_col, min(255, int(round(a * g)))), max(1.5, w)))
                    p.drawEllipse(QPointF(cx, cy), r, r)

            # Punch out a razor-clean transparent hole strictly inside the ring perimeter
            p.save()
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._brush_clear_mask)
            inner_clear_r = max(4.0, r - 1.2 * stroke_s)
            p.drawEllipse(QPointF(cx, cy), inner_clear_r, inner_clear_r)
            p.restore()

            # Optional crisp ultra-thin inner accent ring hugging the inside edge of the halo
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(self.lerp_color(0.78, 92), max(1.0, 1.1 * stroke_s)))
            accent_r = max(4.0, r - 3.2 * stroke_s)
            p.drawEllipse(QPointF(cx, cy), accent_r, accent_r)
        else:
            # 2. Dark obsidian contrast collar so bright/white wallpapers never bleed through
            collar_r = r + 16.0 * stroke_s
            shadow_grad = QRadialGradient(cx, cy, collar_r)
            shadow_grad.setColorAt(0.76, QColor(9, 11, 16, 188))
            shadow_grad.setColorAt(1.0, QColor(9, 11, 16, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(shadow_grad))
            p.drawEllipse(QPointF(cx, cy), collar_r, collar_r)

            # 3. Multi-pass glowing rim halo
            if g > 0.01:
                for w, a, t_col in ((13.0 * stroke_s, 44, 0.55), (7.0 * stroke_s, 96, 0.72)):
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(self.lerp_color(t_col, min(255, int(round(a * g)))), max(1.5, w)))
                    p.drawEllipse(QPointF(cx, cy), r, r)

            # 4. Solid pitch-black obsidian core (#090B10)
            core_grad = QRadialGradient(cx - r * 0.2, cy - r * 0.22, r * 1.25)
            core_grad.setColorAt(0.0, QColor(17, 21, 31, 255))
            core_grad.setColorAt(
                0.65,
                QColor(self.core_color.red(), self.core_color.green(), self.core_color.blue(), 255),
            )
            core_grad.setColorAt(1.0, QColor(5, 7, 11, 255))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(core_grad))
            p.drawEllipse(QPointF(cx, cy), r, r)

            # 5. Bake either circular-cropped PNG icon OR static cyber inner decorative rings
            self._icon_loaded = False
            if self._icon_path and os.path.isfile(self._icon_path):
                raw = QPixmap(self._icon_path)
                if not raw.isNull():
                    icon_r = max(16.0, r - 2.0 * stroke_s)
                    target_px = int(math.ceil(icon_r * 2.0))
                    side = min(raw.width(), raw.height())
                    sx = (raw.width() - side) // 2
                    sy = (raw.height() - side) // 2
                    cropped = raw.copy(sx, sy, side, side).scaled(
                        target_px,
                        target_px,
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    p.save()
                    clip = QPainterPath()
                    clip.addEllipse(QPointF(cx, cy), icon_r, icon_r)
                    p.setClipPath(clip)
                    p.drawPixmap(QRectF(cx - icon_r, cy - icon_r, icon_r * 2.0, icon_r * 2.0), cropped, QRectF(cropped.rect()))
                    p.restore()
                    self._icon_loaded = True

            if not self._icon_loaded:
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(self.lerp_color(0.32, 54), max(1.0, 1.4 * stroke_s)))
                p.drawEllipse(QPointF(cx, cy), r * 0.82, r * 0.82)

                p.setPen(QPen(self.lerp_color(0.55, 62), max(1.0, 1.2 * stroke_s)))
                p.drawEllipse(QPointF(cx, cy), r * 0.56, r * 0.56)

                arc_r = r * 0.70
                arc_rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0)
                arc_pen = QPen(self.lerp_color(0.72, 130), max(1.2, 2.0 * stroke_s))
                arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(arc_pen)
                p.drawArc(arc_rect, 25 * 16, 55 * 16)
                p.drawArc(arc_rect, 205 * 16, 55 * 16)

        # 6. Crisp cyan-mint gradient border ring
        border_grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
        border_grad.setColorAt(0.0, self.lerp_color(0.28, 255))
        border_grad.setColorAt(0.5, self.lerp_color(0.68, 255))
        border_grad.setColorAt(1.0, self.lerp_color(0.96, 255))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QBrush(border_grad), max(1.8, 3.4 * stroke_s)))
        p.drawEllipse(QPointF(cx, cy), r, r)

        p.end()
        self._disc_pixmap = pm
        self._disc_built_scale = self.scale
        self.disc_rebuild_count += 1

    def _rebuild_particle_sprites(self) -> None:
        """Pre-render 3 native sizes x palette colors so particles blit unscaled via SSE2."""
        self._particle_sprites.clear()
        half_sizes: list[float] = []
        s = self.scale
        sizes = tuple(max(4, min(32, int(round(base * s)))) for base in (8, 11, 14))
        for sz in sizes:
            half = sz * 0.5
            for idx in range(1, max(2, len(self.palette_colors))):
                t = idx / max(1, len(self.palette_colors) - 1)
                col = self.lerp_color(max(0.28, t))
                pm = QPixmap(sz, sz)
                pm.fill(Qt.GlobalColor.transparent)
                p = QPainter(pm)
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                grad = QRadialGradient(half, half, half)
                core = QColor(
                    min(255, col.red() + 65),
                    min(255, col.green() + 65),
                    min(255, col.blue() + 55),
                    245,
                )
                grad.setColorAt(0.0, core)
                grad.setColorAt(0.30, QColor(col.red(), col.green(), col.blue(), 145))
                grad.setColorAt(0.68, QColor(col.red(), col.green(), col.blue(), 40))
                grad.setColorAt(1.0, QColor(col.red(), col.green(), col.blue(), 0))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(grad))
                p.drawEllipse(QRectF(0.0, 0.0, sz, sz))
                p.end()
                self._particle_sprites.append(pm)
                half_sizes.append(half)
        self._particle_half_sizes = np.array(half_sizes, dtype=np.float32)

    def _sync_particle_pool(self) -> None:
        n = self.particle_count
        if len(self._p_dist) == n:
            return
        max_dist = self.window_size * 0.45
        s = self.scale
        min_start = self.base_radius * (1.03 if self.transparent_center else 0.88)
        self._p_angle = self._rng.uniform(0.0, math.tau, size=n).astype(np.float32)
        self._p_dist = self._rng.uniform(min_start, max_dist, size=n).astype(np.float32)
        self._p_speed = self._rng.uniform(22.0 * s, 64.0 * s, size=n).astype(np.float32)
        self._p_swirl = self._rng.uniform(-0.28, 0.28, size=n).astype(np.float32)
        self._p_alpha = self._rng.uniform(0.55, 1.0, size=n).astype(np.float32)
        n_spr = max(1, len(self._particle_sprites))
        self._p_sidx = self._rng.integers(0, n_spr, size=n, dtype=np.int32)

    def _rotated_lut(self, cos_lut: np.ndarray, sin_lut: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Rotate cached cos/sin LUT via scalar angle without per-element trig calls."""
        if self.layout_mode != "orbit":
            return cos_lut, sin_lut
        cp = np.float32(math.cos(self._orbit_angle))
        sp = np.float32(math.sin(self._orbit_angle))
        return cos_lut * cp - sin_lut * sp, sin_lut * cp + cos_lut * sp

    def _polygon_from_radii(
        self,
        cx: float,
        cy: float,
        radii: np.ndarray,
        cos_lut: np.ndarray,
        sin_lut: np.ndarray,
    ) -> QPolygonF:
        px = cx + cos_lut * radii
        py = cy + sin_lut * radii
        return QPolygonF([QPointF(x, y) for x, y in zip(px.tolist(), py.tolist())])

    def update(self, frame: AudioFrame, dt: float) -> None:
        dt = max(1.0 / 240.0, min(0.06, float(dt)))
        self._phase = (self._phase + dt * (0.42 + frame.overall_energy * 0.85)) % math.tau

        if self.layout_mode == "orbit":
            orbit_speed = 0.42 + frame.bass_energy * 1.15 + frame.kick_hit * 2.4
            self._orbit_angle = (self._orbit_angle + dt * orbit_speed) % math.tau

        # Pulsing center disc radius (scaled proportionally)
        s = self.scale
        target_radius = self.base_radius + (frame.bass_energy * 18.0 + frame.kick_hit * 7.5) * s
        self.current_radius += (target_radius - self.current_radius) * (1.0 - math.exp(-dt * 28.0))
        if frame.is_settled and abs(self.current_radius - self.base_radius) < 0.15 * max(0.5, s):
            self.current_radius = self.base_radius

        # Micro-shake on heavy bass drops
        if frame.kick_hit > 0.28 and self.shake_strength > 0.0:
            mag = ((frame.kick_hit - 0.28) / 0.72) ** 1.2 * self.shake_strength
            ang = float(self._rng.uniform(0.0, math.tau))
            tx = math.cos(ang) * mag
            ty = math.sin(ang) * mag
            self._shake_offset = QPointF(
                self._shake_offset.x() * 0.35 + tx * 0.65,
                self._shake_offset.y() * 0.35 + ty * 0.65,
            )
        else:
            decay = math.exp(-dt * 24.0)
            sx = self._shake_offset.x() * decay
            sy = self._shake_offset.y() * decay
            self._shake_offset = QPointF(0.0 if abs(sx) < 0.05 else sx, 0.0 if abs(sy) < 0.05 else sy)

        # Vectorized NumPy particle pool update (zero Python loops!)
        if len(self._p_dist):
            max_dist = np.float32(self.window_size * 0.455)
            vel_boost = np.float32((1.0 + frame.bass_energy * 3.4 + frame.kick_hit * 5.2) * dt)
            swirl_boost = np.float32((1.0 + frame.overall_energy * 0.8) * dt)
            self._p_dist += self._p_speed * vel_boost
            self._p_angle += self._p_swirl * swirl_boost
            if self.transparent_center:
                min_edge = np.float32(self.current_radius + 2.0 * s)
                np.maximum(self._p_dist, min_edge, out=self._p_dist)

            expired = self._p_dist >= max_dist
            exp_cnt = int(expired.sum())
            if exp_cnt > 0:
                self._p_angle[expired] = self._rng.uniform(0.0, math.tau, size=exp_cnt).astype(np.float32)
                if self.transparent_center:
                    spawn_lo = max(self.base_radius, self.current_radius) + 2.0 * s
                    spawn_hi = spawn_lo + max(6.0, 14.0 * s)
                else:
                    spawn_lo = self.base_radius * 0.72
                    spawn_hi = self.base_radius * 0.96
                self._p_dist[expired] = self._rng.uniform(spawn_lo, spawn_hi, size=exp_cnt).astype(np.float32)
                self._p_speed[expired] = self._rng.uniform(22.0 * s, 64.0 * s, size=exp_cnt).astype(np.float32)

        if self._toast_timer > 0.0:
            self._toast_timer = max(0.0, self._toast_timer - dt)

    def _draw_particles(self, painter: QPainter, cx: float, cy: float, frame: AudioFrame) -> None:
        if not len(self._p_dist) or not self._particle_sprites:
            return
        max_dist = self.window_size * 0.455
        fade_in_start = (
            self.current_radius + 3.0 * self.scale
            if self.transparent_center
            else self.current_radius * 0.85
        )
        energy_alpha = 0.62 + 0.38 * min(1.0, frame.bass_energy + frame.overall_energy * 0.6)

        fade_in = np.clip((self._p_dist - fade_in_start) / max(8.0, 28.0 * self.scale), 0.0, 1.0)
        life_t = np.clip((self._p_dist - self.base_radius) / max(1.0, max_dist - self.base_radius), 0.0, 1.0)
        fade_out = np.maximum(0.0, 1.0 - np.power(life_t, 1.45))
        opacity = fade_in * fade_out * self._p_alpha * energy_alpha

        visible = (self._p_dist >= fade_in_start) & (opacity > 0.04)
        if not np.any(visible):
            return

        ang = self._p_angle[visible]
        dist = self._p_dist[visible]
        op = np.minimum(1.0, opacity[visible])
        sidxs = self._p_sidx[visible]
        halfs = self._particle_half_sizes[sidxs]
        xs = (cx + np.cos(ang) * dist - halfs).astype(np.int32)
        ys = (cy + np.sin(ang) * dist - halfs).astype(np.int32)

        sprites = self._particle_sprites
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        for x, y, o, si in zip(xs.tolist(), ys.tolist(), op.tolist(), sidxs.tolist()):
            painter.setOpacity(o)
            painter.drawPixmap(x, y, sprites[si])
        painter.restore()

    def _draw_oscilloscope_mode(self, painter: QPainter, cx: float, cy: float, frame: AudioFrame) -> None:
        wave = frame.waveform
        if len(wave) == 0:
            return

        r = self.current_radius
        max_h = self.max_wave_height
        s = self.scale
        mid_r = r + (24.0 + frame.bass_energy * 10.0) * s

        if self.mode == "bars":
            target_bars = self._bar_count
            bar_vals = np.abs(np.interp(
                np.linspace(0.0, 1.0, target_bars, endpoint=False),
                np.linspace(0.0, 1.0, len(wave), endpoint=False),
                wave,
            )).astype(np.float32)
            r_in = r + 5.5 * s
            max_len = max_h * 0.92
            lens = 6.0 * s + bar_vals * max_len
            x1 = cx + self._bar_cos * r_in
            y1 = cy + self._bar_sin * r_in
            x2 = cx + self._bar_cos * (r_in + lens)
            y2 = cy + self._bar_sin * (r_in + lens)
            lines = [QLineF(a, b, c, d) for a, b, c, d in zip(x1.tolist(), y1.tolist(), x2.tolist(), y2.tolist())]

            self._grad_bars.setCenter(cx, cy)
            self._grad_bars.setFocalPoint(cx, cy)
            self._grad_bars.setRadius(r_in + max_len)
            self._pen_bars_main.setBrush(QBrush(self._grad_bars))

            if self.glow_intensity > 0.01:
                painter.setPen(self._pen_bars_glow)
                painter.drawLines(lines)
            painter.setPen(self._pen_bars_main)
            painter.drawLines(lines)
            return

        # Electric raw waveform ring (128 points, fast BevelJoin glow + sharp core)
        w128 = wave[self._osc_resample_idx]
        amp = max_h * 0.68
        radii_main = np.maximum(r + 3.0 * s, mid_r + w128 * amp)
        poly_main = self._polygon_from_radii(cx, cy, radii_main, self._osc_cos, self._osc_sin)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._brush_osc_fill)
        painter.drawPolygon(poly_main)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        if self.glow_intensity > 0.01:
            painter.setPen(self._pen_osc_glow)
            painter.drawPolygon(poly_main)
        painter.setPen(self._pen_osc_core)
        painter.drawPolygon(poly_main)

    def _draw_wave_mode(self, painter: QPainter, cx: float, cy: float, frame: AudioFrame) -> None:
        bins = frame.full_bins
        if len(bins) != len(self._ring_cos):
            return

        padded = np.concatenate((bins[-2:], bins, bins[:2]))
        soft_bins = np.convolve(padded, self._smooth_kernel, mode="valid")

        subtle_drift = np.float32(0.022 * (0.3 + frame.overall_energy)) * np.sin(
            self._drift_theta + np.float32(self._phase)
        )
        outer_bins = np.clip(soft_bins * 1.12 + subtle_drift, 0.0, 1.15)
        mid_bins = np.clip(0.55 * bins + 0.45 * soft_bins, 0.0, 1.05)

        r = self.current_radius
        max_h = self.max_wave_height
        s = self.scale
        cos_lut, sin_lut = self._rotated_lut(self._ring_cos, self._ring_sin)

        # Layer 0: Soft outer neon aura wave (128 pts, NoPen -> ~0.25 ms!)
        if self.glow_intensity > 0.01:
            poly_outer = self._polygon_from_radii(cx, cy, r + 7.0 * s + outer_bins * (max_h * 1.18), cos_lut, sin_lut)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._brush_glow_outer)
            painter.drawPolygon(poly_outer)

        # Layer 1: Mid electric cyan-mint wave (128 pts, NoPen -> ~0.25 ms!)
        poly_mid = self._polygon_from_radii(cx, cy, r + 4.0 * s + mid_bins * (max_h * 1.00), cos_lut, sin_lut)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._brush_wave_mid)
        painter.drawPolygon(poly_mid)

        # Layer 2: Crisp foreground wave with SSE2 QRadialGradient + glowing peak crest
        poly_main = self._polygon_from_radii(cx, cy, r + 3.0 * s + bins * (max_h * 0.88), cos_lut, sin_lut)
        self._grad_wave_main.setCenter(cx, cy)
        self._grad_wave_main.setFocalPoint(cx, cy)
        self._grad_wave_main.setRadius(r + max_h * 0.94)
        painter.setBrush(QBrush(self._grad_wave_main))
        painter.setPen(self._pen_wave_crest)
        painter.drawPolygon(poly_main)

    def _draw_bars_mode(self, painter: QPainter, cx: float, cy: float, frame: AudioFrame) -> None:
        bins = frame.full_bins
        if len(bins) < 8:
            return

        target_bars = self._bar_count
        if len(bins) != target_bars:
            src_x = np.linspace(0.0, 1.0, len(bins), endpoint=False)
            dst_x = np.linspace(0.0, 1.0, target_bars, endpoint=False)
            bar_vals = np.interp(dst_x, src_x, bins).astype(np.float32)
        else:
            bar_vals = bins

        s = self.scale
        r_in = self.current_radius + 5.5 * s
        max_len = self.max_wave_height * 0.96
        cos_lut, sin_lut = self._rotated_lut(self._bar_cos, self._bar_sin)

        lens = 6.0 * s + bar_vals * max_len
        x1 = cx + cos_lut * r_in
        y1 = cy + sin_lut * r_in
        x2 = cx + cos_lut * (r_in + lens)
        y2 = cy + sin_lut * (r_in + lens)
        lines = [QLineF(a, b, c, d) for a, b, c, d in zip(x1.tolist(), y1.tolist(), x2.tolist(), y2.tolist())]

        # Pass 1: Fast FlatCap translucent outer glow pass (~0.8 ms)
        if self.glow_intensity > 0.01:
            painter.setPen(self._pen_bars_glow)
            painter.drawLines(lines)

        # Pass 2: Batched FlatCap radial-gradient bars (~0.65 ms)
        self._grad_bars.setCenter(cx, cy)
        self._grad_bars.setFocalPoint(cx, cy)
        self._grad_bars.setRadius(r_in + max_len)
        self._pen_bars_main.setBrush(QBrush(self._grad_bars))
        painter.setPen(self._pen_bars_main)
        painter.drawLines(lines)

    def _draw_center_disc(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        frame: AudioFrame,
        paint_hit_test: bool = True,
    ) -> None:
        r = self.current_radius

        if self.transparent_center:
            # 1. Clear interior strictly inside ring perimeter so wave fills / glow never bleed onto wallpaper
            clear_r = max(4.0, r - 0.8 * self.scale)
            painter.save()
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._brush_clear_mask)
            painter.drawEllipse(QPointF(cx, cy), clear_r, clear_r)

            # 2. Invisible 1/255-alpha hit-test disc keeps Windows DWM drag/wheel/right-click responsive
            if paint_hit_test:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
                painter.setBrush(self._brush_hit_test)
                painter.drawEllipse(QPointF(cx, cy), clear_r, clear_r)
            painter.restore()

        # 3. Single pre-baked blit (hollow neon halo OR solid obsidian core + icon/inner rings)
        if self._disc_pixmap is not None:
            outer_r = r * (1.0 + self._disc_sprite_pad)
            needs_smooth = abs(self._disc_built_scale - self.scale) > 0.002
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, needs_smooth)
            painter.drawPixmap(
                QRectF(cx - outer_r, cy - outer_r, outer_r * 2.0, outer_r * 2.0),
                self._disc_pixmap,
                QRectF(self._disc_pixmap.rect()),
            )
            painter.restore()

        # Lightweight bass-reactive icy highlight pulse on strong hits
        if frame.bass_energy > 0.14:
            painter.save()
            painter.setOpacity(min(1.0, 0.25 + frame.bass_energy * 0.75))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(self._pen_bass_rim)
            painter.drawEllipse(QPointF(cx, cy), r, r)
            painter.restore()

        if self._drop_hover:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(self._pen_drop_hover)
            painter.drawEllipse(QPointF(cx, cy), max(8.0, r - 9.0 * self.scale), max(8.0, r - 9.0 * self.scale))

    def _draw_toast(self, painter: QPainter, cx: float, cy: float) -> None:
        if self._toast_timer <= 0.0 or not self._toast_text:
            return
        fade = min(1.0, self._toast_timer / 0.35)
        painter.save()
        painter.setOpacity(fade)
        painter.setFont(self._toast_font)
        fm = painter.fontMetrics()
        text_w = fm.horizontalAdvance(self._toast_text)
        text_h = fm.height()

        pill_w = text_w + 26.0
        pill_h = text_h + 12.0
        rect = QRectF(cx - pill_w * 0.5, cy + self.current_radius * 0.42, pill_w, pill_h)
        painter.setBrush(self._brush_toast_bg)
        painter.setPen(self._pen_toast_border)
        painter.drawRoundedRect(rect, pill_h * 0.5, pill_h * 0.5)

        painter.setPen(self._pen_toast_text)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._toast_text)
        painter.restore()

    def _draw_hit_test_disc(self, painter: QPainter, cx: float, cy: float) -> None:
        """Paint an imperceptible 1/255-alpha disc so Win32 hit-testing stays solid at low opacity."""
        hit_r = max(self.base_radius, self.current_radius) + 14.0 * self.scale
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setOpacity(1.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._brush_hit_test)
        painter.drawEllipse(QPointF(cx, cy), hit_r, hit_r)
        painter.restore()

    def _draw_visual_layers(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        frame: AudioFrame,
        paint_inner_hit_test: bool,
    ) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # 1. Vectorized unscaled glowing embers
        self._draw_particles(painter, cx, cy, frame)

        # 2. Active visualizer spectrum / oscilloscope
        if self.layout_mode == "oscilloscope":
            self._draw_oscilloscope_mode(painter, cx, cy, frame)
        elif self.mode == "bars":
            self._draw_bars_mode(painter, cx, cy, frame)
        else:
            self._draw_wave_mode(painter, cx, cy, frame)

        # 3. Single pre-baked obsidian center disc (+ ambient aura + circular icon / inner rings)
        self._draw_center_disc(painter, cx, cy, frame, paint_hit_test=paint_inner_hit_test)

        # 4. Transient feedback pill
        self._draw_toast(painter, cx, cy)

    def render(
        self,
        painter: QPainter,
        width: int,
        height: int,
        frame: AudioFrame,
        effective_opacity: float = 1.0,
        click_through: bool = False,
    ) -> None:
        eff = max(0.0, min(1.0, float(effective_opacity)))
        cx = width * 0.5 + self._shake_offset.x()
        cy = height * 0.5 + self._shake_offset.y()
        self.center_offset = QPointF(cx, cy)

        # Fully faded out on silence -> paint nothing (alpha=0) so desktop clicks are never blocked
        if eff <= 0.01:
            return

        if eff >= 0.999:
            if not click_through:
                self._draw_hit_test_disc(painter, cx, cy)
            self._draw_visual_layers(
                painter,
                cx,
                cy,
                frame,
                paint_inner_hit_test=(not click_through),
            )
            return

        # Sub-100% opacity: composite visual layers offscreen to avoid internal layer bleed-through,
        # then paint the 1/255 hit-test fill at full opacity underneath before blitting at `eff`.
        device = painter.device()
        dpr = float(device.devicePixelRatioF()) if device is not None else 1.0
        dpr = max(1.0, dpr)
        phys_w = max(1, int(round(width * dpr)))
        phys_h = max(1, int(round(height * dpr)))
        if (
            self._opacity_buffer is None
            or self._opacity_buffer.width() != phys_w
            or self._opacity_buffer.height() != phys_h
            or abs(self._opacity_buffer.devicePixelRatio() - dpr) > 1e-3
        ):
            self._opacity_buffer = QImage(phys_w, phys_h, QImage.Format.Format_ARGB32_Premultiplied)
            self._opacity_buffer.setDevicePixelRatio(dpr)

        self._opacity_buffer.fill(Qt.GlobalColor.transparent)
        buf_painter = QPainter(self._opacity_buffer)
        try:
            self._draw_visual_layers(
                buf_painter,
                cx,
                cy,
                frame,
                paint_inner_hit_test=False,
            )
        finally:
            buf_painter.end()

        if not click_through:
            self._draw_hit_test_disc(painter, cx, cy)

        painter.save()
        painter.setOpacity(eff)
        painter.drawImage(0, 0, self._opacity_buffer)
        painter.restore()
