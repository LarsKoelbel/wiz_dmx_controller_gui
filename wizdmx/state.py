"""Application state and JSON API handlers."""
import copy
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time

from . import show, wiz
from .testpattern import idle_state as test_idle
from .messages import NOTIFY

log = logging.getLogger("show")

POS_LIMIT = 100000
NAME_RE = re.compile(r"^[\w\- .()+&,'äöüÄÖÜß]{1,80}$")


class ApiError(Exception):
    pass


def _ip(v, field):
    try:
        return str(ipaddress.IPv4Address(str(v).strip()))
    except ValueError:
        raise ApiError(f"{field}: '{v}' is not a valid IPv4 address")


def _int(v, field, lo, hi):
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ApiError(f"{field}: must be a number")
    if not lo <= v <= hi:
        raise ApiError(f"{field}: must be between {lo} and {hi}")
    return v


def _float(v, field, lo, hi):
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ApiError(f"{field}: must be a number")
    if not lo <= v <= hi:
        raise ApiError(f"{field}: must be between {lo} and {hi}")
    return v


def _pos(p):
    if p is None:
        return None
    try:
        return [_int(p[0], "x", -POS_LIMIT, POS_LIMIT), _int(p[1], "y", -POS_LIMIT, POS_LIMIT)]
    except (TypeError, IndexError):
        raise ApiError("Position must be [x, y]")


