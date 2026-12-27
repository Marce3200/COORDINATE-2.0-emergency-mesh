"""Tests for work package P1: many-to-one traffic (MANY_TO_ONE)."""
import csv
import json
import tempfile
import unittest
from collections import Counter, defaultdict
from pathlib import Path

from sim import simulator
from sim.core import Clock, Room, Space
from sim.many_to_one import ManyToOne


GATEWAY = 4  # centre of the 3x3 mesh


def base_config(directory, **updates):
    cfg = {
        'RESULTS_DIR': str(directory),
        'LOGFILE': str(directory / 'events.csv'),
        'ARCHITECTURE': 'decentralized',
        'TOPOLOGY_NAME': 'mesh9',
        'N_ROOMS': 9,
        'SOURCE': 0,
        'N_ROBOTS': 3,
        'N_MALICIOUS': 0,
        'RANDOM_SEED': 7,
        'SIM_TIME': 2000,
        'ITEM_SPAWNING_TIME': 10,
        'ITEM_SPAWNING_DISTR': 'deterministic',
        'IMPORTANCE_PROBABILITIES': [1.0, 0.0, 0.0],
        'EXPIRATION_TIME': [-1, -1, -1],
        'EXPIRATION_DISTR': ['deterministic'] * 3,
        'FAIL_PROB': 0.0,
        'COMM_FAIL_PROB': 0.0,
        'LOAD_TIME': 0.0,
        'DROP_TIME': 0.0,
        'MOVEMENT_TIME': 1.0,
        'COMM_TIME': 0.5,
        'COMP_TIME': 0.1,
        'RECOVERY_TIME': 60.0,
        'MANY_TO_ONE': True,
        'GATEWAY': GATEWAY,
        'LOG_ITEM': True,
        'LOG_LOAD': True,
        'LOG_MOVE': True,
        'LOG_DELIVERY': True,
        'LOG_FAIL': True,
    }
    for activity in ('LOAD', 'DROP', 'MOVEMENT', 'COMM', 'COMP', 'RECOVERY'):
        cfg[f'{activity}_DISTR'] = 'deterministic'
    cfg.update(updates)
    path = directory / 'config.json'
    path.write_text(json.dumps(cfg), encoding='utf-8')
    return path


