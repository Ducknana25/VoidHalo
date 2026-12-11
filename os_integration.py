"""Zero-dependency Windows desktop integration helpers for VoidHalo v1.1 Phase A.

Provides:
- Smooth scale interpolation & floating-point center-anchored geometry math
- Off-Screen Monitor Guard virtual desktop bounds validation & recentering
- Win32 WS_EX_TRANSPARENT click-through ("Ghost Mode") toggling
- Win32 same-monitor fullscreen detection (excluding desktop/taskbar/cloaked shell windows)
- HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run startup registration
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol, Sequence

if sys.platform == "win32":
    import winreg
    from ctypes import wintypes
else:  # pragma: no cover - non-Windows fallback
    winreg = None
    wintypes = None


# --- Smooth Atomic Resize Helpers ---

SCALE_LERP_SPEED: float = 16.0
SCALE_LERP_EPSILON: float = 0.0015


def lerp_scale_step(
    current: float,
    target: float,
    dt: float,
    speed: float = SCALE_LERP_SPEED,
    epsilon: float = SCALE_LERP_EPSILON,
) -> tuple[float, bool]:
    """Advance `current` scale smoothly toward `target` using frame-rate-independent lerp.

    Returns `(next_scale, settled)` where `settled` is True once within `epsilon`.
    """
    cur = float(current)
    tgt = float(target)
    diff = tgt - cur
    if abs(diff) <= epsilon:
        return tgt, True

    safe_dt = max(0.0, min(0.1, float(dt)))
    alpha = 1.0 - math.exp(-safe_dt * max(0.1, float(speed)))
    alpha = max(0.0, min(1.0, alpha))
    nxt = cur + diff * alpha
    if abs(tgt - nxt) <= epsilon:
        return tgt, True
    return nxt, False


def compute_anchored_geometry(anchor_cx: float, anchor_cy: float, size: int) -> tuple[int, int, int, int]:
    """Compute atomic `(x, y, width, height)` centered on floating-point `(anchor_cx, anchor_cy)`."""
    sz = max(1, int(size))
    x = int(round(float(anchor_cx) - sz * 0.5))
    y = int(round(float(anchor_cy) - sz * 0.5))
    return x, y, sz, sz


# --- Off-Screen Monitor Guard Helpers ---

@dataclass(frozen=True)
class ScreenRect:
    """Axis-aligned integer screen/window rectangle supporting negative virtual-desktop coords."""

    x: int
    y: int
    width: int
    height: int

    @property
    def left(self) -> int:
        return self.x

    @property
    def top(self) -> int:
        return self.y

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    @property
    def center_x(self) -> float:
        return self.x + self.width * 0.5

    @property
    def center_y(self) -> float:
        return self.y + self.height * 0.5

    def contains_point(self, px: float, py: float, margin: float = 0.0) -> bool:
        if self.width <= 0 or self.height <= 0:
            return False
        m_x = min(float(margin), self.width * 0.25)
        m_y = min(float(margin), self.height * 0.25)
        return (
            (self.left + m_x) <= px < (self.right - m_x)
            and (self.top + m_y) <= py < (self.bottom - m_y)
        )


def center_on_rect(target_rect: ScreenRect, window_size: int) -> tuple[int, int]:
    """Return top-left `(x, y)` that centers a square `window_size` window inside `target_rect`."""
    sz = max(1, int(window_size))
    x = target_rect.x + (target_rect.width - sz) // 2
    y = target_rect.y + (target_rect.height - sz) // 2
    return int(x), int(y)


def is_window_center_on_monitors(
    window_x: float,
    window_y: float,
    window_size: int,
    monitors: Sequence[ScreenRect],
) -> bool:
    """Return True if the halo's center disc falls within any connected monitor's bounds."""
    if not monitors:
        return True
    cx = float(window_x) + float(window_size) * 0.5
    cy = float(window_y) + float(window_size) * 0.5
    return any(mon.contains_point(cx, cy) for mon in monitors)


def validate_window_position(
    window_x: Optional[float],
    window_y: Optional[float],
    window_size: int,
    monitors: Sequence[ScreenRect],
    primary_available: Optional[ScreenRect],
) -> tuple[int, int, bool]:
    """Validate saved `(window_x, window_y)` against connected monitors.

    Returns `(x, y, was_recentered)`.
    - Missing/non-finite coordinates or centers outside all connected monitors are auto-recentered
      on `primary_available` (falling back to the first monitor if `primary_available` is None).
    - Coordinates whose center falls inside any connected monitor are preserved verbatim with
      `was_recentered=False` so user placement never drifts.
    """
    fallback_rect = primary_available or (monitors[0] if monitors else None)

    has_valid_saved = (
        isinstance(window_x, (int, float))
        and isinstance(window_y, (int, float))
        and not isinstance(window_x, bool)
        and not isinstance(window_y, bool)
        and math.isfinite(float(window_x))
        and math.isfinite(float(window_y))
    )

    if has_valid_saved:
        wx = int(round(float(window_x)))
        wy = int(round(float(window_y)))
        if is_window_center_on_monitors(wx, wy, window_size, monitors):
            return wx, wy, False

    if fallback_rect is not None:
        rx, ry = center_on_rect(fallback_rect, window_size)
        return rx, ry, True

    if has_valid_saved:
        return int(round(float(window_x))), int(round(float(window_y))), False
    return 0, 0, True


# --- Win32 Click-Through ("Ghost Mode") Helpers ---

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

MONITOR_DEFAULTTONEAREST = 2
GA_ROOT = 2
DWMWA_CLOAKED = 14
QUNS_RUNNING_D3D_FULL_SCREEN = 3

EXCLUDED_FULLSCREEN_CLASSES: frozenset[str] = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "toplevelwindowforoverflowxamlisland",
        "tasklistthumbnailwnd",
        "multitaskingviewframe",
        "foregroundstaging",
        "shell_dim",
    }
)


def _get_win32_style_funcs():
    """Return properly typed `(get_long_ptr, set_long_ptr)` on Windows (64-bit safe)."""
    user32 = ctypes.windll.user32
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        get_fn = user32.GetWindowLongPtrW
        set_fn = user32.SetWindowLongPtrW
        val_t = ctypes.c_ssize_t
    else:
        get_fn = user32.GetWindowLongW
        set_fn = user32.SetWindowLongW
        val_t = ctypes.c_long
    get_fn.argtypes = [wintypes.HWND, ctypes.c_int]
    get_fn.restype = val_t
    set_fn.argtypes = [wintypes.HWND, ctypes.c_int, val_t]
    set_fn.restype = val_t
    return user32, get_fn, set_fn


def is_window_click_through(hwnd: int) -> bool:
    """Return True if the Win32 window currently has `WS_EX_TRANSPARENT` enabled."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        _, get_long_ptr, _ = _get_win32_style_funcs()
        ex_style = int(get_long_ptr(int(hwnd), GWL_EXSTYLE))
        return bool(ex_style & WS_EX_TRANSPARENT)
    except Exception:
        return False


