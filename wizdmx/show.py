"""Show file model: settings + lights, saved as JSON."""
import copy
import json
import os
import uuid

from . import wiz

FORMAT = "wiz-dmx-show"
VERSION = 1

DEFAULT_SETTINGS = {
    "artnet": {"enabled": True, "bind_ip": "0.0.0.0", "port": 6454},
    "discovery": {
        "broadcast": "10.255.255.255",
        "range_start": "10.201.0.1",
        "range_end": "10.201.255.254",
        "timeout": 2.5,
        "scan_rate": 1000,          # range scan: addresses per second
        "stress_pause": 15,         # range scan: first pause (s) when the network is under high load
    },
    "output": {
        "ct_min": 2200,             # Kelvin at CT channel = 0
        "ct_max": 6500,             # Kelvin at CT channel = 255
        "refresh_interval": 0.5,    # resend an unconfirmed command after n seconds
        "keepalive": 10,            # resend a confirmed state every n seconds
        "min_interval": 0.03,       # minimum time between two commands per light
    },
    "arrange": {
        "highlight_color": "#ffffff",   # selected lights
        "highlight_level": 100,
        "identify_color": "#00a0ff",    # light under the mouse (blinks)
        "identify_level": 100,
        "lowlight_color": "#ff8000",    # all other lights
        "lowlight_level": 0,            # 0 = off
    },
    "test": {
        "hold": 2,                  # test pattern: seconds each light stays on
        "timeout": 3,               # test pattern: max. seconds to wait for a light to confirm
    },
    "health": {
        "interval": 60,             # check silent lights every n seconds (0 = off)
        "timeout": 3,               # no answer within n seconds = offline
    },
}


def default_settings():
    return copy.deepcopy(DEFAULT_SETTINGS)


def default_manual():
    # dimmer..ct are used by bulbs, "on" by sockets
    return {"enabled": False, "dimmer": 255, "r": 0, "g": 0, "b": 0, "w": 255, "ct": 128, "on": True}


def new_light(mac, ip, module=""):
    return {
        "mac": mac,
        "ip": ip,
        "name": "",
        "module": module,
        "kind": wiz.kind_from_module(module),
        "trigger": 128,             # sockets: on when the channel is >= trigger
        "universe": None,
        "address": None,
        "pos": None,
        "manual": default_manual(),
    }


def _merge(base, override):
    """Copy known keys of override into base (recursively), keeping types sane."""
    for k, v in (override or {}).items():
        if k not in base:
            continue
        if isinstance(base[k], dict) and isinstance(v, dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def sanitize_light(d: dict) -> dict:
    light = new_light(d["mac"], d.get("ip", ""), d.get("module", ""))
    for k in ("name", "universe", "address", "pos", "trigger"):
        if k in d:
            light[k] = d[k]
    if d.get("kind") in wiz.KINDS:
        light["kind"] = d["kind"]
    light["manual"] = _merge(default_manual(), d.get("manual"))
    if light["pos"] is not None:
        light["pos"] = [int(light["pos"][0]), int(light["pos"][1])]
    return light


def load(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != FORMAT:
        raise ValueError("Not a WiZ DMX show file")
    settings = _merge(default_settings(), data.get("settings"))
    lights = {}
    for d in data.get("lights", []):
        light = sanitize_light(d)
        lights[light["mac"]] = light
    groups = []
    taken = set()
    for g in data.get("groups", []):
        members = [m for m in g.get("members", []) if m in lights and m not in taken]
        taken.update(members)
        groups.append({"id": str(g.get("id") or new_group_id()), "name": str(g.get("name", "Group")),
                       "color": str(g.get("color", GROUP_COLORS[0])), "members": members})
    return settings, lights, groups


GROUP_COLORS = ["#f0a020", "#3d8bfd", "#3ccf6e", "#c026d3", "#e5484d", "#14b8a6", "#eab308", "#f472b6"]


def new_group_id():
    return uuid.uuid4().hex[:8]


def save(path, settings, lights, groups):
    data = {
        "format": FORMAT,
        "version": VERSION,
        "settings": settings,
        "lights": list(lights.values()),
        "groups": groups,
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)
