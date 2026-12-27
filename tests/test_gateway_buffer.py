"""Tests for work package P6 (E2): finite gateway buffer (H5)."""
import tempfile
import unittest
from pathlib import Path

from test_contact_windows import write_plan
from test_many_to_one import run

# One late window: messages pile up at the gateway before it opens.
WINDOWS = [(600.0, 1900.0)]
SIM_TIME = 2000
CAPACITY = 5


def count(rows, event):
    return sum(1 for r in rows if r['event'] == event)


class GatewayBuffer(unittest.TestCase):
    def run_case(self, windows=WINDOWS, **updates):
        cfg = {'LINK_TIMES': True, 'SIM_TIME': SIM_TIME}
        cfg.update(updates)
        with tempfile.TemporaryDirectory() as d:
            plan = write_plan(d, windows, horizon=cfg['SIM_TIME'])
            return run(Path(d) / 'run', CONTACT_WINDOWS=str(plan), **cfg)

    def test_unlimited_buffer_by_default(self):
        result, rows = self.run_case()
        m = result.metrics
        self.assertIsNone(m['m2o_buffer_capacity'])
        self.assertEqual(m['m2o_messages_blocked'], 0)
        self.assertEqual(m['m2o_messages_dropped'], 0)
        self.assertGreater(m['m2o_max_buffer_occupancy'], CAPACITY)
        self.assertEqual(count(rows, 'drop'), 0)

    def test_large_capacity_matches_unlimited(self):
        unlimited, _ = self.run_case()
        large, _ = self.run_case(GATEWAY_BUFFER_CAPACITY=10_000)
        for key in ('m2o_avg_gateway_time_s', 'm2o_max_uplink_queue', 'm2o_gateway_arrivals'):
            self.assertEqual(unlimited.metrics[key], large.metrics[key], key)
        self.assertEqual(large.metrics['m2o_buffer_full_fraction'], 0.0)

    def test_drop_newest_never_exceeds_capacity(self):
        result, rows = self.run_case(GATEWAY_BUFFER_CAPACITY=CAPACITY, BUFFER_POLICY='drop_newest')
        m = result.metrics
        self.assertLessEqual(m['m2o_max_buffer_occupancy'], CAPACITY)
        self.assertLessEqual(m['m2o_avg_buffer_occupancy'], CAPACITY)
        self.assertGreater(m['m2o_messages_dropped'], 0)
        self.assertEqual(m['m2o_messages_blocked'], 0)
        self.assertEqual(count(rows, 'drop'), m['m2o_messages_dropped'])
        self.assertAlmostEqual(m['m2o_drop_fraction'], m['m2o_messages_dropped'] / m['m2o_gateway_arrivals'])
        self.assertGreater(m['m2o_buffer_full_fraction'], 0.0)

    def test_drop_newest_conserves_messages(self):
        result, rows = self.run_case(GATEWAY_BUFFER_CAPACITY=CAPACITY, BUFFER_POLICY='drop_newest')
        m = result.metrics
        accounted = count(rows, 'deliver') + m['m2o_messages_dropped'] + m['m2o_uplink_queue_at_end']
        # At most one message can still be in the 0.0208 s downlink when the run stops.
        self.assertIn(m['m2o_gateway_arrivals'] - accounted, (0, 1))

    def test_block_upstream_loses_nothing(self):
        result, rows = self.run_case(GATEWAY_BUFFER_CAPACITY=CAPACITY, BUFFER_POLICY='block')
        m = result.metrics
        self.assertLessEqual(m['m2o_max_buffer_occupancy'], CAPACITY)
        self.assertEqual(m['m2o_messages_dropped'], 0)
        self.assertEqual(count(rows, 'drop'), 0)
        self.assertGreater(m['m2o_messages_blocked'], 0)
        self.assertGreater(m['m2o_avg_block_time_s'], 0.0)
        self.assertGreater(m['m2o_max_blocked_at_once'], 0)

    def test_block_delivers_what_drop_loses(self):
        # The window is long enough to empty everything that arrived before it.
        block, block_rows = self.run_case(GATEWAY_BUFFER_CAPACITY=CAPACITY, BUFFER_POLICY='block')
        drop, drop_rows = self.run_case(GATEWAY_BUFFER_CAPACITY=CAPACITY, BUFFER_POLICY='drop_newest')
        self.assertEqual(block.metrics['m2o_gateway_arrivals'], drop.metrics['m2o_gateway_arrivals'])
        self.assertGreater(count(block_rows, 'deliver'), count(drop_rows, 'deliver'))
        # Only messages that arrived after the window closed (one every 10 s) can remain blocked.
        self.assertLessEqual(block.metrics['m2o_blocked_at_end'], (SIM_TIME - WINDOWS[-1][1]) / 10)

    def test_blocking_moves_the_wait_to_the_relay(self):
        unlimited, _ = self.run_case()
        block, _ = self.run_case(GATEWAY_BUFFER_CAPACITY=CAPACITY, BUFFER_POLICY='block')
        # Time inside the gateway shrinks; the difference is spent blocked at the last relay.
        self.assertLess(block.metrics['m2o_avg_gateway_time_s'], unlimited.metrics['m2o_avg_gateway_time_s'])

    def test_continuous_uplink_with_small_buffer(self):
        # Without windows (P3) and with an uplink slower than arrivals, the buffer fills too.
        with tempfile.TemporaryDirectory() as d:
            result, _ = run(Path(d) / 'run', LINK_TIMES=True, SIM_TIME=SIM_TIME,
                            UPLINK_SERVICE_TIME=15.0, GATEWAY_BUFFER_CAPACITY=3, BUFFER_POLICY='drop_newest')
        self.assertLessEqual(result.metrics['m2o_max_buffer_occupancy'], 3)
        self.assertGreater(result.metrics['m2o_messages_dropped'], 0)

    def test_invalid_configurations_are_rejected(self):
        cases = {
            'without LINK_TIMES': {'LINK_TIMES': False, 'GATEWAY_BUFFER_CAPACITY': 5},
            'zero capacity': {'LINK_TIMES': True, 'GATEWAY_BUFFER_CAPACITY': 0},
            'fractional capacity': {'LINK_TIMES': True, 'GATEWAY_BUFFER_CAPACITY': 2.5},
            'unknown policy': {'LINK_TIMES': True, 'GATEWAY_BUFFER_CAPACITY': 5, 'BUFFER_POLICY': 'drop_oldest'},
        }
        for name, updates in cases.items():
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as d, self.assertRaises((ValueError, SystemExit)):
                    run(Path(d) / 'run', **updates)


if __name__ == '__main__':
    unittest.main()
