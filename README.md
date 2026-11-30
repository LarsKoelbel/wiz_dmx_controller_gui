# WiZ DMX controller

Receives Art-Net from a lighting console and drives WiZ smart bulbs over UDP
(port 38899). It uses only the Python 3 standard library, so there is nothing to install.

## Start

```
start.bat                 (or)   python app.py [show.json] [--port 8080] [--no-browser]
```

The web UI opens at http://localhost:8080. It listens on all interfaces, so a tablet on
the same network can use it too (`--host 127.0.0.1` restricts it to this PC). The last
saved or loaded show is loaded again on startup. Shows are saved by name in `shows/`.

## On a phone

Open `http://<pc-ip>:8080` on a phone on the same network. On a narrow screen in portrait
the page switches to phone mode:
- The grid fills the screen, and a tab bar at the bottom has **Grid · Lights · Edit · Arrange**.
- File, patch, mode and tool buttons are in the **☰** menu.
- **Tap** a light to select it, and tap it again to edit it. With **Multi** on, taps add to the selection.
- **Long-press** a light, then drag it to move it. A quick drag pans, and pinching zooms.
- In the Lights tab, tap a new light and choose **Place on grid**.

Walking around the room with Arrange on is the easiest way to find lights: each tapped
light is highlighted.

## Channel layout (6 channels per light)

| Ch | Function | Notes |
|----|----------|-------|
| 1 | Dimmer | 0 = off; 1–255 maps to WiZ dimming 10–100 % |
| 2–4 | Red, Green, Blue | if any of R/G/B > 0 the light shows that color |
| 5 | White | used when R/G/B are all 0; brightness = Dimmer × White |
| 6 | CT | 0–255 maps to *CT min*–*CT max* (default 2200–6500 K, set under Settings) |

Addresses are written `universe.address`, and the universe number is the Art-Net
universe: `2.005` means Art-Net universe 2, channel 5, and the first address is `0.001`.
You can also type an absolute address (e.g. `1029` = `2.005`).

## Sockets

WiZ sockets (smart plugs) use **1 channel**: the socket is on when the channel is at or
above its **trigger value** (set per socket, default 128), and off below it. The type is
detected from the WiZ model name, and you can change it under *Type* in the light's
panel. Otherwise a socket works like a bulb (grid, groups, patch, availability check),
and it has its own icon.
- **Manual override**: a single ON/OFF switch.
- **Arrange mode**: on when selected, blinks on hover, otherwise off. The low-light color
  does not apply to sockets.

## What controls a light (highest priority first)

1. **Arrange mode**: selected lights show the highlight color (default white). A light that
   is not selected flashes in the hover color (default blue) while the mouse is over it.
   All other lights show the low-light color (default off). Set the colors and levels under
   Settings → Arrange mode.
2. **Manual (MAN)**: the light's own dimmer, color, white and CT values. Use this for
   static installations without a console.
3. **DMX**: values from Art-Net. The last values received are held.
4. Otherwise the light is not touched.

**Test pattern** (Test button next to Arrange, or the **T** key) checks every light in
turn, ignoring DMX. Order: x left to right, then y top to bottom; lights not on the grid
come last. For each light: switch it on in its own rainbow color (sockets just switch on),
wait until it confirms, keep it on (default 2 s), switch it off, wait until it confirms,
then the next light. All other lights are off. It repeats until you stop it, and after
each round it lists the lights that did not respond. Arrange mode and the test pattern
cannot be on at the same time. The on-time and the reply timeout are under
Settings → Test pattern.

**Blackout** (Mode → Blackout) switches every light off, regardless of DMX and manual
overrides, until you switch it off again. Blackout, Arrange and Test pattern exclude each
other.

**Turn off** (Selection → Turn off, or in the light / selection panel) sends a single
turn-off command to the selected lights and reports how many confirmed. It is meant for
clearing values a light kept after power-up while there is no Art-Net yet. Nothing in the
app changes: a light that DMX or a manual override controls gets its value again at the
next keep-alive (within 10 s).

**Manual values for several lights**: with several lights selected, the selection panel
has the same manual controls as a single light (dimmer, color, white, CT; ON/OFF for
sockets). They start with the values of the last selected light. Moving a control sets
that value on all selected lights, which keep their other values. The checkbox switches
the manual override on or off for all of them.

