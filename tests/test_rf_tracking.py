import math
from pathlib import Path
import sys
import unittest

from rf_tracking import Direction, Mode, Profile, Sample, StepTracker, virtual_position

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from simulate_rf_tracking import simulate


class TrackingTest(unittest.TestCase):
    def setUp(self):
        self.tracker = StepTracker(Profile((-20, 20), (0, 35), 3, 2, 1, .6, 3, .4, 3))
        self.point = Direction(0, 12)

    def test_explicit_arm_and_manual_override(self):
        self.assertIsNone(self.tracker.advance(1, Sample(1, 5, "rf")))
        self.assertEqual(self.tracker.arm(Mode.RF, self.point, "rf", 1).direction, self.point)
        self.tracker.stop()
        self.assertIsNone(self.tracker.advance(2, Sample(2, 5, "rf")))
        self.assertIsNone(self.tracker.arm(Mode.GPS, None, None, 2))

    def test_settle_future_stale_and_duplicate(self):
        self.tracker.arm(Mode.RF, self.point, "rf", 0)
        for now, at in ((.5, .4), (1.2, 1.3), (2.0, 1.1)):
            self.assertIsNone(self.tracker.advance(now, Sample(at, 50, "rf")))
        self.assertIsNone(self.tracker.advance(2.1, Sample(2.1, 1, "rf")))
        self.assertIsNone(self.tracker.advance(2.1, Sample(2.1, 60, "rf")))
        self.assertIsNone(self.tracker.advance(2.2, Sample(2.2, math.nan, "rf")))
        self.assertIsNone(self.tracker.advance(2.3, Sample(2.3, 2, "rf")))
        self.assertEqual(self.tracker.advance(2.4, Sample(2.4, 3, "rf")).direction, Direction(3, 12))
        self.assertEqual(self.tracker.score, 2)

    def test_timeout_and_configuration_change_inhibit(self):
        self.tracker.arm(Mode.RF, self.point, "1", 0)
        self.tracker.advance(1, Sample(1, 2, "2"))
        self.assertEqual(self.tracker.reason, "configuration_changed")
        self.assertIsNone(self.tracker.command)
        self.tracker.arm(Mode.RF, self.point, "2", 5)
        self.tracker.advance(8)
        self.assertEqual(self.tracker.reason, "measurement_timeout")
        self.assertIsNone(self.tracker.command)

    def test_projection_wraps_longitude_and_uses_msl(self):
        lat, lon, msl = virtual_position(0, 179.9998, 75, Direction(90, 45), 100)
        self.assertAlmostEqual(lat, 0, places=8)
        self.assertLess(lon, -179.99)
        self.assertAlmostEqual(msl, 175)
        with self.assertRaises(ValueError):
            virtual_position(0, 0, 75, Direction(90, 45), 10)

    def test_offline_bridge_encodes_virtual_position(self):
        from bridge import Bridge, WIRE, mav_parser

        bridge = Bridge(75, None, False)
        bridge.update(("fixture",), "RF fixture", *virtual_position(45, -75, 75, Direction(90, 45), 100))
        _, _, _, _, length, frames = WIRE.unpack(next(bridge.snapshots()))
        gps, position = mav_parser().parse_buffer(frames[:length])
        self.assertEqual(gps.get_type(), "GPS_RAW_INT")
        self.assertEqual(gps.alt, 175000)
        self.assertEqual(position.get_type(), "GLOBAL_POSITION_INT")
        self.assertEqual(position.relative_alt, 100000)

    def test_simulated_dual_axis_improvement_and_hybrid_bound(self):
        gps, _ = simulate("clean", "gps", 17)
        axis, trace = simulate("clean", "axis", 17)
        self.assertLess(axis["mean_error_deg"], gps["mean_error_deg"])
        self.assertTrue(any(row["requested"]["direction"]["el"] > 20 for row in trace))
        _, hybrid = simulate("clean", "hybrid", 17)
        self.assertTrue(all(abs(row["requested"]["direction"]["az"]) <= 6
                            and abs(row["requested"]["direction"]["el"] - 15) <= 4 for row in hybrid))

    def test_faults_remain_inhibited(self):
        for scenario, reason in (("power-change", "configuration_changed"), ("loss", "measurement_timeout")):
            summary, trace = simulate(scenario, "axis", 17)
            self.assertEqual(summary["final_state"], reason)
            self.assertTrue(all(row["requested"] is None for row in trace[-100:]))
