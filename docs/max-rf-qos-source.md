# Ascent VRX Max 19.2.17 RF QoS source

Tracker's first Ascent RF input is the stock Ground-to-GlassesUI IPv4 TCP
telemetry stream. This is an offline decoder candidate for a passive VRX
capture. It is separate from the desktop snapshot API and issues no RF
commands. The decoder accepts a saved reassembled stream, starting at a
frame boundary, and produces JSON Lines.

## Receiver binary evidence

The extracted 19.2.17 Ascent VRX Max Ground executable SHA-256 is
`3168957c0e259f4fe6ccc68c0752bef431c4a5e79e123252966bf0014ba71db0`.
The 19.2.17 intake and older Style3 field ownership trace are retained in
the ASCENT Control corpus. The addresses below are for that exact executable.

| Evidence | Address |
| --- | --- |
| Periodic producer change check and 20 ms sleep | 0x9f884–0x9f8d4 |
| Ground and Sky getter call | 0x9f8d8–0x9f8e0 |
| Getter invokes baseband GET DEBUG_RF 0x0100006b | 0xa788c |
| Ground SNR-derived signed display integer at payload +0x68 | 0x9fce8–0x9fd2c |
| Ground gain A/B at payload +0x70/+0x74 | 0x9fd38–0x9fd64 |
| Ground/Sky TX frequency kHz at payload +0xc8/+0xcc | 0x9fec8–0x9fed4 |
| Type 1 and 300-byte payload passed to IPC sender | 0xa0000–0xa002c |
| 8-byte envelope, 0x258e magic, sequence, command, length and XOR | 0xb91b4–0xb9284 |
| IPv4 TCP and payload send | 0xb892c–0xb8938, 0xb93d4 |

The SNR field is the vendor's *display representation*. The producer converts
its input using 10 × log10(value / 36) and scales by 100 before storing the
signed integer. Retain the raw display value and validate its usable range and
invalid values on the target device. The gains are receive-chain codes, with no
calibrated dBm or physical connector assignment. Sky TX frequency identifies
the aircraft-to-ground direction. Ground TX frequency identifies the return
direction. The 20 ms sleep is a producer scheduling detail. It does not provide
the measured update rate or baseband sample timestamp.

## Reuse from Relay

ASCENT Control already carries per-radio identity, slot link state, peer ID,
channel, power, MCS, and throughput through its Relay QoS reader and UI. See
`runtime/caddx_relay_qos.py` (read_radio), `runtime/dev_harness.py`
(network_relay_qos) and `runtime/www/app.js` in the consolidated engineering
tree. The Relay path establishes the importance of binding fields to the
correct radio and peer and of retaining raw/inferred distinctions. Its MCS and
throughput are useful context. The Ascent VRX Max periodic path supplies the Ground SNR
and receive-chain gain candidates that the Relay UI does not expose.

## Capture and qualification

1. On an authorized bench, identify the existing Ground TCP connection with
   process and socket metadata. Capture that connection passively on the
   observed local interface. Leave the GlassesUI listener and connection in
   place. Retain a timestamped packet capture, Ground binary digest, and
   receiver and peer identity with the evidence.
2. Reassemble the Ground-to-UI direction into a byte stream with frame
   boundaries, then decode it with
   `python tools/read_ascent_rf_capture.py stream.bin --ground-sha256 DIGEST`.
   The parser validates IPC framing and checksum, and reports sequence deltas.
   Keep the original capture for timing and gap analysis. IPC sequence is
   transport metadata and does not identify a new baseband sample.
3. Record fixed-angle baselines, controlled azimuth/elevation steps, link
   loss, a known peer change, and separate changes in RF frequency and power.
   Correlate Ground fields to the actual antenna and movement. Verify
   polarity, quantization, observed change latency, linked/disconnected
   behavior and stale field behavior.
4. Bind the future VRX sample adapter to the selected receiver and link.
   Invalidate the objective on verified changes in peer, channel or RF
   configuration. Establish a freshness bound with bench data before exposing
   live values as samples to the tracking policy.

Current evidence establishes the producer, wire format and field offsets.
A target capture is still required to establish validity and a usable RF
quality objective. No synthetic orientation output is connected.

### Preserving capture timestamps

The packet at payload +0 also carries the vendor display link-state integer.
The producer sets it along several branches at 0x9f980–0x9fac4, including
special RF/mode handling. Keep it raw until linked, reconnecting and
disconnected captures establish its meaning for the selected mode.

On a workstation, export the observed TCP stream and Ground-to-UI destination
port from a bounded pcap captured on the VRX. Substitute the stream and port
identified from the bench socket metadata.

