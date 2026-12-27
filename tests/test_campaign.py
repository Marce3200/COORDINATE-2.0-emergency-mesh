"""Tests for work package P7: deadline metrics, hop limit and the campaign runner."""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

from test_many_to_one import run

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import run_campaign  # noqa: E402

H1_H4 = ROOT / 'scenarios' / 'campaigns' / 'h1_h4.json'
H5 = ROOT / 'scenarios' / 'campaigns' / 'h5_buffer.json'
SENSITIVITY = ROOT / 'scenarios' / 'campaigns' / 'fail_prob_sensitivity.json'
TOPOLOGY = ROOT / 'scenarios' / 'topologies' / 'reference_mesh_30.json'
LABELS = ('15min', '30min', '60min', '360min')


class DeadlineMetrics(unittest.TestCase):
    def run_case(self, **updates):
        with tempfile.TemporaryDirectory() as d:
            return run(Path(d) / 'run', **updates)

    def test_late_fractions_decrease_with_the_deadline(self):
        result, _ = self.run_case(LINK_TIMES=True, UPLINK_SERVICE_TIME=12.0, SIM_TIME=30000)
        values = [result.metrics[f'm2o_late_fraction_{label}'] for label in LABELS]
        for value in values:
            self.assertTrue(0.0 <= value <= 1.0)
        self.assertEqual(values, sorted(values, reverse=True))
        self.assertGreater(values[0], 0.0)

    def test_fast_network_is_always_on_time(self):
        result, _ = self.run_case(LINK_TIMES=True, SIM_TIME=20000)
        self.assertEqual(result.metrics['m2o_late_fraction_30min'], 0.0)
        # Only the message in transit when the run stops is undelivered.
        self.assertLess(result.metrics['m2o_undelivered_fraction'], 0.01)

    def test_only_messages_older_than_the_deadline_are_counted(self):
        result, rows = self.run_case(LINK_TIMES=True, SIM_TIME=5000)
        created = [float(r['simTime']) for r in rows if r['event'] == 'create']
        self.assertEqual(result.metrics['m2o_generated_messages'], len(created))
        self.assertEqual(result.metrics['m2o_deadline_eligible_30min'], sum(t <= 5000 - 1800 for t in created))

    def test_unreachable_messages_count_as_late(self):
        # Failing nodes 1 and 3 cuts node 0 off from the gateway (4) in the 3x3 mesh.
        result, _ = self.run_case(LINK_TIMES=True, SIM_TIME=20000, FAILED_NODES=[1, 3])
        m = result.metrics
        self.assertGreater(m['m2o_unreachable_fraction'], 0.0)
        self.assertGreaterEqual(m['m2o_late_fraction_30min'], m['m2o_unreachable_fraction'] * 0.9)
        self.assertGreater(m['m2o_undelivered_fraction'], 0.0)

    def test_dropped_messages_count_as_late(self):
        result, _ = self.run_case(LINK_TIMES=True, SIM_TIME=20000, UPLINK_SERVICE_TIME=15.0,
                                  GATEWAY_BUFFER_CAPACITY=2, BUFFER_POLICY='drop_newest')
        m = result.metrics
        self.assertGreater(m['m2o_drop_fraction'], 0.0)
        self.assertGreater(m['m2o_undelivered_fraction'], 0.0)


class HopLimit(unittest.TestCase):
    def run_case(self, **updates):
        with tempfile.TemporaryDirectory() as d:
            return run(Path(d) / 'run', **updates)

    def test_a_generous_limit_changes_nothing(self):
        free, _ = self.run_case(LINK_TIMES=True)
        limited, _ = self.run_case(LINK_TIMES=True, HOP_LIMIT=7)
        self.assertEqual(free.metrics['avg_latency_s'], limited.metrics['avg_latency_s'])
        self.assertEqual(limited.metrics['m2o_hop_limit_losses'], 0)

    def test_nodes_beyond_the_limit_are_unreachable(self):
        # In the 3x3 mesh the corners are two hops from the gateway (4).
        result, _ = self.run_case(LINK_TIMES=True, FAILED_NODES=[1], HOP_LIMIT=1)
        self.assertGreater(result.metrics['m2o_unreachable_fraction'], 0.3)
        result, _ = self.run_case(LINK_TIMES=True, FAILED_NODES=[1], HOP_LIMIT=2)
        self.assertEqual(result.metrics['m2o_unreachable_fraction'], 0.0)

    def test_origin_beyond_the_limit_without_failures_is_rejected(self):
        with self.assertRaises((ValueError, SystemExit)):
            self.run_case(LINK_TIMES=True, HOP_LIMIT=1)

    def test_invalid_limit_is_rejected(self):
        for value in (0, 2.5):
            with self.subTest(value=value), self.assertRaises((ValueError, SystemExit)):
                self.run_case(LINK_TIMES=True, HOP_LIMIT=value)


