"""Tests for work package P4 (E4, minimal version): shared mesh channel."""
import tempfile
import unittest
from pathlib import Path

from test_many_to_one import run
from test_link_times import DISTANCE, DOWN, EMIT, HOP, UP


class ChannelContention(unittest.TestCase):
    def run_case(self, **updates):
        cfg = {'LINK_TIMES': True, 'CHANNEL_CONTENTION': True}
        cfg.update(updates)
        with tempfile.TemporaryDirectory() as d:
            return run(Path(d), **cfg)

    def test_disabled_keeps_p3_behaviour(self):
        with tempfile.TemporaryDirectory() as d:
            p3, _ = run(Path(d), LINK_TIMES=True)
        p4_off, _ = self.run_case(CHANNEL_CONTENTION=False)
        self.assertEqual(p3.metrics['avg_latency_s'], p4_off.metrics['avg_latency_s'])
        self.assertNotIn('m2o_channel_utilization', p4_off.metrics)

    def test_isolated_message_is_not_delayed(self):
        # One message every 10 s never finds the channel busy.
        result, rows = self.run_case()
        created = {r['itemId']: (float(r['simTime']), int(r['position'])) for r in rows if r['event'] == 'create'}
        for r in rows:
            if r['event'] == 'deliver':
                t0, origin = created[r['itemId']]
                self.assertAlmostEqual(float(r['simTime']) - t0, EMIT + DISTANCE[origin] * HOP + UP + DOWN, places=6)
        self.assertEqual(result.metrics['m2o_avg_channel_wait_s'], 0.0)

    def test_hops_never_overlap_on_the_channel(self):
        # Two messages per second: hops compete for the single channel.
        result, rows = self.run_case(ITEM_SPAWNING_TIME=0.5, SIM_TIME=200)
        ends = sorted(float(r['simTime']) for r in rows if r['event'] == 'move')
        gaps = [b - a for a, b in zip(ends, ends[1:])]
        self.assertTrue(all(g >= HOP - 1e-9 for g in gaps))
        self.assertGreater(result.metrics['m2o_avg_channel_wait_s'], 0.0)
        self.assertGreater(result.metrics['m2o_max_channel_queue'], 0)

    def test_channel_utilization_matches_offered_load(self):
        # Utilization = arrival rate x mean hops x hop time (0.1 x 1.5 x 0.3287).
        result, _ = self.run_case(SIM_TIME=100000)
        expected = 0.1 * 1.5 * HOP
        self.assertLess(abs(result.metrics['m2o_channel_utilization'] - expected) / expected, 0.05)

    def test_contention_increases_latency_under_load(self):
        with tempfile.TemporaryDirectory() as d:
            p3, _ = run(Path(d), LINK_TIMES=True, ITEM_SPAWNING_TIME=0.5, SIM_TIME=200, UPLINK_SERVICE_TIME=0.1)
        p4, _ = self.run_case(ITEM_SPAWNING_TIME=0.5, SIM_TIME=200, UPLINK_SERVICE_TIME=0.1)
        self.assertGreater(p4.metrics['m2o_avg_mesh_time_s'], p3.metrics['m2o_avg_mesh_time_s'])

    def test_relay_failures_with_contention(self):
        for arch in ('decentralized', 'semi-decentralized', 'centralized-impprox'):
            with self.subTest(arch=arch):
                result, _ = self.run_case(ARCHITECTURE=arch, FAIL_PROB=0.3, FAILED_NODE_FRACTION=0.2, SIM_TIME=20000)
                finished = [t for t in result.tasks.values() if t.created_at < 19000]
                self.assertTrue(all(t.outcome == 'deliver' for t in finished))

    def test_requires_link_times(self):
        with self.assertRaises((ValueError, SystemExit)):
            self.run_case(LINK_TIMES=False)


if __name__ == '__main__':
    unittest.main()