```sh
tshark -r max-qos.pcap -Y 'tcp.stream == STREAM && tcp.dstport == PORT && tcp.len > 0' \
  -T fields -e frame.time_epoch -e tcp.seq -e tcp.payload > max-qos.tsv
python tools/read_ascent_rf_capture.py max-qos.tsv --timed-tsv --ground-sha256 DIGEST
```

Start at the connection beginning or at a known IPC frame boundary and end on
a complete frame. The decoder checks overlap consistency and capture gaps, and
timestamps when the complete frame's TCP byte prefix first becomes observable.
Buffered frames may share a capture timestamp. The timestamp is a receipt
observation, and the output remains diagnostic until sample age and link
validity are established. The TSV replay runs offline, with no tshark
dependency on the receiver.

### Native loopback capture

The 19.2.17 Ground initializer at 0xb95b0–0xb95cc assigns TCP port 2765 to
the exact IPC handle used by the periodic sender. The GlassesUI initializer at
0x956d8–0x956f4 registers the matching listener. The adjacent 2767 channel has
a separate handle. The extracted GlassesUI digest is
`3230408b80f8f94f0b1ae392ecfd28045291a4aae481b306fa3064b6c7b5eb01`.

The VRX can use Tracker's Python 3 environment to capture this feed without
tcpdump. After identifying the Ground PID and its ephemeral source port from
the established loopback TCP connection, an authorized operator can run:

```sh
python3 tools/capture_max_rf.py --ground-pid PID --source-port SOURCE_PORT \
  --seconds 30 > max-qos.tsv
python3 tools/read_ascent_rf_capture.py max-qos.tsv --timed-tsv --trim-edges \
  --ground-sha256 3168957c0e259f4fe6ccc68c0752bef431c4a5e79e123252966bf0014ba71db0
```

The capture uses Linux AF_PACKET with permission to observe loopback. It checks
the SHA-256 of the running Ground executable and the established socket's
ownership. It sends no packets and opens no connection to GlassesUI. Keep each
capture within one established TCP connection. Record receiver and RF settings
alongside it. Capture timestamps from this tool are userspace receive times.
A capture can begin or end inside a frame. Edge trimming is explicit and
checksum failures and gaps in the interior remain errors.

### Compare settled pointing trials

Save timestamped decoder output as `max-qos.jsonl`. Record external angle
and link observations on the capture clock. For each azimuth and elevation
probe, annotate settled baseline, settled probe, and settled return-to-baseline
windows in order. Repeat both directions on each axis, with one RF
configuration and one verified peer per capture. Keep deliberate link loss
and transmitter changes in separate captures. The annotation JSON is an array.
For example, these illustrative timestamps specify one comparison:

```json
[
  {"label": "azimuth +5 degrees", "before": ["1", "4"],
   "probe": ["5", "8"], "after": ["9", "12"]}
]
```

```sh
python3 tools/analyze_max_rf.py max-qos.jsonl pointing-windows.json
```

The report shows receipt cadence, value changes and the median difference for
each metric, together with baseline drift and spread. It excludes comparisons
with too few records, observed IPC sequence discontinuities, or changes in
the decoded link, frequency, power-indication or bandwidth context anywhere
between baseline and return. Only the affirmative raw baseband indicator (1)
is admitted by this comparison. Record peer, power configuration and antenna
routing separately. Review repeatability and resolution on both
axes, then assess loss behavior and response latency from the original timed
capture. The report does not qualify a field or promote a receipt time to
a measurement timestamp.

### Link validity and timing context

The unstripped Standard 19.2.17 Ground binary
(`28d82894a1e11f3ae59b69b1ee6d53e975bce725e0283c25e55269c620a7b99d`)
names the fields in DWARF. The corresponding writes were independently
checked in the pinned Ascent VRX Max producer. The earlier interpretation of payload
+0 as the connection indicator was incomplete. The producer separately
writes its display classification at +0 and its connection indicator at +8.

| Field | Payload offset | Ascent VRX Max evidence |
| --- | --- | --- |
| Baseband connection indicator | +8 | 0x9f83c–0x9f880 reads the connection state, with a mode-dependent extra condition, and 0x9fadc–0x9fae0 stores it. The Standard reference names it `bb_is_connect`. |
| Sky and Ground power indications | +84 and +128 | 0x9fcc0–0x9fcc8 and 0x9fda8–0x9fdac. Retained raw. Their labels in the reference do not establish RF output power. |
| Ground receive bandwidth indication | +136 | 0x9fdd4–0x9fdd8. Retained raw. |
| Producer elapsed milliseconds | +176 | 0x9f814–0x9f818 and 0x9fe60–0x9fe70 subtract a start reference from the 32-bit `CLOCK_MONOTONIC_RAW` millisecond clock (0xb13b4). |

