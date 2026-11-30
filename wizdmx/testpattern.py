"""Test pattern: switch the lights on one after the other, each in its own rainbow color.

For every light: on -> wait until the light confirms -> hold n seconds -> off -> wait until
it confirms -> next light. Order: x left to right, then y top to bottom; lights that are not
on the grid come last. While the test runs all other lights are off and DMX is ignored
(the engine reads state.test). After the last light it starts over.
"""
import colorsys
import logging
import threading
import time

from .messages import NOTIFY

log = logging.getLogger("test")


def rainbow(i, n):
    r, g, b = colorsys.hsv_to_rgb(i / max(1, n), 1.0, 1.0)
    return [int(round(r * 255)), int(round(g * 255)), int(round(b * 255))]


def idle_state():
    return {"enabled": False, "current": None, "phase": None, "index": 0, "total": 0,
            "color": None, "round": 0, "missed": []}


class TestPattern:
    def __init__(self, state, transport, engine):
        self.state = state
        self.transport = transport
        self.engine = engine
        self._gen = 0

    # called with state.lock held or not - both fine (RLock)
    def start(self):
        st = self.state
        with st.lock:
            self._gen += 1
            gen = self._gen
            st.arrange.update(enabled=False, hover=None)
            st.blackout = False
            st.test = idle_state()
            st.test["enabled"] = True
        log.info("Test pattern started")
        threading.Thread(target=self._run, args=(gen,), name="testpattern", daemon=True).start()

    def stop(self, quiet=False):
        st = self.state
        with st.lock:
            was = st.test["enabled"]
            self._gen += 1
            st.test = idle_state()
        if was and not quiet:
            log.info("Test pattern stopped")

    def _order(self):
        st = self.state
        placed = sorted((l for l in st.lights.values() if l["pos"]), key=lambda l: (l["pos"][0], l["pos"][1]))
        unplaced = [l for l in st.lights.values() if not l["pos"]]
        return [(l["mac"], l["ip"], l["name"] or l["ip"] or l["mac"]) for l in placed + unplaced]

    def _alive(self, gen):
        return gen == self._gen

    def _sleep(self, gen, seconds):
        end = time.monotonic() + seconds
        while self._alive(gen) and time.monotonic() < end:
            time.sleep(0.05)

    def _set_phase(self, gen, **kw):
        with self.state.lock:
            if not self._alive(gen):
                return None
            self.state.test.update(kw)
        return time.monotonic()

    def _confirmed(self, gen, mac, ip, want_on, since, timeout):
        """Wait until the engine has sent the new state to the light and the light answered."""
        end = time.monotonic() + timeout
        sent_at = None
        while self._alive(gen) and time.monotonic() < end:
            if sent_at is None:
                s = self.engine._sent.get(mac)
                if s and s[2] >= since and bool(s[0].get("state")) == want_on:
                    sent_at = s[2]
            elif self.transport.last_reply.get(ip, 0) > sent_at:
                return True
            time.sleep(0.02)
        return False

    def _run(self, gen):
        rnd = 0
        while self._alive(gen):
            with self.state.lock:
                order = self._order()
                cfg = self.state.settings["test"]
                hold, timeout = float(cfg["hold"]), float(cfg["timeout"])
            if not order:
                log.warning("Test pattern: there are no lights in the show", extra=NOTIFY)
                self.stop(quiet=True)
                return
            rnd += 1
            missed = []
            n = len(order)
            for i, (mac, ip, name) in enumerate(order):
                if not self._alive(gen):
                    return
                color = rainbow(i, n)
                t = self._set_phase(gen, current=mac, phase="on", index=i + 1, total=n,
                                    color=color, round=rnd)
                if t is None:
                    return
                ok_on = bool(ip) and self._confirmed(gen, mac, ip, True, t, timeout)
                if not self._alive(gen):
                    return
                if not ok_on:
                    missed.append(name)
                    log.warning("Test pattern: '%s' (%s) did not confirm 'on'", name, ip or "no IP")
                if self._set_phase(gen, phase="hold") is None:
                    return
                self._sleep(gen, hold)
                t = self._set_phase(gen, phase="off")
                if t is None:
                    return
                if ok_on and not self._confirmed(gen, mac, ip, False, t, timeout) and self._alive(gen):
                    log.warning("Test pattern: '%s' (%s) did not confirm 'off'", name, ip)
            if not self._alive(gen):
                return
            with self.state.lock:
                if self._alive(gen):
                    self.state.test["missed"] = missed
            if missed:
                log.warning("Test pattern round %d: %d of %d light(s) did not respond: %s",
                            rnd, len(missed), n, ", ".join(missed), extra=NOTIFY)
            else:
                log.info("Test pattern round %d: all %d lights responded", rnd, n, extra=NOTIFY)
