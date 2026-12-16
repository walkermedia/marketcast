"""Basic broadcast audio processing for the program output, 48 kHz stereo float32 blocks.

Chain: rumble filter (high-pass) -> bass (low shelf) -> AGC (slow level riding, gated in
silence) -> compressor (wideband, stereo-linked) -> look-ahead peak limiter (never above the
ceiling). Presets set the AGC and compressor; the ceiling, bass and AGC switch are separate.
Everything is block-based numpy; the filters use scipy when it's installed (they're skipped,
with a warning, when it isn't). Latency: the limiter's look-ahead, about 15 ms.
"""
from __future__ import annotations

import logging
import math

import numpy as np

log = logging.getLogger("onair.processing")

SR = 48000
LOOK = 720                         # limiter look-ahead and attack: 15 ms
HOLD = 480                         # limiter hold before release: 10 ms

PRESETS = {
    #           compressor                            AGC
    "light":  {"threshold": -14.0, "ratio": 2.0, "attack": 0.030, "release": 0.40, "agc_range": 6.0, "makeup": 1.0},
    "medium": {"threshold": -18.0, "ratio": 3.0, "attack": 0.020, "release": 0.25, "agc_range": 9.0, "makeup": 3.0},
    "heavy":  {"threshold": -22.0, "ratio": 5.0, "attack": 0.010, "release": 0.15, "agc_range": 12.0, "makeup": 6.0},
}
DEFAULTS = {"on": False, "apply_to": "stream", "preset": "medium", "agc": True, "target_db": -18.0,
            "ceiling_db": -1.0, "bass_db": 0.0, "highpass_hz": 40}

try:
    from scipy.signal import butter, sosfilt
except ImportError:  # pragma: no cover - the onair image has scipy
    butter = sosfilt = None


def _low_shelf(f0: float, gain_db: float) -> np.ndarray:
    """RBJ cookbook low shelf (S = 1) as one second-order section."""
    a = 10 ** (gain_db / 40)
    w = 2 * math.pi * f0 / SR
    cw, alpha = math.cos(w), math.sin(w) / 2 * math.sqrt(2)
    sa = 2 * math.sqrt(a) * alpha
    b0, b1, b2 = a * ((a + 1) - (a - 1) * cw + sa), 2 * a * ((a - 1) - (a + 1) * cw), a * ((a + 1) - (a - 1) * cw - sa)
    a0, a1, a2 = (a + 1) + (a - 1) * cw + sa, -2 * ((a - 1) + (a + 1) * cw), (a + 1) + (a - 1) * cw - sa
    return np.array([[b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]])


def db(x: float) -> float:
    return 20 * math.log10(max(x, 1e-9))


