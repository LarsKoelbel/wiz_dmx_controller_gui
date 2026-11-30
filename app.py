"""WiZ DMX controller - start with:  python app.py [show.json] [--port 8080]"""
import argparse
import logging
import os
import sys
import threading
import webbrowser

from wizdmx import wiz
from wizdmx.artnet import ArtNetReceiver
from wizdmx.engine import Engine
from wizdmx.health import Health
from wizdmx.messages import MessageLog
from wizdmx.netmon import NetMonitor
from wizdmx.testpattern import TestPattern
from wizdmx.state import AppState, ApiError
from wizdmx.web import make_server

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser(description="Art-Net to WiZ light controller")
    ap.add_argument("show", nargs="?", help="show file to load (default: last used show)")
    ap.add_argument("--host", default="0.0.0.0", help="web UI listen address (default 0.0.0.0)")
    ap.add_argument("--port", type=int, default=8080, help="web UI port (default 8080)")
    ap.add_argument("--shows-dir", default=os.path.join(BASE_DIR, "shows"))
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(asctime)s %(name)-7s %(levelname)-7s %(message)s",
                                           datefmt="%H:%M:%S"))
    messages = MessageLog()
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(console)
    root.addHandler(messages)
    log = logging.getLogger("app")

    state = AppState(BASE_DIR, os.path.abspath(args.shows_dir))
    transport = wiz.Transport()
    artnet = ArtNetReceiver()
    engine = Engine(state, transport, artnet)
    health = Health(state, transport, artnet)
    state.transport, state.artnet, state.engine = transport, artnet, engine
    state.health, state.messages = health, messages
    netmon = NetMonitor()
    transport.on_rtt = netmon.add
    state.netmon = health.netmon = netmon
    state.testpattern = TestPattern(state, transport, engine)
    state.on_settings_changed = lambda s: artnet.configure(s["artnet"])

    to_load = args.show or state.last_show()
    if to_load and os.path.exists(to_load):
        try:
            state.load_path(os.path.abspath(to_load))
        except ApiError as e:
            log.error("%s", e)
    artnet.configure(state.settings["artnet"])
    engine.start()
    health.start()

    try:
        srv = make_server(state, args.host, args.port)
    except OSError as e:
        log.error("Cannot start web UI on %s:%d: %s", args.host, args.port, e)
        sys.exit(1)
    url = f"http://localhost:{args.port}/"
    log.info("Web UI: %s  (shows folder: %s)", url, state.shows_dir)
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopping")
    finally:
        engine.stop()
        health.stop()


if __name__ == "__main__":
    main()