**Check** (Selection → Check, or *Check connection* in the light / selection panel) pings
the selected lights and lists which ones answered (with reply time, Wi-Fi signal strength
and on/off state) and which ones did not. Lights that have not answered after 1.5 s get a
second ping; the result is ready after 3 s. *Select failed* selects the lights that did
not answer, e.g. to run *Update IP* on them.

**Ctrl+A** selects every light in the show (on the grid or not).

**Reset** switches off all manual overrides, arrange mode, test pattern and blackout, so only Art-Net is used.
A light that nothing controls any more is switched off once.

## Grid

The **?** button next to the zoom controls lists all mouse and keyboard shortcuts.
The grid has no edges. Drag the background to pan, use the mouse wheel to zoom (pinch on
touch screens), and press **F** to fit all lights in view.

Selecting:
- **Right-click + drag** (anywhere) or **Shift+drag** (on the background): rectangle select.
- **Shift+click** on a light: selects every light in the rectangle between the first selected light and this one.
- **Ctrl** with a click or a rectangle: adds to the selection.

Dragging several selected lights moves
them together and keeps their layout.

## Groups

Groups (for example, the lights on one string) are only for display and do not change
the output. Select lights and press **G** (or click *Create group*). A light belongs to one
group at a time. On the grid, each group gets a coloured outline that follows its cells.
Click the group's label (or its entry in the sidebar) to select the whole group, or drag
the label to move the group. The outline is a rectangle that grows to include every
light in the group, even one dragged out of line.

## Blind

**Blind** (next to the zoom buttons, or the **B** key) stops showing live light colors in
the browser, which helps when the page is slow. The lights themselves keep working
normally.

## Patch

Select lights, then click **Patch…** (or press **P**). The lights are numbered by grid
position, x first and then y (or rows first), with the direction you choose. If the
selection already has addresses, the lowest one is suggested as the start; otherwise the
lowest free address. A light is never split across two universes, and overlaps with
other lights are flagged.

**Unpatch** (next to Patch, or in the selection panel) removes the DMX address from all
selected lights, after a confirmation.

**Flip** (⇆ / ⇅ next to Unpatch, or in the selection panel) is for a strip that was hung
the wrong way around. ⇆ reverses the address order in each row of the selection, and ⇅ in
each column. Flipping again restores the original addresses. Only lights on the grid are
flipped.

## Availability and messages

Lights that are being controlled answer every command, so they are not pinged. Lights
that were silent for the whole check interval (default 60 s) are pinged one after
another. A light with no answer for 3 s turns red. If it drops out after being online, a
pop-up appears in the corner.
**Console** (or the ` key) shows the message history. It also has a field that sends a
raw JSON command to the selected light and shows the answer.

**Update IP** (light panel or selection panel) removes the IP of the selected lights and
finds them again by MAC: first by broadcast, then by scanning the IP range if some are
still missing. Lights that cannot be found keep no IP, are shown in red, and a warning
names them.

**Range scans are paced** (default 1000 addresses/s, so about 65 s for 10.201.0.0/16) so
they do not flood the Wi-Fi. While a scan runs, the app pings up to 3 known lights
twice a second and watches how fast they answer (replies to the scan itself are not
used, because a bulb that is contacted for the first time in a while answers slowly
even on a quiet network). Nothing is judged until the app has learned the normal reply
time. If replies become much slower than normal (median of the last 5 s above
5× normal and normal + 100 ms, for at least 6 s, so a short burst such as all lights waking up after a mode change does not count), the scan pauses (default 15 s, doubled on each repeat,
max. 2 min) and then tries again. A warning bar stays at the top of the page while
the high load lasts. Speed and pause are under Settings → Discovery.

**Traffic to the lights**: every WiZ light answers every command, so the app knows what
arrived. A changed state is sent right away. A confirmed state is only repeated every
10 s (keep-alive). An unconfirmed command is retried every 0.5 s, and a light that does
not answer at all only every 3 s, so a struggling Wi-Fi is not loaded even more. Both
intervals are under Settings → Output.

**Pop-ups for connection problems** appear only when a light has been gone for 10 s, and
lights that drop out together are reported in one message. Tiles turn red immediately.

**Diagnostics** (Tools → Diagnostics, or `/diag.html`): traffic per second by type,
reply rate and reply times per light, network load, output engine timing, CPU load of
the machine running the app and, on Linux, its Wi-Fi (access point mode and number of
connected clients). *Copy JSON* copies everything, e.g. to send it to someone. The same
data is available as JSON at `/api/diag`.

Lights are identified by MAC address. When **Find lights** sees a known MAC at a new IP,
the light's IP is updated automatically.
