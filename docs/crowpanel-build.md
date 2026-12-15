# CrowPanel companion application build

The candidate target is the Elecrow CrowPanel DIE01021S with ESP32-S3. This
profile builds an application image offline. It does not enumerate a board,
write flash, or add the output digest to the writer's reviewed-image list.
The Ascent VRX Max panel remains a separate target.

## Inputs

- Arduino CLI 0.35.3 and Espressif Arduino core 2.0.14.
- esptool 4.5.1 for offline image inspection.
- GxEPD2 1.6.5, Adafruit GFX Library 1.11.9, and Adafruit BusIO 1.15.0.
  Put the three pinned libraries in a dedicated directory, with one folder per
  library. The repository supplies MatcWire.
- ESP32-S3, 8 MB flash, DIO, OPI PSRAM, 8 MB default partition profile, and
  USB CDC on boot disabled. The compiled partition layout does not authorize
  an attached board for flashing.

## Compile and inspect

With the pinned tools on PATH, run from the repository root:

```text
python tools/build_crowpanel.py --libraries pinned-libraries candidate
```

The output directory must be new. The tool emits the candidate app image and
a JSON receipt with the board settings, tool versions, and SHA-256. The compiler
remaps local paths and uses a fresh core cache for each output. The exporter
refuses images containing local account,
computer, or home-path markers. The compile uses a fixed source date. It retains
the compile log and esptool image report locally. Treat those logs, binary
dependencies, and candidate images as separate publication inputs
requiring review. Rebuild a reviewed source commit before validating a new
image for the guarded writer. The writer continues to enforce its existing
image allowlist, selected board identity, partition table, app0 backup and
readback.

## Build from the standalone widget

Extract the standalone AAT-capable ZIP and start the local widget with explicit
build inputs. Use a fresh candidate directory.

```text
python host/widget_server.py tracker-status.json --aat-build-libraries pinned-libraries --aat-build-output candidate
```

The local page displays **Build companion application**. The request uses the fixed
inputs assigned at startup. The browser cannot supply paths or tool arguments.
Build and flash share a single operation lock. A candidate build does not change
the reviewed flash list or the separately selected flash image.

Public Widget Manager can discover the SDK preview. Its trusted host still
needs integration for in-app Build and Flash.

The standalone widget stops an active candidate build when its launcher
closes the parent pipe, or after a 20-minute build deadline. Build cancellation
does not cancel an in-progress firmware write. Use a fresh output directory
after cancellation, and preserve any relevant local compile log.

## Windows reproducibility result

Two builds in separate output directories with fresh core caches produced
identical application bytes. The [build receipt](crowpanel-reproducibility.json)
records the image SHA-256 and fingerprints for the installed tools, core and
libraries used in the repeat. The launcher checks tool and library versions.
The receipt provides a byte-level reference for this specific environment.

The matching candidate remains outside the flash allowlist. The repeat used no
receiver, attached board or flash command.


## Remembered playback

Confirm selects the highlighted source. Play selects it and arms playback.
Stop keeps the selection and saves playback off. Browsing alone changes only
the highlight. The Elecrow stores the confirmed numeric source ID, Play
choice and Ascent VRX Max peer together in NVS. An empty preference starts stopped.
A newly configured peer clears the previous choice. The existing pairing
and display theme use their original preference keys.

After a power cycle the Elecrow waits for a fresh forwarding presence
from the configured Ascent VRX Max and a fresh frame carrying the saved source ID.
Other rows may appear first. Reordering and a changed callsign do not
switch the selection. If the selected source or peer disappears, playback
waits for it to return. A stale position can repeat only after that
position was output fresh in the same session. Telemetry, retries, screen
updates and simple browsing do not write the preference.

The Ascent VRX Max assigns CoT IDs from the full event UID, independent of callsign.
The wire carries 31 bits of the UID hash plus a protocol discriminator.
The Elecrow cannot distinguish two UIDs with the same wire ID. A CRSF
selection identifies the configured input stream. Changing aircraft on
that same input does not give the stream a new ID. MSL and pairing
remain separately managed settings.

## Provisioning an optional display

Tracker can discover sources without the companion display. Select the printed Elecrow CrowPanel
DIE01021S model and connect only the intended display using a USB data cable.
For a board running Tracker, first use its setup console at 57600 baud. The
`mac` command reports the **station** address and `peer?` reports the saved
front panel peer. There is no reason to flash a working display to read these.

For an unprovisioned display, replace COM3 with its selected local port and run
`python host/aat_flash.py COM3 --model "CrowPanel DIE01021S" --probe`.
This enters the bootloader, checks the chip, reads the board address and resets
the supported target. The chip alone does not identify the board model.
Keep addresses local. Never include them in a package or release note.

Flash only a reviewed application with a matching board and partition layout.
The writer backs up app0 and checks the bytes after writing. This checkout
currently lists no approved application digest. The probe does not authorize
a flash. After boot, read the station address from the console for pairing.

The companion and front panel each need the other board’s station address.
Changing the companion peer clears its saved source selection.
Check both before changing either. Runtime replacement requires compatible
front panel firmware and receiver bridge. Verify a fresh acknowledgment and
repeat the check after reboot. A saved address alone cannot prove a live link.
