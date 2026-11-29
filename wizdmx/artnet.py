"""Minimal Art-Net receiver (ArtDmx only)."""
import logging
import socket
import threading
import time

log = logging.getLogger("artnet")

HEADER = b"Art-Net\x00"
OP_DMX = 0x5000


class ArtNetReceiver:
    def __init__(self):
        self.universes = {}       # port-address (int) -> bytes(512)
        self.uni_last = {}        # port-address -> monotonic time
        self.packets = 0
        self.sources = {}         # ip -> monotonic time
        self.error = None
        self.config = None
        self._sock = None
        self._thread = None
        self._gen = 0
        self._lock = threading.Lock()
        self._rate_count = 0
        self._rate_t = time.monotonic()
        self.rate = 0.0

    def configure(self, cfg: dict):
        """(Re)start listening according to settings['artnet']."""
        cfg = dict(cfg)
        with self._lock:
            if cfg == self.config and (self._sock or not cfg.get("enabled")):
                return
            self.config = cfg
            self._gen += 1
            gen = self._gen
            if self._sock:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
            self.error = None
            if not cfg.get("enabled", True):
                return
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((cfg.get("bind_ip") or "0.0.0.0", int(cfg.get("port", 6454))))
                s.settimeout(0.5)
            except OSError as e:
                self.error = f"Cannot listen on {cfg.get('bind_ip')}:{cfg.get('port')}: {e}"
                log.error(self.error)
                return
            self._sock = s
            log.info("Art-Net listening on %s:%s", cfg.get("bind_ip"), cfg.get("port"))
        threading.Thread(target=self._loop, args=(s, gen), name="artnet", daemon=True).start()

    def _loop(self, s, gen):
        while gen == self._gen:
            try:
                data, addr = s.recvfrom(1024)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                if gen != self._gen:
                    return
                continue
            if len(data) < 18 or data[:8] != HEADER:
                continue
            opcode = data[8] | (data[9] << 8)
            if opcode != OP_DMX:
                continue
            uni = data[14] | ((data[15] & 0x7F) << 8)
            length = (data[16] << 8) | data[17]
            dmx = data[18:18 + length]
            if len(dmx) < 512:
                dmx = dmx + bytes(512 - len(dmx))
            now = time.monotonic()
            self.universes[uni] = bytes(dmx)
            self.uni_last[uni] = now
            self.sources[addr[0]] = now
            self.packets += 1
            self._rate_count += 1

    def get(self, universe: int):
        return self.universes.get(universe)

    def stats(self) -> dict:
        now = time.monotonic()
        dt = now - self._rate_t
        if dt >= 1.0:
            self.rate = self._rate_count / dt
            self._rate_count = 0
            self._rate_t = now
        return {
            "listening": self._sock is not None,
            "error": self.error,
            "packets": self.packets,
            "rate": round(self.rate, 1),
            "universes": {str(u): round(now - t, 1) for u, t in sorted(self.uni_last.items())},
            "sources": [ip for ip, t in self.sources.items() if now - t < 5],
            "active": any(now - t < 2 for t in self.uni_last.values()),
        }
