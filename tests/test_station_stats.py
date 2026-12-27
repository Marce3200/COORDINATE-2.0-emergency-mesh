"""Tests for the station statistics used to validate the simulator against JMVA."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from test_many_to_one import run
from test_link_times import DOWN, EMIT, HOP, UP

ROOT = Path(__file__).resolve().parents[1]


def load_validator():
    spec = importlib.util.spec_from_file_location('validate_jmva', ROOT / 'scripts' / 'validate_jmva.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StationStats(unittest.TestCase):
    def run_case(self, **updates):
        cfg = {'LINK_TIMES': True, 'CHANNEL_CONTENTION': True}
        cfg.update(updates)
        with tempfile.TemporaryDirectory() as d:
            return run(Path(d), **cfg)[0].metrics

    def test_only_reported_with_channel_contention(self):
        with tempfile.TemporaryDirectory() as d:
            p3 = run(Path(d), LINK_TIMES=True)[0].metrics
        self.assertNotIn('m2o_station_uplink_utilization', p3)
        self.assertIn('m2o_station_uplink_utilization', self.run_case())

    def test_deterministic_low_load_values(self):
        # One message every 10 s, mean 1.5 hops in mesh9, no queueing anywhere.
        m = self.run_case(SIM_TIME=50000)
        self.assertAlmostEqual(m['m2o_station_emitter_residence_s'], EMIT, places=6)
        self.assertAlmostEqual(m['m2o_station_uplink_residence_s'], UP, places=6)
        self.assertAlmostEqual(m['m2o_station_downlink_residence_s'], DOWN, places=6)
        self.assertLess(abs(m['m2o_station_channel_residence_s'] - 1.5 * HOP) / (1.5 * HOP), 0.03)
        for station in ('emitter', 'channel', 'uplink', 'downlink'):
            self.assertLess(abs(m[f'm2o_station_{station}_throughput'] - 0.1) / 0.1, 0.01, station)
        self.assertLess(abs(m['m2o_station_uplink_utilization'] - 0.1 * UP) / (0.1 * UP), 0.01)
        # Little's law at the uplink: N = X R
        self.assertAlmostEqual(m['m2o_station_uplink_number'],
                               m['m2o_station_uplink_throughput'] * m['m2o_station_uplink_residence_s'], places=3)

    def test_warmup_discards_initial_samples(self):
        full = self.run_case(SIM_TIME=20000)
        half = self.run_case(SIM_TIME=20000, STATS_WARMUP=10000)
        self.assertLess(half['m2o_station_uplink_samples'], 0.6 * full['m2o_station_uplink_samples'])
        self.assertGreater(half['m2o_station_uplink_samples'], 0.4 * full['m2o_station_uplink_samples'])


class ValidationScript(unittest.TestCase):
    def test_reference_topology_has_mean_hops_1_8(self):
        validator = load_validator()
        topo = validator.reference_topology()
        adjacency = {n['id']: set() for n in topo['nodes']}
        for e in topo['edges']:
            adjacency[e['source']].add(e['target'])
            adjacency[e['target']].add(e['source'])
        distance, frontier = {0: 0}, [0]
        while frontier:
            nxt = []
            for node in frontier:
                for nb in adjacency[node]:
                    if nb not in distance:
                        distance[nb] = distance[node] + 1
                        nxt.append(nb)
            frontier = nxt
        hops = [d for n, d in distance.items() if n != 0]
        self.assertEqual(len(hops), 30)
        self.assertAlmostEqual(sum(hops) / len(hops), 1.8)

    def test_jmva_models_are_read(self):
        validator = load_validator()
        demands, solutions = validator.read_jmva(ROOT / 'validation' / 'jmva' / 'baseline_N1.jmva')
        self.assertAlmostEqual(demands['EnlaceSubida'], 162.11)
        self.assertAlmostEqual(solutions[0.0005][('EnlaceSubida', 'Residence time')], 176.40881663211619)

    def test_short_replication_runs(self):
        validator = load_validator()
        demands, _ = validator.read_jmva(ROOT / 'validation' / 'jmva' / 'baseline_N4.jmva')
        metrics = validator.run_replication((0.005, demands, 1, 20000.0, 2000.0))
        self.assertIn('m2o_station_uplink_residence_s', metrics)
        self.assertGreater(metrics['m2o_station_uplink_samples'], 0)


if __name__ == '__main__':
    unittest.main()
