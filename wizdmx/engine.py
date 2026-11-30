"""Output engine: decides what every light should show and sends it.

Priority per light:
  0. Test pattern  -> one light after the other in rainbow colors, all others off
  1. Arrange mode  -> everything off, selected lights white, hovered light blinks
  2. Manual        -> the light's own dimmer / color / white / CT values
  3. DMX           -> 6 channels from the Art-Net universe at the light's address
  4. nothing       -> light is left alone (switched off once if it was controlled before)
"""
import threading
import time

from . import wiz

TICK = 0.01


class Engine:
    def __init__(self, state, transport, artnet):
        self.state = state
        self.transport = transport
        self.artnet = artnet
        self.output = {}   # mac -> {"source", "channels", "pilot"}
        self._sent = {}    # mac -> (pilot, ip, time)
        self._stop = False

    def start(self):
        threading.Thread(target=self._loop, name="engine", daemon=True).start()

    def stop(self):
        self._stop = True

    def _desired(self, now, light, kind, arrange, ct_min, ct_max, mac, test=None):
        socket = kind == "socket"
        if test and test["enabled"]:
            if mac == test["current"] and test["phase"] in ("on", "hold"):
                if socket:
                    return "test", None, dict(wiz.SOCKET_ON)
                r, g, b = test["color"]
                return "test", None, {"state": True, "dimming": 100, "r": r, "g": g, "b": b}
            return "test", None, dict(wiz.OFF)
        if arrange["enabled"]:
            # sockets can only be fully on, so the low light never switches them on
            low = wiz.OFF if socket else arrange["p_low"]
            if mac in arrange["selected"]:
                src, p = "highlight", arrange["p_highlight"]
            elif mac == arrange["hover"]:
                src, p = "identify", (arrange["p_identify"] if int(now * 4) % 2 == 0 else low)
            else:
                src, p = "arrange", low
            return src, None, (wiz.as_socket(p) if socket else p)
        if light is None:
            return None, None, None
        m = light["manual"]
        if m["enabled"]:
            if socket:
                on = m.get("on", True)
                return "manual", [255 if on else 0], dict(wiz.SOCKET_ON if on else wiz.OFF)
            ch = [m["dimmer"], m["r"], m["g"], m["b"], m["w"], m["ct"]]
            return "manual", ch, wiz.channels_to_pilot(ch, ct_min, ct_max)
        if light["universe"] is not None and light["address"] is not None:
            data = self.artnet.get(light["universe"])
            if data is not None:
                fp = wiz.footprint(kind)
                a = light["address"] - 1
                ch = list(data[a:a + fp])
                if len(ch) == fp:
                    if socket:
                        on = ch[0] >= int(light.get("trigger", 128))
                        return "dmx", ch, dict(wiz.SOCKET_ON if on else wiz.OFF)
                    return "dmx", ch, wiz.channels_to_pilot(ch, ct_min, ct_max)
        return None, None, None

    def _loop(self):
        while not self._stop:
            now = time.monotonic()
            todo = []
            output = {}
            st = self.state
            with st.lock:
                out_cfg = st.settings["output"]
                ct_min, ct_max = int(out_cfg["ct_min"]), int(out_cfg["ct_max"])
                min_iv = float(out_cfg["min_interval"])
                refresh = float(out_cfg["refresh_interval"])
                ac = st.settings["arrange"]
                arrange = {"enabled": st.arrange["enabled"],
                           "selected": set(st.arrange["selected"]),
                           "hover": st.arrange["hover"],
                           "p_highlight": wiz.color_pilot(ac["highlight_color"], ac["highlight_level"]),
                           "p_identify": wiz.color_pilot(ac["identify_color"], ac["identify_level"]),
                           "p_low": wiz.color_pilot(ac["lowlight_color"], ac["lowlight_level"])}
                test = {"enabled": st.test["enabled"], "current": st.test["current"],
                        "phase": st.test["phase"], "color": st.test["color"]}
                targets = [(mac, l["ip"], l, l.get("kind", "bulb")) for mac, l in st.lights.items()]
                if arrange["enabled"]:
                    targets += [(mac, d["ip"], None, wiz.kind_from_module(d.get("module")))
                                for mac, d in st.discovered.items() if mac not in st.lights]
                no_ip = {mac for mac, ip, _, _ in targets if not ip}
                for mac, ip, light, kind in targets:
                    source, ch, pilot = self._desired(now, light, kind, arrange, ct_min, ct_max, mac, test)
                    output[mac] = {"source": source, "channels": ch, "pilot": pilot}
                    if pilot is not None and ip:
                        todo.append((mac, ip, pilot))
            # Lights nothing controls any more (manual switched off without DMX,
            # reset, end of arrange mode, removed from show) are switched off once.
            active = {mac for mac, _, _ in todo}
            for mac, (p_pilot, p_ip, _) in list(self._sent.items()):
                # a light whose IP was removed must not get anything at its old address
                if mac not in active and mac not in no_ip and p_pilot != wiz.OFF:
                    self.transport.send_pilot(p_ip, wiz.OFF)
                    self._sent[mac] = (wiz.OFF, p_ip, now)
            for mac, ip, pilot in todo:
                prev = self._sent.get(mac)
                if prev is None:
                    send = True
                else:
                    p_pilot, p_ip, p_t = prev
                    age = now - p_t
                    if p_pilot != pilot or p_ip != ip:
                        send = age >= min_iv
                    else:
                        send = age >= refresh
                if send:
                    self.transport.send_pilot(ip, pilot)
                    self._sent[mac] = (pilot, ip, now)
            self.output = output
            time.sleep(TICK)
