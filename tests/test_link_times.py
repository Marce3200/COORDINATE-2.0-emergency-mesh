"""Tests for work package P3 (E3): link times, uplink queue and downlink."""
import tempfile
import unittest
from pathlib import Path

from test_many_to_one import run

EMIT, HOP, UP, DOWN = 0.3287, 0.3287, 2.302, 0.0208
DISTANCE = {0: 2, 1: 1, 2: 2, 3: 1, 5: 1, 6: 2, 7: 1, 8: 2}  # hops to the gateway in mesh9


class LinkTimes(unittest.TestCase):
    def run_case(self, **updates):
        cfg = {'LINK_TIMES': True}
        cfg.update(updates)
        with tempfile.TemporaryDirectory() as d:
            return run(Path(d), **cfg)

    def test_disabled_keeps_previous_behaviour(self):
        with tempfile.TemporaryDirectory() as d:
            result, rows = run(Path(d))
        self.assertNotIn('m2o_avg_mesh_time_s', result.metrics)
        self.assertNotIn('atGateway', {r['event'] for r in rows})

    def test_latency_is_end_to_end_without_queueing(self):
        # One message every 10 s and 2.302 s of uplink: the queue never builds up.
        _, rows = self.run_case()
        created = {r['itemId']: (float(r['simTime']), int(r['position'])) for r in rows if r['event'] == 'create'}
        delivered = {r['itemId']: float(r['simTime']) for r in rows if r['event'] == 'deliver'}
        self.assertTrue(delivered)
        for item_id, t_end in delivered.items():
            t0, origin = created[item_id]
            expected = EMIT + DISTANCE[origin] * HOP + UP + DOWN
            self.assertAlmostEqual(t_end - t0, expected, places=6)

    def test_mesh_and_gateway_parts(self):
        result, rows = self.run_case()
        m = result.metrics
        origins = [int(r['position']) for r in rows if r['event'] == 'create']
        hops = [DISTANCE[o] for o in origins[:m['delivered']]]
        self.assertAlmostEqual(m['m2o_avg_mesh_time_s'], EMIT + HOP * sum(hops) / len(hops), places=6)
        self.assertAlmostEqual(m['m2o_avg_gateway_time_s'], UP + DOWN, places=6)
        self.assertEqual(m['m2o_max_uplink_queue'], 1)

    def test_message_reaches_gateway_before_delivery(self):
        _, rows = self.run_case()
        at_gw = {r['itemId']: float(r['simTime']) for r in rows if r['event'] == 'atGateway'}
        for r in rows:
            if r['event'] == 'deliver':
                self.assertAlmostEqual(float(r['simTime']) - at_gw[r['itemId']], UP + DOWN, places=6)

    def test_uplink_is_a_single_fcfs_server(self):
        # One message per second against 2.302 s of uplink: messages queue at the gateway.
        result, rows = self.run_case(ITEM_SPAWNING_TIME=1, SIM_TIME=300)
        ends = sorted(float(r['simTime']) for r in rows if r['event'] == 'deliver')
        gaps = [b - a for a, b in zip(ends, ends[1:])]
        self.assertTrue(all(g >= UP - 1e-9 for g in gaps))
        self.assertGreater(result.metrics['m2o_max_uplink_queue'], 10)
        # FCFS: messages leave the uplink in the order they reached the gateway.
        order_in = [r['itemId'] for r in rows if r['event'] == 'atGateway']
        order_out = [r['itemId'] for r in rows if r['event'] == 'deliver']
        self.assertEqual(order_out, order_in[:len(order_out)])

    def test_exponential_uplink_matches_mm1(self):
        # Poisson arrivals (mean 10 s) and exponential uplink (mean 5 s): rho = 0.5.
        # M/M/1 time in system = S / (1 - rho) = 10 s, plus the downlink.
        result, _ = self.run_case(ITEM_SPAWNING_DISTR='exponential', LINK_DISTR='exponential',
                                  UPLINK_SERVICE_TIME=5.0, SIM_TIME=400000, RANDOM_SEED=11)
        expected = 5.0 / (1 - 0.5) + DOWN
        self.assertLess(abs(result.metrics['m2o_avg_gateway_time_s'] - expected) / expected, 0.05)

    def test_relay_failures_with_link_times(self):
        for arch in ('decentralized', 'semi-decentralized', 'centralized-impprox'):
            with self.subTest(arch=arch):
                result, _ = self.run_case(ARCHITECTURE=arch, FAIL_PROB=0.3, SIM_TIME=20000)
                finished = [t for t in result.tasks.values() if t.created_at < 19000]
                self.assertTrue(all(t.outcome == 'deliver' for t in finished))
                self.assertGreater(result.metrics['m2o_relay_failures'], 0)

    def test_invalid_configurations_are_rejected(self):
        cases = {
            'without MANY_TO_ONE': {'MANY_TO_ONE': False},
            'unknown distribution': {'LINK_DISTR': 'normal'},
            'negative time': {'HOP_TIME': -1.0},
        }
        for name, updates in cases.items():
            with self.subTest(case=name):
                with self.assertRaises((ValueError, SystemExit)):
                    self.run_case(**updates)


if __name__ == '__main__':
    unittest.main()
