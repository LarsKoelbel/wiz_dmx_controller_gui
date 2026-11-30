"""WiZ bulb protocol: JSON over UDP port 38899.

Channel layout (6 channels, same as the old adapter):
    1 Dimmer, 2 Red, 3 Green, 4 Blue, 5 White, 6 Color temperature
"""
import collections
import ipaddress
import json
import logging
import select
import socket
import threading
import time

WIZ_PORT = 38899
# Device types. Bulbs use 6 channels; sockets use 1 channel that switches
# on at or above the socket's trigger value.
KINDS = {
    "bulb": {"footprint": 6, "channels": ["Dim", "R", "G", "B", "W", "CT"]},
    "socket": {"footprint": 1, "channels": ["On"]},
}
SOCKET_ON = {"state": True}


def kind_from_module(module: str) -> str:
    m = (module or "").upper()
    return "socket" if ("SOCKET" in m or "PLUG" in m) else "bulb"


def footprint(kind: str) -> int:
    return KINDS.get(kind, KINDS["bulb"])["footprint"]


def as_socket(pilot: dict) -> dict:
    """Sockets only know on/off."""
    return dict(SOCKET_ON) if pilot.get("state") else dict({"state": False})

OFF = {"state": False}
HIGHLIGHT = {"state": True, "dimming": 100, "temp": 4000}


def color_pilot(hex_color: str, level: float) -> dict:
    """'#rrggbb' + level 0..100 % -> setPilot params. Grey/white uses the white LEDs."""
    try:
        r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    except (ValueError, TypeError, IndexError):
        r = g = b = 255
    if level <= 0 or r + g + b == 0:
        return dict(OFF)
    dim = max(10, min(100, int(round(level))))
    if r == g == b:
        return {"state": True, "dimming": dim, "temp": 4000}
    return {"state": True, "dimming": dim, "r": r, "g": g, "b": b}

log = logging.getLogger("wiz")


def normalize_mac(mac: str) -> str:
    return mac.lower().replace(":", "").replace("-", "").strip()


def ct_to_kelvin(ct: int, ct_min: int, ct_max: int) -> int:
    return int(round(ct_min + (ct_max - ct_min) * ct / 255))


def dim_percent(level: float) -> int:
    """0..255 -> WiZ dimming 10..100 (WiZ does not go below 10 %)."""
    return int(round(10 + 90 * level / 255))


def channels_to_pilot(ch, ct_min: int, ct_max: int) -> dict:
    """Translate 6 DMX channel values into a WiZ setPilot params dict."""
    d, r, g, b, w, ct = ch
    if d == 0 or (r + g + b == 0 and w == 0):
        return dict(OFF)
    if r + g + b > 0:
        return {"state": True, "dimming": dim_percent(d), "r": r, "g": g, "b": b}
    # White mode: brightness = dimmer * white level, tint from CT channel
    return {"state": True, "dimming": dim_percent(d * w / 255),
            "temp": ct_to_kelvin(ct, ct_min, ct_max)}


def ip_in_range(ip: str, start: str, end: str) -> bool:
    try:
        v = int(ipaddress.IPv4Address(ip))
        return int(ipaddress.IPv4Address(start)) <= v <= int(ipaddress.IPv4Address(end))
    except ValueError:
        return False