def set_window_click_through(hwnd: int, enabled: bool) -> bool:
    """Enable or disable OS-level Win32 mouse pass-through (`WS_EX_TRANSPARENT`) without flicker."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32, get_long_ptr, set_long_ptr = _get_win32_style_funcs()
        target_hwnd = int(hwnd)
        ex_style = int(get_long_ptr(target_hwnd, GWL_EXSTYLE))
        if enabled:
            new_style = ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            new_style = ex_style & ~WS_EX_TRANSPARENT

        if new_style == ex_style:
            return True

        set_long_ptr(target_hwnd, GWL_EXSTYLE, new_style)
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.SetWindowPos(
            target_hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        return True
    except Exception:
        return False


# --- Fullscreen Auto-Hide Helpers ---

def evaluate_fullscreen_window(
    win_rect: ScreenRect,
    monitor_rect: ScreenRect,
    style: int,
    is_zoomed: bool,
    class_name: str,
    is_d3d_fullscreen: bool = False,
    tolerance: int = 2,
) -> bool:
    """Pure decision logic for whether a foreground window is fullscreen on `monitor_rect`.

    Rejects:
    - Windows Desktop (`Progman`, `WorkerW`), taskbar (`Shell_TrayWnd`, `Shell_SecondaryTrayWnd`),
      and transient shell surfaces.
    - Normal maximized desktop windows (even when taskbar auto-hide makes work area == monitor)
      that retain both `WS_CAPTION` and `WS_THICKFRAME`.
    """
    cls = (class_name or "").strip().lower()
    if cls in EXCLUDED_FULLSCREEN_CLASSES:
        return False
    if monitor_rect.width <= 0 or monitor_rect.height <= 0:
        return False
    if win_rect.width <= 0 or win_rect.height <= 0:
        return False

    tol = max(0, int(tolerance))
    covers_monitor = (
        win_rect.left <= (monitor_rect.left + tol)
        and win_rect.top <= (monitor_rect.top + tol)
        and win_rect.right >= (monitor_rect.right - tol)
        and win_rect.bottom >= (monitor_rect.bottom - tol)
    )
    if not covers_monitor:
        return False

    if is_d3d_fullscreen:
        return True

    # A standard maximized desktop app with auto-hide taskbar can match monitor bounds while
    # keeping its titlebar (WS_CAPTION) and resize border (WS_THICKFRAME). Fullscreen videos
    # and borderless games strip caption/frame styles.
    has_standard_frame = ((style & WS_CAPTION) == WS_CAPTION) and ((style & WS_THICKFRAME) != 0)
    if is_zoomed and has_standard_frame:
        return False

    return True


if sys.platform == "win32":
    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]


def _query_d3d_fullscreen_state() -> bool:
    """Return True if Windows shell reports an active exclusive D3D fullscreen app."""
    if sys.platform != "win32":
        return False
    try:
        shell32 = ctypes.windll.shell32
        state = ctypes.c_int(0)
        shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
        shell32.SHQueryUserNotificationState.restype = ctypes.c_long
        if shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
            return state.value == QUNS_RUNNING_D3D_FULL_SCREEN
    except Exception:
        pass
    return False


def _is_window_cloaked(hwnd: int) -> bool:
    """Return True if DWM considers `hwnd` cloaked (e.g., hidden on another virtual desktop)."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        dwmapi = ctypes.windll.dwmapi
        cloaked = ctypes.c_int(0)
        dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
        hr = dwmapi.DwmGetWindowAttribute(
            int(hwnd),
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def is_foreground_window_fullscreen_on_monitor(own_hwnd: int) -> bool:
    """Return True if the active Windows foreground window is fullscreen on `own_hwnd`'s monitor."""
    if sys.platform != "win32" or not own_hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetDesktopWindow.restype = wintypes.HWND
        user32.GetShellWindow.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.IsZoomed.argtypes = [wintypes.HWND]
        user32.IsZoomed.restype = wintypes.BOOL
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromWindow.restype = wintypes.HMONITOR
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int

        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        if not fg_hwnd:
            return False

        target_own = int(own_hwnd)
        if fg_hwnd == target_own:
            return False
        if fg_hwnd == int(user32.GetDesktopWindow() or 0):
            return False
        if fg_hwnd == int(user32.GetShellWindow() or 0):
            return False

        fg_root = int(user32.GetAncestor(fg_hwnd, GA_ROOT) or fg_hwnd)
        if fg_root == target_own:
            return False

        if not user32.IsWindowVisible(fg_hwnd) or user32.IsIconic(fg_hwnd):
            return False
        if _is_window_cloaked(fg_hwnd):
            return False

        class_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(fg_hwnd, class_buf, 256)
        class_name = class_buf.value
        if class_name.strip().lower() in EXCLUDED_FULLSCREEN_CLASSES:
            return False

        own_mon = int(user32.MonitorFromWindow(target_own, MONITOR_DEFAULTTONEAREST) or 0)
        fg_mon = int(user32.MonitorFromWindow(fg_hwnd, MONITOR_DEFAULTTONEAREST) or 0)
        if not own_mon or not fg_mon or own_mon != fg_mon:
            return False

        mon_info = _MONITORINFO()
        mon_info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(fg_mon, ctypes.byref(mon_info)):
            return False

        win_rc = wintypes.RECT()
        if not user32.GetWindowRect(fg_hwnd, ctypes.byref(win_rc)):
            return False

        _, get_long_ptr, _ = _get_win32_style_funcs()
        style = int(get_long_ptr(fg_hwnd, GWL_STYLE))
        is_zoomed = bool(user32.IsZoomed(fg_hwnd))

        mon_rect = ScreenRect(
            x=mon_info.rcMonitor.left,
            y=mon_info.rcMonitor.top,
            width=mon_info.rcMonitor.right - mon_info.rcMonitor.left,
            height=mon_info.rcMonitor.bottom - mon_info.rcMonitor.top,
        )
        win_rect = ScreenRect(
            x=win_rc.left,
            y=win_rc.top,
            width=win_rc.right - win_rc.left,
            height=win_rc.bottom - win_rc.top,
        )

        # Fast-path: check geometry before calling SHQueryUserNotificationState
        if evaluate_fullscreen_window(
            win_rect=win_rect,
            monitor_rect=mon_rect,
            style=style,
            is_zoomed=is_zoomed,
            class_name=class_name,
            is_d3d_fullscreen=False,
        ):
            return True

        # Fallback for exclusive D3D fullscreen windows that still carry WS_CAPTION
        if _query_d3d_fullscreen_state():
            return evaluate_fullscreen_window(
                win_rect=win_rect,
                monitor_rect=mon_rect,
                style=style,
                is_zoomed=is_zoomed,
                class_name=class_name,
                is_d3d_fullscreen=True,
            )
        return False
    except Exception:
        return False


# --- Start with Windows (HKCU Run Registry) Helpers ---

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "VoidHalo"


def build_startup_command(
    app_dir: Path,
    executable: Optional[str] = None,
    frozen: Optional[bool] = None,
    script_path: Optional[Path] = None,
) -> str:
    """Build a safe Windows Run registry command for either packaged `.exe` or Python script.

    - Packaged `.exe` (`sys.frozen` is True): `"<path/to/VoidHalo.exe>"`
    - Python script: prefers silent `pythonw.exe` next to `sys.executable` or inside `.venv/Scripts`,
      falling back to `sys.executable`: `"<pythonw.exe>" "<path/to/main.py>"`
    """
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    exe_str = executable if executable is not None else sys.executable
    exe_path = Path(exe_str).resolve()

    if is_frozen:
        return f'"{exe_path}"'

    # Prefer pythonw.exe for silent zero-console startup on Windows login
    chosen_py = exe_path
    if exe_path.name.lower() == "python.exe":
        sibling_pyw = exe_path.with_name("pythonw.exe")
        if sibling_pyw.is_file():
            chosen_py = sibling_pyw
    elif exe_path.name.lower() != "pythonw.exe":
        venv_pyw = (Path(app_dir) / ".venv" / "Scripts" / "pythonw.exe")
        if venv_pyw.is_file():
            chosen_py = venv_pyw.resolve()

    main_py = (script_path if script_path is not None else (Path(app_dir) / "main.py")).resolve()
    return f'"{chosen_py}" "{main_py}"'


class StartupRegistryBackend(Protocol):
    """Minimal registry backend interface so StartupManager is 100% testable without touching HKCU."""

    def read_value(self, subkey: str, name: str) -> Optional[str]:
        ...

    def write_value(self, subkey: str, name: str, value: str) -> None:
        ...

    def delete_value(self, subkey: str, name: str) -> None:
        ...


class WinRegStartupBackend:
    """Windows HKCU registry backend backed by stdlib `winreg`."""

    def read_value(self, subkey: str, name: str) -> Optional[str]:
        if winreg is None:
            return None
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
                value, reg_type = winreg.QueryValueEx(key, name)
                if reg_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str):
                    return value
                return None
        except FileNotFoundError:
            return None

    def write_value(self, subkey: str, name: str, value: str) -> None:
        if winreg is None:
            raise OSError("winreg is unavailable on this platform")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))

    def delete_value(self, subkey: str, name: str) -> None:
        if winreg is None:
            return
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            pass


class StartupManager:
    """Manages VoidHalo's `Start with Windows` HKCU Run entry cleanly and idempotently."""

    def __init__(
        self,
        app_dir: Optional[Path] = None,
        value_name: str = RUN_VALUE_NAME,
        reg_path: str = RUN_REG_PATH,
        backend: Optional[StartupRegistryBackend] = None,
    ) -> None:
        self.app_dir = Path(app_dir) if app_dir is not None else Path(__file__).resolve().parent
        self.value_name = value_name
        self.reg_path = reg_path
        self._backend: StartupRegistryBackend = backend if backend is not None else WinRegStartupBackend()

    def get_command(self) -> Optional[str]:
        try:
            val = self._backend.read_value(self.reg_path, self.value_name)
            if isinstance(val, str) and val.strip():
                return val
            return None
        except OSError:
            return None

    def is_enabled(self) -> bool:
        return self.get_command() is not None

    def set_enabled(self, enabled: bool, command: Optional[str] = None) -> bool:
        try:
            if enabled:
                cmd = command if command is not None else build_startup_command(self.app_dir)
                self._backend.write_value(self.reg_path, self.value_name, cmd)
            else:
                self._backend.delete_value(self.reg_path, self.value_name)
            return True
        except OSError:
            return False
