# Tracker qualification and AC+ integration

## Bench evidence carried forward

- On an Ascent VRX Max WF, Tracker observed five TAK protobuf position sources over Wi-Fi.
  The sample demonstrated source discovery and altitude decoding. Source
  labels, coordinates, addresses and raw captures are kept out of this repo.
- Observed packets for several sources were about ten seconds apart. The
  three-second position freshness window and 90-second display retention
  serve different purposes. A visible row can contain stale data.
- The Ascent VRX Max boot hook, payload and position settings survived power loss.
  The RTC returned an invalid date and startup stopped rather than
  accepting incorrectly timed position data. Restoring UTC brought back the
  feed. Cold startup with the optional USB monitor clock handoff remains open.
- The corrected CrowPanel application was flashed and verified by readback.
  With the Ascent VRX Max feed restored, its UART capture decoded 88 GPS_RAW_INT and 88
  GLOBAL_POSITION_INT messages. The operator reported the setup working. The
  Crossbow position counter and an isolated Play-versus-Stop timing comparison
  were not captured on that retest.
- Use the panel's marked controls. Ascent VRX Max panel forwarding and CrowPanel Play
  are explicit operator actions. A stale playback repeat remains stale.

## Ascent VRX Max WF panel update on 2026-12-06

On an Ascent VRX Max WF running receiver firmware 19.2.17, the panel reported stock
version 1.18.5. The factory updater accepted the paired Tracker ESP32-S3
application on the first transfer. The first checksum-validated Tracker
status reply reported startup phase 3, radio initialized, forwarding off
and zero sources.

A separate post-boot query again reported phase 3 and radio initialized.
Forwarding was on, the source count was zero and the Elecrow had not
acknowledged the panel. The receiver UI regained the panel UART after
the query. The operator observed `Waiting for Sources` on the display.
Cold boot and physical return to stock with this build, Elecrow
acknowledgment and live position delivery to the Crossbow remain open
at this checkpoint.

### Receiver runtime and Elecrow link on the same Ascent VRX Max WF

The Tracker receiver package from `b502e32` completed a clean install in
one attempt, leaving 17,540 KiB free. The authenticated PC clock sync
verified receiver UTC and the RTC. Starting Tracker through its boot hook
produced a running process and an updating status file. The service observed
a fresh aircraft CRSF source and five named CoT sources.

After saving the Ascent VRX Max peer on the Elecrow and resetting the Elecrow, the
operator saw source labels and `STARTED - AAT LINKED` on the Ascent VRX Max. This
confirms a peer acknowledgment with forwarding enabled. The remaining
checks for this build are fresh position delivery to the Crossbow, cold
startup and physical return of the panel to stock.

### Cold boot of the installed receiver package

The operator cold-booted the same Ascent VRX Max WF. An authenticated read at 54 seconds
of uptime confirmed a new boot, the installed executable and boot hook, and a
running ingress process. Its fresh status contained an aircraft CRSF row and
one CoT row. The check involved no manual Tracker start or clock write.

Receiver UTC matched the PC on reconnection. Independent RTC retention and
the source of time during startup remain unverified. The receiver had no
position configuration, so its default output was limited to source identity
and heartbeats. The Elecrow acknowledgment was observed before the cold boot.
Post-boot peer acknowledgment, fresh position delivery to the Crossbow and
physical return of this panel build to stock remain open.

### Elecrow UART retest on 2026-12-06

A passive 10.0-second capture of the Elecrow output contained 511 bytes.
It decoded 30 MAVLink `HEARTBEAT` messages, zero `GPS_RAW_INT` messages
and zero `GLOBAL_POSITION_INT` messages. The capture left playback and
configuration untouched. The preceding Ascent VRX Max check found the installed
`b502e32` receiver package in identity-only mode. The Ascent VRX Max was not selected
over USB during this capture. Crossbow position delivery remains open.

### Ascent VRX Max position-mode repair and receiver readback

On 2026-12-06, the selected Ascent VRX Max WF on receiver firmware 19.2.17 had no saved position configuration. A passive five-second check found 46 valid CRSF GPS frames with nonzero satellite counts. A separate passive sample decoded 11 unexpired TAK mesh packets with coordinates and nonsentinel HAE. Satellite count alone does not establish the aircraft's fix quality or altitude datum.

The running receiver was updated to Tracker `37d7448` using the operator-supplied home elevation and the checksum-verified EGM96 grid. The receiver retained a backup of the previous code. After service restart, two successive status publications verified startup. During 11.8 seconds of observation, the converter wrote nine CoT position snapshots and 36 aircraft CRSF heartbeat snapshots to its receiver ingress pipe. CRSF position conversion remained disabled because the aircraft altitude datum had not been established.

