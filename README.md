# ASCENT Tracker

Tracker discovers CRSF, CoT and MAVLink sources on Ascent VRX Max HF and WF.
The desktop shows each source's name, protocol and last-seen age. Tracker
starts independently with the stock display. Front Panel Manager in AC+
owns display firmware, settings and optional port handoff. With a compatible
panel and Tracker running, the panel can show Tracker fields, adjust station
MSL and forward data to a paired AAT ESP32-S3 companion. Loading Tracker
does not install panel firmware.

The antenna tracker runs its manufacturer's stock firmware. ASCENT does
not modify it. The optional Elecrow CrowPanel tools apply only to the
ESP32-S3 companion.

On an Ascent VRX Max with receiver settings installed, open **http://tracker.local/** on
the Ascent VRX Max Wi-Fi or its local Ethernet link. The receiver serves the station
elevation editor and checks its clocks automatically when the page opens.
The phone or laptop supplies UTC locally, including when it has no Internet
connection. [Receiver setup and clock behavior](docs/tracker-widget.md)

Like every ASCENT widget it is self-contained — its own loopback host server and its
own `widget/` UI — and the base application (Ascent Control / Ascent Control+) only
scans, moves and loads/unloads it.

## Downloads

- **SDK preview ZIP** (`tracker-preview`, separate from the built-in Tracker ID) — put this in the ASCENT Control Widgets folder and choose
  **Rescan**. It uses the public Widget SDK 0.1 declarative schema. The catalog
  validates its metadata and text view.
- **Standalone monitor ZIP** — extract it, then run
  `python host/widget_server.py tracker-status.json` and open the printed local URL.
  Point it at an existing Tracker status feed. The monitor uses the Python
  standard library. For an Ascent VRX Max with Tracker already installed, the included
  status mirror can show an invalid receiver clock without changing it.

The public SDK catalog does not start the monitor or deploy the receiver.
The monitor runs independently of AC and AC+. See the
[Tracker guide](docs/tracker-widget.md) for receiver and CrowPanel scope.
Receiver and firmware images are separate from the monitor release.
See [qualification and AC+ integration](docs/qualification-and-host-integration.md)
for the bench evidence, open limits, and approved AAT endpoint.

## Development

Install the pinned dependencies with `python -m pip install -r host/requirements.txt`.
From this directory, run `PYTHONPATH=host python -m unittest discover -s tests`
for offline host checks. A C++ host
compiler can also run `tests/source-row-test.cpp`. These checks use synthetic
data. They do not qualify hardware, standalone cold boot, or receiver output.

Build the catalog package with `python tools/build_sdk_preview.py tracker-sdk-preview.zip`.
Use the [CrowPanel build recipe](docs/crowpanel-build.md) for offline companion builds
from the command line or the standalone widget.

Build the monitor from a committed source revision with
`python tools/build_tracker_widget.py tracker-standalone.zip`.

## Optional RF prototype

The [RF tracking study and simulator](docs/dual-axis-rf-tracking.md) describe
the Ascent VRX Max prototype and its offline evaluation. The standard receiver installer
and desktop preview do not enable this prototype.

### Panel status without station settings

The optional `--panel-only` mode of `host/panel_station.py` serves the
existing local panel socket using only the Python standard library. It reads
the shared display layout or honors the panel's saved selectors. Only
verified live receiver readings are returned. Tracker presence reports
waiting, station elevation stays unavailable, and elevation reads and
writes are ignored. The normal station invocation is unchanged.

This worker never opens the UART. It requires the existing exclusive bridge
and shares its station lock with the full provider. Stop one provider before
starting the other. The worker alone cannot replace a serial bridge or
keep a receiver process alive across widget removal. It is not automatically
installed or started by this revision.

### Independent C01 status session

The optional `host/panel_status_session.py` supervisor and
`receiver/panel_status.c` bridge carry panel status without loading the
Tracker station. Build the native component with a Linux C11 compiler and
`-D_DEFAULT_SOURCE`. The worker uses the Python standard library. Both
components must live outside the widget tree with an independent interpreter.

The caller owns C01 eligibility, identity and the boot-bound session. It must
confirm stock handback before Tracker installation, panel settings or
maintenance. A compatible Widget Manager requests handback on the open
display lease during Tracker installation. The status supervisor returns
an acknowledgement through that same descriptor after verifying the
original stock process has reclaimed the port. A status read leaves the
provider running. Other clients must stop it before changing ownership. The supervisor checks the stock process,
Tracker absence and the updater, obtains the exclusive display lease and
hands a single serial descriptor to the bridge. The independent sockets
live under `/tmp/ascent-panel`. Only display polls get replies. After
three missed polls and one response window the bridge exits. No retry,
station change or firmware operation is automatic.

An authorized caller can arm `after_unload(enabled, binary)` once for the
current boot. The manager signals an explicit Tracker removal by locking
the pending request after verifying the unload. Startup requires the
request to remain held until the provider has the port and reply socket.
Revocation, failed startup or a withdrawn request leaves no success
acknowledgement. Temporary absence during update does not signal startup.

Use `supervise(approval, binary, start_now=...)` for repeated handoffs.
The caller verifies the selected Max, C01 release and operator choice,
then supplies the current receiver boot, approved factory version and
full approved application SHA-256. Returning None revokes the session.
Use immediate start only for a verified idle display. Otherwise wait for
an explicit unload. A successful return to stock arms another request.
Every acquisition reads the running build with a fresh nonce before
giving the port to the status bridge. A timeout, changed approval or
ownership error ends the session. The bridge remains status-only.

Run `PYTHONPATH=host python3 -B -m unittest discover -s tests -p test_panel_status_bridge.py`
on Linux. The test uses a pseudo-terminal and simulated stock process.
This revision does not install a service or enable the provider on a receiver.
Physical handback, stock controls and startup still need qualification.