class AppState:
    def __init__(self, base_dir, shows_dir):
        self.lock = threading.RLock()
        self.base_dir = base_dir
        self.shows_dir = shows_dir
        os.makedirs(shows_dir, exist_ok=True)
        self.config_path = os.path.join(base_dir, "app_config.json")
        self.settings = show.default_settings()
        self.lights = {}        # mac -> light (in the show)
        self.discovered = {}    # mac -> {mac, ip, module, fw}
        self.groups = []        # [{id, name, color, members: [mac]}] - visual only
        self.arrange = {"enabled": False, "selected": [], "hover": None}
        self.test = test_idle()       # test pattern status (driven by TestPattern)
        self.blackout = False         # every light off, regardless of DMX (runtime only)
        self.testpattern = None
        self.path = None
        self.dirty = False
        self.discovery = {"running": False, "mode": None, "progress": 0.0,
                          "found": 0, "error": None, "finished": None}
        self.on_settings_changed = None
        self.engine = None
        self.transport = None
        self.artnet = None
        self.health = None
        self.messages = None
        self.netmon = None
        self._last_canary = 0.0
        self._scan_backoff = None

    # ------------------------------------------------------------ helpers
    def _changed(self):
        self.dirty = True

    def _light(self, mac):
        mac = wiz.normalize_mac(mac or "")
        if mac not in self.lights:
            raise ApiError("Unknown light")
        return self.lights[mac]

    def _label(self, light):
        return light["name"] or light["ip"]

    def _apply_settings_changed(self):
        if self.on_settings_changed:
            self.on_settings_changed(copy.deepcopy(self.settings))

    def _show_path(self, name):
        """Show files live in the shows folder; only a name is accepted."""
        name = (name or "").strip()
        if name.lower().endswith(".json"):
            name = name[:-5].strip()
        if not name or not NAME_RE.match(name) or name.startswith("."):
            raise ApiError("Invalid name: use letters, digits, spaces, - _ . ( )")
        return os.path.join(self.shows_dir, name + ".json")

    def _remember_last(self):
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump({"last_show": self.path}, f)
        except OSError as e:
            log.warning("Cannot write %s: %s", self.config_path, e)

    def last_show(self):
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                return json.load(f).get("last_show")
        except (OSError, ValueError):
            return None

    # ------------------------------------------------------------ dispatch
    def api(self, method, route, body):
        routes = {
            ("GET", "state"): self.get_state,
            ("GET", "diag"): self.diag,
            ("POST", "discover"): self.start_discovery,
            ("POST", "health/check"): self.health_check,
            ("POST", "light/update_ip"): self.update_ips,
            ("POST", "light/probe"): self.probe_light,
            ("POST", "light/add"): self.add_light,
            ("POST", "light/update"): self.update_light,
            ("POST", "light/manual"): self.set_manual_many,
            ("POST", "light/place"): self.place_lights,
            ("POST", "light/patch"): self.patch_lights,
            ("POST", "light/unpatch"): self.unpatch_lights,
            ("POST", "light/remove"): self.remove_light,
            ("POST", "group/create"): self.create_group,
            ("POST", "group/update"): self.update_group,
            ("POST", "group/delete"): self.delete_group,
            ("POST", "arrange"): self.set_arrange,
            ("POST", "test"): self.set_test,
            ("POST", "blackout"): self.set_blackout,
            ("POST", "light/off"): self.send_off,
            ("POST", "light/check"): self.check_connection,
            ("POST", "reset"): self.reset,
            ("POST", "settings"): self.update_settings,
            ("POST", "debug/send"): self.debug_send,
            ("GET", "show/files"): self.list_files,
            ("POST", "show/new"): self.new_show,
            ("POST", "show/save"): self.save_show,
            ("POST", "show/load"): self.load_show,
        }
        handler = routes.get((method, route))
        if handler is None:
            raise ApiError(f"Unknown API route {method} {route}")
        return handler(body or {})

    # ------------------------------------------------------------ state
    def _status(self, mac):
        return self.health.get(mac) if self.health else "unknown"

    def get_state(self, body=None):
        try:
            since = int((body or {}).get("since", 0))
        except ValueError:
            since = 0
        with self.lock:
            lights = []
            for l in self.lights.values():
                d = copy.deepcopy(l)
                d["status"] = self._status(l["mac"]) if l["ip"] else "offline"
                lights.append(d)
            discovered = []
            for mac, d in self.discovered.items():
                if mac in self.lights:
                    continue
                d = dict(d)
                d["status"] = self._status(mac)
                d["kind"] = wiz.kind_from_module(d.get("module"))
                discovered.append(d)
            return {
                "settings": copy.deepcopy(self.settings),
                "lights": lights,
                "discovered": discovered,
                "groups": copy.deepcopy(self.groups),
                "arrange": copy.deepcopy(self.arrange),
                "test": copy.deepcopy(self.test),
                "blackout": self.blackout,
                "file": {"path": self.path,
                         "name": os.path.splitext(os.path.basename(self.path))[0] if self.path else None,
                         "dirty": self.dirty},
                "discovery": dict(self.discovery),
                "artnet": self.artnet.stats() if self.artnet else None,
                "output": dict(self.engine.output) if self.engine and str(
                    (body or {}).get("output", "1")) != "0" else {},
                "kinds": wiz.KINDS,
                "messages": self.messages.since(since) if self.messages else [],
                "network": self.netmon.snapshot() if self.netmon else None,
            }

    # ------------------------------------------------------------ diagnostics
    _cpu_mark = None

    def diag(self, _body=None):
        """Everything needed to understand connection problems, in one JSON document."""
        now, cpu = time.monotonic(), time.process_time()
        system = {"platform": platform.platform(), "python": sys.version.split()[0],
                  "cpus": os.cpu_count(), "threads": threading.active_count()}
        if self._cpu_mark:
            dt = now - self._cpu_mark[0]
            if dt > 0.2:
                system["app_cpu_percent"] = round(100 * (cpu - self._cpu_mark[1]) / dt, 1)
        AppState._cpu_mark = (now, cpu)
        try:
            system["loadavg_1_5_15"] = [round(x, 2) for x in os.getloadavg()]
        except (AttributeError, OSError):
            pass
        with self.lock:
            lights = [(l["mac"], l["name"], l["ip"], l.get("kind", "bulb")) for l in self.lights.values()]
            settings = {k: copy.deepcopy(self.settings[k]) for k in ("output", "health")}
            modes = {"arrange": self.arrange["enabled"], "test": self.test["enabled"],
                     "discovery_running": self.discovery["running"]}
        out = self.engine.output if self.engine else {}
        rows = []
        for mac, name, ip, kind in lights:
            row = {"mac": mac, "name": name or mac[-6:], "ip": ip, "kind": kind,
                   "status": self._status(mac) if ip else "no IP",
                   "source": (out.get(mac) or {}).get("source"),
                   "on": bool(((out.get(mac) or {}).get("pilot") or {}).get("state"))}
            if ip and self.transport:
                row.update(self.transport.ip_stats(ip))
            rows.append(row)
        rows.sort(key=lambda r: (r.get("reply_rate") is None, r.get("reply_rate") or 0))
        return {
            "system": system,
            "wifi": self._wifi_info(),
            "modes": modes,
            "engine": self.engine.tick_stats() if self.engine else {},
            "traffic_10s": self.transport.traffic() if self.transport else {},
            "network": self.netmon.snapshot() if self.netmon else None,
            "artnet": self.artnet.stats() if self.artnet else None,
            "settings": settings,
            "lights": rows,
        }

    @staticmethod
    def _wifi_info():
        """On Linux: Wi-Fi interfaces of this machine and, if it is an access point,
        how many clients are connected (a Raspberry Pi's built-in Wi-Fi handles only a few)."""
        if not sys.platform.startswith("linux") or not shutil.which("iw"):
            return None
        info = {}
        try:
            dev = subprocess.run(["iw", "dev"], capture_output=True, text=True, timeout=2).stdout
            for m in re.finditer(r"Interface (\S+)(.*?)(?=\n\s*Interface |\Z)", dev, re.S):
                name, block = m.group(1), m.group(2)
                kind = re.search(r"type (\S+)", block)
                entry = {"type": kind.group(1) if kind else "?"}
                ch = re.search(r"channel (\d+)", block)
                if ch:
                    entry["channel"] = int(ch.group(1))
                if entry["type"] == "AP":
                    st = subprocess.run(["iw", "dev", name, "station", "dump"], capture_output=True,
                                        text=True, timeout=2).stdout
                    signals = [int(x) for x in re.findall(r"signal:\s*(-?\d+)", st)]
                    entry["clients"] = st.count("Station ")
                    if signals:
                        entry["weakest_signal_dbm"] = min(signals)
                info[name] = entry
        except (OSError, subprocess.SubprocessError) as e:
            info["error"] = str(e)
        return info

    # ------------------------------------------------------------ discovery
    def start_discovery(self, body):
        mode = body.get("mode", "broadcast")
        if mode not in ("broadcast", "scan"):
            raise ApiError("mode must be broadcast or scan")
        with self.lock:
            if self.discovery["running"]:
                raise ApiError("Discovery already running")
            cfg = dict(self.settings["discovery"])
            self.discovery.update(running=True, mode=mode, progress=0.0, found=0, error=None, paused=False)
        log.info("Discovery started (%s)", mode)
        threading.Thread(target=self._run_discovery, args=(mode, cfg), daemon=True).start()
        return {"ok": True}

    def _run_discovery(self, mode, cfg):
        def progress(p, n):
            with self.lock:
                self.discovery.update(progress=p, found=n)
        error = None
        found = {}
        try:
            found = wiz.discover(cfg["broadcast"], cfg["range_start"], cfg["range_end"],
                                 float(cfg["timeout"]), scan=(mode == "scan"), progress=progress,
                                 **self._scan_opts(cfg))
        except Exception as e:  # noqa: BLE001 - report anything to the UI
            log.exception("Discovery failed")
            error = str(e)
        with self.lock:
            for mac, info in found.items():
                self._register(info)
            new = [m for m in found if m not in self.lights]
            missing = [self._label(l) for m, l in self.lights.items() if m not in found]
            self.discovery.update(running=False, progress=1.0, found=len(found),
                                  error=error, finished=time.time())
        if error is None:
            log.info("Discovery: %d light(s) answered, %d not in the show yet",
                     len(found), len(new), extra=NOTIFY)
            if missing:
                log.warning("Discovery: %d light(s) of the show did not answer: %s",
                            len(missing), ", ".join(missing), extra=NOTIFY)

    # ------------------------------------------------------------ paced range scan
    def _scan_opts(self, cfg):
        self._scan_backoff = float(cfg.get("stress_pause", 15))
        return {"rate": float(cfg.get("scan_rate", 1000)), "gate": self._scan_gate}

    def _canary(self):
        """Twice a second ping up to 3 lights the PC already talks to (show lights first,
        then lights found by the broadcast). Their reply times show the network load
        during a scan, even when no light is being controlled. Replies to the scan itself
        are not used: they are often the first contact with a bulb in a while, and a
        sleeping Wi-Fi bulb answers that slowly even on a quiet network."""
        now = time.monotonic()
        if not self.transport or now - self._last_canary < 0.5:
            return
        self._last_canary = now
        with self.lock:
            cands = [(l["mac"], l["ip"]) for l in self.lights.values()]
            cands += [(m, d["ip"]) for m, d in self.discovered.items() if m not in self.lights]
            ips = [ip for mac, ip in cands if ip and self._status(mac) != "offline"][:3]
        for ip in ips:
            self.transport.ping(ip)

    def _scan_gate(self):
        """Called by the range scan between batches. While the network is under high load
        the scan waits; each further pause is twice as long (max. 2 minutes)."""
        self._canary()
        mon = self.netmon
        if not mon:
            return 0.0
        start = time.monotonic()
        paused = False
        base = float(self.settings["discovery"].get("stress_pause", 15))
        while mon.evaluate():
            paused = True
            pause = self._scan_backoff or base
            mon.scan_paused_until = time.monotonic() + pause
            with self.lock:
                self.discovery["paused"] = True
            log.warning("Range scan paused for %d s: the network is under high load "
                        "(replies %s ms, normal %s ms)", pause, mon.snapshot()["rtt_ms"],
                        mon.snapshot()["baseline_ms"], extra=NOTIFY)
            while time.monotonic() < mon.scan_paused_until:
                self._canary()
                time.sleep(0.25)
            self._scan_backoff = min(2 * pause, 120.0)
            # replies already back to normal? let the warning clear instead of pausing again
            settle_until = time.monotonic() + 10
            while (mon.stressed and mon.recent is not None and mon.recent < 0.6 * mon.threshold()
                   and time.monotonic() < settle_until):
                self._canary()
                time.sleep(0.25)
                mon.evaluate()
        waited = time.monotonic() - start if paused else 0.0
        if waited:
            mon.scan_paused_until = 0.0
            with self.lock:
                self.discovery["paused"] = False
            log.info("Network load is normal again - range scan continues", extra=NOTIFY)
        else:
            self._scan_backoff = base
        return waited

    def _register(self, info):
        """Remember a found bulb; update the IP of a known light (MAC is the identity)."""
        mac = info["mac"]
        self.discovered[mac] = {"mac": mac, "ip": info["ip"],
                                "module": info.get("module", ""), "fw": info.get("fw", "")}
        light = self.lights.get(mac)
        if light:
            if light["ip"] != info["ip"]:
                if light["ip"]:
                    log.warning("Light '%s' changed IP %s -> %s (updated)", light["name"] or mac,
                                light["ip"], info["ip"], extra=NOTIFY)
                else:
                    log.info("Light '%s' found at %s", light["name"] or mac, info["ip"])
                light["ip"] = info["ip"]
                self._changed()
            if info.get("module") and light.get("module") != info["module"]:
                light["module"] = info["module"]

    def update_ips(self, body):
        """Forget the IPs of the given lights and find them again by MAC:
        broadcast first, then a scan of the configured range for the ones still missing."""
        with self.lock:
            if self.discovery["running"]:
                raise ApiError("A search is already running - try again in a moment")
            lights = [self._light(m) for m in body.get("macs") or []]
            if not lights:
                raise ApiError("Select lights in the show first")
            macs = [l["mac"] for l in lights]
            for l in lights:
                l["ip"] = ""
                self.discovered.pop(l["mac"], None)     # forget the stale address there too
            self._changed()
            cfg = dict(self.settings["discovery"])
            self.discovery.update(running=True, mode="update", progress=0.0, found=0, error=None, paused=False)
        log.info("Updating the IP of %d light(s): searching by MAC", len(macs))
        threading.Thread(target=self._run_update_ips, args=(macs, cfg), daemon=True).start()
        return {"ok": True}

    def _run_update_ips(self, macs, cfg):
        def progress(p, n):
            with self.lock:
                self.discovery.update(progress=p, found=n)

        found_all = {}
        error = None
        try:
            found_all.update(wiz.discover(cfg["broadcast"], cfg["range_start"], cfg["range_end"],
                                          float(cfg["timeout"]), progress=progress))
            if any(m not in found_all for m in macs):
                with self.lock:
                    self.discovery.update(mode="update-scan", progress=0.0)
                log.info("Not all lights answered the broadcast - scanning %s - %s",
                         cfg["range_start"], cfg["range_end"])
                found_all.update(wiz.discover(cfg["broadcast"], cfg["range_start"], cfg["range_end"],
                                              float(cfg["timeout"]), scan=True, progress=progress,
                                              **self._scan_opts(cfg)))
        except Exception as e:  # noqa: BLE001
            log.exception("IP update failed")
            error = str(e)
        with self.lock:
            for info in found_all.values():
                self._register(info)
            ok = [m for m in macs if m in found_all]
            missing = [self._label(self.lights[m]) + f" ({m})" for m in macs
                       if m not in found_all and m in self.lights]
            self.discovery.update(running=False, mode="update", progress=1.0, found=len(ok),
                                  error=error, finished=time.time())
        if self.health:
            self.health.check_now()
        if missing:
            log.warning("Update IP: %d of %d light(s) could not be found and have no IP now: %s",
                        len(missing), len(macs), ", ".join(missing), extra=NOTIFY)
        elif error is None:
            log.info("Update IP: all %d light(s) found", len(ok), extra=NOTIFY)

    def probe_light(self, body):
        """Add a light by IP address (for when broadcast does not reach it)."""
        ip = _ip(body.get("ip"), "IP")
        info = wiz.query(ip)
        if not info:
            raise ApiError(f"No WiZ light answered at {ip}")
        with self.lock:
            self._register(info)
        log.info("Found light %s at %s", info["mac"], ip)
        return {"ok": True, "mac": info["mac"]}

    def health_check(self, _body=None):
        if self.health:
            self.health.check_now()
        return {"ok": True}

    # ------------------------------------------------------------ lights
    def _ensure_in_show(self, mac):
        mac = wiz.normalize_mac(mac or "")
        if mac in self.lights:
            return self.lights[mac]
        d = self.discovered.get(mac)
        if not d:
            raise ApiError("Unknown light - run discovery first")
        light = show.new_light(mac, d["ip"], d.get("module", ""))
        self.lights[mac] = light
        log.info("Added light %s (%s) to the show", mac, d["ip"])
        return light

    def add_light(self, body):
        with self.lock:
            light = self._ensure_in_show(body.get("mac"))
            if "pos" in body:
                self._set_pos(light, body["pos"])
            self._changed()
            return {"ok": True}

    def _set_pos(self, light, pos):
        """Move one light; swap with a light already in the target cell."""
        pos = _pos(pos)
        if pos is not None:
            for other in self.lights.values():
                if other is not light and other["pos"] == pos:
                    other["pos"] = light["pos"]
        light["pos"] = pos

    def place_lights(self, body):
        """Move / add several lights at once: {"moves": [{"mac", "pos"}]}.
        One light swaps with an occupant; several lights need free cells."""
        moves = body.get("moves") or []
        with self.lock:
            if len(moves) == 1:
                light = self._ensure_in_show(moves[0].get("mac"))
                self._set_pos(light, moves[0].get("pos"))
                self._changed()
                return {"ok": True}
            targets = {}
            for m in moves:
                mac = wiz.normalize_mac(m.get("mac", ""))
                if mac not in self.lights and mac not in self.discovered:
                    raise ApiError("Unknown light")
                targets[mac] = _pos(m.get("pos"))
            occupied = {tuple(l["pos"]) for mac, l in self.lights.items()
                        if l["pos"] and mac not in targets}
            seen = set()
            for p in targets.values():
                if p is None:
                    continue
                if tuple(p) in occupied or tuple(p) in seen:
                    raise ApiError("Target cells are occupied - move the lights somewhere free")
                seen.add(tuple(p))
            for mac, p in targets.items():
                self._ensure_in_show(mac)["pos"] = p
            self._changed()
            return {"ok": True}

    def unpatch_lights(self, body):
        """Remove the DMX address of several lights: {"macs": [...]}."""
        with self.lock:
            lights = [self._light(m) for m in body.get("macs") or []]
            n = 0
            for light in lights:
                if light["address"] is not None:
                    light["universe"] = light["address"] = None
                    n += 1
            if n:
                self._changed()
        log.info("Unpatched %d light(s)", n)
        return {"ok": True, "count": n}

    def patch_lights(self, body):
        """Set DMX addresses of several lights: {"patch": [{"mac", "universe", "address"}]}.
        universe and address both null = no address. All are checked before anything changes."""
        items = body.get("patch") or []
        with self.lock:
            checked = []
            for it in items:
                light = self._light(it.get("mac"))
                if it.get("universe") is None and it.get("address") is None:
                    checked.append((light, None, None))
                    continue
                u = _int(it.get("universe"), "Universe", 0, 32767)
                a = _int(it.get("address"), f"Address of '{self._label(light)}'", 1,
                         513 - wiz.footprint(light.get("kind")))
                checked.append((light, u, a))
            for light, u, a in checked:
                light["universe"], light["address"] = u, a
            self._changed()
        log.info("Patched %d light(s)", len(checked))
        return {"ok": True}

    def update_light(self, body):
        with self.lock:
            light = self._light(body.get("mac"))
            if "name" in body:
                light["name"] = str(body["name"])[:64]
            if "ip" in body:
                light["ip"] = _ip(body["ip"], "IP")
            if "kind" in body:
                kind = body["kind"]
                if kind not in wiz.KINDS:
                    raise ApiError("Type must be bulb or socket")
                if light["address"] and light["address"] > 513 - wiz.footprint(kind):
                    raise ApiError(f"Address {light['address']} is too high for a {kind} - change it first")
                light["kind"] = kind
            if "trigger" in body:
                light["trigger"] = _int(body["trigger"], "Trigger value", 1, 255)
            if "universe" in body or "address" in body:
                u, a = body.get("universe"), body.get("address")
                if u is None or a is None or u == "" or a == "":
                    light["universe"] = light["address"] = None
                else:
                    light["universe"] = _int(u, "Universe", 0, 32767)
                    light["address"] = _int(a, "Address", 1, 513 - wiz.footprint(light.get("kind")))
            if "pos" in body:
                self._set_pos(light, body["pos"])
            if "manual" in body:
                light["manual"].update(self._manual_patch(body["manual"]))
            self._changed()
            return {"ok": True}

    @staticmethod
    def _manual_patch(m):
        """Validated manual values; only the keys that are given."""
        m = m or {}
        out = {}
        for k in ("enabled", "on"):
            if k in m:
                out[k] = bool(m[k])
        for k in ("dimmer", "r", "g", "b", "w", "ct"):
            if k in m:
                out[k] = _int(m[k], k, 0, 255)
        return out

    def set_manual_many(self, body):
        """Apply the same manual values to several lights: {"macs": [...], "manual": {...}}.
        Only the given keys change, every light keeps its other values."""
        with self.lock:
            lights = [self._light(m) for m in body.get("macs") or []]
            if not lights:
                raise ApiError("Select lights first")
            patch = self._manual_patch(body.get("manual"))
            for l in lights:
                l["manual"].update(patch)
            self._changed()
        return {"ok": True, "count": len(lights)}

    def remove_light(self, body):
        with self.lock:
            macs = body.get("macs") or [body.get("mac")]
            for mac in macs:
                light = self._light(mac)
                del self.lights[light["mac"]]
                self.discovered.setdefault(light["mac"], {"mac": light["mac"], "ip": light["ip"],
                                                          "module": light.get("module", ""), "fw": ""})
                log.info("Removed light '%s' from the show", self._label(light))
                self._ungroup([light["mac"]])
            self._changed()
            return {"ok": True}

    # ------------------------------------------------------------ groups (visual only)
    def _group(self, gid):
        for g in self.groups:
            if g["id"] == gid:
                return g
        raise ApiError("Unknown group")

    def _ungroup(self, macs):
        """Take lights out of whatever group they are in; drop groups that become empty."""
        macs = set(macs)
        for g in self.groups:
            g["members"] = [m for m in g["members"] if m not in macs]
        self.groups = [g for g in self.groups if g["members"]]

    def _members(self, macs):
        out = []
        for m in macs or []:
            m = wiz.normalize_mac(m)
            if m not in self.lights:
                raise ApiError("Only lights in the show can be grouped")
            if m not in out:
                out.append(m)
        if not out:
            raise ApiError("Select lights to group first")
        return out

    def create_group(self, body):
        with self.lock:
            members = self._members(body.get("macs"))
            self._ungroup(members)          # a light belongs to one group (one string)
            used = {g["color"] for g in self.groups}
            color = next((c for c in show.GROUP_COLORS if c not in used),
                         show.GROUP_COLORS[len(self.groups) % len(show.GROUP_COLORS)])
            name = str(body.get("name") or f"Group {len(self.groups) + 1}")[:64]
            g = {"id": show.new_group_id(), "name": name, "color": color, "members": members}
            self.groups.append(g)
            self._changed()
        log.info("Created group '%s' (%d lights)", name, len(members))
        return {"ok": True, "id": g["id"]}

    def update_group(self, body):
        with self.lock:
            g = self._group(body.get("id"))
            if "name" in body:
                g["name"] = str(body["name"])[:64] or g["name"]
            if "color" in body:
                c = str(body["color"])
                if not re.fullmatch(r"#[0-9a-fA-F]{6}", c):
                    raise ApiError("Color must look like #ff8800")
                g["color"] = c
            if "add" in body:
                members = self._members(body["add"])
                self._ungroup(members)
                g = next((x for x in self.groups if x["id"] == body["id"]), None)
                if g is None:                # group was emptied by the move
                    raise ApiError("Unknown group")
                g["members"] += [m for m in members if m not in g["members"]]
            if "remove" in body:
                rm = {wiz.normalize_mac(m) for m in body["remove"] or []}
                g["members"] = [m for m in g["members"] if m not in rm]
                self.groups = [x for x in self.groups if x["members"]]
            self._changed()
            return {"ok": True}

    def delete_group(self, body):
        with self.lock:
            g = self._group(body.get("id"))
            self.groups.remove(g)
            self._changed()
        log.info("Deleted group '%s'", g["name"])
        return {"ok": True}

    # ------------------------------------------------------------ arrange / reset
    def set_arrange(self, body):
        with self.lock:
            if "enabled" in body:
                on = bool(body["enabled"])
                if on and self.testpattern:
                    self.testpattern.stop()     # only one of arrange / test pattern / blackout
                if on and self.blackout:
                    self.blackout = False
                    log.info("Blackout off")
                if on != self.arrange["enabled"]:
                    log.info("Arrange mode %s", "on" if on else "off")
                self.arrange["enabled"] = on
                if not on:
                    self.arrange["hover"] = None
            if "selected" in body:
                self.arrange["selected"] = [wiz.normalize_mac(m) for m in body["selected"] or []]
            if "hover" in body:
                self.arrange["hover"] = wiz.normalize_mac(body["hover"]) if body["hover"] else None
            return {"ok": True}

    def set_test(self, body):
        if not self.testpattern:
            raise ApiError("Test pattern is not available")
        if body.get("enabled"):
            with self.lock:
                if self.blackout:
                    self.blackout = False
                    log.info("Blackout off")
            self.testpattern.start()
        else:
            self.testpattern.stop()
        return {"ok": True}

    def set_blackout(self, body):
        """Every light off, regardless of DMX and manual overrides (until switched off again)."""
        on = bool(body.get("enabled"))
        if on and self.testpattern:
            self.testpattern.stop()
        with self.lock:
            if on:
                self.arrange.update(enabled=False, hover=None)
            changed = on != self.blackout
            self.blackout = on
        if changed and on:
            log.warning("Blackout on - all lights are off", extra=NOTIFY)
        elif changed:
            log.info("Blackout off - lights follow DMX / manual again", extra=NOTIFY)
        return {"ok": True}

    def check_connection(self, body):
        """Ping the given lights (getPilot) and report who answered. Lights that have not
        answered after 1.5 s get one more ping (a single UDP packet can get lost); the
        result is ready after 3 s. Replies also update the online status as usual."""
        with self.lock:
            lights = [self._light(m) for m in body.get("macs") or []]
            targets = [(l["mac"], l["ip"], self._label(l)) for l in lights if l["ip"]]
            no_ip = [self._label(l) for l in lights if not l["ip"]]
        if not lights:
            raise ApiError("Select lights first")
        results = {}                     # ip -> (rtt, data)
        sent_at = {}
        tr = self.transport

        def make_cb(ip):
            def cb(data, t):
                if ip not in results:
                    results[ip] = (t - sent_at[ip], data)
            return cb

        for _, ip, _ in targets:
            tr.capture[ip] = make_cb(ip)
        try:
            for _, ip, _ in targets:
                sent_at[ip] = time.monotonic()
                tr.ping(ip, "check")
            end = time.monotonic() + 3.0
            retried = False
            while time.monotonic() < end and len(results) < len(targets):
                if not retried and time.monotonic() > end - 1.5:
                    retried = True
                    for _, ip, _ in targets:
                        if ip not in results:
                            tr.ping(ip, "check")     # rtt stays measured from the first ping
                time.sleep(0.02)
        finally:
            for _, ip, _ in targets:
                tr.capture.pop(ip, None)
        ok, failed = [], []
        for mac, ip, name in targets:
            if ip in results:
                rtt, data = results[ip]
                res = {}
                try:
                    res = json.loads(data).get("result") or {}
                except (ValueError, AttributeError):
                    pass
                ok.append({"mac": mac, "name": name, "ip": ip, "rtt_ms": round(rtt * 1000),
                           "rssi": res.get("rssi"), "on": res.get("state")})
            else:
                failed.append({"mac": mac, "name": name, "ip": ip})
        ok.sort(key=lambda r: r["rtt_ms"])
        log.info("Connection check: %d of %d light(s) answered%s", len(ok), len(targets),
                 (" - no answer: " + ", ".join(f["name"] for f in failed)) if failed else "")
        return {"responded": ok, "failed": failed, "no_ip": no_ip}

    def send_off(self, body):
        """Send one turn-off command to each given light (e.g. to clear values a light kept
        after power-up while there is no Art-Net yet). Nothing in the app changes: a light
        that DMX or a manual override controls gets its value again at the next keep-alive.
        Returns how many lights confirmed within 1.5 s."""
        with self.lock:
            targets = [(l["mac"], l["ip"], self._label(l)) for l in
                       (self._light(m) for m in body.get("macs") or []) if l["ip"]]
        if not targets:
            raise ApiError("None of the selected lights has an IP address")
        t = time.monotonic()
        for _, ip, _ in targets:
            self.transport.send_pilot(ip, wiz.OFF, "turn_off")
        end = t + 1.5
        while time.monotonic() < end:
            if all(self.transport.last_reply.get(ip, 0) > t for _, ip, _ in targets):
                break
            time.sleep(0.05)
        missing = [name for _, ip, name in targets if self.transport.last_reply.get(ip, 0) <= t]
        log.info("Turn-off sent to %d light(s), %d confirmed%s", len(targets), len(targets) - len(missing),
                 (" - no answer: " + ", ".join(missing)) if missing else "")
        return {"ok": True, "sent": len(targets), "confirmed": len(targets) - len(missing), "missing": missing}

    def reset(self, _body=None):
        """Remove everything that is not Art-Net: manual overrides, arrange mode, test pattern, blackout."""
        if self.testpattern:
            self.testpattern.stop(quiet=True)
        with self.lock:
            n = 0
            for l in self.lights.values():
                if l["manual"]["enabled"]:
                    l["manual"]["enabled"] = False
                    n += 1
            self.arrange.update(enabled=False, hover=None)
            self.blackout = False
            if n:
                self._changed()
        log.info("Reset: %d manual override(s) cleared, arrange mode, test pattern and blackout off - only Art-Net is used now",
                 n, extra=NOTIFY)
        return {"ok": True}

    def debug_send(self, body):
        payload = body.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError as e:
                raise ApiError(f"Invalid JSON: {e}")
        if not isinstance(payload, dict) or "method" not in payload:
            raise ApiError('Payload must be a JSON object with "method", e.g. {"method":"getPilot"}')
        payload.setdefault("params", {})
        with self.lock:
            if body.get("mac"):
                mac = wiz.normalize_mac(body["mac"])
                src = self.lights.get(mac) or self.discovered.get(mac)
                if not src:
                    raise ApiError("Unknown light")
                ip = src["ip"]
            else:
                ip = _ip(body.get("ip"), "IP")
        self.transport.send_debug(ip, payload)
        return {"ok": True}

    # ------------------------------------------------------------ settings
    def update_settings(self, body):
        with self.lock:
            s = copy.deepcopy(self.settings)
            a = body.get("artnet") or {}
            if "enabled" in a:
                s["artnet"]["enabled"] = bool(a["enabled"])
            if "bind_ip" in a:
                s["artnet"]["bind_ip"] = _ip(a["bind_ip"], "Art-Net bind IP")
            if "port" in a:
                s["artnet"]["port"] = _int(a["port"], "Art-Net port", 1, 65535)
            d = body.get("discovery") or {}
            for k in ("broadcast", "range_start", "range_end"):
                if k in d:
                    s["discovery"][k] = _ip(d[k], k.replace("_", " "))
            if "timeout" in d:
                s["discovery"]["timeout"] = _float(d["timeout"], "Discovery timeout", 0.5, 30)
            if "scan_rate" in d:
                s["discovery"]["scan_rate"] = _int(d["scan_rate"], "Scan rate", 20, 20000)
            if "stress_pause" in d:
                s["discovery"]["stress_pause"] = _int(d["stress_pause"], "Pause on high load", 2, 600)
            if int(ipaddress.IPv4Address(s["discovery"]["range_start"])) > \
                    int(ipaddress.IPv4Address(s["discovery"]["range_end"])):
                raise ApiError("Range start must be before range end")
            o = body.get("output") or {}
            if "ct_min" in o:
                s["output"]["ct_min"] = _int(o["ct_min"], "CT min", 1000, 20000)
            if "ct_max" in o:
                s["output"]["ct_max"] = _int(o["ct_max"], "CT max", 1000, 20000)
            if "refresh_interval" in o:
                s["output"]["refresh_interval"] = _float(o["refresh_interval"], "Refresh interval", 0.05, 60)
            if "keepalive" in o:
                s["output"]["keepalive"] = _float(o["keepalive"], "Keep-alive interval", 1, 600)
            if "min_interval" in o:
                s["output"]["min_interval"] = _float(o["min_interval"], "Min interval", 0, 5)
            ar = body.get("arrange") or {}
            for k in ("highlight", "identify", "lowlight"):
                if f"{k}_color" in ar:
                    c = str(ar[f"{k}_color"])
                    if not re.fullmatch(r"#[0-9a-fA-F]{6}", c):
                        raise ApiError("Color must look like #ff8800")
                    s["arrange"][f"{k}_color"] = c.lower()
                if f"{k}_level" in ar:
                    s["arrange"][f"{k}_level"] = _int(ar[f"{k}_level"], f"{k} level", 0, 100)
            tp = body.get("test") or {}
            if "hold" in tp:
                s["test"]["hold"] = _float(tp["hold"], "Test pattern on-time", 0.1, 120)
            if "timeout" in tp:
                s["test"]["timeout"] = _float(tp["timeout"], "Test pattern reply timeout", 0.5, 30)
            h = body.get("health") or {}
            if "interval" in h:
                s["health"]["interval"] = _float(h["interval"], "Check interval", 0, 3600)
            if "timeout" in h:
                s["health"]["timeout"] = _float(h["timeout"], "Check timeout", 0.5, 60)
            self.settings = s
            self._changed()
            self._apply_settings_changed()
        log.info("Settings changed")
        return {"ok": True}

    # ------------------------------------------------------------ files
    def list_files(self, _body=None):
        files = []
        for n in sorted(os.listdir(self.shows_dir), key=str.lower):
            p = os.path.join(self.shows_dir, n)
            if n.lower().endswith(".json") and os.path.isfile(p):
                files.append({"name": n[:-5], "modified": os.path.getmtime(p)})
        return {"files": files}

    def new_show(self, _body=None):
        if self.testpattern:
            self.testpattern.stop(quiet=True)
        with self.lock:
            self.settings = show.default_settings()
            self.lights = {}
            self.groups = []
            self.arrange = {"enabled": False, "selected": [], "hover": None}
            self.path = None
            self.dirty = False
            self._apply_settings_changed()
        log.info("New show")
        return {"ok": True}

    def save_show(self, body):
        with self.lock:
            if body.get("name"):
                path = self._show_path(body["name"])
                if os.path.exists(path) and path != self.path and not body.get("overwrite"):
                    raise ApiError(f"A show named '{body['name']}' already exists")
            else:
                path = self.path
            if not path:
                raise ApiError("No name given")
            try:
                show.save(path, self.settings, self.lights, self.groups)
            except OSError as e:
                raise ApiError(f"Cannot save: {e}")
            self.path = path
            self.dirty = False
            self._remember_last()
        log.info("Saved show '%s'", os.path.basename(path)[:-5])
        return {"ok": True}

    def load_show(self, body):
        return self.load_path(self._show_path(body.get("name")))

    def load_path(self, path):
        if self.testpattern:
            self.testpattern.stop(quiet=True)
        try:
            settings, lights, groups = show.load(path)
        except FileNotFoundError:
            raise ApiError(f"Show not found: {os.path.basename(path)}")
        except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
            raise ApiError(f"Cannot load {os.path.basename(path)}: {e}")
        with self.lock:
            self.settings = settings
            self.lights = lights
            self.groups = groups
            self.arrange = {"enabled": False, "selected": [], "hover": None}
            self.path = path
            self.dirty = False
            self._remember_last()
            self._apply_settings_changed()
        log.info("Loaded show '%s' (%d lights)", os.path.basename(path)[:-5], len(lights))
        if self.health:
            self.health.check_now()
        return {"ok": True}