class Transport:
    """One UDP socket used for all light commands; tracks replies per IP."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.bind(("", 0))
        self.sock.settimeout(0.5)
        self.last_reply = {}     # ip -> monotonic time of the last answer
        self.pending_since = {}  # ip -> time of the first send not answered yet
        self.debug_until = {}    # ip -> log replies from this ip until this time
        self.capture = {}        # ip -> callback(data, time) for replies someone waits for
        self.on_rtt = None       # callback(seconds): reply time of every answered command
        # statistics for /api/diag (deques are appended from several threads; single
        # append/popleft calls are thread-safe)
        self.events = collections.deque()                      # (t, reason) of every send
        self.replies = collections.deque()                     # t of every reply
        self.ip_sent = collections.defaultdict(collections.deque)    # ip -> send times
        self.ip_rtt = collections.defaultdict(collections.deque)     # ip -> (t, rtt)
        self.send_errors = collections.Counter()               # error text -> count
        self._stop = False
        threading.Thread(target=self._recv_loop, name="wiz-recv", daemon=True).start()

    def _send(self, ip: str, obj: dict, reason: str = "other"):
        now = time.monotonic()
        try:
            self.sock.sendto(json.dumps(obj).encode(), (ip, WIZ_PORT))
            self.pending_since.setdefault(ip, now)
        except OSError as e:
            self.send_errors[f"{type(e).__name__}: {e.strerror or e}"] += 1
            log.debug("send to %s failed: %s", ip, e)
        self.events.append((now, reason))
        self.ip_sent[ip].append(now)

    def send_pilot(self, ip: str, params: dict, reason: str = "change"):
        self._send(ip, {"method": "setPilot", "params": params}, reason)

    def ping(self, ip: str, reason: str = "ping"):
        self._send(ip, {"method": "getPilot", "params": {}}, reason)

    @staticmethod
    def _prune(dq, older_than, key=lambda x: x):
        while dq and key(dq[0]) < older_than:
            dq.popleft()

    def traffic(self, window=10.0):
        """Packets per second over the last `window` seconds, by reason."""
        now = time.monotonic()
        self._prune(self.events, now - 60, key=lambda e: e[0])
        self._prune(self.replies, now - 60)
        # copy first: list(deque) is one step, while iterating a deque that another
        # thread appends to raises "deque mutated during iteration"
        recent = [r for t, r in list(self.events) if t >= now - window]
        by = collections.Counter(recent)
        return {"sent_per_s": round(len(recent) / window, 1),
                "replies_per_s": round(sum(1 for t in list(self.replies) if t >= now - window) / window, 1),
                "by_reason_per_s": {k: round(v / window, 2) for k, v in by.most_common()},
                "send_errors": dict(self.send_errors)}

    def ip_stats(self, ip, window=60.0):
        now = time.monotonic()
        sent, rtts = self.ip_sent.get(ip), self.ip_rtt.get(ip)
        if sent is not None:
            self._prune(sent, now - window)
        if rtts is not None:
            self._prune(rtts, now - window, key=lambda x: x[0])
        vals = sorted(r for _, r in list(rtts or []))
        n_sent = len(sent or [])
        pend = self.pending_since.get(ip)
        rep = self.last_reply.get(ip)
        return {
            "sent_60s": n_sent,
            "replies_60s": len(vals),
            "reply_rate": round(min(1.0, len(vals) / n_sent), 2) if n_sent else None,
            "rtt_median_ms": round(1000 * vals[len(vals) // 2]) if vals else None,
            "rtt_max_ms": round(1000 * vals[-1]) if vals else None,
            "last_reply_s": round(now - rep, 1) if rep else None,
            "unanswered_s": round(now - pend, 1) if pend else 0,
        }

    def send_debug(self, ip: str, obj: dict):
        """Send an arbitrary command and log the replies for a few seconds."""
        self.debug_until[ip] = time.monotonic() + 3
        log.info("-> %s %s", ip, json.dumps(obj))
        self._send(ip, obj)

    def _recv_loop(self):
        while not self._stop:
            try:
                data, addr = self.sock.recvfrom(2048)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                # Windows reports ICMP port unreachable as ConnectionResetError
                continue
            ip = addr[0]
            now = time.monotonic()
            self.last_reply[ip] = now
            self.replies.append(now)
            sent = self.pending_since.pop(ip, None)
            if sent is not None:
                self.ip_rtt[ip].append((now, now - sent))
                if self.on_rtt:
                    self.on_rtt(now - sent)
            if self.debug_until.get(ip, 0) > now:
                log.info("<- %s %s", ip, data.decode(errors="replace"))
            cb = self.capture.get(ip)
            if cb:
                cb(data, now)


def _parse_config_reply(data: bytes):
    try:
        msg = json.loads(data)
        res = msg.get("result") or {}
        mac = res.get("mac")
        if not mac:
            return None
        return {"mac": normalize_mac(mac), "module": res.get("moduleName", ""),
                "fw": res.get("fwVersion", "")}
    except (ValueError, AttributeError):
        return None


_CONFIG_MSG = json.dumps({"method": "getSystemConfig", "params": {}}).encode()


def query(ip: str, timeout: float = 1.5):
    """Ask a single bulb for its config. Returns dict with mac/ip/module or None."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(("", 0))
        deadline = time.monotonic() + timeout
        for _ in range(3):
            s.sendto(_CONFIG_MSG, (ip, WIZ_PORT))
            wait_until = min(deadline, time.monotonic() + timeout / 3)
            while time.monotonic() < wait_until:
                r, _, _ = select.select([s], [], [], max(0, wait_until - time.monotonic()))
                if not r:
                    break
                try:
                    data, addr = s.recvfrom(2048)
                except OSError:
                    continue
                info = _parse_config_reply(data)
                if info and addr[0] == ip:
                    info["ip"] = ip
                    return info
        return None
    finally:
        s.close()


def discover(broadcast: str, start: str, end: str, timeout: float,
             scan: bool = False, progress=None, rate: float = 1000.0, gate=None):
    """Find bulbs. Broadcast mode sends to the broadcast address; scan mode
    sends a unicast query to every address in [start, end].
    Only replies from addresses within [start, end] are returned.

    The scan is paced at `rate` addresses per second so it never floods the network.
    `gate()` is called between batches; it may block (e.g. while the network is under
    high load) and returns how many seconds it waited.
    Returns dict mac -> {mac, ip, module, fw}."""
    found = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("", 0))
    s.setblocking(False)

    def drain(wait: float):
        end_t = time.monotonic() + wait
        while True:
            remaining = end_t - time.monotonic()
            r, _, _ = select.select([s], [], [], max(0.0, remaining))
            if not r:
                if remaining <= 0:
                    return
                continue
            try:
                data, addr = s.recvfrom(2048)
            except OSError:
                continue
            info = _parse_config_reply(data)
            if info and ip_in_range(addr[0], start, end):
                info["ip"] = addr[0]
                found[info["mac"]] = info

    try:
        if scan:
            a = int(ipaddress.IPv4Address(start))
            b = int(ipaddress.IPv4Address(end))
            total = max(1, b - a + 1)
            rate = max(1.0, float(rate))
            batch = max(1, min(64, int(rate / 20)))     # ~20 batches per second
            t0 = time.monotonic()
            for i, v in enumerate(range(a, b + 1)):
                if i % batch == 0:
                    if gate:
                        t0 += gate() or 0.0             # a pause shifts the schedule, no catch-up burst
                    drain(max(0.0, t0 + i / rate - time.monotonic()))   # wait for the schedule
                    if progress:
                        progress(i / total, len(found))
                try:
                    s.sendto(_CONFIG_MSG, (str(ipaddress.IPv4Address(v)), WIZ_PORT))
                except OSError:
                    pass
            drain(timeout)
        else:
            for i in range(3):
                try:
                    s.sendto(_CONFIG_MSG, (broadcast, WIZ_PORT))
                except OSError as e:
                    raise RuntimeError(f"Broadcast to {broadcast} failed: {e}")
                drain(timeout / 3)
                if progress:
                    progress((i + 1) / 3, len(found))
    finally:
        s.close()
    return found
