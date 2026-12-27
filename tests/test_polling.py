"""Tests for work package P8 (H3, Are We There Yet?): periodic polling on the mesh channel."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from test_many_to_one import run

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import run_campaign  # noqa: E402

HOP = 0.3287
# mesh9 with the gateway in the centre: four nodes at 1 hop and four at 2 hops.
MEAN_HOPS = 1.5
POLLERS = 8


class Polling(unittest.TestCase):
    def run_case(self, **updates):
        cfg = {'LINK_TIMES': True, 'CHANNEL_CONTENTION': True, 'HOP_TIME': HOP, 'SIM_TIME': 50000}
        cfg.update(updates)
        with tempfile.TemporaryDirectory() as d:
            return run(Path(d) / 'run', **cfg)

    def test_disabled_by_default(self):
        result, _ = self.run_case()
        self.assertNotIn('m2o_polls_sent', result.metrics)

    def test_poll_demand_equals_a_data_message(self):
        result, _ = self.run_case(POLL_PERIOD=60)
        self.assertAlmostEqual(result.metrics['m2o_poll_service_time_s'], HOP * MEAN_HOPS)

    def test_periodic_polls_follow_the_timer(self):
        result, _ = self.run_case(POLL_PERIOD=100)
        expected = POLLERS * 50000 / 100
        self.assertLessEqual(abs(result.metrics['m2o_polls_sent'] - expected), POLLERS)

    def test_channel_utilization_matches_the_analytical_load(self):
        for distr in ('periodic', 'exponential'):
            with self.subTest(distr=distr):
                result, _ = self.run_case(POLL_PERIOD=20, POLL_DISTR=distr)
                # Polling load plus the data load (one message every 10 s, 1.5 hops each).
                expected = (POLLERS / 20 + 1 / 10) * HOP * MEAN_HOPS
                utilization = result.metrics['m2o_channel_utilization']
                self.assertLess(abs(utilization - expected) / expected, 0.05)

    def test_service_time_can_be_set(self):
        result, _ = self.run_case(POLL_PERIOD=60, POLL_SERVICE_TIME=0.1)
        self.assertEqual(result.metrics['m2o_poll_service_time_s'], 0.1)

    def test_short_period_saturates_the_channel(self):
        result, _ = self.run_case(POLL_PERIOD=3, SIM_TIME=5000)
        m = result.metrics
        self.assertGreater(m['m2o_channel_utilization'], 0.99)
        self.assertGreater(m['m2o_polls_waiting_at_end'], 1000)

    def test_polling_slows_the_data_hops(self):
        quiet, _ = self.run_case()
        busy, _ = self.run_case(POLL_PERIOD=6)
        self.assertGreater(busy.metrics['m2o_avg_channel_wait_s'], quiet.metrics['m2o_avg_channel_wait_s'])

    def test_invalid_configurations_are_rejected(self):
        cases = {
            'without CHANNEL_CONTENTION': {'CHANNEL_CONTENTION': False, 'POLL_PERIOD': 60},
            'zero period': {'POLL_PERIOD': 0},
            'unknown distribution': {'POLL_PERIOD': 60, 'POLL_DISTR': 'uniform'},
        }
        for name, updates in cases.items():
            with self.subTest(case=name), self.assertRaises((ValueError, SystemExit)):
                self.run_case(**updates)


class PollingCampaign(unittest.TestCase):
    def test_sixty_node_topology_keeps_the_density(self):
        topo = json.loads((ROOT / 'scenarios' / 'topologies' / 'reference_mesh_60.json').read_text(encoding='utf-8'))
        self.assertEqual(len(topo['nodes']), 61)
        self.assertTrue(all(node['hops'] >= 0 for node in topo['nodes']))
        self.assertGreater(topo['mean_hops_to_gateway'], 2.0)
        self.assertGreater(topo['mean_degree'], 5.0)

    def test_h3_campaign_points(self):
        spec = run_campaign.load_campaign(ROOT / 'scenarios' / 'campaigns' / 'h3_polling.json')
        points = list(run_campaign.factor_grid(spec))
        self.assertEqual(len(points), 30)
        point = next(p for p in points if p['nodes'] == 60 and p['poll_period'] == 60)
        with tempfile.TemporaryDirectory() as d:
            cfg = json.loads(run_campaign.build_config(spec, point, 1000, d).read_text(encoding='utf-8'))
        self.assertEqual(cfg['POLL_PERIOD'], 60.0)
        self.assertEqual(cfg['POLL_DISTR'], 'periodic')
        self.assertEqual(len(cfg['CUSTOM_TOPOLOGY']['nodes']), 61)
        self.assertEqual(cfg['N_ROOMS'], 61)

    def test_control_campaign_compares_both_arrival_patterns(self):
        spec = run_campaign.load_campaign(ROOT / 'scenarios' / 'campaigns' / 'h3_polling_control.json')
        self.assertEqual(spec['factors']['poll_distr'], ['periodic', 'exponential'])
        self.assertEqual(len(list(run_campaign.factor_grid(spec))), 12)


if __name__ == '__main__':
    unittest.main()