def run(directory, **updates):
    directory.mkdir(parents=True, exist_ok=True)
    result = simulator.run_with_stats(str(base_config(directory, **updates)), collect_tasks=True)
    with open(result.logfile, newline='', encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    return result, rows


class ManyToOneTraffic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.result, cls.rows = run(Path(cls._tmp.name) / 'base')

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def creates(self):
        return [r for r in self.rows if r['event'] == 'create']

    def test_no_message_originates_at_the_gateway(self):
        origins = {int(r['position']) for r in self.creates()}
        self.assertNotIn(GATEWAY, origins)

    def test_gateway_is_the_only_destination(self):
        self.assertEqual({int(r['destination']) for r in self.creates()}, {GATEWAY})
        delivered = [r for r in self.rows if r['event'] == 'deliver']
        self.assertTrue(delivered)
        self.assertEqual({int(r['position']) for r in delivered}, {GATEWAY})

    def test_origins_are_evenly_distributed(self):
        _, rows = run(Path(self._tmp.name) / 'long', SIM_TIME=40000)
        counts = Counter(int(r['position']) for r in rows if r['event'] == 'create')
        self.assertEqual(set(counts), set(range(9)) - {GATEWAY})
        expected = sum(counts.values()) / len(counts)
        for origin, count in counts.items():
            self.assertLess(abs(count - expected) / expected, 0.2, f'origin {origin}: {count} vs {expected:.0f}')

    def test_no_wait_for_a_robot(self):
        created = {r['itemId']: float(r['simTime']) for r in self.creates()}
        started = {r['itemId']: float(r['simTime']) for r in self.rows if r['event'] == 'startLoading'}
        self.assertEqual(set(created), set(started))
        for item_id, t in created.items():
            self.assertEqual(started[item_id], t)

    def test_one_robot_per_message_and_no_return_trip(self):
        delivered_by = {}
        robots_per_item = defaultdict(set)
        for r in self.rows:
            if r['robotId'] != '-1':
                robots_per_item[r['itemId']].add(r['robotId'])
            if r['event'] == 'deliver':
                delivered_by[r['robotId']] = float(r['simTime'])
        for item_id, robots in robots_per_item.items():
            self.assertEqual(len(robots), 1, f'item {item_id} used robots {robots}')
        for r in self.rows:
            rid = r['robotId']
            if r['event'] == 'move' and rid in delivered_by:
                self.assertLessEqual(float(r['simTime']), delivered_by[rid])

    def test_load_is_preserved(self):
        created = len(self.creates())
        self.assertEqual(created, int(2000 / 10))
        self.assertEqual(self.result.metrics['m2o_relay_failures'], 0)

    def test_latency_matches_hop_distance_without_failures(self):
        # With zero load/drop time and 1 s per hop, latency equals the hop count.
        created = {r['itemId']: (float(r['simTime']), int(r['position'])) for r in self.creates()}
        distance = {0: 2, 1: 1, 2: 2, 3: 1, 5: 1, 6: 2, 7: 1, 8: 2}
        for r in self.rows:
            if r['event'] == 'deliver':
                t0, origin = created[r['itemId']]
                self.assertAlmostEqual(float(r['simTime']) - t0, distance[origin])


class ManyToOneRelayFailures(unittest.TestCase):
    def run_arch(self, arch, **updates):
        with tempfile.TemporaryDirectory() as d:
            result, _ = run(Path(d), ARCHITECTURE=arch, FAIL_PROB=0.3, SIM_TIME=20000, **updates)
        return result

    def test_every_message_is_eventually_delivered(self):
        for arch in ('decentralized', 'semi-decentralized', 'centralized-impprox'):
            with self.subTest(arch=arch):
                result = self.run_arch(arch)
                self.assertGreater(result.metrics['m2o_relay_failures'], 0)
                finished = [t for t in result.tasks.values() if t.created_at < 19000]
                self.assertTrue(all(t.outcome == 'deliver' for t in finished))

    def test_fd_uses_only_the_timeout(self):
        result = self.run_arch('decentralized')
        self.assertEqual(result.metrics['m2o_reforwarded_by_coordination'], 0)
        self.assertGreater(result.metrics['m2o_reforwarded_by_timeout'], 0)

    def test_ce_and_sd_reforward_through_coordination(self):
        for arch in ('semi-decentralized', 'centralized-impprox'):
            with self.subTest(arch=arch):
                result = self.run_arch(arch)
                self.assertGreater(result.metrics['m2o_reforwarded_by_coordination'], 0)

    def test_ce_never_needs_the_timeout_when_messages_are_not_lost(self):
        result = self.run_arch('centralized-impprox')
        self.assertEqual(result.metrics['m2o_reforwarded_by_timeout'], 0)

    def test_sd_falls_back_when_no_neighbour_is_up(self):
        # SD needs a live neighbour to answer; with many relays down it waits for the timeout.
        result = self.run_arch('semi-decentralized')
        self.assertEqual(result.metrics['m2o_coordination_messages_lost'],
                         result.metrics['m2o_reforwarded_by_timeout'])

    def test_lost_coordination_falls_back_to_the_timeout(self):
        result = self.run_arch('centralized-impprox', COMM_FAIL_PROB=1.0)
        self.assertEqual(result.metrics['m2o_reforwarded_by_coordination'], 0)
        self.assertGreater(result.metrics['m2o_coordination_messages_lost'], 0)
        self.assertGreater(result.metrics['m2o_reforwarded_by_timeout'], 0)

    def test_coordination_is_faster_than_the_timeout(self):
        fd = self.run_arch('decentralized').metrics
        sd = self.run_arch('semi-decentralized').metrics
        ce = self.run_arch('centralized-impprox').metrics
        self.assertLess(ce['avg_latency_s'], fd['avg_latency_s'])
        self.assertLess(sd['avg_latency_s'], fd['avg_latency_s'])


class ManyToOneRouting(unittest.TestCase):
    def controller(self):
        from sim.core import Cfg
        from sim.env_maps import topologyName_dict
        cfg = Cfg({'ARCHITECTURE': 'decentralized', 'SOURCE': 0, 'GATEWAY': GATEWAY, 'RECOVERY_TIME': 60.0,
                   'RECOVERY_TRACE': '_', 'RECOVERY_DISTR': 'deterministic'})
        rooms = [Room(i) for i in range(9)]
        clock = Clock()
        space = Space(cfg, rooms, topologyName_dict['mesh9'], clock, source=rooms[0])
        return ManyToOne(cfg, space, rooms, clock, [], 'unused.csv'), rooms

    def test_route_avoids_a_relay_that_is_down(self):
        m2o, rooms = self.controller()
        m2o.down_until[rooms[1]] = 100.0
        for _ in range(20):
            route = m2o.route(rooms[0], rooms[GATEWAY], now=10.0)
            self.assertEqual(len(route), 2)
            self.assertNotIn(rooms[1], route)
            self.assertEqual(route[-1], rooms[GATEWAY])

    def test_route_is_none_when_all_relays_are_down(self):
        m2o, rooms = self.controller()
        m2o.down_until[rooms[1]] = 100.0
        m2o.down_until[rooms[3]] = 100.0
        self.assertIsNone(m2o.route(rooms[0], rooms[GATEWAY], now=10.0))
        self.assertIsNotNone(m2o.route(rooms[0], rooms[GATEWAY], now=200.0))


class ManyToOneValidation(unittest.TestCase):
    def test_invalid_configurations_are_rejected(self):
        cases = {
            'dynamic-adaptation': {'ARCHITECTURE': 'dynamic-adaptation'},
            'malicious': {'N_MALICIOUS': 1},
            'gateway as origin': {'ORIGIN_NODES': [0, GATEWAY]},
            'gateway out of range': {'GATEWAY': 9},
        }
        for name, updates in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as d:
                with self.assertRaises((ValueError, SystemExit)):
                    run(Path(d), **updates)


if __name__ == '__main__':
    unittest.main()
