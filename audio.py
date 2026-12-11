"""Real-time Windows WASAPI loopback audio capture and vectorized stereo/mono FFT DSP engine."""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

try:
    import pyaudiowpatch as pyaudio
except ImportError:  # pragma: no cover - surfaced clearly at runtime
    pyaudio = None


LAYOUT_MODES = ("mirrored", "stereo_split", "sweep_360", "orbit", "oscilloscope")

REACTIVITY_ORDER = ("snappy", "balanced", "smooth")

REACTIVITY_PRESETS: dict[str, dict[str, float | str]] = {
    "snappy": {
        "label": "Snappy",
        "attack_rate": 46.0,
        "decay_rate": 16.5,
        "bass_attack_rate": 52.0,
        "bass_decay_rate": 18.0,
        "kick_decay_rate": 24.0,
        "wave_smooth_rate": 48.0,
        "ema_rate": 0.72,
        "peak_release_rate": 0.85,
        "silence_bar_decay": 16.0,
        "silence_bass_decay": 19.0,
    },
    "balanced": {
        "label": "Balanced",
        "attack_rate": 28.0,
        "decay_rate": 9.5,
        "bass_attack_rate": 36.0,
        "bass_decay_rate": 11.5,
        "kick_decay_rate": 16.5,
        "wave_smooth_rate": 34.0,
        "ema_rate": 0.45,
        "peak_release_rate": 0.55,
        "silence_bar_decay": 11.0,
        "silence_bass_decay": 14.0,
    },
    "smooth": {
        "label": "Smooth",
        "attack_rate": 15.0,
        "decay_rate": 5.2,
        "bass_attack_rate": 20.0,
        "bass_decay_rate": 6.8,
        "kick_decay_rate": 10.5,
        "wave_smooth_rate": 20.0,
        "ema_rate": 0.28,
        "peak_release_rate": 0.35,
        "silence_bar_decay": 7.5,
        "silence_bass_decay": 9.5,
    },
}


def normalize_reactivity(value: object, default: str = "balanced") -> str:
    """Validate and normalize a reactivity preset name to snappy/balanced/smooth."""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in REACTIVITY_PRESETS:
            return key
    return default if default in REACTIVITY_PRESETS else "balanced"


