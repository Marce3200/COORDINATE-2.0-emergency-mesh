"""Tests for work package P2: nodes destroyed at the start of the run."""
import tempfile
import unittest
from pathlib import Path

from test_many_to_one import GATEWAY, run


class FailedNodes(unittest.TestCase):
    def run_case(self, **updates):
        with tempfile.TemporaryDirectory() as d:
            return run(Path(d), **updates)

    def test_zero_fraction_matches_p1(self):
        base, _ = self.run_case()
        zero, _ = self.run_case(FAILED_NODE_FRACTION=0.0)
        for key in ('created', 'delivered', 'avg_latency_s'):
            self.assertEqual(base.metrics[key], zero.metrics[key])
        self.assertEqual(zero.metrics['m2o_failed_nodes'], 0)
        self.assertEqual(zero.metrics['m2o_unreachable_messages'], 0)

    def test_number_of_failed_nodes_and_gateway_survives(self):
        for fraction, expected in ((0.2, 2), (0.4, 3)):  # 8 candidates
            with self.subTest(fraction=fraction):
                result, _ = self.run_case(FAILED_NODE_FRACTION=fraction)
                failed = result.metrics['m2o_failed_node_ids']
                self.assertEqual(len(failed), expected)
                self.assertNotIn(GATEWAY, failed)

    def test_failed_nodes_neither_originate_nor_forward(self):
        result, rows = self.run_case(FAILED_NODE_FRACTION=0.4, SIM_TIME=10000)
        failed = {str(i) for i in result.metrics['m2o_failed_node_ids']}
        for r in rows:
            if r['event'] in ('create', 'move', 'deliver'):
                self.assertNotIn(r['position'], failed, r)

    def test_same_seed_gives_same_damage_for_every_mechanism(self):
        sets = []
        for arch in ('decentralized', 'semi-decentralized', 'centralized-impprox'):
            result, _ = self.run_case(ARCHITECTURE=arch, FAILED_NODE_FRACTION=0.4)
            sets.append(result.metrics['m2o_failed_node_ids'])
        self.assertEqual(sets[0], sets[1])
        self.assertEqual(sets[0], sets[2])

    def test_different_seeds_give_different_damage(self):
        sets = {tuple(self.run_case(RANDOM_SEED=seed, FAILED_NODE_FRACTION=0.4)[0].metrics['m2o_failed_node_ids'])
                for seed in range(8)}
        self.assertGreater(len(sets), 1)

    def test_isolated_survivors_are_counted_as_unreachable(self):
        # In the 3x3 mesh, losing 1 and 3 cuts corner 0 off from the gateway (4).
        result, rows = self.run_case(FAILED_NODES=[1, 3], SIM_TIME=10000)
        m = result.metrics
        self.assertEqual(m['m2o_isolated_nodes'], 1)
        self.assertGreater(m['m2o_unreachable_messages'], 0)
        self.assertNotIn('0', {r['position'] for r in rows if r['event'] == 'create'})
        # load preserved: reachable plus unreachable equals every arrival
        self.assertEqual(m['created'] + m['m2o_unreachable_messages'], int(10000 / 10))
        self.assertAlmostEqual(m['m2o_unreachable_fraction'],
                               m['m2o_unreachable_messages'] / int(10000 / 10))
        # unreachable messages do not count as pending or as latency samples
        self.assertEqual(m['pending'], m['created'] - m['delivered'] - m['expired'])
        self.assertLessEqual(m['pending'], 2)

    def test_total_load_is_kept_over_survivors(self):
        result, _ = self.run_case(FAILED_NODE_FRACTION=0.4)
        m = result.metrics
        self.assertEqual(m['created'] + m['m2o_unreachable_messages'], int(2000 / 10))

    def test_relay_failures_still_recover_with_failed_nodes(self):
        for arch in ('decentralized', 'semi-decentralized', 'centralized-impprox'):
            with self.subTest(arch=arch):
                result, _ = self.run_case(ARCHITECTURE=arch, FAILED_NODE_FRACTION=0.2,
                                          FAIL_PROB=0.3, SIM_TIME=20000)
                finished = [t for t in result.tasks.values() if t.created_at < 19000]
                self.assertTrue(finished)
                self.assertTrue(all(t.outcome == 'deliver' for t in finished))

    def test_invalid_configurations_are_rejected(self):
        cases = {
            'fraction too high': {'FAILED_NODE_FRACTION': 1.0},
            'negative fraction': {'FAILED_NODE_FRACTION': -0.1},
            'gateway listed': {'FAILED_NODES': [GATEWAY]},
            'without MANY_TO_ONE': {'MANY_TO_ONE': False, 'FAILED_NODE_FRACTION': 0.2},
        }
        for name, updates in cases.items():
            with self.subTest(case=name):
                with self.assertRaises((ValueError, SystemExit)):
                    self.run_case(**updates)


if __name__ == '__main__':
    unittest.main()
