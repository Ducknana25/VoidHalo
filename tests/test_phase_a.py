"""Unit and Qt integration tests for VoidHalo v1.1 Phase A features.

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
from PySide6.QtCore import Qt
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

    def __init__(self, initial: Optional[dict[tuple[str, str], str]] = None, fail_writes: bool = False) -> None:
        self.store: dict[tuple[str, str], str] = dict(initial or {})
        self.fail_writes = fail_writes

    def read_value(self, subkey: str, name: str) -> Optional[str]:
        return self.store.get((subkey, name))

    def write_value(self, subkey: str, name: str, value: str) -> None:
        if self.fail_writes:
            raise PermissionError("Simulated registry write denial")
        self.store[(subkey, name)] = value

    def delete_value(self, subkey: str, name: str) -> None:
        if self.fail_writes:
            raise PermissionError("Simulated registry delete denial")
        self.store.pop((subkey, name), None)


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)
    return app


class TestConfigBackwardCompatibility(unittest.TestCase):
    def test_v1_0_config_falls_back_to_phase_a_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            legacy_cfg = {
                "window_size": 760,
                "scale": 1.25,
                "window_x": 300,
                "window_y": 200,
                "fps": 30,
                "mode": "bars",
                "layout_mode": "stereo_split",
                "theme": "abyss_violet",
                "always_on_top": False,
                "lock_position": True,
                "transparent_center": True,
                "sensitivity": 1.8,
                "palette": {"core_obsidian": "#111111"},
            }
            cfg_path.write_text(json.dumps(legacy_cfg), encoding="utf-8")

            loaded = vh_main.load_config(cfg_path)
            # Preserved v1.0 preferences
            self.assertEqual(loaded["scale"], 1.25)
            self.assertEqual(loaded["window_x"], 300)
            self.assertEqual(loaded["window_y"], 200)
            self.assertEqual(loaded["fps"], 30)
            self.assertEqual(loaded["mode"], "bars")
            self.assertEqual(loaded["layout_mode"], "stereo_split")
            self.assertEqual(loaded["theme"], "abyss_violet")
            self.assertFalse(loaded["always_on_top"])
            self.assertTrue(loaded["lock_position"])
            self.assertTrue(loaded["transparent_center"])
            self.assertEqual(loaded["palette"]["core_obsidian"], "#111111")
            self.assertIn("spectrum", loaded["palette"])

            # Safe Phase A defaults
            self.assertFalse(loaded["click_through"])
            self.assertTrue(loaded["fullscreen_auto_hide"])
            self.assertFalse(loaded["start_with_windows"])

    def test_null_booleans_and_corrupt_json_fall_back_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps({"click_through": None, "fullscreen_auto_hide": None, "start_with_windows": None}),
                encoding="utf-8",
            )
            loaded = vh_main.load_config(cfg_path)
            self.assertFalse(loaded["click_through"])
            self.assertTrue(loaded["fullscreen_auto_hide"])
            self.assertFalse(loaded["start_with_windows"])

            cfg_path.write_text("{broken json", encoding="utf-8")
            fallback = vh_main.load_config(cfg_path)
            self.assertEqual(fallback["scale"], vh_main.DEFAULT_CONFIG["scale"])
            self.assertFalse(fallback["click_through"])
            self.assertTrue(fallback["fullscreen_auto_hide"])


class TestSmoothAtomicResizeMath(unittest.TestCase):
    def test_lerp_converges_monotonically_without_overshoot(self) -> None:
        # Grow 0.75 -> 1.80
        cur = 0.75
        target = 1.80
        steps = 0
        settled = False
        while not settled and steps < 200:
            nxt, settled = osi.lerp_scale_step(cur, target, dt=1.0 / 60.0)
            self.assertGreaterEqual(nxt, cur)
            self.assertLessEqual(nxt, target)
            cur = nxt
            steps += 1
        self.assertTrue(settled)
        self.assertEqual(cur, target)
        self.assertGreater(steps, 3)
        self.assertLess(steps, 60)

        # Shrink 1.80 -> 0.50
        cur = 1.80
        target = 0.50
        steps = 0
        settled = False
        while not settled and steps < 200:
            nxt, settled = osi.lerp_scale_step(cur, target, dt=1.0 / 60.0)
            self.assertLessEqual(nxt, cur)
            self.assertGreaterEqual(nxt, target)
            cur = nxt
            steps += 1
        self.assertTrue(settled)
        self.assertEqual(cur, target)

    def test_floating_point_center_anchor_zero_drift(self) -> None:
        anchor_cx = 960.0
        anchor_cy = 540.0
        max_drift = 0.0
        for scale in np.linspace(0.5, 2.5, 120):
            sz = vh_renderer.compute_scaled_window_size(760, 108.0, 135.0, 6.0, float(scale), quantize=False)
            self.assertEqual(sz % 2, 0)
            x, y, w, h = osi.compute_anchored_geometry(anchor_cx, anchor_cy, sz)
            self.assertEqual(w, sz)
            self.assertEqual(h, sz)
            drift = math.hypot((x + w * 0.5) - anchor_cx, (y + h * 0.5) - anchor_cy)
            max_drift = max(max_drift, drift)
        self.assertEqual(max_drift, 0.0)


class TestOffScreenMonitorGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.primary = osi.ScreenRect(0, 0, 1920, 1080)
        self.primary_avail = osi.ScreenRect(0, 0, 1920, 1040)
        self.left_mon = osi.ScreenRect(-1920, 0, 1920, 1080)
        self.right_mon = osi.ScreenRect(1920, 0, 2560, 1440)

    def test_missing_or_non_finite_coords_recenter_on_primary(self) -> None:
        for wx, wy in ((None, None), (None, 100), (float("nan"), 100.0), (float("inf"), 0.0)):
            x, y, recentered = osi.validate_window_position(wx, wy, 760, [self.primary], self.primary_avail)
            self.assertTrue(recentered)
            self.assertEqual((x, y), osi.center_on_rect(self.primary_avail, 760))

    def test_valid_on_screen_and_negative_secondary_monitor_preserved(self) -> None:
        # Slightly overhanging transparent margin on primary, center still on-screen
        x, y, recentered = osi.validate_window_position(-80, 1, 760, [self.primary], self.primary_avail)
        self.assertFalse(recentered)
        self.assertEqual((x, y), (-80, 1))

        # Placed on left negative-coordinate secondary monitor
        x2, y2, recentered2 = osi.validate_window_position(
            -1200, 120, 760, [self.left_mon, self.primary], self.primary_avail
        )
        self.assertFalse(recentered2)
        self.assertEqual((x2, y2), (-1200, 120))

    def test_disconnected_secondary_monitor_auto_recenters(self) -> None:
        # Saved on right monitor (1920..4480), now only primary (0..1920) is connected
        x, y, recentered = osi.validate_window_position(2400, 300, 760, [self.primary], self.primary_avail)
        self.assertTrue(recentered)
        self.assertEqual((x, y), osi.center_on_rect(self.primary_avail, 760))

        # Extreme negative off-screen coords
        x2, y2, recentered2 = osi.validate_window_position(-5000, -5000, 760, [self.primary], self.primary_avail)
        self.assertTrue(recentered2)
        self.assertEqual((x2, y2), osi.center_on_rect(self.primary_avail, 760))


class TestFullscreenDetectionLogic(unittest.TestCase):
    def setUp(self) -> None:
        self.mon = osi.ScreenRect(0, 0, 1920, 1080)

    def test_excludes_desktop_and_taskbar(self) -> None:
        for cls in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "workerw"):
            self.assertFalse(
                osi.evaluate_fullscreen_window(
                    win_rect=self.mon,
                    monitor_rect=self.mon,
                    style=0,
                    is_zoomed=False,
                    class_name=cls,
                ),
                f"Expected {cls} to never false-trigger fullscreen auto-hide",
            )

    def test_rejects_normal_and_autohide_taskbar_maximized_windows(self) -> None:
        # Standard maximized window above 40px taskbar
        max_above_taskbar = osi.ScreenRect(-8, -8, 1936, 1056)
        self.assertFalse(
            osi.evaluate_fullscreen_window(
                win_rect=max_above_taskbar,
                monitor_rect=self.mon,
                style=osi.WS_CAPTION | osi.WS_THICKFRAME,
                is_zoomed=True,
                class_name="Chrome_WidgetWin_1",
            )
        )

        # Maximized window when Windows taskbar is auto-hidden (covers full monitor rect)
        max_autohide = osi.ScreenRect(-8, -8, 1936, 1096)
        self.assertFalse(
            osi.evaluate_fullscreen_window(
                win_rect=max_autohide,
                monitor_rect=self.mon,
                style=osi.WS_CAPTION | osi.WS_THICKFRAME,
                is_zoomed=True,
                class_name="Chrome_WidgetWin_1",
            )
        )

    def test_detects_borderless_fullscreen_and_d3d_fullscreen(self) -> None:
        # Borderless fullscreen game / YouTube fullscreen (WS_POPUP, no WS_CAPTION)
        self.assertTrue(
            osi.evaluate_fullscreen_window(
                win_rect=self.mon,
                monitor_rect=self.mon,
                style=0x80000000,  # WS_POPUP
                is_zoomed=False,
                class_name="UnrealWindow",
            )
        )

        # Exclusive D3D fullscreen even if window reports caption style
        self.assertTrue(
            osi.evaluate_fullscreen_window(
                win_rect=self.mon,
                monitor_rect=self.mon,
                style=osi.WS_CAPTION | osi.WS_THICKFRAME,
                is_zoomed=True,
                class_name="D3DGameWindow",
                is_d3d_fullscreen=True,
            )
        )


class TestStartupManagerHelpers(unittest.TestCase):
    def test_build_startup_command_for_frozen_exe_and_python_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "Void Halo App"
            scripts_dir = app_dir / ".venv" / "Scripts"
            scripts_dir.mkdir(parents=True)
            py_exe = scripts_dir / "python.exe"
            pyw_exe = scripts_dir / "pythonw.exe"
            main_py = app_dir / "main.py"
            py_exe.write_bytes(b"")
            pyw_exe.write_bytes(b"")
            main_py.write_text("", encoding="utf-8")

            # Python script prefers sibling pythonw.exe and quotes paths with spaces
            cmd_script = osi.build_startup_command(
                app_dir=app_dir,
                executable=str(py_exe),
                frozen=False,
                script_path=main_py,
            )
            self.assertEqual(cmd_script, f'"{pyw_exe.resolve()}" "{main_py.resolve()}"')

            # Fallback to python.exe if pythonw.exe does not exist
            pyw_exe.unlink()
            cmd_fallback = osi.build_startup_command(
                app_dir=app_dir,
                executable=str(py_exe),
                frozen=False,
                script_path=main_py,
            )
            self.assertEqual(cmd_fallback, f'"{py_exe.resolve()}" "{main_py.resolve()}"')

            # Packaged frozen .exe entry point
            frozen_exe = app_dir / "VoidHalo.exe"
            frozen_exe.write_bytes(b"")
            cmd_frozen = osi.build_startup_command(
                app_dir=app_dir,
                executable=str(frozen_exe),
                frozen=True,
            )
            self.assertEqual(cmd_frozen, f'"{frozen_exe.resolve()}"')

    def test_startup_manager_toggle_and_error_handling_isolated(self) -> None:
        backend = FakeRegistryBackend()
        mgr = osi.StartupManager(app_dir=REPO_ROOT, backend=backend)

        self.assertFalse(mgr.is_enabled())
        self.assertIsNone(mgr.get_command())

        self.assertTrue(mgr.set_enabled(True, command='"C:\\VoidHalo\\VoidHalo.exe"'))
        self.assertTrue(mgr.is_enabled())
        self.assertEqual(mgr.get_command(), '"C:\\VoidHalo\\VoidHalo.exe"')

        self.assertTrue(mgr.set_enabled(False))
        self.assertFalse(mgr.is_enabled())
        # Idempotent disable when already absent
        self.assertTrue(mgr.set_enabled(False))

        # Simulated permission error never crashes
        backend.fail_writes = True
        self.assertFalse(mgr.set_enabled(True, command='"C:\\VoidHalo\\VoidHalo.exe"'))
        self.assertFalse(mgr.is_enabled())


class TestPhaseAWidgetIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_qapp()

    def _make_widget(
        self,
        cfg_data: dict,
        enable_tray: bool = True,
        fake_reg: Optional[FakeRegistryBackend] = None,
    ) -> tuple[vh_main.DesktopVisualizerWidget, Path, FakeRegistryBackend]:
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        cfg_path = Path(tmp_dir.name) / "config.json"
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")

        backend = fake_reg if fake_reg is not None else FakeRegistryBackend()
        startup_mgr = osi.StartupManager(app_dir=REPO_ROOT, backend=backend)
        widget = vh_main.DesktopVisualizerWidget(
            config_path=cfg_path,
            silent_demo=True,
            enable_tray=enable_tray,
            startup_manager=startup_mgr,
            enable_fullscreen_monitor=False,
        )
        self.addCleanup(widget.shutdown)
        self.addCleanup(widget.close)
        return widget, cfg_path, backend

    def test_offscreen_guard_and_smooth_atomic_resize_zero_drift(self) -> None:
        # Saved way off-screen -> must auto-recenter on launch
        w, cfg_path, _ = self._make_widget(
            {"window_x": 99999, "window_y": 99999, "scale": 1.0, "fps": 60},
            enable_tray=False,
        )
        w.show()
        self.app.processEvents()

        self.assertLess(w.x(), 9000)
        self.assertLess(w.y(), 9000)
        anchor_cx0 = w._anchor_cx
        anchor_cy0 = w._anchor_cy
        self.assertAlmostEqual(w.x() + w.width() * 0.5, anchor_cx0, places=3)
        self.assertAlmostEqual(w.y() + w.height() * 0.5, anchor_cy0, places=3)

        # Put widget into idle sleep, then trigger smooth scale transition
        w._enter_idle_sleep()
        self.assertTrue(w._sleeping)
        rebuilds_before = w.renderer.disc_rebuild_count

        # Rapid wheel-style target updates accumulate against _target_scale (6 x +0.05 = +0.30)
        for _ in range(6):
            w.set_scale(w._target_scale + 0.05, immediate_cache=False, immediate_save=False)
        self.assertAlmostEqual(w._target_scale, 1.30, places=2)
        self.assertFalse(w._sleeping)  # Must wake immediately
        self.assertTrue(w._is_scale_animating())

        # Advance simulated 60 FPS lerp frames; verify timer stays awake and zero center drift
        max_drift = 0.0
        saw_intermediate = False
        for _ in range(80):
            if not w._is_scale_animating():
                break
            w._last_tick -= 1.0 / 60.0
            w._on_tick()
            if w._is_scale_animating():
                saw_intermediate = True
                self.assertFalse(w._sleeping)
            drift = math.hypot((w.x() + w.width() * 0.5) - anchor_cx0, (w.y() + w.height() * 0.5) - anchor_cy0)
            max_drift = max(max_drift, drift)

        self.assertTrue(saw_intermediate, "Expected smooth multi-step lerp transition")
        self.assertFalse(w._is_scale_animating())
        self.assertAlmostEqual(w.renderer.scale, 1.30, places=2)
        self.assertLessEqual(max_drift, 0.5)
        self.assertEqual(w.renderer.disc_rebuild_count, rebuilds_before, "No disc rebuild thrash mid-lerp")

        # Once toast expires & scale has settled, silent widget cleanly returns to idle sleep
        w.renderer._toast_timer = 0.0
        for _ in range(10):
            w._last_tick -= 1.0 / 60.0
            w._on_tick()
        self.assertTrue(w._sleeping, "Widget should re-enter idle sleep after smooth resize settles")

        # Debounced cache rebuild + config save flush
        w._on_scale_cache_rebuild()
        self.assertEqual(w.renderer.disc_rebuild_count, rebuilds_before + 1)
        w._flush_scale_save()
        persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(persisted["scale"], 1.30, places=2)

    def test_ghost_mode_toggle_and_no_tray_safety_guard(self) -> None:
        # Without tray, click_through in config must NOT trap the user
        w_notray, _, _ = self._make_widget({"click_through": True}, enable_tray=False)
        self.assertFalse(w_notray._click_through)
        self.assertFalse(w_notray.config["click_through"])
        w_notray.toggle_click_through(True)
        self.assertFalse(w_notray._click_through)

        # With tray available, Ghost Mode toggles OS WS_EX_TRANSPARENT + persists config
        w, cfg_path, _ = self._make_widget({"click_through": False}, enable_tray=True)
        w.show()
        self.app.processEvents()
        hwnd = int(w.winId())

        if w._tray is not None:
            w.toggle_click_through(True)
            self.assertTrue(w._click_through)
            self.assertTrue(w.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
            if sys.platform == "win32":
                self.assertTrue(osi.is_window_click_through(hwnd))
            self.assertTrue(json.loads(cfg_path.read_text(encoding="utf-8"))["click_through"])

            # Toggling Always on Top keeps Ghost Mode intact
            w.toggle_always_on_top()
            self.assertTrue(w._click_through)
            if sys.platform == "win32":
                self.assertTrue(osi.is_window_click_through(int(w.winId())))

            # Disable Ghost Mode cleanly
            w.toggle_click_through(False)
            self.assertFalse(w._click_through)
            self.assertFalse(w.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
            if sys.platform == "win32":
                self.assertFalse(osi.is_window_click_through(int(w.winId())))
            self.assertFalse(json.loads(cfg_path.read_text(encoding="utf-8"))["click_through"])

    def test_fullscreen_auto_hide_pause_and_restore(self) -> None:
        w, cfg_path, _ = self._make_widget({"fullscreen_auto_hide": True}, enable_tray=True)
        w.show()
        self.app.processEvents()
        self.assertTrue(w.isVisible())
        self.assertTrue(w._timer.isActive())

        # Simulate fullscreen entering on same monitor
        w._detect_fullscreen_on_monitor = lambda: True  # type: ignore[method-assign]
        w._check_fullscreen_state()
        self.assertTrue(w._fullscreen_hidden)
        self.assertFalse(w.isVisible())
        self.assertFalse(w._timer.isActive())

        # Simulate fullscreen exiting -> restores cleanly without stealing focus
        w._detect_fullscreen_on_monitor = lambda: False  # type: ignore[method-assign]
        w._check_fullscreen_state()
        self.assertFalse(w._fullscreen_hidden)
        self.assertTrue(w.isVisible())
        self.assertTrue(w._timer.isActive())

        # If user explicitly hid VoidHalo while fullscreen, exiting fullscreen keeps it hidden
        w._detect_fullscreen_on_monitor = lambda: True  # type: ignore[method-assign]
        w._check_fullscreen_state()
        w.toggle_visibility()  # Marks user-hidden
        self.assertTrue(w._user_hidden)
        w._detect_fullscreen_on_monitor = lambda: False  # type: ignore[method-assign]
        w._check_fullscreen_state()
        self.assertFalse(w._fullscreen_hidden)
        self.assertFalse(w.isVisible())
        w.toggle_visibility()  # User unhides again
        self.assertTrue(w.isVisible())

        # Disabling toggle while hidden by fullscreen restores immediately
        w._detect_fullscreen_on_monitor = lambda: True  # type: ignore[method-assign]
        w._check_fullscreen_state()
        self.assertTrue(w._fullscreen_hidden)
        w.toggle_fullscreen_auto_hide(False)
        self.assertFalse(w._fullscreen_auto_hide)
        self.assertFalse(w._fullscreen_hidden)
        self.assertTrue(w.isVisible())
        self.assertFalse(json.loads(cfg_path.read_text(encoding="utf-8"))["fullscreen_auto_hide"])

    def test_startup_toggle_reflects_actual_registry_state(self) -> None:
        # Registry already has startup enabled even though config.json says false
        backend = FakeRegistryBackend(
            initial={(osi.RUN_REG_PATH, osi.RUN_VALUE_NAME): '"C:\\VoidHalo\\VoidHalo.exe"'}
        )
        w, cfg_path, _ = self._make_widget({"start_with_windows": False}, enable_tray=True, fake_reg=backend)
        self.assertTrue(w.config["start_with_windows"])
        if w._tray_act_startup is not None:
            self.assertTrue(w._tray_act_startup.isChecked())

        # Toggle OFF -> deletes from fake backend & updates config
        w.toggle_start_with_windows(False)
        self.assertNotIn((osi.RUN_REG_PATH, osi.RUN_VALUE_NAME), backend.store)
        self.assertFalse(w.config["start_with_windows"])
        self.assertFalse(json.loads(cfg_path.read_text(encoding="utf-8"))["start_with_windows"])

        # Toggle ON -> writes command to fake backend & updates config
        w.toggle_start_with_windows(True)
        self.assertIn((osi.RUN_REG_PATH, osi.RUN_VALUE_NAME), backend.store)
        self.assertTrue(w.config["start_with_windows"])
        self.assertTrue(json.loads(cfg_path.read_text(encoding="utf-8"))["start_with_windows"])


class TestV101AudioRegressionSanity(unittest.TestCase):
    def test_extract_channels_and_sample_rate_reinit(self) -> None:
        raw_mono = np.linspace(-0.5, 0.5, 64, dtype=np.float32)
        m, l, r = audio.extract_channels(raw_mono, 1)
        self.assertEqual(len(m), 64)
        np.testing.assert_array_equal(l, r)

        raw_6ch = np.ones(6 * 32, dtype=np.float32)
        m6, l6, r6 = audio.extract_channels(raw_6ch, 6)
        self.assertEqual(len(m6), 32)
        self.assertTrue(np.all(np.isfinite(l6)) and np.all(np.isfinite(r6)))

        proc = audio.SpectrumProcessor(sample_rate=48000, max_freq=14000.0)
        proc.reconfigure_sample_rate(16000)
        self.assertLessEqual(proc.max_freq, 7680.0)
        proc.reconfigure_sample_rate(48000)
        self.assertAlmostEqual(proc.max_freq, 14000.0, places=1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