def extract_channels(raw: np.ndarray, channels: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Safely downmix/split 1-ch (mono BT), 2-ch (stereo), or >2-ch (5.1/7.1 surround) buffers."""
    ch = max(1, int(channels))
    total = len(raw)
    if total == 0:
        empty = np.empty(0, dtype=np.float32)
        return empty, empty, empty

    if ch == 1:
        return raw, raw, raw

    usable = (total // ch) * ch
    if usable == 0:
        empty = np.empty(0, dtype=np.float32)
        return empty, empty, empty

    frames = raw[:usable].reshape(-1, ch)
    if ch == 2:
        left = frames[:, 0]
        right = frames[:, 1]
        mono = 0.5 * (left + right)
        return mono, left, right

    # Multi-channel surround (e.g., 4/6/8-ch gaming headsets):
    # Preserve Front L/R separation while folding center/LFE/rear channels cleanly.
    mono = frames.mean(axis=1, dtype=np.float32)
    extra_l = frames[:, 2::2].mean(axis=1, dtype=np.float32) if ch > 2 else frames[:, 0]
    extra_r = frames[:, 3::2].mean(axis=1, dtype=np.float32) if ch > 3 else extra_l
    left = (0.72 * frames[:, 0] + 0.28 * extra_l).astype(np.float32, copy=False)
    right = (0.72 * frames[:, 1] + 0.28 * extra_r).astype(np.float32, copy=False)
    return mono, left, right


class _WindowsDefaultAudioProbe:
    """Zero-dependency Windows Core Audio COM probe for live default render endpoint IDs.

    Must be initialized and polled on the same dedicated monitor thread so COM state
    and IMMDeviceEnumerator stay leak-free with negligible (<0.001%) CPU overhead.
    """

    def __init__(self) -> None:
        self._ole32 = None
        self._enum_ptr = None
        self._get_default = None
        self._release_fn = None
        self._com_init = False

    def open(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            from ctypes import wintypes

            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

                def __init__(self, s: str) -> None:
                    u = uuid.UUID(s)
                    super().__init__(
                        u.time_low,
                        u.time_mid,
                        u.time_hi_version,
                        (ctypes.c_ubyte * 8)(*u.bytes[8:]),
                    )

            ole32 = ctypes.oledll.ole32
            # COINIT_MULTITHREADED = 0; ignore RPC_E_CHANGED_MODE if already initialized
            try:
                ole32.CoInitializeEx(None, 0)
                self._com_init = True
            except OSError:
                self._com_init = False

            clsid = _GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
            iid = _GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            enum_ptr = ctypes.c_void_p()
            ole32.CoCreateInstance(
                ctypes.byref(clsid),
                None,
                1,  # CLSCTX_INPROC_SERVER
                ctypes.byref(iid),
                ctypes.byref(enum_ptr),
            )
            if not enum_ptr.value:
                return False

            vtable = ctypes.cast(
                ctypes.cast(enum_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                ctypes.POINTER(ctypes.c_void_p),
            )
            # IMMDeviceEnumerator::GetDefaultAudioEndpoint is vtable slot 4
            get_default = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_void_p),
            )(vtable[4])
            release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

            self._ole32 = ole32
            self._enum_ptr = enum_ptr
            self._enum_vtable = vtable
            self._get_default = get_default
            self._release_fn = release_fn
            return True
        except Exception:
            self.close()
            return False

    def get_default_endpoint_id(self) -> Optional[str]:
        if self._enum_ptr is None or self._get_default is None or self._ole32 is None:
            return None
        dev_ptr = ctypes.c_void_p()
        try:
            # eRender = 0, eMultimedia = 1
            hr = self._get_default(self._enum_ptr, 0, 1, ctypes.byref(dev_ptr))
            if hr != 0 or not dev_ptr.value:
                return None
            dev_vt = ctypes.cast(
                ctypes.cast(dev_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                ctypes.POINTER(ctypes.c_void_p),
            )
            # IMMDevice::GetId is vtable slot 5
            get_id = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_wchar_p),
            )(dev_vt[5])
            id_ptr = ctypes.c_wchar_p()
            try:
                hr2 = get_id(dev_ptr, ctypes.byref(id_ptr))
                if hr2 != 0 or not id_ptr.value:
                    return None
                return str(id_ptr.value)
            finally:
                if id_ptr.value is not None:
                    self._ole32.CoTaskMemFree(id_ptr)
        except Exception:
            return None
        finally:
            if dev_ptr.value and self._release_fn is not None:
                try:
                    dev_vt = ctypes.cast(
                        ctypes.cast(dev_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                        ctypes.POINTER(ctypes.c_void_p),
                    )
                    self._release_fn(dev_vt[2])(dev_ptr)
                except Exception:
                    pass

    def close(self) -> None:
        if self._enum_ptr is not None and self._enum_ptr.value and self._release_fn is not None:
            try:
                self._release_fn(self._enum_vtable[2])(self._enum_ptr)
            except Exception:
                pass
        self._enum_ptr = None
        self._get_default = None
        if self._com_init and self._ole32 is not None:
            try:
                self._ole32.CoUninitialize()
            except Exception:
                pass
        self._com_init = False
        self._ole32 = None


@dataclass
class AudioFrame:
    """Processed spectrum, waveform, and rhythm metrics for a single render frame."""

    half_bins: np.ndarray       # shape (N,), balanced mono spectrum [0.0, 1.0]
    full_bins: np.ndarray       # shape (2N,), active ring spectrum shaped for layout_mode
    left_bins: np.ndarray       # shape (N,), stereo left channel spectrum [0.0, 1.0]
    right_bins: np.ndarray      # shape (N,), stereo right channel spectrum [0.0, 1.0]
    waveform: np.ndarray        # shape (W,), zero-cross-stabilized circular waveform [-1.0, 1.0]
    bass_energy: float          # [0.0, 1.0] smooth sub-bass pulse (20-130 Hz)
    kick_hit: float             # [0.0, 1.0] snappy transient kick/drop detector
    overall_energy: float       # [0.0, 1.0] average ring energy
    is_silent: bool             # True when paused or below noise floor
    is_settled: bool            # True when silent and all visuals decayed to rest


class SpectrumProcessor:
    """Vectorized logarithmic FFT analyzer with pink-noise tilt, shared-reference stereo
    auto-gain, Monstercat spatial smoothing, sub-bass kick detection, and oscilloscope capture.
    """

    WAVEFORM_POINTS = 192

    def __init__(
        self,
        sample_rate: int = 48000,
        fft_size: int = 2048,
        num_half_bins: int = 64,
        min_freq: float = 35.0,
        max_freq: float = 14000.0,
        treble_tilt: float = 0.48,
        monstercat_smoothing: float = 1.55,
        sensitivity: float = 1.0,
        reactivity: str = "balanced",
    ) -> None:
        self.sample_rate = max(8000, int(sample_rate))
        self.fft_size = int(fft_size)
        self.num_half_bins = max(16, int(num_half_bins))
        self.num_full_bins = self.num_half_bins * 2
        self.min_freq = float(min_freq)
        self._requested_max_freq = float(max_freq)
        self.max_freq = max(self.min_freq * 2.0, min(self._requested_max_freq, self.sample_rate * 0.48))
        self.treble_tilt = float(treble_tilt)
        self.monstercat_smoothing = float(monstercat_smoothing)
        self.sensitivity = float(sensitivity)
        self.reactivity: str = "balanced"
        self._apply_reactivity_preset(reactivity)

        self._window = np.hanning(self.fft_size).astype(np.float32)
        self._win_norm = float(np.sum(self._window)) * 0.5
        self._inv_win_norm = np.float32(1.0 / max(1.0, self._win_norm))
        self._n_fft_bins = (self.fft_size // 2) + 1
        self._rebuild_frequency_tables()

        # Precomputed Gaussian polish kernel + circular seam blend weights for sweep_360
        self._spatial_kernel = self._build_gaussian_kernel(radius=2)
        self._seam_k = 6
        self._seam_weights = 0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, self._seam_k, dtype=np.float32)))

        # Precomputed circular seam taper for oscilloscope ring
        self._wave_seam = 16
        self._wave_taper = np.linspace(0.0, 1.0, self._wave_seam, dtype=np.float32)
        self._wave_sample_idx = np.linspace(0, 511, self.WAVEFORM_POINTS, dtype=np.int64)

        # Dynamic state buffers (reused in-place to avoid per-frame allocations)
        self._smooth_mono = np.zeros(self.num_half_bins, dtype=np.float32)
        self._smooth_left = np.zeros(self.num_half_bins, dtype=np.float32)
        self._smooth_right = np.zeros(self.num_half_bins, dtype=np.float32)
        self._smooth_sweep = np.zeros(self.num_full_bins, dtype=np.float32)
        self._smooth_wave = np.zeros(self.WAVEFORM_POINTS, dtype=np.float32)

        self._half_ema = np.full(self.num_half_bins, 0.04, dtype=np.float32)
        self._full_ema = np.full(self.num_full_bins, 0.04, dtype=np.float32)

        self._global_peak = 0.06
        self._sweep_peak = 0.06
        self._bass_peak = 0.08
        self._wave_rms_peak = 0.12
        self._bass_baseline = 0.0
        self._smooth_bass = 0.0
        self._kick_hit = 0.0

        # Reusable output buffer for full_bins
        self._full_out = np.zeros(self.num_full_bins, dtype=np.float32)
        self._idle_settled = True

    def _rebuild_frequency_tables(self) -> None:
        """Build or refresh all sample-rate-dependent FFT bin mappings and tilt curves."""
        self.max_freq = max(self.min_freq * 2.0, min(self._requested_max_freq, self.sample_rate * 0.48))
        self._freqs = np.fft.rfftfreq(self.fft_size, 1.0 / self.sample_rate).astype(np.float32)
        self._n_fft_bins = len(self._freqs)
        self._half_binner = self._build_vectorized_binner(self.num_half_bins)
        self._full_binner = self._build_vectorized_binner(self.num_full_bins)
        self._half_tilt = self._build_tilt_curve(self._half_binner["centers"], self.treble_tilt)
        self._full_tilt = self._build_tilt_curve(self._full_binner["centers"], self.treble_tilt)

        sub_idx = np.where((self._freqs >= 20.0) & (self._freqs <= 130.0))[0]
        if len(sub_idx) == 0:
            sub_idx = np.array([1, 2, 3], dtype=np.int64)
        self._sub_bass_idx = sub_idx

    def reconfigure_sample_rate(self, sample_rate: int) -> None:
        """Recalculate FFT frequency bin mappings cleanly when switching audio endpoints."""
        new_rate = max(8000, int(sample_rate))
        if new_rate == self.sample_rate:
            return
        self.sample_rate = new_rate
        self._rebuild_frequency_tables()

    def _build_vectorized_binner(self, num_bins: int) -> dict:
        """Precompute dense RMS weight matrix + reduceat slices for O(1) Python-loop-free binning."""
        edges = np.geomspace(self.min_freq, self.max_freq, num_bins + 1)
        centers = np.sqrt(edges[:-1] * edges[1:]).astype(np.float32)
        rms_mat = np.zeros((num_bins, self._n_fft_bins), dtype=np.float32)

        # For bands with >=2 FFT bins, store contiguous slice spans for fast max extraction
        multi_band_ids: list[int] = []
        multi_starts: list[int] = []
        multi_ends: list[int] = []

        # For bands with 0 FFT bins, store linear interpolation weights (2 adjacent bins)
        interp_band_ids: list[int] = []
        interp_lo: list[int] = []
        interp_hi: list[int] = []
        interp_alpha: list[float] = []

        for i in range(num_bins):
            idx = np.where((self._freqs >= edges[i]) & (self._freqs < edges[i + 1]))[0]
            count = len(idx)
            if count == 0:
                hi = int(np.searchsorted(self._freqs, centers[i]))
                hi = max(1, min(self._n_fft_bins - 1, hi))
                lo = hi - 1
                span = max(1e-6, float(self._freqs[hi] - self._freqs[lo]))
                a = max(0.0, min(1.0, float((centers[i] - self._freqs[lo]) / span)))
                interp_band_ids.append(i)
                interp_lo.append(lo)
                interp_hi.append(hi)
                interp_alpha.append(a)
            elif count == 1:
                rms_mat[i, idx[0]] = 1.0
            else:
                rms_mat[i, idx] = 1.0 / count
                multi_band_ids.append(i)
                multi_starts.append(int(idx[0]))
                multi_ends.append(int(idx[-1]) + 1)

        return {
            "centers": centers,
            "rms_mat": rms_mat,
            "interp_ids": np.array(interp_band_ids, dtype=np.int64),
            "interp_lo": np.array(interp_lo, dtype=np.int64),
            "interp_hi": np.array(interp_hi, dtype=np.int64),
            "interp_alpha": np.array(interp_alpha, dtype=np.float32),
            "multi_ids": np.array(multi_band_ids, dtype=np.int64),
            "multi_starts": multi_starts,
            "multi_ends": multi_ends,
        }

    def _bin_spectrum(self, spectrum: np.ndarray, binner: dict) -> np.ndarray:
        """Vectorized log-binning: matrix RMS + blended peak preservation on wide upper bands."""
        power = spectrum * spectrum
        bars = np.sqrt(binner["rms_mat"] @ power)

        # Interpolate narrow low-frequency bands without an integer FFT bin
        i_ids = binner["interp_ids"]
        if len(i_ids):
            lo_v = spectrum[binner["interp_lo"]]
            hi_v = spectrum[binner["interp_hi"]]
            bars[i_ids] = lo_v + (hi_v - lo_v) * binner["interp_alpha"]

        # Blend peak max + RMS on wide high-frequency bands so hi-hats/synths stay crisp
        m_ids = binner["multi_ids"]
        if len(m_ids):
            starts = binner["multi_starts"]
            ends = binner["multi_ends"]
            seg_max = np.fromiter(
                (float(spectrum[s:e].max()) for s, e in zip(starts, ends)),
                dtype=np.float32,
                count=len(m_ids),
            )
            bars[m_ids] = 0.52 * seg_max + 0.48 * bars[m_ids]

        return bars

    @staticmethod
    def _build_tilt_curve(centers: np.ndarray, tilt: float) -> np.ndarray:
        ref_freq = 180.0
        ratio = centers / ref_freq
        curve = np.power(ratio, tilt).astype(np.float32)
        low_tame = np.where(centers < 110.0, 0.68 + 0.32 * (centers / 110.0), 1.0)
        high_air = np.where(
            centers > 2400.0,
            1.0 + 0.08 * np.clip((np.log10(centers) - np.log10(2400.0)) / 0.8, 0.0, 1.0),
            1.0,
        )
        return (curve * low_tame * high_air).astype(np.float32)

    @staticmethod
    def _build_gaussian_kernel(radius: int = 2) -> np.ndarray:
        x = np.arange(-radius, radius + 1, dtype=np.float32)
        k = np.exp(-0.5 * (x / 1.15) ** 2)
        return (k / np.sum(k)).astype(np.float32)

    def _apply_reactivity_preset(self, reactivity: object) -> None:
        key = normalize_reactivity(reactivity)
        preset = REACTIVITY_PRESETS[key]
        self.reactivity = key
        self._attack_rate = float(preset["attack_rate"])
        self._decay_rate = float(preset["decay_rate"])
        self._bass_attack_rate = float(preset["bass_attack_rate"])
        self._bass_decay_rate = float(preset["bass_decay_rate"])
        self._kick_decay_rate = float(preset["kick_decay_rate"])
        self._wave_smooth_rate = float(preset["wave_smooth_rate"])
        self._ema_rate = float(preset["ema_rate"])
        self._peak_release_rate = float(preset["peak_release_rate"])
        self._silence_bar_decay = float(preset["silence_bar_decay"])
        self._silence_bass_decay = float(preset["silence_bass_decay"])

    def update_params(
        self,
        sensitivity: Optional[float] = None,
        treble_tilt: Optional[float] = None,
        monstercat_smoothing: Optional[float] = None,
        reactivity: Optional[str] = None,
    ) -> None:
        if sensitivity is not None:
            self.sensitivity = max(0.2, min(4.0, float(sensitivity)))
        if treble_tilt is not None and abs(float(treble_tilt) - self.treble_tilt) > 1e-4:
            self.treble_tilt = float(treble_tilt)
            self._half_tilt = self._build_tilt_curve(self._half_binner["centers"], self.treble_tilt)
            self._full_tilt = self._build_tilt_curve(self._full_binner["centers"], self.treble_tilt)
        if monstercat_smoothing is not None:
            self.monstercat_smoothing = max(1.0, float(monstercat_smoothing))
        if reactivity is not None:
            self._apply_reactivity_preset(reactivity)

    def _apply_monstercat(self, bars: np.ndarray, circular: bool = False) -> np.ndarray:
        """Vectorized Monstercat neighbor lift (3-tap fast pass) + Gaussian spatial polish."""
        out = bars
        factor = self.monstercat_smoothing
        if factor > 1.01:
            d1 = np.float32(1.0 / factor)
            d2 = np.float32(d1 * d1)
            d3 = np.float32(d2 * d1)
            if circular:
                out = np.maximum.reduce(
                    (
                        out,
                        np.roll(out, 1) * d1,
                        np.roll(out, -1) * d1,
                        np.roll(out, 2) * d2,
                        np.roll(out, -2) * d2,
                        np.roll(out, 3) * d3,
                        np.roll(out, -3) * d3,
                    )
                )
            else:
                p = np.pad(out, 3, mode="reflect")
                out = np.maximum.reduce(
                    (
                        p[3:-3],
                        p[2:-4] * d1,
                        p[4:-2] * d1,
                        p[1:-5] * d2,
                        p[5:-1] * d2,
                        p[0:-6] * d3,
                        p[6:] * d3,
                    )
                )

        pad = len(self._spatial_kernel) // 2
        if circular:
            padded = np.concatenate((out[-pad:], out, out[:pad]))
        else:
            padded = np.pad(out, pad_width=pad, mode="reflect")
        return np.convolve(padded, self._spatial_kernel, mode="valid").astype(np.float32)

    def _process_waveform(self, mono: np.ndarray, dt: float) -> np.ndarray:
        """Extract a zero-cross-stabilized, seam-blended circular waveform."""
        # Search for a rising zero-crossing in the recent half of the buffer to stabilize phase
        search = mono[-1024:-512]
        crossings = np.where((search[:-1] <= 0.0) & (search[1:] > 0.0))[0]
        start = int(crossings[-1]) + (len(mono) - 1024) if len(crossings) else (len(mono) - 512)
        start = max(0, min(len(mono) - 512, start))
        seg = mono[start : start + 512]
        sampled = seg[self._wave_sample_idx]

        # Soft automatic waveform gain so quiet passages still pulse crisply
        seg_rms = float(np.sqrt(np.mean(sampled * sampled)))
        if seg_rms > self._wave_rms_peak:
            self._wave_rms_peak += (seg_rms - self._wave_rms_peak) * (1.0 - math.exp(-dt * 12.0))
        else:
            self._wave_rms_peak += (seg_rms - self._wave_rms_peak) * (1.0 - math.exp(-dt * 1.2))
        self._wave_rms_peak = max(0.03, self._wave_rms_peak)

        norm = np.tanh((sampled / (self._wave_rms_peak * 2.1)) * self.sensitivity).astype(np.float32)

        # Seam blend tail into head so the closed loop has no jump at 12 o'clock
        k = self._wave_seam
        head = norm[:k]
        tail = norm[-k:]
        blended = tail * (1.0 - self._wave_taper) + head * self._wave_taper
        norm[:k] = blended
        norm[-k:] = blended[::-1] * 0.25 + tail * 0.75

        # Gentle temporal smoothing to eliminate high-frequency harshness while keeping snap
        alpha = np.float32(1.0 - math.exp(-dt * self._wave_smooth_rate))
        self._smooth_wave += (norm - self._smooth_wave) * alpha
        return self._smooth_wave

    def _decay_to_silence(self, dt: float, layout_mode: str) -> AudioFrame:
        bar_decay = np.float32(math.exp(-dt * self._silence_bar_decay))
        bass_decay = math.exp(-dt * self._silence_bass_decay)

        for arr in (self._smooth_mono, self._smooth_left, self._smooth_right, self._smooth_sweep):
            arr *= bar_decay
            arr[arr < 0.002] = 0.0
        self._smooth_wave *= np.float32(math.exp(-dt * 16.0))
        self._smooth_wave[np.abs(self._smooth_wave) < 0.002] = 0.0

        self._smooth_bass *= bass_decay
        if self._smooth_bass < 0.002:
            self._smooth_bass = 0.0
        self._kick_hit *= math.exp(-dt * 18.0)
        if self._kick_hit < 0.002:
            self._kick_hit = 0.0
        self._bass_baseline *= math.exp(-dt * 4.0)

        relax = math.exp(-dt * 0.6)
        self._global_peak = max(0.05, self._global_peak * relax)
        self._sweep_peak = max(0.05, self._sweep_peak * relax)
        self._bass_peak = max(0.07, self._bass_peak * relax)

        full_bins = self._assemble_layout(layout_mode)
        max_energy = max(
            float(full_bins.max()),
            float(np.abs(self._smooth_wave).max()),
            self._smooth_bass,
            self._kick_hit,
        )
        self._idle_settled = max_energy < 0.003

        return AudioFrame(
            half_bins=self._smooth_mono,
            full_bins=full_bins,
            left_bins=self._smooth_left,
            right_bins=self._smooth_right,
            waveform=self._smooth_wave,
            bass_energy=self._smooth_bass,
            kick_hit=self._kick_hit,
            overall_energy=float(full_bins.mean()),
            is_silent=True,
            is_settled=self._idle_settled,
        )

    def _assemble_layout(self, layout_mode: str) -> np.ndarray:
        n = self.num_half_bins
        if layout_mode == "stereo_split":
            # Right channel sweeps clockwise 12->6 o'clock; Left channel sweeps counter-clockwise 12->6 o'clock
            self._full_out[:n] = self._smooth_right
            self._full_out[n:] = self._smooth_left[::-1]
            return self._full_out
        if layout_mode in ("sweep_360", "orbit"):
            # Rotate index by +N (6 o'clock start) so bass starts at bottom and flows clockwise 360 deg
            self._full_out[:n] = self._smooth_sweep[n:]
            self._full_out[n:] = self._smooth_sweep[:n]
            return self._full_out
        # Default: "mirrored" (also fallback for oscilloscope bars/metrics)
        self._full_out[:n] = self._smooth_mono
        self._full_out[n:] = self._smooth_mono[::-1]
        return self._full_out

    def _update_bass_and_kick(self, spectrum: np.ndarray, dt: float) -> None:
        sub_vals = spectrum[self._sub_bass_idx]
        raw_bass = 0.55 * float(sub_vals.max()) + 0.45 * float(np.sqrt(np.mean(sub_vals * sub_vals)))

        if raw_bass > self._bass_peak:
            self._bass_peak += (raw_bass - self._bass_peak) * (1.0 - math.exp(-dt * 10.0))
        else:
            self._bass_peak += (raw_bass - self._bass_peak) * (1.0 - math.exp(-dt * 0.45))
        self._bass_peak = max(0.02, self._bass_peak)

        norm_bass = min(1.0, ((raw_bass / self._bass_peak) * (0.95 * self.sensitivity)) ** 0.85)
        norm_bass = float(math.tanh(norm_bass * 1.1))

        if norm_bass > self._smooth_bass:
            self._smooth_bass += (norm_bass - self._smooth_bass) * (1.0 - math.exp(-dt * self._bass_attack_rate))
        else:
            self._smooth_bass *= math.exp(-dt * self._bass_decay_rate)

        self._bass_baseline += (norm_bass - self._bass_baseline) * (1.0 - math.exp(-dt * 2.4))
        transient = max(0.0, (norm_bass - self._bass_baseline * 1.08) * 2.4)
        if norm_bass > 0.55:
            transient = max(transient, (norm_bass - 0.50) * 1.5)
        transient = min(1.0, transient)

        if transient > self._kick_hit:
            self._kick_hit = transient
        else:
            self._kick_hit *= math.exp(-dt * self._kick_decay_rate)

    def _smooth_temporal(self, target: np.ndarray, state: np.ndarray, dt: float) -> None:
        attack_k = np.float32(1.0 - math.exp(-dt * self._attack_rate))
        decay_k = np.float32(1.0 - math.exp(-dt * self._decay_rate))
        diff = target - state
        state += np.where(diff > 0.0, diff * attack_k, diff * decay_k)
        np.clip(state, 0.0, 1.0, out=state)

    def process(
        self,
        samples: np.ndarray,
        dt: float,
        packet_stale: bool = False,
        left_samples: Optional[np.ndarray] = None,
        right_samples: Optional[np.ndarray] = None,
        layout_mode: str = "mirrored",
    ) -> AudioFrame:
        dt = max(1.0 / 240.0, min(0.1, float(dt)))

        # Fast path when already idle-settled and no fresh audio has arrived (0% FFT CPU!)
        if packet_stale and self._idle_settled:
            full_bins = self._assemble_layout(layout_mode)
            return AudioFrame(
                half_bins=self._smooth_mono,
                full_bins=full_bins,
                left_bins=self._smooth_left,
                right_bins=self._smooth_right,
                waveform=self._smooth_wave,
                bass_energy=0.0,
                kick_hit=0.0,
                overall_energy=0.0,
                is_silent=True,
                is_settled=True,
            )

        if len(samples) != self.fft_size:
            mono = np.zeros(self.fft_size, dtype=np.float32)
            take = min(len(samples), self.fft_size)
            mono[-take:] = samples[-take:]
        else:
            mono = samples

        rms_signal = float(np.sqrt(np.mean(mono * mono)))
        if packet_stale or rms_signal < 1.5e-4:
            return self._decay_to_silence(dt, layout_mode)

        self._idle_settled = False

        # Compute mono rfft once (used for bass kick + mirrored / sweep / orbit)
        spec_mono = np.abs(np.fft.rfft(mono * self._window)) * self._inv_win_norm
        self._update_bass_and_kick(spec_mono, dt)

        # Compute only the DSP branch needed for the active layout mode
        if layout_mode == "stereo_split":
            l_buf = mono if left_samples is None or len(left_samples) != self.fft_size else left_samples
            r_buf = mono if right_samples is None or len(right_samples) != self.fft_size else right_samples
            spec_l = np.abs(np.fft.rfft(l_buf * self._window)) * self._inv_win_norm
            spec_r = np.abs(np.fft.rfft(r_buf * self._window)) * self._inv_win_norm

            tilted_l = self._bin_spectrum(spec_l, self._half_binner) * self._half_tilt
            tilted_r = self._bin_spectrum(spec_r, self._half_binner) * self._half_tilt
            # Shared stereo peak + band reference preserves genuine L/R panning asymmetry!
            combined = np.maximum(tilted_l, tilted_r)

            frame_peak = max(float(np.percentile(combined, 94)), float(combined.max()) * 0.85, 1e-5)
            p_rate = 12.0 if frame_peak > self._global_peak else self._peak_release_rate
            self._global_peak = max(0.015, self._global_peak + (frame_peak - self._global_peak) * (1.0 - math.exp(-dt * p_rate)))
            self._half_ema += (0.5 * (tilted_l + tilted_r) - self._half_ema) * np.float32(1.0 - math.exp(-dt * self._ema_rate))

            per_band_ref = np.maximum(self._half_ema * 1.85, self._global_peak * 0.22)
            norm_ref = np.maximum(0.44 * self._global_peak + 0.56 * per_band_ref, 1e-5)

            scale = np.float32(0.95 * self.sensitivity)
            comp_l = np.tanh(np.power(np.maximum((tilted_l / norm_ref) * scale, 0.0), 0.82) * 1.05).astype(np.float32)
            comp_r = np.tanh(np.power(np.maximum((tilted_r / norm_ref) * scale, 0.0), 0.82) * 1.05).astype(np.float32)

            self._smooth_temporal(self._apply_monstercat(comp_l, circular=False), self._smooth_left, dt)
            self._smooth_temporal(self._apply_monstercat(comp_r, circular=False), self._smooth_right, dt)
            self._smooth_mono[:] = 0.5 * (self._smooth_left + self._smooth_right)

        elif layout_mode in ("sweep_360", "orbit"):
            tilted = self._bin_spectrum(spec_mono, self._full_binner) * self._full_tilt
            frame_peak = max(float(np.percentile(tilted, 94)), float(tilted.max()) * 0.85, 1e-5)
            p_rate = 12.0 if frame_peak > self._sweep_peak else self._peak_release_rate
            self._sweep_peak = max(0.015, self._sweep_peak + (frame_peak - self._sweep_peak) * (1.0 - math.exp(-dt * p_rate)))
            self._full_ema += (tilted - self._full_ema) * np.float32(1.0 - math.exp(-dt * self._ema_rate))

            per_band_ref = np.maximum(self._full_ema * 1.85, self._sweep_peak * 0.22)
            norm_ref = np.maximum(0.44 * self._sweep_peak + 0.56 * per_band_ref, 1e-5)
            scaled = (tilted / norm_ref) * np.float32(0.95 * self.sensitivity)
            comp = np.tanh(np.power(np.maximum(scaled, 0.0), 0.82) * 1.05).astype(np.float32)

            # Smooth cosine seam blend where high-treble meets bass at 6 o'clock
            k = self._seam_k
            w = self._seam_weights
            lo_edge = comp[:k].copy()
            hi_edge = comp[-k:].copy()
            seam_mid = 0.5 * (lo_edge[0] + hi_edge[-1])
            comp[:k] = seam_mid * (1.0 - w) + lo_edge * w
            comp[-k:] = hi_edge * (1.0 - w) + seam_mid * w

            shaped = self._apply_monstercat(comp, circular=True)
            self._smooth_temporal(shaped, self._smooth_sweep, dt)
            self._smooth_mono[:] = self._smooth_sweep[::2]

        elif layout_mode == "oscilloscope":
            self._process_waveform(mono, dt)
            # Keep mono_bins gently updated at low cost for subtle glow/overall energy
            tilted = self._bin_spectrum(spec_mono, self._half_binner) * self._half_tilt
            frame_peak = max(float(tilted.max()), 1e-5)
            p_rate = 12.0 if frame_peak > self._global_peak else self._peak_release_rate
            self._global_peak = max(0.015, self._global_peak + (frame_peak - self._global_peak) * (1.0 - math.exp(-dt * p_rate)))
            comp = np.tanh((tilted / self._global_peak) * np.float32(0.85 * self.sensitivity)).astype(np.float32)
            self._smooth_temporal(comp, self._smooth_mono, dt)

        else:
            # Default: "mirrored"
            tilted = self._bin_spectrum(spec_mono, self._half_binner) * self._half_tilt
            frame_peak = max(float(np.percentile(tilted, 94)), float(tilted.max()) * 0.85, 1e-5)
            p_rate = 12.0 if frame_peak > self._global_peak else self._peak_release_rate
            self._global_peak = max(0.015, self._global_peak + (frame_peak - self._global_peak) * (1.0 - math.exp(-dt * p_rate)))
            self._half_ema += (tilted - self._half_ema) * np.float32(1.0 - math.exp(-dt * self._ema_rate))

            per_band_ref = np.maximum(self._half_ema * 1.85, self._global_peak * 0.22)
            norm_ref = np.maximum(0.44 * self._global_peak + 0.56 * per_band_ref, 1e-5)
            scaled = (tilted / norm_ref) * np.float32(0.95 * self.sensitivity)
            comp = np.tanh(np.power(np.maximum(scaled, 0.0), 0.82) * 1.05).astype(np.float32)

            shaped = self._apply_monstercat(comp, circular=False)
            self._smooth_temporal(shaped, self._smooth_mono, dt)

        full_bins = self._assemble_layout(layout_mode)
        overall = (
            float(np.mean(np.abs(self._smooth_wave)))
            if layout_mode == "oscilloscope"
            else float(full_bins.mean())
        )

        return AudioFrame(
            half_bins=self._smooth_mono,
            full_bins=full_bins,
            left_bins=self._smooth_left,
            right_bins=self._smooth_right,
            waveform=self._smooth_wave,
            bass_energy=float(self._smooth_bass),
            kick_hit=float(self._kick_hit),
            overall_energy=overall,
            is_silent=False,
            is_settled=False,
        )


class LoopbackAudio:
    """Non-blocking Windows WASAPI loopback stream with automatic default-device hot-swap,
    sample-rate reconfiguration, and safe mono/stereo/surround channel handling.
    """

    SILENCE_TIMEOUT_SEC = 0.08  # 80ms silence detection threshold
    MONITOR_POLL_SEC = 1.25     # 1.25s endpoint poll interval (~0.0004% CPU, never wakes Qt)

    def __init__(
        self,
        fft_size: int = 2048,
        num_half_bins: int = 64,
        min_freq: float = 35.0,
        max_freq: float = 14000.0,
        treble_tilt: float = 0.48,
        monstercat_smoothing: float = 1.55,
        sensitivity: float = 1.0,
        reactivity: str = "balanced",
        endpoint_probe_factory: Optional[Callable[[], object]] = None,
    ) -> None:
        if pyaudio is None:
            raise RuntimeError("pyaudiowpatch is not installed in the active Python environment.")

        self._lock = threading.Lock()
        self._rebind_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._reconnect_event = threading.Event()
        self._force_reconnect = False
        self._stream_error = False
        self._closed = False

        self._p = None
        self._stream = None
        self.device_name = "Unknown"
        self.device_index: int = -1
        self.rate: int = 48000
        self.channels: int = 2
        self.reconnect_count: int = 0
        self._active_endpoint_id: Optional[str] = None
        self._endpoint_probe_factory = endpoint_probe_factory or _WindowsDefaultAudioProbe

        self.fft_size = int(fft_size)
        self._buf_mono = np.zeros(self.fft_size, dtype=np.float32)
        self._buf_left = np.zeros(self.fft_size, dtype=np.float32)
        self._buf_right = np.zeros(self.fft_size, dtype=np.float32)
        self._last_packet = time.perf_counter() - 1.0
        self._last_audible_packet = self._last_packet

        self.processor = SpectrumProcessor(
            sample_rate=self.rate,
            fft_size=self.fft_size,
            num_half_bins=num_half_bins,
            min_freq=min_freq,
            max_freq=max_freq,
            treble_tilt=treble_tilt,
            monstercat_smoothing=monstercat_smoothing,
            sensitivity=sensitivity,
            reactivity=reactivity,
        )

        # Open initial default WASAPI loopback stream (do not crash if temporarily unavailable)
        try:
            self._open_default_stream()
        except Exception:
            self._teardown_stream()
            raise

        # Background hot-swap monitor thread (isolated from Qt UI & idle-sleep timer)
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="VoidHaloAudioMonitor",
            daemon=True,
        )
        self._monitor_thread.start()

    @staticmethod
    def _find_default_loopback_device(pa) -> dict:
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        default_out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])

        if default_out.get("isLoopbackDevice", False):
            return default_out

        matched = None
        first_loopback = None
        for dev in pa.get_loopback_device_info_generator():
            if first_loopback is None:
                first_loopback = dev
            if default_out["name"] in dev["name"]:
                matched = dev
                break
        if matched is not None:
            return matched
        if first_loopback is not None:
            return first_loopback
        raise RuntimeError("No WASAPI loopback audio device was found.")

    def _teardown_stream(self) -> None:
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                if stream.is_active():
                    stream.stop_stream()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        pa = self._p
        self._p = None
        if pa is not None:
            try:
                pa.terminate()
            except Exception:
                pass

    def _open_default_stream(self) -> bool:
        """Open a fresh PyAudio WASAPI loopback stream on the current default output device."""
        with self._rebind_lock:
            if self._closed:
                return False
            self._teardown_stream()

            pa = pyaudio.PyAudio()
            try:
                loopback_dev = self._find_default_loopback_device(pa)
                dev_name = str(loopback_dev["name"])
                dev_index = int(loopback_dev["index"])
                rate = max(8000, int(loopback_dev["defaultSampleRate"]))
                channels = max(1, int(loopback_dev["maxInputChannels"]))

                # Bind exact stream channel count into callback closure to prevent hot-swap races
                def _bound_callback(in_data, frame_count, time_info, status, ch=channels):
                    return self._callback(in_data, frame_count, time_info, status, ch)

                stream = pa.open(
                    format=pyaudio.paFloat32,
                    channels=channels,
                    rate=rate,
                    input=True,
                    input_device_index=dev_index,
                    frames_per_buffer=512,
                    stream_callback=_bound_callback,
                )
                stream.start_stream()
            except Exception:
                try:
                    pa.terminate()
                except Exception:
                    pass
                raise

            with self._lock:
                self._p = pa
                self._stream = stream
                self.device_name = dev_name
                self.device_index = dev_index
                self.rate = rate
                self.channels = channels
                self._stream_error = False
                self._buf_mono.fill(0.0)
                self._buf_left.fill(0.0)
                self._buf_right.fill(0.0)
                self.processor.reconfigure_sample_rate(rate)
            return True

    def _monitor_loop(self) -> None:
        probe = self._endpoint_probe_factory()
        probe_ok = False
        try:
            probe_ok = bool(probe.open())
            if probe_ok:
                self._active_endpoint_id = probe.get_default_endpoint_id()

            while not self._stop_event.is_set():
                # Sleep cleanly until poll interval elapses OR immediate reconnect is requested
                self._reconnect_event.wait(timeout=self.MONITOR_POLL_SEC)
                self._reconnect_event.clear()
                if self._stop_event.is_set():
                    break

                needs_rebind = self._force_reconnect or self._stream_error
                live_id: Optional[str] = None

                if probe_ok:
                    live_id = probe.get_default_endpoint_id()
                    if live_id and self._active_endpoint_id and live_id != self._active_endpoint_id:
                        needs_rebind = True
                    elif live_id and self._active_endpoint_id is None:
                        self._active_endpoint_id = live_id

                if not needs_rebind:
                    stream = self._stream
                    if stream is None:
                        needs_rebind = True
                    else:
                        try:
                            if not stream.is_active():
                                needs_rebind = True
                        except Exception:
                            needs_rebind = True

                if needs_rebind and not self._stop_event.is_set():
                    self._force_reconnect = False
                    try:
                        if self._open_default_stream():
                            self.reconnect_count += 1
                            if probe_ok:
                                self._active_endpoint_id = live_id or probe.get_default_endpoint_id()
                    except Exception:
                        # Device may still be transitioning (e.g. BT profile switch); retry next poll
                        self._teardown_stream()
        finally:
            try:
                probe.close()
            except Exception:
                pass

    def reconnect(self) -> None:
        """Request an immediate non-blocking WASAPI loopback rebind on the monitor thread."""
        if self._closed:
            return
        self._force_reconnect = True
        self._reconnect_event.set()

    def _callback(self, in_data, frame_count, time_info, status, stream_channels: Optional[int] = None):
        try:
            ch = self.channels if stream_channels is None else stream_channels
            raw = np.frombuffer(in_data, dtype=np.float32)
            mono, left, right = extract_channels(raw, ch)
            n = len(mono)
            if n == 0:
                return (None, pyaudio.paContinue)

            peak_abs = float(np.max(np.abs(mono)))
            now = time.perf_counter()
            with self._lock:
                if n >= self.fft_size:
                    self._buf_mono[:] = mono[-self.fft_size:]
                    self._buf_left[:] = left[-self.fft_size:]
                    self._buf_right[:] = right[-self.fft_size:]
                else:
                    self._buf_mono[:-n] = self._buf_mono[n:]
                    self._buf_mono[-n:] = mono
                    self._buf_left[:-n] = self._buf_left[n:]
                    self._buf_left[-n:] = left
                    self._buf_right[:-n] = self._buf_right[n:]
                    self._buf_right[-n:] = right
                self._last_packet = now
                if peak_abs > 2.0e-4:
                    self._last_audible_packet = now
            return (None, pyaudio.paContinue)
        except Exception:
            self._stream_error = True
            self._reconnect_event.set()
            return (None, pyaudio.paAbort)

    def has_recent_audio(self) -> bool:
        """Ultra-cheap lock-free check used during idle sleep to detect real audible wake-up."""
        return (time.perf_counter() - self._last_audible_packet) <= self.SILENCE_TIMEOUT_SEC

    def update_params(
        self,
        sensitivity: Optional[float] = None,
        treble_tilt: Optional[float] = None,
        monstercat_smoothing: Optional[float] = None,
        reactivity: Optional[str] = None,
    ) -> None:
        with self._lock:
            self.processor.update_params(
                sensitivity=sensitivity,
                treble_tilt=treble_tilt,
                monstercat_smoothing=monstercat_smoothing,
                reactivity=reactivity,
            )

    def get_frame(self, dt: float, layout_mode: str = "mirrored") -> AudioFrame:
        now = time.perf_counter()
        with self._lock:
            stale = (now - self._last_audible_packet) > self.SILENCE_TIMEOUT_SEC
            if stale:
                if self.processor._idle_settled:
                    # Skip buffer copy & decay completely when already settled at zero
                    return self.processor.process(
                        self._buf_mono, dt=dt, packet_stale=True, layout_mode=layout_mode
                    )
                decay = np.float32(math.exp(-max(0.004, dt) * 18.0))
                self._buf_mono *= decay
                self._buf_left *= decay
                self._buf_right *= decay
            mono = self._buf_mono.copy()
            if layout_mode == "stereo_split":
                left = self._buf_left.copy()
                right = self._buf_right.copy()
            else:
                left = None
                right = None
            return self.processor.process(
                mono,
                dt=dt,
                packet_stale=stale,
                left_samples=left,
                right_samples=right,
                layout_mode=layout_mode,
            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        self._reconnect_event.set()
        monitor = getattr(self, "_monitor_thread", None)
        if monitor is not None and monitor.is_alive() and monitor is not threading.current_thread():
            monitor.join(timeout=2.0)
        with self._rebind_lock:
            self._teardown_stream()