class Processor:
    def __init__(self, cfg: dict | None = None):
        c = {**DEFAULTS, **(cfg or {})}
        p = PRESETS.get(c.get("preset") or "medium", PRESETS["medium"])
        self.threshold, self.ratio = p["threshold"], p["ratio"]
        self.attack, self.release = p["attack"], p["release"]
        self.agc_on, self.agc_range = bool(c.get("agc", True)), p["agc_range"]
        self.target = float(c.get("target_db", -18.0))
        self.ceiling = 10 ** (min(0.0, float(c.get("ceiling_db", -1.0))) / 20)
        self.makeup = p["makeup"]
        # filters
        sos = []
        if butter is not None:
            hp = float(c.get("highpass_hz") or 0)
            if hp > 0:
                sos.append(butter(2, hp, "highpass", fs=SR, output="sos"))
            bass = float(c.get("bass_db") or 0)
            if bass:
                sos.append(_low_shelf(120.0, max(-6.0, min(9.0, bass))))
        elif c.get("highpass_hz") or c.get("bass_db"):
            log.warning("scipy isn't installed: the rumble filter and bass are off")
        self.sos = np.concatenate(sos) if sos else None
        self.zi = np.zeros((len(self.sos), 2, 2)) if self.sos is not None else None
        # state
        self.agc_db = 0.0                     # current AGC gain
        self.agc_level = None                 # slow average of the gated level (dB)
        self.comp_db = 0.0                    # current compressor gain reduction (<= 0)
        self.last_gain = 1.0                  # gain at the end of the previous block (for ramps)
        self.r_prev = np.ones(LOOK + HOLD - 1 + LOOK - 1, np.float32)
        self.x_prev = np.zeros((LOOK - 1, 2), np.float32)
        self.meter = {"agc_db": 0.0, "comp_db": 0.0, "limit_db": 0.0, "out_db": -120.0}

    # ------------------------------------------------------------ stages
    def _filters(self, x):
        if self.sos is None:
            return x
        y, self.zi = sosfilt(self.sos, x, axis=0, zi=self.zi)
        return y.astype(np.float32)

    def _levels(self, x, n):
        rms = float(np.sqrt(np.mean(np.square(x)))) if n else 0.0
        level = db(rms)
        dt = n / SR
        # AGC: rides the slow average toward the target, only while there's programme (gate -45 dBFS)
        if self.agc_on and level > -45:
            k = 1 - math.exp(-dt / 3.0)
            self.agc_level = level if self.agc_level is None else self.agc_level + k * (level - self.agc_level)
            want = max(-self.agc_range, min(self.agc_range, self.target - self.agc_level))
            step = 3.0 * dt                                       # at most 3 dB a second
            self.agc_db += max(-step, min(step, want - self.agc_db))
        # compressor on the level after AGC, soft 6 dB knee
        lv = level + self.agc_db
        over = lv - self.threshold
        if over <= -3:
            want = 0.0
        elif over < 3:
            want = -(1 - 1 / self.ratio) * (over + 3) ** 2 / 12
        else:
            want = -(1 - 1 / self.ratio) * over
        tau = self.attack if want < self.comp_db else self.release
        self.comp_db += (want - self.comp_db) * (1 - math.exp(-dt / tau))
        return 10 ** ((self.agc_db + self.comp_db + self.makeup) / 20)

    def _limit(self, x):
        """Look-ahead limiter: gain <= ceiling/|peak| at every sample, ramped down over the LOOK samples
        before a peak, held HOLD samples after it, then ramped back up over LOOK. Output is delayed
        LOOK - 1 samples. (Output sample k lines up with r_all[k + W - 1]: every min window averaged
        into its gain covers it.)"""
        n = x.shape[0]
        W, S = LOOK + HOLD, LOOK                     # min window (look-ahead + hold), smoothing length
        peak = np.max(np.abs(x), axis=1)
        r = np.minimum(1.0, self.ceiling / np.maximum(peak, 1e-9)).astype(np.float32)
        r_all = np.concatenate([self.r_prev, r])
        x_all = np.concatenate([self.x_prev, x])
        m = np.lib.stride_tricks.sliding_window_view(r_all, W).min(axis=1)      # forward min over W
        c = np.concatenate([[0.0], np.cumsum(m, dtype=np.float64)])
        g = ((c[S:S + n] - c[:n]) / S).astype(np.float32)                    # backward mean over S
        y = x_all[:n] * g[:, None]
        keep = W - 1 + S - 1
        self.r_prev = r_all[-keep:]
        self.x_prev = x_all[n:]
        self.meter["limit_db"] = db(float(g.min())) if n else 0.0
        return np.clip(y, -self.ceiling, self.ceiling)

    # ------------------------------------------------------------ public
    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, np.float32)
        n = x.shape[0]
        if not n:
            return x
        x = self._filters(x)
        gain = self._levels(x, n)
        ramp = np.linspace(self.last_gain, gain, n, endpoint=False, dtype=np.float32) if gain != self.last_gain \
            else np.float32(gain)
        self.last_gain = gain
        y = self._limit(x * (ramp[:, None] if np.ndim(ramp) else ramp))
        self.meter.update(agc_db=round(self.agc_db, 1), comp_db=round(self.comp_db, 1),
                          out_db=round(db(float(np.sqrt(np.mean(np.square(y))))), 1))
        return y

    @property
    def latency(self) -> int:
        return LOOK - 1
