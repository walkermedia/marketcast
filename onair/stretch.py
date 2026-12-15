"""Real-time tempo change without a pitch change (WSOLA), for timing hours to the second.

A song plays `rate` times as fast: 1.03 squeezes it 3 % shorter, 0.97 stretches it 3 %
longer, with voices and instruments at their normal pitch. It works a 10 ms hop at a
time on the decoded int16 audio, so the rate can be set (or changed) the moment a
song starts and no second decode is needed.

Each hop takes a 20 ms window of input from near where the song "should" be
(advancing `rate` × 10 ms per hop), shifted by up to ±5 ms to where it lines up best
with how the previous window carried on, and overlap-adds it with a Hann window. At
rate 1.0 the best shift is always zero and the output is the input exactly.
"""
from __future__ import annotations

import numpy as np

H = 480                 # hop: 10 ms at 48 kHz
N = 2 * H               # window
TOL = 240               # how far a window may shift to line up (5 ms)
_WIN = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N) / N)).astype(np.float32)   # periodic Hann: halves sum to 1
_DEC = 4                # the coarse search runs on every 4th sample


class Stretcher:
    """Reads a song (int16 [n, 2]) from `start` at `rate`, a hop at a time."""

    def __init__(self, data: np.ndarray, start: int, rate: float):
        self.data = data
        self.rate = float(rate)
        self.ipos = float(start)          # where the next window ideally starts (input frames)
        self.prev = start - H             # where the last window started: the first output is the input as is
        self.tail = self._frame(start - H)[H:]
        self.buf = np.zeros((0, 2), np.float32)

    def _seg(self, a: int, n: int) -> np.ndarray:
        """Input frames [a, a+n) as float, zero outside the song."""
        out = np.zeros((n, 2), np.float32)
        lo, hi = max(a, 0), min(a + n, self.data.shape[0])
        if hi > lo:
            out[lo - a:hi - a] = self.data[lo:hi]
        return out * (1.0 / 32768.0)

    def _frame(self, a: int) -> np.ndarray:
        return self._seg(a, N) * _WIN[:, None]

    def _best(self, ideal: int) -> int:
        """The window start near `ideal` that best continues the previous window."""
        nat = self._seg(self.prev + H, N).sum(1)            # how the last window naturally carries on
        lo = ideal - TOL
        cand = self._seg(lo, N + 2 * TOL).sum(1)
        # coarse search on decimated audio, then refine around the winner
        n_d, c_d = nat[::_DEC], cand[::_DEC]
        if not n_d.any():
            return ideal
        corr = np.correlate(c_d, n_d, "valid")
        energy = np.sqrt(np.convolve(c_d * c_d, np.ones(len(n_d), np.float32), "valid")) + 1e-9
        k = int(np.argmax(corr / energy)) * _DEC
        best, score = k, -np.inf
        for j in range(max(0, k - _DEC), min(2 * TOL, k + _DEC) + 1):
            w = cand[j:j + N]
            s = float(np.dot(w, nat)) / (float(np.sqrt(np.dot(w, w))) + 1e-9)
            if s > score:
                best, score = j, s
        return lo + best

    def _hop(self) -> None:
        ideal = int(round(self.ipos))
        a = ideal if self.rate == 1.0 else self._best(ideal)
        fr = self._frame(a)
        out = self.tail + fr[:H]
        self.tail = fr[H:]
        self.prev = a
        self.ipos += H * self.rate
        self.buf = np.concatenate([self.buf, out]) if self.buf.size else out

    def read(self, k: int) -> np.ndarray:
        """The next k output frames (float32, [k, 2])."""
        while self.buf.shape[0] < k:
            self._hop()
        out, self.buf = self.buf[:k], self.buf[k:]
        return out

    @property
    def pos(self) -> float:
        """The input position reached by what has been read so far."""
        return self.ipos + H * (1 - self.rate) - self.buf.shape[0] * self.rate