The elapsed field lets bench analysis compare application emission intervals
with captured receipt intervals. The producer reads it after collecting the
RF outputs. It therefore provides no absolute baseband measurement age.
The firmware variant can retain signal numbers while its connection indicator
is false. The bench must still confirm acquisition, loss, and reconnect
behavior before Tracker consumes the values.

### Failed baseband reads

The Ascent VRX Max getter has two distinct failure paths. If its baseband connection
state is false, 0xa7830–0xa7840 returns before changing either output buffer.
The producer's connection observation is separate from that check. When the
link drops between the two observations, the periodic packet can therefore
carry RF values from an earlier iteration with a prior connection indication.

If GET DEBUG_RF itself fails, 0xa78a8–0xa78f4 clears both 40-byte output
buffers, writes the value 1 to each SNR input, and returns failure. The
producer at 0x9f8e0–0x9f908 saves the return value for a conditional helper,
then continues building the periodic packet. The resulting display SNR can
be about −15.56 on its scaled display representation and both TX frequencies
are zero. SNR alone is ambiguous because a successful getter could provide the
same input value. The bench analyzer excludes zero-frequency intervals even
when the reported connection and numbers are stable.

The stock periodic record carries no confirmed per-sample getter success bit.
A successful-looking record can help characterize the bench response, while
its readiness for actuation still depends on the loss/reconnect capture and
a freshness bound. Preserve transition intervals in raw captures instead of
dropping them before analysis.

### Stable-link cadence and receive-chain handling

The Ascent VRX Max 19.2.17 producer sets a countdown of 20 at 0x9f81c–0x9f824.
When both polled states stay unchanged, it sleeps 20 ms per iteration and
counts down before fetching RF data and building the next record. That is
about **400 ms of sleep per stable-state report**, plus query and scheduling
time. A state change exits early. One mode also sleeps another 30 ms after
sending. The 20 ms check loop should therefore not be used as the regular
sampling rate for Tracker. At the nominal stable cadence, five observations
can already consume about two seconds after accounting for arrival phase,
before adding mechanical settling and other delays.

The bench report shows the largest captured and producer intervals as well
as medians, and requires at least three distinct producer timestamps per
settled window. Distinct producer timestamps can bound what was emitted.
The baseband could still repeat its latest reading across multiple reports.

At 0xa7ba8–0xa7bfc the Ascent VRX Max getter copies both Ground gain bytes directly from
offsets 6 and 7 in the local baseband record. There is no successful-read
branch in that copy that substitutes zero for Ground B. The analogous peer
copy at 0xa7940–0xa797c can suppress Sky B by project. A Ground B value of zero
therefore cannot establish whether the physical receive chain is disabled,
at a valid gain code, or affected by baseband behavior. Bench each Ground
chain independently.

### Annotate deliberate link loss

For a link-loss capture, pass an annotation object with a `loss_events`
array. Each event has a `label`, the externally observed `lost` and
`restored` timestamps, and an exclusive `end` timestamp for observing
recovery. Use the same Unix seconds clock as the capture. The object can
also include a `trials` array in the settled-probe format above.

The report counts records still satisfying the preliminary RF checks
during the known outage and reports the last such receipt. It also shows
the first failing check after loss and the first candidate after restoration.
No records during an outage are reported separately from a record with an
explicit invalid signal. The external annotations and receipt timestamps
measure observed behavior and cannot establish an internal baseband timestamp.

### Retained hardware QoS cross-check

Two archived RPC captures from the operator's Downloads contain successful
216-byte `0x0100006b` replies and separate 300-byte STATUS replies. These
predate the Ascent VRX Max periodic capture work. The figures below re-decode the raw
reply payloads using ASCENT Control's existing RF and Relay STATUS decoders.
The older exporter labeled the DEBUG_RF payload using provisional field
names. Its labels were not used here.

| Archived observation | Work ID and role code | STATUS slot link state | Local raw SNR | Local gains A/B |
| --- | --- | --- | --- | --- |
| Relay two-radio capture | 0, role 1 | 2 | 201 | 22 / 23 |
| Relay two-radio capture | 1, role 0 | 2 | 679 | 30 / 27 |
| Disconnected single-radio capture | 0, role 1 | 0 | 0 | 0 / 0 |

