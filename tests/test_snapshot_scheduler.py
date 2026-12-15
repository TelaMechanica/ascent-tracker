from io import BytesIO
from unittest.mock import patch

from bridge import WIRE
from receiver_ingress import AIRCRAFT_PERIOD, Ingress, MAX_FRAMES_PER_TICK
from test_crsf_baro import gps, baro


def feed_aircraft(ingress, stamp):
    with patch('time.monotonic', return_value=stamp):
        ingress.crsf_input(gps(), 'tap/aircraft:0', 'aircraft')
        ingress.crsf_input(baro(), 'tap/aircraft:0', 'aircraft')


def test_aircraft_only_emits_new_measurements_at_bounded_rate():
    ingress = Ingress(100, None, False)
    stream = BytesIO()
    feed_aircraft(ingress, 10)
    with patch('time.monotonic', return_value=10):
        ingress.write_due_snapshots(stream, 10)
        ingress.write_due_snapshots(stream, 10.2)
    assert ingress.pipe_counts['position']['crsf'] == 1
    feed_aircraft(ingress, 10.3)
    with patch('time.monotonic', return_value=10.3):
        ingress.write_due_snapshots(stream, 10.3)
    assert ingress.pipe_counts['position']['crsf'] == 2
    with patch('time.monotonic', return_value=11.5):
        ingress.write_due_snapshots(stream, 11.5)
    assert ingress.pipe_counts['position']['crsf'] == 2


def test_non_aircraft_keeps_three_hz_and_one_shot_data():
    ingress = Ingress(100, 0, False)
    stream = BytesIO()
    key = ('cot', 'single-shot')
    with patch('time.monotonic', return_value=10):
        source_id = ingress.source(key, 'point', ttl=3)
        ingress.positions.cot_position(key, 'point', 3, 1, 2, 100)
        ingress.align_position(key, source_id, 'point')
        ingress.write_due_snapshots(stream, 10)
    with patch('time.monotonic', return_value=10.2):
        ingress.write_due_snapshots(stream, 10.2)
    with patch('time.monotonic', return_value=10.34):
        ingress.write_due_snapshots(stream, 10.34)
    assert ingress.pipe_counts['position']['cot'] == 2
    with patch('time.monotonic', return_value=13.1):
        ingress.write_due_snapshots(stream, 13.1)
    assert ingress.pipe_counts['position']['cot'] == 2


def test_overloaded_sources_make_fair_progress_without_queued_frames():
    ingress = Ingress(None, None, False)
    stream = BytesIO()
    with patch('time.monotonic', return_value=10):
        for i in range(100):
            ingress.source(('mav', 'test', i), 'source')
    last = 0
    for i in range(16):
        now = 10 + i * AIRCRAFT_PERIOD
        with patch('time.monotonic', return_value=now):
            ingress.write_due_snapshots(stream, now)
        current = len(stream.getvalue()) // WIRE.size
        assert current - last <= MAX_FRAMES_PER_TICK
        last = current
    decoded = list(WIRE.iter_unpack(stream.getvalue()))
    assert len({record[1] for record in decoded}) == 100
    assert not hasattr(ingress, 'pending_snapshots')


def test_aircraft_tap_reset_forgets_last_revision():
    ingress = Ingress(100, None, False)
    stream = BytesIO()
    feed_aircraft(ingress, 10)
    with patch('time.monotonic', return_value=10):
        ingress.write_due_snapshots(stream, 10)
        ingress.reset_tap()
    assert ingress.aircraft_sent_revision is None
    feed_aircraft(ingress, 10.4)
    with patch('time.monotonic', return_value=10.4):
        ingress.write_due_snapshots(stream, 10.4)
    assert ingress.pipe_counts['position']['crsf'] == 2


def test_aircraft_progresses_with_99_busy_peers_and_fresh_input():
    ingress = Ingress(100, None, False)
    stream = BytesIO()
    with patch('time.monotonic', return_value=10):
        for number in range(99):
            ingress.source(('mav', 'test', number), 'source')
    for tick in range(24):
        now = 10 + tick * AIRCRAFT_PERIOD
        feed_aircraft(ingress, now)
        with patch('time.monotonic', return_value=now):
            ingress.write_due_snapshots(stream, now)
    assert ingress.pipe_counts['position']['crsf'] >= 1
    assert ingress.pipe_counts['heartbeat']['mav'] >= 99


def test_monitor_still_purges_cot_when_clock_becomes_invalid():
    from receiver_ingress import CLOCK_FLOOR
    ingress = Ingress(None, None, False)
    with patch('time.time', return_value=CLOCK_FLOOR + 10), patch('time.monotonic', return_value=10):
        ingress.source(('cot', 'fixture'), 'point')
        ingress.write_due_snapshots(None, 10)
        assert ingress.sources
    with patch('time.time', return_value=CLOCK_FLOOR - 1), patch('time.monotonic', return_value=11):
        ingress.write_due_snapshots(None, 11)
        assert not ingress.sources


def test_fractional_tick_rounding_keeps_three_hz():
    ingress = Ingress(None, None, False)
    stream = BytesIO()
    tick = 10.0
    with patch('time.monotonic', return_value=tick):
        ingress.source(('mav', 'test', 1), 'source')
    for _ in range(7):
        with patch('time.monotonic', return_value=tick):
            ingress.write_due_snapshots(stream, tick)
        tick += AIRCRAFT_PERIOD
    assert ingress.pipe_counts['heartbeat']['mav'] == 4


def test_aircraft_reserved_slot_with_continuously_renewed_peers():
    ingress = Ingress(100, None, False)
    stream = BytesIO()
    dispatch = []
    for tick in range(60):
        now = 10 + tick * AIRCRAFT_PERIOD
        with patch('time.monotonic', return_value=now):
            for number in range(99):
                ingress.source(('mav', 'test', number), 'source')
            feed_aircraft(ingress, now)
            previous = ingress.pipe_counts['position']['crsf']
            ingress.write_due_snapshots(stream, now)
            if ingress.pipe_counts['position']['crsf'] > previous:
                dispatch.append(now)
    assert len(dispatch) == 60
    assert max(later - earlier for earlier, later in zip(dispatch, dispatch[1:])) < 0.2
    peer_ids = {item[1] for item in WIRE.iter_unpack(stream.getvalue()) if item[4] != 74}
    assert len(peer_ids) == 99


def test_unsent_ticks_do_not_advance_mavlink_sequence():
    from bridge import mav_parser
    ingress = Ingress(100, 0, False)
    stream = BytesIO()
    key = ('cot', 'fixture')
    with patch('time.monotonic', return_value=10):
        source_id = ingress.source(key, 'point', ttl=3)
        ingress.positions.cot_position(key, 'point', 3, 1, 2, 100)
        ingress.align_position(key, source_id, 'point')
    for tick in range(7):
        now = 10 + tick * AIRCRAFT_PERIOD
        with patch('time.monotonic', return_value=now):
            ingress.write_due_snapshots(stream, now)
    sequence = []
    for item in WIRE.iter_unpack(stream.getvalue()):
        sequence.extend(message.get_seq() for message in mav_parser().parse_buffer(item[5][:item[4]]))
    assert sequence == list(range(len(sequence)))
    assert len(sequence) == 8
