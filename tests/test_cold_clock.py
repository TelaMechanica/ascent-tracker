import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

from receiver_ingress import CLOCK_FLOOR, Ingress
from test_tak_identity import record
from test_crsf_baro import gps, baro, record as tap_record, rows


def test_clock_invalid_allows_crsf_and_blocks_cot_until_new_event():
    ingress = Ingress(100, None, False)
    with patch('time.time', return_value=CLOCK_FLOOR - 100), patch('time.monotonic', return_value=10):
        ingress.datagram(record((CLOCK_FLOOR + 30) * 1000, point=(1, 2, 100)))
        ingress.tap_record(tap_record(gps()))
        ingress.tap_record(tap_record(baro()))
        assert len(rows(ingress)[0]) == 2
        assert not any(key[0] == 'cot' for key in ingress.sources)
    with patch('time.time', return_value=CLOCK_FLOOR + 10), patch('time.monotonic', return_value=11):
        ingress.datagram(record((CLOCK_FLOOR + 30) * 1000, point=(1, 2, 100)))
        assert not any(key[0] == 'cot' for key in ingress.sources)
    with patch('time.time', return_value=CLOCK_FLOOR + 13), patch('time.monotonic', return_value=14):
        ingress.datagram(record((CLOCK_FLOOR + 30) * 1000, point=(1, 2, 100)))
        assert any(key[0] == 'cot' for key in ingress.sources)


def test_clock_jumps_purge_old_cot_and_preserve_crsf():
    ingress = Ingress(100, None, False)
    with patch('time.time', return_value=CLOCK_FLOOR + 10), patch('time.monotonic', return_value=10):
        ingress.datagram(record((CLOCK_FLOOR + 100) * 1000, point=(1, 2, 100)))
        ingress.tap_record(tap_record(gps()))
        ingress.tap_record(tap_record(baro()))
        assert any(key[0] == 'cot' for key in ingress.sources)
    with patch('time.time', return_value=CLOCK_FLOOR + 20), patch('time.monotonic', return_value=10.1):
        list(ingress.snapshots())
        assert not any(key[0] == 'cot' for key in ingress.sources)
        assert any(key[0] == 'crsf' for key in ingress.positions.sources)
        ingress.datagram(record((CLOCK_FLOOR + 100) * 1000))
        assert not any(key[0] == 'cot' for key in ingress.sources)
    with patch('time.time', return_value=CLOCK_FLOOR - 1), patch('time.monotonic', return_value=11):
        ingress.datagram(record((CLOCK_FLOOR + 100) * 1000))
        assert not any(key[0] == 'cot' for key in ingress.sources)


def test_xml_expiry_future_and_fresh_use_same_utc():
    ingress = Ingress(10, 5, False)
    def send(start, stale):
        def timestamp(value):
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        event = (f'<event uid="fixture" start="{timestamp(start)}" stale="{timestamp(stale)}">'
                 '<point lat="1" lon="2" hae="20" /></event>').encode()
        ingress.datagram(b'6969 1 192.0.2.1:6969 ' + event.hex().encode())
    with patch('time.time', return_value=CLOCK_FLOOR + 100), patch('time.monotonic', return_value=10):
        send(CLOCK_FLOOR + 200, CLOCK_FLOOR + 300)
        assert not ingress.sources
        send(CLOCK_FLOOR + 1, CLOCK_FLOOR + 2)
        assert not ingress.sources
        send(CLOCK_FLOOR + 99, CLOCK_FLOOR + 102)
        assert any(key[0] == 'cot' for key in ingress.sources)
        assert len(rows(ingress)[0]) == 2
    with patch('time.time', return_value=CLOCK_FLOOR + 103), patch('time.monotonic', return_value=13):
        assert not list(ingress.snapshots())


