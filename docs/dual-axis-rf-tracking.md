# Headless dual-axis RF tracking

The first increment is a transport-independent tracking policy and a repeatable
offline comparison. Its deployment target is the Ascent VRX Max receiver. The
traditional Ascent VRX Max ESP32-S3 to CrowPanel ESP32-S3 link and CrowPanel MAVLink UART
remain the planned path to an unmodified Crossbow. The desktop monitor is
optional. No RF policy runs in the current receiver installer.

## Existing paths and integration

Tracker receives TAK/CoT, MAVLink and CRSF positions. The receiver package uses
the native UDP tap and Python bridge, which owns source identity, freshness,
HAE-to-MSL conversion and MAVLink generation. The ESP32 firmware handles
forwarding, source selection and CrowPanel playback. The desktop loopback
monitor consumes status separately. GPS mode continues to use that path.
See [the Tracker guide](tracker-widget.md) and
[qualification and AC+ integration](qualification-and-host-integration.md).

The VRX needs a qualified local RF producer with capture time on a monotonic
clock, sample validity, a receiver/link identity and a configuration epoch.
An epoch changes on receiver, peer, channel, bandwidth, antenna selection or
transmit power changes. The policy consumes those samples and returns requested
angles. A future receiver service should own exclusive synthetic output,
explicit arm and override, a watchdog, an output acknowledgment or conservative
settling model, and a local status/log feed. AC+ may expose reviewed controls
through a receiver-bound host adapter. Headless operation must remain possible
without AC, Windows, or the PC USB monitor. An invalid receiver UTC clock is
still a GPS/CoT startup issue. RF sample timing should use a monotonic clock.

**Output interlock required before bench actuation.** The current CrowPanel can
replay a stale position at 1 Hz while Ascent VRX Max forwarding remains present. Dropping
an RF source does not guarantee that Crossbow stops receiving the last virtual
target. Synthetic output requires finite expiry at the consuming ESP32 and
verified inhibition on Stop, expiry, transport failure, manual override and
process restart. Keep real and synthetic source identity distinct. Scope
virtual targets to the Crossbow output path and exclude them from shared
aircraft feeds. The receiver should default to GPS/passive after restart and
require a fresh explicit arm for RF/HYBRID after interruption.

## Measurement inventory

The [Ascent VRX Max 19.2.17 producer trace and capture decoder](max-rf-qos-source.md)
identify the stock periodic Ground feed as the primary headless RF input.
The following RPC snapshot inventory provides complementary context.