class Campaign(unittest.TestCase):
    def test_reference_topology_matches_the_thesis_geometry(self):
        topo = json.loads(TOPOLOGY.read_text(encoding='utf-8'))
        self.assertEqual(len(topo['nodes']), 31)
        self.assertAlmostEqual(topo['mean_hops_to_gateway'], 1.8, places=2)
        self.assertLessEqual(topo['max_hops_to_gateway'], 3)
        self.assertGreater(topo['mean_degree'], 5.0)
        self.assertTrue(all(node['hops'] >= 0 for node in topo['nodes']))

    def test_main_campaign_has_108_points(self):
        spec = run_campaign.load_campaign(H1_H4)
        self.assertEqual(len(list(run_campaign.factor_grid(spec))), 108)
        self.assertEqual(spec['repetitions'], 30)
        self.assertEqual(spec['fixed']['HOP_LIMIT'], 7)
        self.assertEqual(spec['fixed']['FAIL_PROB'], 0.15)

    def test_fail_prob_sensitivity_sets_the_probability(self):
        spec = run_campaign.load_campaign(SENSITIVITY)
        points = list(run_campaign.factor_grid(spec))
        self.assertEqual(len(points), 54)
        self.assertNotIn('FAIL_PROB', spec['fixed'])
        with tempfile.TemporaryDirectory() as d:
            cfg = json.loads(run_campaign.build_config(spec, points[-1], 1000, d).read_text(encoding='utf-8'))
        self.assertEqual(cfg['FAIL_PROB'], 0.30)

    def test_point_translates_into_a_configuration(self):
        spec = run_campaign.load_campaign(H1_H4)
        point = {'mechanism': 'CE', 'satellites': 4, 'messages_per_day': 600, 'failed_fraction': 0.2}
        with tempfile.TemporaryDirectory() as d:
            cfg = json.loads(run_campaign.build_config(spec, point, 1003, d).read_text(encoding='utf-8'))
        self.assertEqual(cfg['ARCHITECTURE'], 'centralized-impprox')
        self.assertEqual(cfg['COMM_TIME'], 2.302)
        self.assertAlmostEqual(cfg['ITEM_SPAWNING_TIME'], 86400 / 600)
        self.assertEqual(cfg['FAILED_NODE_FRACTION'], 0.2)
        self.assertTrue(cfg['CONTACT_WINDOWS'].endswith('contact_plan_4sat_30d.csv'))
        self.assertEqual(cfg['RANDOM_SEED'], 1003)
        self.assertEqual(len(cfg['CUSTOM_TOPOLOGY']['nodes']), 31)
        self.assertNotIn('GATEWAY_BUFFER_CAPACITY', cfg)

    def test_runs_and_summary(self):
        spec = run_campaign.load_campaign(H1_H4)
        spec['days'] = 0.5
        point = {'mechanism': 'SD', 'satellites': 36, 'messages_per_day': 600, 'failed_fraction': 0.0}
        rows = [run_campaign.run_one((spec, point, rep)) for rep in range(2)]
        self.assertEqual([r['seed'] for r in rows], [1000, 1001])
        self.assertTrue(all(r['m2o_generated_messages'] > 0 for r in rows))
        with tempfile.TemporaryDirectory() as d:
            runs = Path(d) / 'runs.csv'
            fields = ['point', *spec['factors'], 'rep', 'seed', *run_campaign.RUN_METRICS]
            with open(runs, 'w', newline='', encoding='utf-8') as fh:
                writer = csv.DictWriter(fh, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            self.assertEqual(run_campaign.done_runs(runs), {(rows[0]['point'], 0), (rows[0]['point'], 1)})
            run_campaign.summarize(runs, Path(d) / 'summary.csv', list(spec['factors']))
            with open(Path(d) / 'summary.csv', newline='', encoding='utf-8') as fh:
                summary = list(csv.DictReader(fh))
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]['n'], '2')
        mean = sum(r['avg_latency_s'] for r in rows) / 2
        self.assertAlmostEqual(float(summary[0]['avg_latency_s_mean']), mean)

    def test_h5_keeps_only_points_where_the_buffer_fills(self):
        spec = run_campaign.load_campaign(H5)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / 'h1_h4').mkdir()
            with open(out / 'h1_h4' / 'summary.csv', 'w', newline='', encoding='utf-8') as fh:
                writer = csv.writer(fh)
                writer.writerow(['mechanism', 'satellites', 'messages_per_day', 'failed_fraction',
                                 'm2o_max_buffer_occupancy_mean'])
                writer.writerow(['CE', 1, 600, 0.0, 3000])
                writer.writerow(['CE', 36, 600, 0.0, 15])
            points = run_campaign.selected_points(spec, out)
        self.assertEqual(len(points), 4)  # 2 capacities x 2 policies for the single saturated point
        self.assertTrue(all(p['satellites'] == 1 for p in points))


if __name__ == '__main__':
    unittest.main()
