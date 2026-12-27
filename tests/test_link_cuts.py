"""Tests for work package P9 (H4, Where Was I?): link cuts and loss of transmission state."""
import json
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from test_contact_windows import write_plan
from test_link_times import DOWN
from test_many_to_one import run

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import run_campaign  # noqa: E402

# Short windows every 400 s; each fits a few 2.302 s messages.
WINDOWS = [(400.0 * k + 100.0, 400.0 * k + 160.0) for k in range(100)]
SIM_TIME = 40000


def deliveries(rows):
    return [float(r['simTime']) for r in rows if r['event'] == 'deliver']


class MessageCuts(unittest.TestCase):
    def run_case(self, **updates):
        cfg = {'LINK_TIMES': True, 'SIM_TIME': 20000}
        cfg.update(updates)
        with tempfile.TemporaryDirectory() as d:
            return run(Path(d) / 'run', **cfg)

    def test_no_cuts_by_default(self):
        base, _ = self.run_case()
        self.assertEqual(base.metrics['m2o_link_cuts'], 0)
        self.assertEqual(base.metrics['m2o_retransmissions'], 0)

    def test_zero_probability_changes_nothing(self):
        base, _ = self.run_case()
        zero, _ = self.run_case(CUT_PROB=0.0, CUT_MODE='message')
        self.assertEqual(base.metrics['avg_latency_s'], zero.metrics['avg_latency_s'])

    def test_affected_share_matches_the_probability(self):
        result, rows = self.run_case(CUT_PROB=0.3)
        m = result.metrics
        sent = len(deliveries(rows))
        self.assertLess(abs(m['m2o_retransmissions'] / sent - 0.3), 0.05)
        self.assertEqual(m['m2o_link_cuts'], m['m2o_retransmissions'])

    def test_one_extra_transmission_per_affected_message(self):
        # Demand x (1 + p): with p = 0.5 the gateway time grows by half an uplink on average.
        base, _ = self.run_case(UPLINK_SERVICE_TIME=1.0)
        cut, _ = self.run_case(UPLINK_SERVICE_TIME=1.0, CUT_PROB=0.5)
        extra = cut.metrics['m2o_avg_gateway_time_s'] - base.metrics['m2o_avg_gateway_time_s']
        self.assertAlmostEqual(extra, 0.5, delta=0.06)


class WindowCuts(unittest.TestCase):
    def run_plan(self, **updates):
        cfg = {'LINK_TIMES': True, 'SIM_TIME': SIM_TIME}
        cfg.update(updates)
        with tempfile.TemporaryDirectory() as d:
            plan = write_plan(d, WINDOWS, horizon=SIM_TIME)
            return run(Path(d) / 'run', CONTACT_WINDOWS=str(plan), **cfg)

    def test_cuts_hit_the_expected_share_of_windows(self):
        result, _ = self.run_plan(CUT_PROB=0.4, CUT_MODE='window')
        m = result.metrics
        self.assertLess(abs(m['m2o_link_cuts'] / m['m2o_windows_used'] - 0.4), 0.15)
        self.assertGreater(m['m2o_window_time_lost_s'], 0.0)

    def test_checkpoint_at_the_end_of_the_window(self):
        _, rows = self.run_plan(ACK_EVERY=0)
        ends = {round(end + DOWN, 6) for _, end in WINDOWS}
        times = deliveries(rows)
        self.assertTrue(times)
        self.assertTrue(all(round(t, 6) in ends for t in times))

    def test_checkpoint_every_ten_messages(self):
        _, rows = self.run_plan(ACK_EVERY=10, SIM_TIME=4000, ITEM_SPAWNING_TIME=2)
        batches = Counter(round(t, 6) for t in deliveries(rows))
        ends = {round(end + DOWN, 6) for _, end in WINDOWS}
        inside = [n for t, n in batches.items() if t not in ends]
        self.assertTrue(inside)
        self.assertTrue(all(n == 10 for n in inside))

    def test_a_cut_loses_every_unacknowledged_message(self):
        per_message, _ = self.run_plan(CUT_PROB=0.5, CUT_MODE='window', ACK_EVERY=1)
        per_window, _ = self.run_plan(CUT_PROB=0.5, CUT_MODE='window', ACK_EVERY=0)
        self.assertGreater(per_window.metrics['m2o_retransmissions'], per_message.metrics['m2o_retransmissions'])
        self.assertGreater(per_window.metrics['m2o_retransmissions'], per_window.metrics['m2o_link_cuts'])

    def test_invalid_configurations_are_rejected(self):
        cases = {
            'probability one': {'CUT_PROB': 1.0},
            'unknown mode': {'CUT_PROB': 0.1, 'CUT_MODE': 'burst'},
            'negative interval': {'ACK_EVERY': -1},
        }
        for name, updates in cases.items():
            with self.subTest(case=name), self.assertRaises((ValueError, SystemExit)):
                self.run_plan(**updates)
        with tempfile.TemporaryDirectory() as d, self.assertRaises((ValueError, SystemExit)):
            run(Path(d) / 'run', LINK_TIMES=True, CUT_PROB=0.1, CUT_MODE='window')


class CutCampaigns(unittest.TestCase):
    def test_validation_campaign_matches_table_31(self):
        spec = run_campaign.load_campaign(ROOT / 'scenarios' / 'campaigns' / 'h4_validation.json')
        points = list(run_campaign.factor_grid(spec))
        self.assertEqual([p['cut_prob'] for p in points], [0.0, 0.1, 0.2, 0.3, 0.4])
        with tempfile.TemporaryDirectory() as d:
            cfg = json.loads(run_campaign.build_config(spec, points[1], 1000, d).read_text(encoding='utf-8'))
        self.assertEqual(cfg['UPLINK_SERVICE_TIME'], 40.53)
        self.assertEqual(cfg['CUT_MODE'], 'message')
        self.assertNotIn('CONTACT_WINDOWS', cfg)

    def test_cut_schemes(self):
        spec = run_campaign.load_campaign(ROOT / 'scenarios' / 'campaigns' / 'h4_cuts.json')
        self.assertEqual(len(list(run_campaign.factor_grid(spec))), 84)
        point = {'mechanism': 'SD', 'satellites': 4, 'messages_per_day': 1600, 'failed_fraction': 0.0,
                 'cut_scheme': 'window_ackend', 'cut_prob': 0.2}
        with tempfile.TemporaryDirectory() as d:
            cfg = json.loads(run_campaign.build_config(spec, point, 1000, d).read_text(encoding='utf-8'))
        self.assertEqual((cfg['CUT_MODE'], cfg['ACK_EVERY'], cfg['CUT_PROB']), ('window', 0, 0.2))


if __name__ == '__main__':
    unittest.main()
