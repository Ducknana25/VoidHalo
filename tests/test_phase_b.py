"""Unit and Qt integration tests for VoidHalo v1.1 Phase B features.

All tests run strictly against temporary config files and an in-memory registry backend
so neither the user's live `config.json` nor the real Windows HKCU registry is touched.
"""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional

import numpy as np
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

# Ensure repo root is importable regardless of working directory
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import audio  # noqa: E402
import main as vh_main  # noqa: E402
import os_integration as osi  # noqa: E402
import renderer as vh_renderer  # noqa: E402


class FakeRegistryBackend:
    """In-memory registry backend for isolated StartupManager testing (zero HKCU writes)."""

    def __init__(self, initial: Optional[dict[tuple[str, str], str]] = None) -> None:
        self.store: dict[tuple[str, str], str] = dict(initial or {})

    def read_value(self, subkey: str, name: str) -> Optional[str]:
        return self.store.get((subkey, name))

    def write_value(self, subkey: str, name: str, value: str) -> None:
        self.store[(subkey, name)] = value

    def delete_value(self, subkey: str, name: str) -> None:
        self.store.pop((subkey, name), None)


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)
    return app


class TestPhaseBConfigCompatibility(unittest.TestCase):
    def test_v1_0_and_phase_a_configs_fall_back_to_phase_b_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            phase_a_cfg = {
                "window_size": 760,
                "scale": 1.15,
                "fps": 60,
                "mode": "wave",
                "layout_mode": "mirrored",
                "theme": "sakura_neon",
                "click_through": False,
                "fullscreen_auto_hide": True,
                "start_with_windows": False,
                "glow_intensity": 1.2,
            }
            cfg_path.write_text(json.dumps(phase_a_cfg), encoding="utf-8")

            loaded = vh_main.load_config(cfg_path)
            self.assertEqual(loaded["theme"], "sakura_neon")
            self.assertAlmostEqual(loaded["scale"], 1.15, places=2)
            self.assertAlmostEqual(loaded["glow_intensity"], 1.2, places=2)
            # Phase B safe defaults
            self.assertEqual(loaded["opacity"], 1.0)
            self.assertFalse(loaded["fade_on_silence"])
            self.assertEqual(loaded["fade_delay_sec"], 2.5)
            self.assertEqual(loaded["fade_min_opacity"], 0.0)
            self.assertEqual(loaded["reactivity"], "balanced")
            self.assertEqual(loaded["custom_theme"], vh_renderer.DEFAULT_CUSTOM_THEME)

    def test_invalid_and_out_of_range_phase_b_values_clamp_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            bad_cfg = {
                "theme": "does_not_exist",
                "opacity": 0.01,
                "glow_intensity": 9.9,
                "fade_on_silence": None,
                "fade_delay_sec": -10.0,
                "fade_min_opacity": 0.95,
                "reactivity": "hyper_turbo",
                "custom_theme": "not-a-dict",
            }
            cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")

            loaded = vh_main.load_config(cfg_path)
            self.assertEqual(loaded["theme"], "cyan_mint")
            self.assertEqual(loaded["opacity"], vh_renderer.OPACITY_MIN)
            self.assertEqual(loaded["glow_intensity"], vh_renderer.GLOW_MAX)
            self.assertFalse(loaded["fade_on_silence"])
            self.assertEqual(loaded["fade_delay_sec"], 0.0)
            self.assertEqual(loaded["fade_min_opacity"], vh_main.FADE_MIN_OPACITY_MAX)
            self.assertEqual(loaded["reactivity"], "balanced")
            self.assertEqual(loaded["custom_theme"], vh_renderer.DEFAULT_CUSTOM_THEME)

            # Non-numeric / boolean / NaN inputs fall back cleanly
            self.assertEqual(vh_renderer.clamp_opacity("bad"), 1.0)
            self.assertEqual(vh_renderer.clamp_opacity(True), 1.0)
            self.assertEqual(vh_renderer.clamp_opacity(float("nan")), 1.0)
            self.assertEqual(vh_renderer.clamp_opacity(float("inf")), 1.0)
            self.assertEqual(vh_renderer.clamp_opacity(5.0), 1.0)
            self.assertEqual(vh_renderer.clamp_glow_intensity("bad"), 1.0)
            self.assertEqual(vh_renderer.clamp_glow_intensity(-5.0), 0.0)
            self.assertEqual(vh_renderer.clamp_glow_intensity(False), 1.0)

    def test_legacy_custom_theme_without_custom_theme_block_migrates_palette(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            legacy = {
                "theme": "custom",
                "palette": {
                    "core_obsidian": "#121212",
                    "spectrum": ["#101010", "#202020", "#303030", "#404040", "#505050"],
                },
            }
            cfg_path.write_text(json.dumps(legacy), encoding="utf-8")
            loaded = vh_main.load_config(cfg_path)
            self.assertEqual(loaded["theme"], "custom")
            self.assertEqual(loaded["custom_theme"]["base"], "#101010")
            self.assertEqual(loaded["custom_theme"]["primary"], "#202020")
            self.assertEqual(loaded["custom_theme"]["glow"], "#303030")
            self.assertEqual(loaded["custom_theme"]["secondary"], "#404040")
            self.assertEqual(loaded["custom_theme"]["accent"], "#505050")
            self.assertEqual(loaded["custom_theme"]["core"], "#121212")

    def test_config_example_json_contains_phase_b_defaults(self) -> None:
        example_path = REPO_ROOT / "config.example.json"
        example = json.loads(example_path.read_text(encoding="utf-8"))
        self.assertEqual(example["opacity"], 1.0)
        self.assertEqual(example["glow_intensity"], 1.0)
        self.assertFalse(example["fade_on_silence"])
        self.assertEqual(example["fade_delay_sec"], 2.5)
        self.assertEqual(example["fade_min_opacity"], 0.0)
        self.assertEqual(example["reactivity"], "balanced")
        self.assertIsInstance(example["custom_theme"], dict)
        for field in ("base", "primary", "glow", "secondary", "accent", "core"):
            self.assertIn(field, example["custom_theme"])


class TestSilenceFadeAndOpacityMath(unittest.TestCase):
    def test_fade_disabled_always_returns_full_and_settled(self) -> None:
        f, elapsed, settled = vh_main.step_silence_fade(
            fade_factor=0.3,
            silence_elapsed=10.0,
            dt=0.016,
            is_silent=True,
            enabled=False,
        )
        self.assertEqual(f, 1.0)
        self.assertEqual(elapsed, 0.0)
        self.assertTrue(settled)

    def test_fade_out_delay_curve_and_immediate_fade_in(self) -> None:
        factor = 1.0
        elapsed = 0.0
        # During 1.0s delay, factor remains 1.0 and settled=True (idle-sleep friendly)
        for _ in range(4):
            factor, elapsed, settled = vh_main.step_silence_fade(
                factor, elapsed, dt=0.2, is_silent=True, enabled=True, delay_sec=1.0, min_opacity=0.0
            )
            self.assertEqual(factor, 1.0)
            self.assertTrue(settled)

        # Crossing delay initiates smooth fade-out down to floor
        saw_intermediate = False
        for _ in range(240):
            factor, elapsed, settled = vh_main.step_silence_fade(
                factor, elapsed, dt=1.0 / 60.0, is_silent=True, enabled=True, delay_sec=1.0, min_opacity=0.0
            )
            if 0.05 < factor < 0.95:
                saw_intermediate = True
                self.assertFalse(settled)
            if settled and factor == 0.0:
                break
        self.assertTrue(saw_intermediate)
        self.assertEqual(factor, 0.0)
        self.assertTrue(settled)

        # Audio resumes -> rapidly fades back up to 1.0 and resets silence_elapsed
        saw_rise = False
        for _ in range(60):
            factor, elapsed, settled = vh_main.step_silence_fade(
                factor, elapsed, dt=1.0 / 60.0, is_silent=False, enabled=True, delay_sec=1.0, min_opacity=0.0
            )
            self.assertEqual(elapsed, 0.0)
            if 0.05 < factor < 0.95:
                saw_rise = True
                self.assertFalse(settled)
            if settled:
                break
        self.assertTrue(saw_rise)
        self.assertEqual(factor, 1.0)
        self.assertTrue(settled)

    def test_multiplicative_opacity_composition_respects_user_cap(self) -> None:
        self.assertAlmostEqual(vh_main.compute_effective_opacity(0.6, 1.0), 0.6, places=4)
        self.assertAlmostEqual(vh_main.compute_effective_opacity(0.6, 0.5), 0.3, places=4)
        self.assertAlmostEqual(vh_main.compute_effective_opacity(0.6, 0.0), 0.0, places=4)
        self.assertAlmostEqual(vh_main.compute_effective_opacity(0.6, 0.15), 0.09, places=4)
        # Clamps user opacity floor to 0.2
        self.assertAlmostEqual(vh_main.compute_effective_opacity(0.05, 1.0), 0.2, places=4)


class TestReactivityPresets(unittest.TestCase):
    def test_preset_normalization_and_parameter_ordering(self) -> None:
        self.assertEqual(audio.normalize_reactivity("SNAPPY"), "snappy")
        self.assertEqual(audio.normalize_reactivity(" Smooth "), "smooth")
        self.assertEqual(audio.normalize_reactivity("unknown"), "balanced")
        self.assertEqual(audio.normalize_reactivity(None), "balanced")

        p_snappy = audio.SpectrumProcessor(reactivity="snappy")
        p_balanced = audio.SpectrumProcessor(reactivity="balanced")
        p_smooth = audio.SpectrumProcessor(reactivity="smooth")

        self.assertGreater(p_snappy._attack_rate, p_balanced._attack_rate)
        self.assertGreater(p_balanced._attack_rate, p_smooth._attack_rate)

        self.assertGreater(p_snappy._decay_rate, p_balanced._decay_rate)
        self.assertGreater(p_balanced._decay_rate, p_smooth._decay_rate)

        self.assertGreater(p_snappy._bass_attack_rate, p_balanced._bass_attack_rate)
        self.assertGreater(p_balanced._bass_attack_rate, p_smooth._bass_attack_rate)

        self.assertGreater(p_snappy._ema_rate, p_balanced._ema_rate)
        self.assertGreater(p_balanced._ema_rate, p_smooth._ema_rate)

    def test_impulse_attack_and_decay_response_across_presets(self) -> None:
        t = np.arange(2048, dtype=np.float32) / 48000.0
        tone = (
            0.55 * np.sin(math.tau * 90.0 * t)
            + 0.35 * np.sin(math.tau * 880.0 * t)
            + 0.20 * np.sin(math.tau * 3200.0 * t)
        ).astype(np.float32)
        zeros = np.zeros(2048, dtype=np.float32)
        dt = 1.0 / 60.0

        rise_energy = {}
        decay_energy = {}
        for name in audio.REACTIVITY_ORDER:
            proc = audio.SpectrumProcessor(reactivity=name)
            # 2-frame attack burst
            frame = proc.process(tone, dt=dt, packet_stale=False)
            frame = proc.process(tone, dt=dt, packet_stale=False)
            self.assertTrue(np.all(np.isfinite(frame.full_bins)))
            rise_energy[name] = frame.overall_energy

            # Reach steady high state, then measure residual after 8 silent decay frames
            for _ in range(30):
                proc.process(tone, dt=dt, packet_stale=False)
            for _ in range(8):
                frame = proc.process(zeros, dt=dt, packet_stale=True)
            decay_energy[name] = frame.overall_energy

            # Confirm every preset settles cleanly to idle
            for _ in range(120):
                frame = proc.process(zeros, dt=dt, packet_stale=True)
                if frame.is_settled:
                    break
            self.assertTrue(frame.is_settled, f"Expected reactivity '{name}' to settle cleanly")

        # Snappy rises fastest on attack and drops fastest on release; Smooth holds longest tail
        self.assertGreater(rise_energy["snappy"], rise_energy["balanced"])
        self.assertGreater(rise_energy["balanced"], rise_energy["smooth"])
        self.assertLess(decay_energy["snappy"], decay_energy["balanced"])
        self.assertLess(decay_energy["balanced"], decay_energy["smooth"])


class TestCustomHexThemeValidationAndTrayIcon(unittest.TestCase):
    def test_hex_validation_and_per_field_fallback(self) -> None:
        self.assertEqual(vh_renderer.normalize_hex_color("#0f8", "#111111"), "#00FF88")
        self.assertEqual(vh_renderer.normalize_hex_color("  #aB12cD ", "#111111"), "#AB12CD")
        self.assertEqual(vh_renderer.normalize_hex_color("not-hex", "#123456"), "#123456")
        self.assertEqual(vh_renderer.normalize_hex_color("#12345", "#123456"), "#123456")
        self.assertEqual(vh_renderer.normalize_hex_color("#ZZZZZZ", "#123456"), "#123456")
        self.assertEqual(vh_renderer.normalize_hex_color(None, "#123456"), "#123456")
        self.assertEqual(vh_renderer.normalize_hex_color(123456, "#123456"), "#123456")

        partial = {
            "base": "#101020",
            "primary": "#ff00aa",
            "glow": "INVALID_HEX",
            "secondary": "#0f0",
            "accent": None,
            "core": "#050607",
        }
        norm = vh_renderer.normalize_custom_theme(partial)
        self.assertEqual(norm["base"], "#101020")
        self.assertEqual(norm["primary"], "#FF00AA")
        self.assertEqual(norm["glow"], vh_renderer.DEFAULT_CUSTOM_THEME["glow"])
        self.assertEqual(norm["secondary"], "#00FF00")
        self.assertEqual(norm["accent"], vh_renderer.DEFAULT_CUSTOM_THEME["accent"])
        self.assertEqual(norm["core"], "#050607")

    def test_tray_icon_pixels_reflect_custom_hex_palette(self) -> None:
        _ensure_qapp()
        green_spec = ["#003300", "#00CC00", "#00FF00", "#33FF33", "#AAFFAA"]
        red_spec = ["#330000", "#CC0000", "#FF0000", "#FF3333", "#FFAAAA"]

        img_green = vh_renderer.render_neon_ring_image("custom", size=48, spectrum=green_spec)
        img_red = vh_renderer.render_neon_ring_image("custom", size=48, spectrum=red_spec)

        def _channel_sums(img) -> tuple[int, int, int]:
            r_sum = g_sum = b_sum = 0
            for y in range(img.height()):
                for x in range(img.width()):
                    col = img.pixelColor(x, y)
                    if col.alpha() > 40:
                        r_sum += col.red()
                        g_sum += col.green()
                        b_sum += col.blue()
            return r_sum, g_sum, b_sum

        gr, gg, gb = _channel_sums(img_green)
        rr, rg, rb = _channel_sums(img_red)
        self.assertGreater(gg, gr * 2)
        self.assertGreater(gg, gb * 2)
        self.assertGreater(rr, rg * 2)
        self.assertGreater(rr, rb * 2)


class TestPhaseBWidgetIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_qapp()

    def _make_widget(
        self,
        cfg_data: dict,
        enable_tray: bool = True,
        silent_demo: bool = True,
    ) -> tuple[vh_main.DesktopVisualizerWidget, Path]:
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        cfg_path = Path(tmp_dir.name) / "config.json"
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")

        backend = FakeRegistryBackend()
        startup_mgr = osi.StartupManager(app_dir=REPO_ROOT, backend=backend)
        widget = vh_main.DesktopVisualizerWidget(
            config_path=cfg_path,
            demo_mode=not silent_demo,
            silent_demo=silent_demo,
            enable_tray=enable_tray,
            startup_manager=startup_mgr,
            enable_fullscreen_monitor=False,
        )
        self.addCleanup(widget.shutdown)
        self.addCleanup(widget.close)
        return widget, cfg_path

    def test_fade_on_silence_lifecycle_opacity_composition_and_fullscreen_harmony(self) -> None:
        w, cfg_path = self._make_widget(
            {
                "opacity": 0.7,
                "fade_on_silence": True,
                "fade_delay_sec": 0.4,
                "fade_min_opacity": 0.0,
                "fullscreen_auto_hide": True,
            },
            enable_tray=True,
            silent_demo=True,
        )
        w.show()
        self.app.processEvents()

        # Initial settled silent tick enters idle sleep during the 0.4s delay at full user opacity (0.7)
        # OS-level windowOpacity stays 1.0 so Win32 hit-testing never degrades at low visual opacity.
        self.assertAlmostEqual(w.windowOpacity(), 1.0, places=2)
        self.assertAlmostEqual(w._effective_opacity, 0.7, places=2)
        w._last_tick -= 1.0 / 60.0
        w._on_tick()
        self.assertTrue(w._sleeping)
        self.assertAlmostEqual(w._effective_opacity, 0.7, places=2)

        # Advance coarse idle ticks past 0.4s delay -> wakes and smoothly fades down to 0.0
        w._last_tick -= 0.25
        w._on_tick()
        self.assertTrue(w._sleeping)
        w._last_tick -= 0.25
        w._on_tick()
        self.assertFalse(w._sleeping, "Should wake from idle sleep once silence delay elapses")
        self.assertLess(w._effective_opacity, 0.7)

        # Run 60 FPS fade ticks until fully faded and re-entered idle sleep
        for _ in range(180):
            if w._sleeping:
                break
            w._last_tick -= 1.0 / 60.0
            w._on_tick()
        self.assertTrue(w._sleeping, "Must re-enter idle sleep once fade-out settles")
        self.assertAlmostEqual(w._fade_factor, 0.0, places=3)
        self.assertAlmostEqual(w._effective_opacity, 0.0, places=3)
        self.assertAlmostEqual(w.windowOpacity(), 1.0, places=2)

        # Fullscreen Auto-Hide enter + exit in silence must NOT fight fade-out or flash visible!
        w._detect_fullscreen_on_monitor = lambda: True  # type: ignore[method-assign]
        w._check_fullscreen_state()
        self.assertTrue(w._fullscreen_hidden)
        self.assertFalse(w.isVisible())

        w._detect_fullscreen_on_monitor = lambda: False  # type: ignore[method-assign]
        w._check_fullscreen_state()
        self.assertFalse(w._fullscreen_hidden)
        self.assertTrue(w.isVisible())
        self.assertAlmostEqual(w._fade_factor, 0.0, places=3)
        self.assertAlmostEqual(w._effective_opacity, 0.0, places=3)
        self.assertAlmostEqual(w.windowOpacity(), 1.0, places=2)
        # First tick after fullscreen exit in silence goes right back to idle sleep at 0.0 opacity
        w._last_tick -= 1.0 / 60.0
        w._on_tick()
        self.assertTrue(w._sleeping)
        self.assertAlmostEqual(w._effective_opacity, 0.0, places=3)

        # Audio resumes -> wakes and fades back up to user's 0.7 opacity cap (never 1.0!)
        w.audio._silent = False
        for _ in range(60):
            w._last_tick -= 1.0 / 60.0
            w._on_tick()
        self.assertFalse(w._sleeping)
        self.assertAlmostEqual(w._fade_factor, 1.0, places=2)
        self.assertAlmostEqual(w._effective_opacity, 0.7, places=2)
        self.assertAlmostEqual(w.windowOpacity(), 1.0, places=2)

        # Toggling fade_on_silence OFF while faded out restores full user opacity & persists
        w._fade_factor = 0.0
        w._apply_effective_opacity(force=True)
        w.toggle_fade_on_silence(False)
        self.assertFalse(w._fade_on_silence)
        self.assertAlmostEqual(w._effective_opacity, 0.7, places=2)
        self.assertAlmostEqual(w.windowOpacity(), 1.0, places=2)
        self.assertFalse(json.loads(cfg_path.read_text(encoding="utf-8"))["fade_on_silence"])

    def test_low_opacity_painter_hit_test_and_silence_fade_passthrough(self) -> None:
        w, _ = self._make_widget({"opacity": 0.2, "transparent_center": True}, enable_tray=False)
        w.show()
        self.app.processEvents()
        self.assertAlmostEqual(w.windowOpacity(), 1.0, places=2)

        sz = w.renderer.window_size
        cx = sz // 2
        cy = sz // 2
        frame = w._last_frame

        def _render_img(eff: float, click_through: bool, transparent_center: bool) -> QImage:
            w.renderer.set_transparent_center(transparent_center)
            img = QImage(sz, sz, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            p = QPainter(img)
            w.renderer.render(p, sz, sz, frame, effective_opacity=eff, click_through=click_through)
            p.end()
            return img

        # 1. At 20% and 40% opacity (not click_through), Hollow Halo interior retains alpha >= 1 for Win32 hit-test
        for low_op in (0.2, 0.4):
            img_hollow = _render_img(low_op, click_through=False, transparent_center=True)
            self.assertGreaterEqual(img_hollow.pixelColor(cx, cy).alpha(), 1)
            self.assertLessEqual(img_hollow.pixelColor(cx, cy).alpha(), 2)
            # Far corner outside halo stays completely click-transparent
            self.assertEqual(img_hollow.pixelColor(4, 4).alpha(), 0)

            # Solid core scales visual alpha down proportionally while remaining clickable
            img_solid = _render_img(low_op, click_through=False, transparent_center=False)
            solid_alpha = img_solid.pixelColor(cx, cy).alpha()
            self.assertGreaterEqual(solid_alpha, 40)
            self.assertLess(solid_alpha, 140)

        # 2. Fully faded out on silence (effective_opacity <= 0.01) paints zero hit-test fill
        img_faded = _render_img(0.0, click_through=False, transparent_center=False)
        self.assertEqual(img_faded.pixelColor(cx, cy).alpha(), 0)
        self.assertEqual(img_faded.pixelColor(cx + int(w.renderer.base_radius), cy).alpha(), 0)

        # 3. Ghost Mode (click_through=True) skips hit-test fill in Hollow Halo mode
        img_ghost = _render_img(0.4, click_through=True, transparent_center=True)
        self.assertEqual(img_ghost.pixelColor(cx, cy).alpha(), 0)

    def test_opacity_glow_and_reactivity_controls_persist_and_clamp(self) -> None:
        w, cfg_path = self._make_widget({"opacity": 1.0, "glow_intensity": 1.0, "reactivity": "balanced"})
        w.show()
        self.app.processEvents()

        # Opacity clamping & persistence (OS windowOpacity remains 1.0; effective opacity tracks user setting)
        w.set_opacity(0.05)
        self.assertAlmostEqual(w._user_opacity, 0.2, places=2)
        self.assertAlmostEqual(w._effective_opacity, 0.2, places=2)
        self.assertAlmostEqual(w.windowOpacity(), 1.0, places=2)
        w.set_opacity(0.6)
        self.assertAlmostEqual(w._user_opacity, 0.6, places=2)
        self.assertAlmostEqual(w._effective_opacity, 0.6, places=2)
        self.assertAlmostEqual(w.windowOpacity(), 1.0, places=2)

        # Glow intensity clamping, brush alpha updates & persistence
        w.set_glow_intensity(0.0)
        self.assertEqual(w.renderer.glow_intensity, 0.0)
        self.assertEqual(w.renderer._brush_glow_outer.color().alpha(), 0)
        w.set_glow_intensity(5.0)
        self.assertEqual(w.renderer.glow_intensity, 2.0)
        w.set_glow_intensity(1.6)
        self.assertAlmostEqual(w.renderer.glow_intensity, 1.6, places=2)
        self.assertGreater(w.renderer._brush_glow_outer.color().alpha(), 44)

        # Reactivity switching & persistence
        w.set_reactivity("snappy")
        self.assertEqual(w.audio.processor.reactivity, "snappy")
        w.set_reactivity("smooth")
        self.assertEqual(w.audio.processor.reactivity, "smooth")

        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(saved["opacity"], 0.6, places=2)
        self.assertAlmostEqual(saved["glow_intensity"], 1.6, places=2)
        self.assertEqual(saved["reactivity"], "smooth")

    def test_custom_hex_theme_preserved_across_theme_switches_and_updates_tray(self) -> None:
        custom_palette = {
            "base": "#120826",
            "primary": "#FF2E93",
            "glow": "#00FF88",
            "secondary": "#38BDF8",
            "accent": "#FFF3B0",
            "core": "#07080D",
        }
        w, cfg_path = self._make_widget(
            {"theme": "custom", "custom_theme": custom_palette},
            enable_tray=True,
        )
        w.show()
        self.app.processEvents()

        self.assertEqual(w.renderer.theme_name, "custom")
        self.assertEqual(
            w.renderer.get_active_spectrum_hex(),
            ["#120826", "#FF2E93", "#00FF88", "#38BDF8", "#FFF3B0"],
        )
        self.assertEqual(w.renderer.get_core_color_hex(), "#07080D")

        if w._tray is not None:
            self.assertIn("Custom", w._tray.toolTip())
            self.assertIn("#FF2E93", w._tray_menu.styleSheet())
            self.assertIn("#FFF3B0", w._tray_menu.styleSheet())
            self.assertTrue(w._tray_theme_actions["custom"].isChecked())

        # Switch away to built-in themes -> custom_theme block MUST remain untouched on disk & in memory
        w.set_theme("sakura_neon")
        self.assertEqual(w.renderer.theme_name, "sakura_neon")
        persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["theme"], "sakura_neon")
        self.assertEqual(persisted["custom_theme"], custom_palette)

        w.set_theme("cyan_mint")
        persisted2 = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted2["custom_theme"], custom_palette)

        # Switch back to custom -> exact custom hex colors restored
        w.set_theme("custom")
        self.assertEqual(w.renderer.theme_name, "custom")
        self.assertEqual(
            w.renderer.get_active_spectrum_hex(),
            ["#120826", "#FF2E93", "#00FF88", "#38BDF8", "#FFF3B0"],
        )
        self.assertEqual(w.renderer.get_core_color_hex(), "#07080D")

        # Cycling past monochrome_ice lands cleanly on custom without wiping custom_theme
        w.set_theme("monochrome_ice")
        w.cycle_theme()
        self.assertEqual(w.renderer.theme_name, "custom")
        self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["custom_theme"], custom_palette)


if __name__ == "__main__":
    unittest.main(verbosity=2)