This readback covers the VRX converter. The Elecrow USB adapter was unavailable for a second physical serial capture during this check. The operator subsequently observed the Crossbow pointing live from CoT. The selected point, angular error, pitch accuracy, and post-update serial message rate were not measured.

## AC+ host scope

The public SDK ZIP describes Tracker in Widget Manager. The display, offline
build recipes, and board-specific writer belong to the Tracker repository.
The catalog cannot run them. The standalone monitor works without AC+.

An in-app Build or Flash action needs a reviewed native AC+ host integration.
For the first version, scope it to the Elecrow CrowPanel DIE01021S ESP32-S3
AAT endpoint. Build against a pinned toolchain and board profile, then show the
image hash and validation result before offering an explicit write. Keep the
existing board and partition checks, app0 backup, and readback verification.
A successful build does not authorize flashing. The Ascent VRX Max panel uses a separate
profile and is outside this approval.

View Day/Night changes the desktop appearance only. The separate AAT preview
theme depicts the panel display and does not change a device setting.

### CRSF relative-altitude live receiver observation

The Ascent VRX Max receiver ran the reviewed CRSF GPS and barometric pairing runtime.
During a 10.8-second sample it emitted 30 CRSF position snapshots and three
CoT position snapshots, with no CRSF or CoT heartbeat-only snapshots in that
sample. The operator confirmed the antenna is at the aircraft launch elevation,
which is required for converting the calibrated relative barometric altitude
to the configured home MSL. The operator had previously confirmed physical
CoT antenna pointing. This sample does not establish a post-change Elecrow or
Crossbow physical response to CRSF, which remains open pending observation.

The operator subsequently reported that CRSF worked well enough. That report
does not quantify pointing accuracy. The cold-clock startup change is an
offline candidate and has not yet been qualified by a receiver cold boot.

### Cold-clock candidate and shutdown receipt

The immutable standalone receiver bench bundle is
`tracker-bench-36b9606-cold-clock.zip`, 12,831,836 bytes, SHA-256
`5ce1bf7692c8505346424835c9da0fa7126c86cafa2e7694b17933c1ecbd9154`.
Its source revision is `36b9606623440ff239d488767de77ea5b42c339d`.
An independent host-only packaged-process check observed CRSF positions while
UTC was invalid and newly received CoT positions after simulated UTC repair.
This is not receiver or cold-boot qualification.

Before shutdown, the receiver's previously deployed `abbb01a` runtime was
read back: changed source hashes matched, the expected executable persistent
startup hook and position configuration and grid were present, and sync had
completed. The operator reported CRSF usable; pointing accuracy was not
quantified. The `36b9606` candidate has not been deployed to the Ascent VRX Max or tested
through a receiver cold boot. A plausible but incorrect RTC date may pass the
clock floor; strict CoT expiry depends on a trustworthy current time source.

### Host-only CRSF refresh comparison

An independent six-second synthetic stream supplied GPS and climbing
barometric observations at 9 Hz. The prior `abbb01a` runtime emitted 18
position pairs with 18 distinct relative altitude values. The bounded refresh
candidate emitted 36 pairs with 36 distinct relative altitude values; the
absolute and relative fields were consistent in both runs. This establishes
host-fixture cadence, not live receiver delivery or physical pitch response.
The aggregate scheduler remains bounded by the receiver UART and fairly
services admitted peers. The existing 100-source admission limit still applies.

### Wired receiver telemetry observation

On the physically bound wired connection, the selected Ascent VRX Max running receiver
firmware 19.2.17 and Tracker `abbb01a` passed the pinned SSH host-key and user
credential checks. Tracker was configured for GPS plus relative barometric
altitude. During a 5.01-second sample, the receiver observed 46 GPS frames
and 45 valid barometric frames with no invalid barometric values. GPS raw
altitude spanned 8.0 m with eight sample-to-sample changes; barometric altitude
spanned 7.9 m with 43 changes. The receiver wrote 15 CRSF position snapshots
to its ingress pipe. This does not establish actual aircraft climb, the
altitude transmitted on the downstream UART, or antenna tilt. The operator
reported never having observed a vertical response.

On the same wired path, RTSP OPTIONS and DESCRIBE each returned 200, with a
video description in the SDP. This checks the RTSP handshake and description,
not video rendering or latency.

## Prototype qualification boundary

The [RF study](dual-axis-rf-tracking.md) and its tools run separately from the
standard Tracker package. Simulator results do not qualify receiver hardware
or grant installation, firmware or runtime access. Keep desktop preview,
receiver deployment and physical panel evidence separate for each revision.
