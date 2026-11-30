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
NOTIFY_DELAY = 10.0     # a light must be gone this long before "lost connection" pops up
GROUP_WINDOW = 1.5      # changes within this time are reported in one message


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
        self._offline_since = {}  # mac -> (time, name, ip) for lights that went offline
        self._notified = set()    # macs reported as "lost connection"
        self._events = {"lost": [], "back": []}
        self._events_t = None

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
                    self._transition(mac, name, ip, old, new, now)
            # ping lights that have been silent for a whole interval
            if interval > 0 and pings < MAX_PINGS_PER_TICK:
                last_act = max(rep, self._last_ping.get(ip, -1e9))
                if now - last_act >= interval:
                    tr.ping(ip)
                    self._last_ping[ip] = now
                    pings += 1
                    log.debug("ping %s (%s)", name, ip)
                    time.sleep(PING_SPACING)
        self._notify(now)
        self._check_artnet()
        if self.netmon:
            self.netmon.evaluate()          # also clears the warning when replies stop coming

    def _transition(self, mac, name, ip, old, new, now):
        """Status changes are shown at once (red tile); pop-ups only for lights that stay
        gone for NOTIFY_DELAY seconds, and grouped when several change together."""
        if new == "offline":
            log.info("Light '%s' (%s) not answering", name, ip)
            if old == "online":
                self._offline_since[mac] = (now, name, ip)
            else:
                log.warning("Light '%s' (%s) is not reachable", name, ip, extra=QUIET)
        elif new == "online":
            self._offline_since.pop(mac, None)
            if mac in self._notified:
                self._notified.discard(mac)
                self._add_event("back", name, now)
            else:
                log.debug("Light '%s' (%s) online", name, ip)

    def _add_event(self, kind, name, now):
        self._events[kind].append(name)
        if self._events_t is None:
            self._events_t = now

    def _notify(self, now):
        for mac, (t, name, ip) in list(self._offline_since.items()):
            if self.status.get(mac) != "offline":
                self._offline_since.pop(mac, None)
            elif now - t >= NOTIFY_DELAY and mac not in self._notified:
                self._notified.add(mac)
                self._offline_since.pop(mac, None)
                self._add_event("lost", name, now)
        if self._events_t is None or now - self._events_t < GROUP_WINDOW:
            return
        for kind, names in self._events.items():
            if not names:
                continue
            shown = ", ".join(names[:6]) + (f" (+{len(names) - 6} more)" if len(names) > 6 else "")
            if kind == "lost":
                log.warning("%s lost connection: %s", "1 light" if len(names) == 1 else f"{len(names)} lights",
                            shown, extra=NOTIFY)
            else:
                log.info("%s back online: %s", "1 light" if len(names) == 1 else f"{len(names)} lights",
                         shown, extra=NOTIFY)
        self._events = {"lost": [], "back": []}
        self._events_t = None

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
