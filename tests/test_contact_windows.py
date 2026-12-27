"""Tests for work package P5 (E1): satellite contact windows."""
import csv
import math
import tempfile
import unittest
from pathlib import Path

from test_many_to_one import run
from test_link_times import DOWN, UP

ROOT = Path(__file__).resolve().parents[1]
PLAN_1SAT = ROOT / 'scenarios' / 'contact_windows' / 'contact_plan_1sat_30d.csv'


def write_plan(directory, windows, horizon=None):
    """Write a contact plan; horizon (s) goes to the companion JSON, as the exporter does."""
    path = Path(directory) / 'plan.csv'
    if horizon is not None:
        import json
        path.with_suffix('.json').write_text(json.dumps({'duration_days': horizon / 86400.0}), encoding='utf-8')
    with open(path, 'w', newline='', encoding='utf-8') as fh:
        writer = csv.writer(fh)
        writer.writerow(['window_id', 'start_s', 'end_s', 'duration_s', 'max_elevation_deg'])
        for i, (start, end) in enumerate(windows, start=1):
            writer.writerow([i, start, end, end - start, 30.0])
    return path


def uplink_ends(rows):
    return [float(r['simTime']) - DOWN for r in rows if r['event'] == 'deliver']


def inside(t_start, t_end, windows):
    return any(s - 1e-9 <= t_start and t_end <= e + 1e-9 for s, e in windows)


class ContactWindows(unittest.TestCase):
    def run_plan(self, windows, **updates):
        cfg = {'LINK_TIMES': True}
        cfg.update(updates)
        with tempfile.TemporaryDirectory() as d:
            plan = write_plan(d, windows, horizon=cfg.get('SIM_TIME', 2000))
            return run(Path(d) / 'run', CONTACT_WINDOWS=str(plan), **cfg)

    def test_uplink_transmits_only_inside_windows(self):
        windows = [(300.0, 320.0), (900.0, 910.0), (1500.0, 1530.0)]
        _, rows = self.run_plan(windows, SIM_TIME=2000)
        ends = uplink_ends(rows)
        self.assertTrue(ends)
        for t in ends:
            self.assertTrue(inside(t - UP, t, windows), t)

    def test_messages_wait_for_the_next_window(self):
        windows = [(500.0, 600.0)]
        result, rows = self.run_plan(windows, SIM_TIME=700)
        ends = uplink_ends(rows)
        self.assertTrue(all(t >= 500.0 for t in ends))
        self.assertGreater(result.metrics['m2o_max_uplink_queue'], 20)

    def test_never_starts_a_message_that_does_not_fit(self):
        # 10 s hold four messages of 2.302 s; 3.5 s hold one.
        windows = [(400.0, 410.0), (800.0, 803.5)]
        _, rows = self.run_plan(windows, SIM_TIME=900)
        ends = uplink_ends(rows)
        self.assertEqual(sum(400 <= t <= 410 for t in ends), math.floor(10 / UP))
        self.assertEqual(sum(800 <= t <= 803.5 for t in ends), 1)

    def test_real_contact_plan_capacity_per_pass(self):
        with tempfile.TemporaryDirectory() as d:
            result, rows = run(Path(d), LINK_TIMES=True, CONTACT_WINDOWS=str(PLAN_1SAT),
                               ITEM_SPAWNING_TIME=60, SIM_TIME=3 * 86400)
        with open(PLAN_1SAT, newline='') as fh:
            windows = [(float(r['start_s']), float(r['end_s'])) for r in csv.DictReader(fh)]
        ends = uplink_ends(rows)
        self.assertTrue(ends)
        for s, e in windows:
            sent = sum(s <= t <= e for t in ends)
            self.assertLessEqual(sent, math.floor((e - s) / UP))
        for t in ends:
            self.assertTrue(inside(t - UP, t, windows))
        self.assertGreater(result.metrics['m2o_windows_used'], 0)

    def test_ce_requests_outside_windows_wait_and_timeout_runs(self):
        # Sparse windows and a short timeout: CE behaves like FD most of the time.
        windows = [(5000.0, 5600.0), (15000.0, 15600.0)]
        result, _ = self.run_plan(windows, ARCHITECTURE='centralized-impprox', FAIL_PROB=0.3,
                                  ACK_TIMEOUT=60.0, SIM_TIME=16000)
        m = result.metrics
        self.assertGreater(m['m2o_ce_requests_deferred'], 0)
        self.assertGreater(m['m2o_reforwarded_by_timeout'], 0)

    def test_ce_requests_leave_when_the_window_opens(self):
        # A timeout longer than the gap: deferred requests are answered after the window opens.
        windows = [(2000.0, 2600.0), (4000.0, 4600.0)]
        result, _ = self.run_plan(windows, ARCHITECTURE='centralized-impprox', FAIL_PROB=0.3,
                                  ACK_TIMEOUT=5000.0, SIM_TIME=4700)
        m = result.metrics
        self.assertGreater(m['m2o_ce_requests_deferred'], 0)
        self.assertGreater(m['m2o_reforwarded_by_coordination'], 0)

    def test_sd_and_fd_do_not_depend_on_windows(self):
        windows = [(5000.0, 5600.0)]
        for arch in ('semi-decentralized', 'decentralized'):
            with self.subTest(arch=arch):
                result, _ = self.run_plan(windows, ARCHITECTURE=arch, FAIL_PROB=0.3, SIM_TIME=5700)
                self.assertEqual(result.metrics['m2o_ce_requests_deferred'], 0)

    def test_invalid_configurations_are_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            plan = write_plan(d, [(10.0, 20.0)])
            for name, updates in {
                'beyond the plan': {'LINK_TIMES': True, 'SIM_TIME': 1000},
                'without LINK_TIMES': {'LINK_TIMES': False, 'SIM_TIME': 15},
            }.items():
                with self.subTest(case=name):
                    with self.assertRaises((ValueError, SystemExit)):
                        run(Path(d) / name.replace(' ', '_'), CONTACT_WINDOWS=str(plan), **updates)


if __name__ == '__main__':
    unittest.main()