def test_hook_rtc_failure_restore_and_valid_clock():
    script = (Path(__file__).resolve().parents[1] / 'receiver/S99ztracker').read_text()
    for initial, rtc_succeeds, expected_calls in ((0, False, 1), (0, True, 1), (CLOCK_FLOOR, False, 0)):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'bin'
            scripts.mkdir()
            (root / 'epoch').write_text(str(initial))
            commands = {
                'date': 'cat "$TEST_EPOCH"',
                'busybox': 'echo x >> "$TEST_RTC_CALLS"; if [ "$RTC_SUCCESS" = 1 ]; then echo 1767225601 > "$TEST_EPOCH"; exit 0; fi; exit 99',
                'start-stop-daemon': 'case "$1" in -K) test -f "$TEST_MARKER";; -S) touch "$TEST_MARKER";; esac',
            }
            for name, code in commands.items():
                path = scripts / name
                path.write_text('#!/bin/sh\n' + code + '\n')
                path.chmod(0o700)
            local = script.replace('/usrdata/ascent/widgets/tracker', str(root / 'tracker'))
            local = local.replace('/tmp/ascent-tracker', str(root / 'run'))
            # The panel service owns firmware updates independently.
            (root / 'fw').mkdir()
            (root / 'fw/esp_fw_1_19_0.bin').touch()
            local = local.replace('/ar8030soc/fw/', str(root / 'fw') + '/')
            env = {**os.environ, 'PATH': str(scripts) + os.pathsep + os.environ['PATH'],
                   'TEST_MARKER': str(root / 'started'), 'TEST_EPOCH': str(root / 'epoch'),
                   'TEST_RTC_CALLS': str(root / 'calls'), 'RTC_SUCCESS': str(int(rtc_succeeds))}
            assert 'busybox hwclock -s -u || true' in local
            assert 'date -u -s' not in local
            for _ in range(2):
                subprocess.run(['sh', '-c', local, 'sh', 'start'], env=env, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            calls = (root / 'calls').read_text().count('x') if (root / 'calls').exists() else 0
            assert calls == expected_calls
            assert (root / 'started').exists()


def test_mesh_future_expired_and_fresh():
    from test_tak_identity import varint, length_field
    ingress = Ingress(10, 5, False)
    def send(event_time, stale):
        event = (length_field(5, b'fixture') + varint(6 * 8) + varint(event_time * 1000)
                 + varint(8 * 8) + varint(stale * 1000))
        packet = b'\xbf\x01\xbf' + length_field(2, event)
        ingress.datagram(b'6969 1 192.0.2.1:6969 ' + packet.hex().encode())
    with patch('time.time', return_value=CLOCK_FLOOR + 100), patch('time.monotonic', return_value=10):
        send(CLOCK_FLOOR + 200, CLOCK_FLOOR + 300)
        assert not ingress.sources
        send(CLOCK_FLOOR + 1, CLOCK_FLOOR + 2)
        assert not ingress.sources
        send(CLOCK_FLOOR + 99, CLOCK_FLOOR + 102)
        assert any(key[0] == 'cot' for key in ingress.sources)
    with patch('time.time', return_value=CLOCK_FLOOR + 103), patch('time.monotonic', return_value=13):
        assert not list(ingress.snapshots())


def test_xml_requires_timezone_for_all_present_times():
    ingress = Ingress(10, 5, False)
    samples = [
        b'<event uid="one" stale="2026-01-01T00:03:00"/>',
        b'<event uid="two" start="2026-01-01T00:01:00" stale="2026-01-01T00:03:00Z"/>',
        b'<event uid="three" time="2026-01-01T00:01:00" stale="2026-01-01T00:03:00Z"/>',
    ]
    with patch('time.time', return_value=CLOCK_FLOOR + 100), patch('time.monotonic', return_value=10):
        for event in samples:
            ingress.datagram(b'6969 1 192.0.2.1:6969 ' + event.hex().encode())
        assert not ingress.sources


def test_backward_jump_above_floor_blocks_until_stable_then_accepts_new_packet():
    ingress = Ingress(None, None, False)
    packet = record((CLOCK_FLOOR + 300) * 1000)
    with patch('time.time', return_value=CLOCK_FLOOR + 200), patch('time.monotonic', return_value=10):
        ingress.datagram(packet)
        assert any(key[0] == 'cot' for key in ingress.sources)
    with patch('time.time', return_value=CLOCK_FLOOR + 100), patch('time.monotonic', return_value=11):
        ingress.datagram(packet)
        assert not any(key[0] == 'cot' for key in ingress.sources)
    with patch('time.time', return_value=CLOCK_FLOOR + 103), patch('time.monotonic', return_value=14):
        ingress.datagram(packet)
        assert any(key[0] == 'cot' for key in ingress.sources)