The shared [AC decoder](https://github.com/TelaMechanica/ascent-control/blob/main/runtime/vendor_rf_telemetry.py)
and AC+ decoder expose a manual read-only GET DEBUG_RF snapshot (0x0100006b).
Two 11-byte prefixes in the 216-byte response represent local ground and peer
air-side data. The existing layouts are pinned to Ascent VRX Max HF 19.2.14 and Gnd485
19.2.4. Ascent VRX Max WF 19.2.17 is unverified. Host receipt time and request duration
are available. Measurement generation time, latency, cadence and effective
resolution are unknown.

| Measurement | Evidence and proposed use |
| --- | --- |
| Local/peer raw SNR | Unsigned 16-bit vendor field. Units, sign, saturation and relation to selected antenna unverified. Local ground field is the first candidate for controlled pointing tests. |
| AGC A/B | Two unsigned 8-bit gain codes. Chain mapping, calibration and even direction of change require bench work. |
| TX MCS / channel / power | Raw unsigned 8-bit codes. Channel is not frequency in MHz and power is not calibrated dBm. Record them with each trial. Treat relevant configuration changes as invalidating comparisons. |
| RX MCS and link state | Separate vendor status fields. MCS is discrete, adapts with hysteresis and lacks sufficient observability as a sole objective. Link state may gate sample validity after qualification. |
| LDPC counters | Raw 16-bit counters. Reset, wrap, integration interval and packet denominator are unqualified. |
| RSSI, packet loss, FEC rates, valid sample age | No verified calibrated RSSI or derived loss rate in this interface. The decoder does not establish capture age. |

Use one measured scalar per trial. A single observation cannot distinguish
azimuth and elevation error. The first experiment should record raw values
against external angle measurements at fixed power and RF configuration.
A composite objective requires evidence that the added signals improve
repeatability or pointing accuracy.

## Algorithm choice

The baseline probes each axis in both directions, with center observations
bracketing the round. Use sample medians, reject drift between center
observations, and require a minimum measurable improvement. Reverse the probe
order on alternate rounds. Tunable azimuth/elevation steps, limits, settling
time, sample age, probe timeout, sample count and deadband define an antenna
profile. The selected step should be large enough to resolve change and small
enough to stay inside the beam and mechanical limits. Start at an operator
reference inside a conservative continuous azimuth window. RF search is local.
Hybrid trials use a fixed GPS-derived reference and constrain each correction
to two configured steps. Updating that reference in flight requires a future
motion-aware controller. Invalid data eventually times out. Epoch change and
manual override immediately clear the requested command and require re-arm.

| Method | Assessment |
| --- | --- |
| Sequential axis search and hill climb | Low state and compute, directly checks the two axes, and supports measured settling. Local maxima and quantization can stall it. Repeated probes cost mechanical travel near the peak. |
| Axis plus diagonal probes | Samples coupled directions with the same policy and freshness gates. More moves per round leave fewer rounds under the same time budget. Implemented as the offline comparator. |
| Multidimensional extremum seeking | Different dither frequencies recover local gradient components under suitable timing. Delayed RF and actuator phase can bias or invert estimates. Continuous excitation adds motion near the peak. |
| Robust conjugate direction search | Sequential bracketed scans and noise-aware direction updates suit recalibration of a stationary objective. Probe count and drift are concerns for moving peaks. |
| Nelder–Mead | Small simplex, no derivative, simple sequential requests. Stale rankings, tied quantized readings and noise can stall or shrink the simplex. Resampling consumes movement and time. |
| Elliptical / conical scan | Can recover slope along both axes with a scalar measurement and known phase. Requires good timing and repeatable mechanics and intentionally moves around best pointing. |

### Donor review

- [Xopt](https://github.com/xopt-org/Xopt) is the strongest reusable donor.
  The active Apache-2.0 project has [extremum seeking](https://xopt.xopt.org/api/generators/sequential/extremumseeking/),
  [RCDS](https://xopt.xopt.org/api/generators/sequential/rcds/) and
  [Nelder–Mead](https://xopt.xopt.org/api/generators/sequential/neldermead/)
  generators plus tests. Its full dependency stack is excessive for this step
  controller. Individual adaptations require attribution and a dependency and
  upstream license review.
- [Sankur extremum seeking](https://github.com/michael-sankur/extremum-seeking)
  contains 1D/2D/ND simulations and high-pass/demodulate/low-pass stages. The
  2023 repository has no identified reuse license. Research reference.
- [Discovery Drive Scan](https://github.com/saveitforparts/Discovery-Drive-Scan)
  uses rotctld and RTL-SDR for raster measurements and sample power maps.
  Unlicense, active in 2026. The raster is useful for bench maps. Direct
  rotor feedback differs from Crossbow.
- [AirTag Locator](https://github.com/CashBailey/airtag-locator) samples target
  advertisements while narrowing yaw and pitch ranges. Its ROS2 system and
  servo/IMU feedback differ from Tracker. The proprietary license restricts
  reuse. Research reference.
- [Eachine Pro58](https://github.com/Damel91/Eachine-pro-58-antenna-tracker)
  averages analog RSSI and uses PID with a deadband and direct motion control.
  Last substantive evidence reviewed dates to 2022. GPL-3.0 obligations and
  hardware fit favor research use.
- [FPV triversity project](https://www.hackster.io/vannoz/fpv-rssi-antenna-triversity-tracker-475a97)
  compares separate left, right and up measurements. The 2018 page labels the
  project MIT and describes incomplete pan/tilt code. Verify the exact
  downloadable source and its licensing before reuse.
- [Adaptive elliptic RSSI tracking](https://doi.org/10.1177/01423312231213677)
  is relevant to scalar two-dimensional scanning. The accessible abstract
  supports the method description. Full experimental conditions and code
  rights remain unverified.
- [SATService step tracking](https://satservicegmbh.de/files/satnms/doc/acu-odu-ac/topic8310.html)
  provides a mature precedent for beamwidth-relative step sizes and settled
  measurements. [NASA JPL conical scan](https://ipnpr.jpl.nasa.gov/progress_report/42-147/147B.pdf)
  provides a precedent for excitation around predicted pointing. Neither
  design establishes Crossbow settling or RF timing.

No donor code is included.

## Simulator and diagnostics

Run from a source checkout with Python 3:

```sh
python tools/simulate_rf_tracking.py
python tools/simulate_rf_tracking.py --scenario delayed --algorithm axis --trace trace.jsonl
PYTHONPATH=host python -m unittest discover -s tests
```

The seeded comparisons use the same duration and noise seed per scenario.
They represent separate beamwidths, heading/nominal pointing error, noise,
quantized quality, multipath, backlash, delay, moving peak, RF configuration
changes and loss. The trace includes raw and received samples, epochs, validity,
median, improvement margin, command sequence and direction, simulated angle,
virtual position and policy status. The improvement margin is evidence for a
decision and does not represent probabilistic confidence. No recorded capture
with qualified RF timestamps was available for replay.

In the clean seed-17 run, mean tail pointing error was 14.42° for the GPS
fixture, 3.91° for axis probes and 3.89° for axis plus diagonals. Diagonals
first reached 4° sooner (45.8 s vs 62.3 s), with more simulated motion
(213° vs 167°). In the noisy case axis probes finished at 3.42° versus 7.28°
for diagonals. Hybrid's limited correction yielded 8.20° in the clean case,
where the fixture's initial error exceeded its configured correction.
Power change and loss inhibited RF output. These are synthetic single-seed
examples. Run additional seeds and fit the simulator to bench observations
before ranking methods for deployment. CPU time is reported independently of
wall time. No NPU or third-party optimizer is needed for this increment.
NPU suitability for a later workload would require separate profiling.

## Hardware qualification procedure

1. Record exact VRX profile, receiver firmware, ESP32 builds, Crossbow
   firmware/altitude/cable mode, antenna beamwidths, bench transmitter settings
   and the configured home. Keep people and cables clear of the movement area.
   Start with an external angle reference and conservative mechanical window.
2. Test current GPS forwarding and verified manual Stop first. Verify both
   MAVLink records and actual message rate at the UART. The
   [Crossbow manual](https://myflydream.com/u_file/Crossbow_en.pdf) specifies
   both records at ≥2 Hz in Appendix B, SetHome, and a roughly 10 m acquisition
   threshold. The current bridge nominally publishes at 3 Hz.
3. With no RF controller active, record RF snapshots on a stationary link
   at known angles across both axes. Verify sample age, rate, scoring direction,
   repeatability, antenna-chain ownership and quantization. Repeat with channel
   and transmitter power changes. Instrument the actual embedded acquisition
   path. A request round trip cannot establish measurement age by itself.
4. Qualify the synthetic projection in an independently enabled dry run.
   Use fixed horizontal range well past the dead zone, true bearing from
   Crossbow home, consistent MSL and relative altitude. Validate offline encoding
   through the existing bridge. Then measure actual motion, repeatability and
   settling of small single-axis steps. ALT=GPS uses GPS altitude and ALT=BARO
   uses relative altitude. Confirm accepted fixes, heading/declination setup
   and behavior near limits. The cable rewind mechanism can move through 360°
   independently of software azimuth normalization.
5. Verify ESP32 stream expiry and explicit override with power loss,
   disconnection and process termination. Observe UART behavior and Crossbow
   behavior independently. Record actual angle and CoreData POS. UART delivery
   alone does not prove a position was accepted or reached.
6. After separately authorized stationary trials, compare repeated GPS, RF
   and Hybrid runs on identical hardware and geometry. Record error, settling,
   convergence, RF margin, reversals, total motion, CPU and failure recovery.
   Keep qualification open until repeatable results include loss and expiry.
