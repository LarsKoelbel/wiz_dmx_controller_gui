"""Application state and JSON API handlers."""
import copy
import ipaddress
import json
import logging
import os
import re
import threading
import time

from . import show, wiz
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
            ("POST", "discover"): self.start_discovery,
            ("POST", "health/check"): self.health_check,
            ("POST", "light/probe"): self.probe_light,
            ("POST", "light/add"): self.add_light,
            ("POST", "light/update"): self.update_light,
            ("POST", "light/place"): self.place_lights,
            ("POST", "light/patch"): self.patch_lights,
            ("POST", "light/unpatch"): self.unpatch_lights,
            ("POST", "light/remove"): self.remove_light,
            ("POST", "group/create"): self.create_group,
            ("POST", "group/update"): self.update_group,
            ("POST", "group/delete"): self.delete_group,
            ("POST", "arrange"): self.set_arrange,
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
                d["status"] = self._status(l["mac"])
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
                "file": {"path": self.path,
                         "name": os.path.splitext(os.path.basename(self.path))[0] if self.path else None,
                         "dirty": self.dirty},
                "discovery": dict(self.discovery),
                "artnet": self.artnet.stats() if self.artnet else None,
                "output": dict(self.engine.output) if self.engine and str(
                    (body or {}).get("output", "1")) != "0" else {},
                "kinds": wiz.KINDS,
                "messages": self.messages.since(since) if self.messages else [],
            }

    # ------------------------------------------------------------ discovery
    def start_discovery(self, body):
        mode = body.get("mode", "broadcast")
        if mode not in ("broadcast", "scan"):
            raise ApiError("mode must be broadcast or scan")
        with self.lock:
            if self.discovery["running"]:
                raise ApiError("Discovery already running")
            cfg = dict(self.settings["discovery"])
            self.discovery.update(running=True, mode=mode, progress=0.0, found=0, error=None)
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
                                 float(cfg["timeout"]), scan=(mode == "scan"), progress=progress)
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

    def _register(self, info):
        """Remember a found bulb; update the IP of a known light (MAC is the identity)."""
        mac = info["mac"]
        self.discovered[mac] = {"mac": mac, "ip": info["ip"],
                                "module": info.get("module", ""), "fw": info.get("fw", "")}
        light = self.lights.get(mac)
        if light:
            if light["ip"] != info["ip"]:
                log.warning("Light '%s' changed IP %s -> %s (updated)", light["name"] or mac,
                            light["ip"], info["ip"], extra=NOTIFY)
                light["ip"] = info["ip"]
                self._changed()
            if info.get("module") and light.get("module") != info["module"]:
                light["module"] = info["module"]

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
                m = body["manual"] or {}
                if "enabled" in m:
                    light["manual"]["enabled"] = bool(m["enabled"])
                if "on" in m:
                    light["manual"]["on"] = bool(m["on"])
                for k in ("dimmer", "r", "g", "b", "w", "ct"):
                    if k in m:
                        light["manual"][k] = _int(m[k], k, 0, 255)
            self._changed()
            return {"ok": True}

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

    def reset(self, _body=None):
        """Remove everything that is not Art-Net: manual overrides and arrange mode."""
        with self.lock:
            n = 0
            for l in self.lights.values():
                if l["manual"]["enabled"]:
                    l["manual"]["enabled"] = False
                    n += 1
            self.arrange.update(enabled=False, hover=None)
            if n:
                self._changed()
        log.info("Reset: %d manual override(s) cleared, arrange mode off - only Art-Net is used now",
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