In the disconnected case the 216-byte reply still has a successful envelope,
and the second record prefix contains nonzero bytes. Treat those bytes as
unusable on a disconnected link. The status and debug replies were separate
requests. This evidence demonstrates real per-radio QoS transport and why
radio/link binding matters. It cannot establish Ascent VRX Max 19.2.17 periodic-stream
behavior, sample freshness, antenna chain assignment, or angle response.

Source file digests for custody:

- Relay `bb_qos.json` — `520a14d765336e1ba5adbf7371bdb536b96052ba2aee8d6439ecdd09ab282045`
- `bb_qos_20260829_205444.json` — `def79f5e72322a986336e901394e72a357ea142d5e810771966fc0e9edae8ad0`

### Direct read cross-check

The existing ASCENT Control Ground RPC uses loopback TCP 50000 on the VRX,
with fixed STATUS and DEBUG_RF request frames defined by the same contract
used for Relay. For an authorized bench,
`python3 tools/read_max_rf_rpc.py --ground-pid GROUND_PID --rpc-pid DAEMON_PID`
takes one observation using only those GETs. It checks the pinned Ground and
RPC daemon binaries, verifies listener ownership by the daemon, validates the reply command, result,
checksum and length, and brackets DEBUG_RF with linked STATUS for the
same local and peer IDs. It records the monotonic interval of the RF request.

Use this diagnostic alongside the passive feed at fixed angles. A validated
RPC response exposes read failure more directly than GlassesUI's numeric
fallback. The separate STATUS reads can miss a change followed by a return
between requests. The raw RF values may also originate in a baseband cache.
The direct probe runs once and remains outside the automatic tracker.

Archived Relay replies contain nonzero values in reply header bytes 9–12
even when request work ID is zero (STATUS 2126 and DEBUG_RF 2130 in the
retained run). The diagnostic uses a single request per TCP connection
and leaves those reply bytes uninterpreted. Replay of those archived
replies checks framing against real transport bytes. The replay uses the
same saved STATUS reply on both sides, so it cannot verify live bracketing.

The pinned Ascent VRX Max Ground process connects to 127.0.0.1:50000 at
0xa51e0–0xa51f4 through the client connect at 0x132a90. The stock
`S99ar8030` starts the separate `/ar8030soc/daemon`, whose default port is
50000 at data 0x33010. Daemon main passes the port to `rpc_init` at 0x3fac,
and the listener setup calls `create_tcp_listen` at 0x79b4. Daemon SHA-256
is `b53d7b1c102c52dd0a0af867b7d42ce1dc90d37a314f4bddf97609c5fa58f60a`.

The direct observation also includes Unix nanoseconds for request start and
reply receipt. This allows alignment with passive capture timestamps from
the same VRX clock. Use the monotonic pair for elapsed time and discard wall
clock comparisons across a clock correction. Neither pair timestamps the
underlying RF measurement. A synthetic TCP test checks the three fixed
GET requests and fragmented replies on separate loopback connections.

Save the one-shot RPC observations as JSON Lines from the same VRX clock as
the passive capture. Add `--direct-rpc direct.jsonl` to the analyzer to show
the last passive record before each request, all records during it, and the
first record afterward. The report includes signed time offsets and raw gain
differences. The SNR comparison applies the traced display formula
`1000 * log10(raw / 36)` as a numerical estimate. Small differences from
firmware rounding are expected. Nearby records may refer to different
baseband observations, including when their receipt times overlap. Keep
the target and antenna stationary during these cross-checks.

The direct diagnostic also decodes TX frequency and RX bandwidth for each
endpoint. Standard 19.2.17 DWARF identifies these at +12 and +16 in each
76-byte baseband record. The pinned Ascent VRX Max getter copies the peer TX frequency
at 0xa79a8–0xa79b8 and the Ground RX bandwidth and TX frequency at
0xa7c3c–0xa7c5c. Comparing direct and passive values now flags differences
in Ground TX frequency, Sky TX frequency, and Ground RX bandwidth alongside
the signal differences. Report differences as observations because the two
GETs can straddle a configuration change.

The named baseband record fields contain no sample timestamp. Its remaining
50 reserved bytes have no established freshness semantics. The daemon's
`sock_dev_bb_ioctl` moves a matching reply through its pending-request list
and sends it to the RPC client (0x961c–0x969c). That correlation supports
query timing and does not establish when the baseband collected RF data.

Keep the raw capture and direct probe output in local bench evidence. Direct
output includes receiver and peer identifiers, and unfiltered traces can
contain additional device traffic. Share reviewed summaries with those
identifiers removed.
