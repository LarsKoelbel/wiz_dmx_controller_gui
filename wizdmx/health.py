"""Periodic availability check of all known lights, plus Art-Net signal monitoring.

Lights that are being controlled answer every setPilot, so they never need an
extra ping. Only lights that were silent for a whole check interval get a
getPilot, and pings are spread out so control traffic always comes first.
"""
import logging
import threading
import time

from .messages import NOTIFY, QUIET

log = logging.getLogger("health")

TICK = 0.5
MAX_PINGS_PER_TICK = 8
PING_SPACING = 0.02


class Health:
    def __init__(self, state, transport, artnet):
        self.state = state
        self.transport = transport
        self.artnet = artnet
        self.status = {}        # mac -> online / offline / unknown
        self._last_ping = {}    # ip -> monotonic
        self._artnet_active = False
        self._artnet_unis = set()
        self._stop = False
        self.netmon = None

    def start(self):
        threading.Thread(target=self._loop, name="health", daemon=True).start()

    def stop(self):
        self._stop = True

    def check_now(self):
        """Forget ping times so every silent light is pinged on the next tick."""
        self._last_ping.clear()
        log.info("Availability check started")

    def get(self, mac):
        return self.status.get(mac, "unknown")

    def _loop(self):
        while not self._stop:
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                log.exception("Health check failed")
            time.sleep(TICK)

    def _tick(self):
        st = self.state
        with st.lock:
            cfg = st.settings["health"]
            interval = float(cfg["interval"])
            timeout = float(cfg["timeout"])
            known = [(mac, l["ip"], l["name"] or mac[-6:], True) for mac, l in st.lights.items()]
            known += [(mac, d["ip"], d["ip"], False) for mac, d in st.discovered.items()
                      if mac not in st.lights]
        now = time.monotonic()
        tr = self.transport
        pings = 0
        for mac, ip, name, in_show in known:
            if not ip:
                continue
            rep = tr.last_reply.get(ip, 0.0)
            pend = tr.pending_since.get(ip)
            old = self.status.get(mac, "unknown")
            if pend is not None and now - pend > timeout:
                new = "offline"
            elif rep and pend is None:
                new = "online"
            else:
                new = old
            if new != old:
                self.status[mac] = new
                if in_show:
                    self._report(name, ip, old, new)
            # ping lights that have been silent for a whole interval
            if interval > 0 and pings < MAX_PINGS_PER_TICK:
                last_act = max(rep, self._last_ping.get(ip, -1e9))
                if now - last_act >= interval:
                    tr.ping(ip)
                    self._last_ping[ip] = now
                    pings += 1
                    log.debug("ping %s (%s)", name, ip)
                    time.sleep(PING_SPACING)
        self._check_artnet()
        if self.netmon:
            self.netmon.evaluate()          # also clears the warning when replies stop coming

    @staticmethod
    def _report(name, ip, old, new):
        if new == "offline" and old == "online":
            log.warning("Light '%s' (%s) lost connection", name, ip, extra=NOTIFY)
        elif new == "offline":
            log.warning("Light '%s' (%s) is not reachable", name, ip, extra=QUIET)
        elif new == "online" and old == "offline":
            log.info("Light '%s' (%s) is back online", name, ip, extra=NOTIFY)
        elif new == "online":
            log.debug("Light '%s' (%s) online", name, ip)

    def _check_artnet(self):
        s = self.artnet.stats()
        unis = {int(u) for u, age in s["universes"].items() if age < 2}
        if s["active"] and not self._artnet_active:
            log.info("Art-Net signal received (universe %s from %s)",
                     ", ".join(map(str, sorted(unis))), ", ".join(s["sources"]) or "?", extra=NOTIFY)
        elif not s["active"] and self._artnet_active:
            log.warning("Art-Net signal lost - lights hold their last DMX values", extra=NOTIFY)
        elif s["active"] and unis - self._artnet_unis:
            log.info("Art-Net: now receiving universe %s",
                     ", ".join(map(str, sorted(unis - self._artnet_unis))))
        self._artnet_active = s["active"]
        self._artnet_unis = unis
