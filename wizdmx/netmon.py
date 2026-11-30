"""Network load detection from light reply times.

Every reply from a light gives a round-trip time (command sent -> answer received).
The monitor learns what is normal for this network and reports high load when the
median of the last few seconds is far above normal. Single slow replies (Wi-Fi power
saving, a lost packet) do not count because only the median is looked at.
"""
import collections
import logging
import statistics
import threading
import time

from .messages import NOTIFY

log = logging.getLogger("network")

WINDOW = 5.0          # seconds of replies that are looked at
MIN_SAMPLES = 4       # replies needed in the window before high load can be detected
SUSTAIN = 6.0         # replies must stay slow this long (longer than WINDOW): a single burst,
                      # e.g. all lights waking up after a mode change, is not high load
CLEAR_HOLD = 10.0     # replies must be back to normal this long before the warning clears
RENOTIFY_AFTER = 120.0  # a new pop-up only if the last warning ended longer ago than this
STALE_CLEAR = 30.0    # no replies at all for this long -> stop warning (nothing to judge)
DEFAULT_BASE = 0.02   # assumed normal reply time until enough replies were seen


class NetMonitor:
    def __init__(self):
        self._lock = threading.Lock()
        self._samples = collections.deque()   # (monotonic time, rtt seconds)
        self._warm = []
        self._last_sample = 0.0
        self._calm_since = None
        self.baseline = None                  # normal reply time (seconds)
        self.recent = None                    # median of the window
        self.stressed = False
        self.since = None
        self.scan_paused_until = 0.0          # set by the range scan while it waits
        self._cleared_at = -1e9
        self._slow_since = None

    def threshold(self):
        b = self.baseline if self.baseline is not None else DEFAULT_BASE
        return max(5 * b, b + 0.1)

    def add(self, rtt):
        if not 0 < rtt < 10:
            return
        now = time.monotonic()
        with self._lock:
            self._samples.append((now, rtt))
            self._last_sample = now
            if not self.stressed:
                if self.baseline is None:
                    self._warm.append(rtt)
                    if len(self._warm) >= 10:
                        self.baseline = statistics.median(self._warm)
                elif rtt < 2 * self.baseline:
                    # slow average of normal replies only: slow replies must not raise "normal",
                    # otherwise a congested network would slowly become the new normal
                    self.baseline = 0.99 * self.baseline + 0.01 * rtt
        self.evaluate()

    def evaluate(self):
        now = time.monotonic()
        change = None
        with self._lock:
            while self._samples and now - self._samples[0][0] > WINDOW:
                self._samples.popleft()
            vals = [r for _, r in self._samples]
            self.recent = statistics.median(vals) if vals else None
            thr = self.threshold()
            if not self.stressed:
                # only judge once we know what is normal for this network
                slow = self.baseline is not None and len(vals) >= MIN_SAMPLES and self.recent > thr
                if not slow:
                    self._slow_since = None
                elif self._slow_since is None:
                    self._slow_since = now
                elif now - self._slow_since >= SUSTAIN:
                    self.stressed, self.since, self._calm_since = True, now, None
                    self._slow_since = None
                    change = "on"
            else:
                if vals:
                    calm = self.recent < 0.6 * thr
                else:
                    calm = now - self._last_sample > STALE_CLEAR
                if not calm:
                    self._calm_since = None
                elif self._calm_since is None:
                    self._calm_since = now
                elif now - self._calm_since >= CLEAR_HOLD:
                    self.stressed, self.since = False, None
                    self._cleared_at = now
                    change = "off"
            recent, base = self.recent, self.baseline
            repeat = now - self._cleared_at < RENOTIFY_AFTER
        # the warning bar shows the state all the time; pop-ups only when it is news
        if change == "on":
            log.warning("High network load: lights answer in %d ms (normal %d ms)",
                        1000 * recent, 1000 * (base or DEFAULT_BASE), extra={"notify": not repeat})
        elif change == "off":
            log.info("Network load is back to normal", extra={"notify": False})
        return self.stressed

    def snapshot(self):
        now = time.monotonic()
        return {
            "stressed": self.stressed,
            "rtt_ms": round(1000 * self.recent) if self.recent is not None else None,
            "baseline_ms": round(1000 * self.baseline) if self.baseline is not None else None,
            "threshold_ms": round(1000 * self.threshold()),
            "since_s": round(now - self.since) if self.since else None,
            "scan_paused_s": max(0, round(self.scan_paused_until - now)),
        }
