"""Run a simulation campaign (P7) defined in a JSON file.

A campaign is the full grid of its factors, repeated with recorded seeds. Every run
is written to runs.csv as soon as it finishes, so an interrupted campaign resumes
where it stopped. summary.csv holds, for each point, the mean, standard deviation
and 95 % confidence half-width (Student t) of every metric over the repetitions.

Usage (from the repository root):
    python scripts/run_campaign.py scenarios/campaigns/h1_h4.json --workers 14
    python scripts/run_campaign.py scenarios/campaigns/h5_buffer.json --workers 14
    python scripts/run_campaign.py scenarios/campaigns/fail_prob_sensitivity.json --workers 14
    python scripts/run_campaign.py scenarios/campaigns/h3_polling.json --workers 14
    python scripts/run_campaign.py scenarios/campaigns/h3_polling_control.json --workers 14
    python scripts/run_campaign.py scenarios/campaigns/h4_validation.json --workers 14
    python scripts/run_campaign.py scenarios/campaigns/h4_cuts.json --workers 14
    python scripts/run_campaign.py scenarios/campaigns/h1_h4.json --dry-run

The same seed is used for repetition r in every point (common random numbers), so
CE, SD and FD face the same arrivals and the same failed nodes in each repetition.
"""
import argparse
import contextlib
import csv
import io
import itertools
import json
import math
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.validate_jmva import reference_topology  # noqa: E402

# Metrics copied from each run into runs.csv (missing ones are left empty).
RUN_METRICS = [
    'created', 'delivered', 'pending', 'avg_latency_s', 'median_latency_s', 'p95_latency_s', 'max_latency_s',
    'm2o_generated_messages', 'm2o_undelivered_fraction',
    'm2o_late_fraction_15min', 'm2o_late_fraction_30min', 'm2o_late_fraction_60min', 'm2o_late_fraction_360min',
    'm2o_unreachable_fraction', 'm2o_relay_failures',
    'm2o_avg_mesh_time_s', 'm2o_avg_gateway_time_s',
    'm2o_max_uplink_queue', 'm2o_uplink_queue_at_end',
    'm2o_avg_buffer_occupancy', 'm2o_max_buffer_occupancy', 'm2o_buffer_full_fraction',
    'm2o_messages_blocked', 'm2o_block_fraction', 'm2o_avg_block_time_s', 'm2o_blocked_at_end',
    'm2o_messages_dropped', 'm2o_drop_fraction',
    'm2o_channel_utilization', 'm2o_avg_channel_wait_s', 'm2o_max_channel_queue',
    'm2o_windows_used', 'm2o_ce_requests_deferred',
    'm2o_polls_sent', 'm2o_poll_service_time_s', 'm2o_avg_poll_wait_s', 'm2o_avg_poll_residence_s',
    'm2o_polls_waiting_at_end',
    'm2o_link_cuts', 'm2o_retransmissions', 'm2o_window_time_lost_s',
    'm2o_station_uplink_utilization', 'm2o_station_uplink_residence_s', 'm2o_station_uplink_number',
]

# P9: link-cut schemes of the H4 campaign (CUT_MODE, ACK_EVERY; 0 = end of the window).
CUT_SCHEMES = {
    'message': ('message', 1),
    'window_ack1': ('window', 1),
    'window_ack10': ('window', 10),
    'window_ackend': ('window', 0),
}

# Student t quantile (0.975) for the 95 % half-width; normal value beyond 30 df.
T975 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262,
        10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131, 16: 2.120, 17: 2.110,
        18: 2.101, 19: 2.093, 20: 2.086, 21: 2.080, 22: 2.074, 23: 2.069, 24: 2.064, 25: 2.060,
        26: 2.056, 27: 2.052, 28: 2.048, 29: 2.045, 30: 2.042}


def load_campaign(path):
    spec = json.loads(Path(path).read_text(encoding='utf-8'))
    spec.setdefault('name', Path(path).stem)
    spec.setdefault('repetitions', 30)
    spec.setdefault('days', 30)
    spec.setdefault('base_seed', 1000)
    spec.setdefault('fixed', {})
    return spec


def factor_grid(spec):
    """All combinations of the factors, in the order they are declared."""
    factors = spec['factors']
    names = list(factors)
    for values in itertools.product(*(factors[name] for name in names)):
        yield dict(zip(names, values))


def point_id(point):
    return '|'.join(f'{k}={point[k]}' for k in point)


def selected_points(spec, out_root):
    """Points of the grid, optionally kept only where another campaign exceeded a threshold."""
    points = list(factor_grid(spec))
    rule = spec.get('select')
    if not rule:
        return points
    summary = out_root / rule['from'] / 'summary.csv'
    if not summary.exists():
        raise SystemExit(f'{summary} not found: run campaign {rule["from"]} first')
    keys = rule['match']
    column = f'{rule["metric"]}_mean'
    keep = set()
    with open(summary, newline='', encoding='utf-8') as fh:
        for row in csv.DictReader(fh):
            if row[column] not in ('', None) and float(row[column]) > float(rule['greater_than']):
                keep.add(tuple(str(row[k]) for k in keys))
    return [p for p in points if tuple(str(p[k]) for k in keys) in keep]


def build_config(spec, point, seed, directory):
    """Translate one campaign point into a COORDINATE 2.0 configuration."""
    # The validation tree (6 relays, 24 leaves) has a single route per node, so a failed
    # relay cannot be bypassed; the campaign uses the geometric mesh of the spec instead.
    if 'nodes' in point:
        # P8: one topology per network size (spec['topologies'] maps size -> file).
        topology = json.loads((ROOT / spec['topologies'][str(point['nodes'])]).read_text(encoding='utf-8'))
    elif spec.get('topology'):
        topology = json.loads((ROOT / spec['topology']).read_text(encoding='utf-8'))
    else:
        topology = reference_topology()
    cfg = {
        'RESULTS_DIR': str(directory), 'LOGFILE': str(Path(directory) / 'events.csv'),
        # 'TOPOLOGY_NAME': 'custom', 'CUSTOM_TOPOLOGY': reference_topology(),
        # 'N_ROOMS': 31, 'SOURCE': 0, 'GATEWAY': 0, 'N_ROBOTS': 1, 'N_MALICIOUS': 0,
        'TOPOLOGY_NAME': 'custom', 'CUSTOM_TOPOLOGY': topology,
        'N_ROOMS': len(topology['nodes']), 'SOURCE': 0, 'GATEWAY': 0, 'N_ROBOTS': 1, 'N_MALICIOUS': 0,
        'RANDOM_SEED': seed, 'SIM_TIME': spec['days'] * 86400.0,
        'IMPORTANCE_PROBABILITIES': [1.0, 0.0, 0.0],
        # No discard by age: the deadline is an evaluation criterion (DEADLINES), not an expiry.
        'EXPIRATION_TIME': [-1, -1, -1], 'EXPIRATION_DISTR': ['deterministic'] * 3,
        'LOAD_TIME': 0.0, 'DROP_TIME': 0.0, 'MOVEMENT_TIME': 0.0,
        'MANY_TO_ONE': True, 'LINK_TIMES': True,
    }
    for name in ('ITEM', 'DELIVERY', 'LOAD', 'DROP', 'EXPIRE', 'MOVE', 'FAIL', 'RECOVERY', 'HELP', 'FAKE', 'RESCUE'):
        cfg[f'LOG_{name}'] = False
    cfg.update(spec['fixed'])
    cfg.update(spec['mechanisms'][point['mechanism']])
    cfg['ITEM_SPAWNING_TIME'] = 86400.0 / float(point['messages_per_day'])
    cfg['FAILED_NODE_FRACTION'] = float(point.get('failed_fraction', 0.0))
    satellites = point.get('satellites')
    if satellites is not None:
        cfg['CONTACT_WINDOWS'] = str(ROOT / spec['contact_plan'].format(satellites=satellites))
    if 'poll_period' in point:
        cfg['POLL_PERIOD'] = float(point['poll_period'])
    if 'poll_distr' in point:
        cfg['POLL_DISTR'] = point['poll_distr']
    if 'cut_prob' in point:
        cfg['CUT_PROB'] = float(point['cut_prob'])
    if 'cut_scheme' in point:
        cfg['CUT_MODE'], cfg['ACK_EVERY'] = CUT_SCHEMES[point['cut_scheme']]
    if 'fail_prob' in point:
        cfg['FAIL_PROB'] = float(point['fail_prob'])
    if 'buffer_capacity' in point:
        cfg['GATEWAY_BUFFER_CAPACITY'] = point['buffer_capacity']
    if 'buffer_policy' in point:
        cfg['BUFFER_POLICY'] = point['buffer_policy']
    for activity in ('LOAD', 'DROP', 'MOVEMENT', 'COMM', 'COMP', 'RECOVERY'):
        cfg.setdefault(f'{activity}_DISTR', 'deterministic')
    path = Path(directory) / 'config.json'
    path.write_text(json.dumps(cfg), encoding='utf-8')
    return path


def run_one(args):
    spec, point, rep = args
    seed = spec['base_seed'] + rep
    from sim import simulator
    with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
        metrics = simulator.run_with_stats(str(build_config(spec, point, seed, d))).metrics
    row = {'point': point_id(point), **point, 'rep': rep, 'seed': seed}
    for key in RUN_METRICS:
        row[key] = metrics.get(key)
    return row


def done_runs(path):
    if not path.exists():
        return set()
    with open(path, newline='', encoding='utf-8') as fh:
        return {(row['point'], int(row['rep'])) for row in csv.DictReader(fh)}


def summarize(runs_csv, summary_csv, factor_names):
    groups = {}
    with open(runs_csv, newline='', encoding='utf-8') as fh:
        for row in csv.DictReader(fh):
            groups.setdefault(row['point'], []).append(row)
    fields = ['point', *factor_names, 'n']
    for key in RUN_METRICS:
        fields += [f'{key}_mean', f'{key}_sd', f'{key}_ci95']
    with open(summary_csv, 'w', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for point in sorted(groups):
            rows = groups[point]
            out = {'point': point, 'n': len(rows), **{k: rows[0][k] for k in factor_names}}
            for key in RUN_METRICS:
                values = [float(r[key]) for r in rows if r.get(key) not in ('', None, 'None')]
                n = len(values)
                mean = sum(values) / n if n else None
                sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1)) if n > 1 else None
                half = T975.get(n - 1, 1.96) * sd / math.sqrt(n) if sd is not None else None
                out[f'{key}_mean'], out[f'{key}_sd'], out[f'{key}_ci95'] = mean, sd, half
            writer.writerow(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('campaign', help='campaign JSON file')
    parser.add_argument('--workers', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    parser.add_argument('--reps', type=int, help='override the number of repetitions')
    parser.add_argument('--days', type=float, help='override the simulated days per run')
    parser.add_argument('--out', default=str(ROOT / 'campaigns' / 'output'), help='output root folder')
    parser.add_argument('--dry-run', action='store_true', help='list the points and stop')
    args = parser.parse_args()

    spec = load_campaign(args.campaign)
    if args.reps:
        spec['repetitions'] = args.reps
    if args.days:
        spec['days'] = args.days
    out_root = Path(args.out)
    points = selected_points(spec, out_root)
    total = len(points) * spec['repetitions']
    print(f"Campaign {spec['name']}: {len(points)} points x {spec['repetitions']} repetitions = {total} runs, "
          f"{spec['days']} days each")
    if args.dry_run:
        for point in points:
            print('  ', point_id(point))
        return

    out_dir = out_root / spec['name']
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / 'campaign.json').write_text(json.dumps(spec, indent=2), encoding='utf-8')
    runs_csv = out_dir / 'runs.csv'
    finished = done_runs(runs_csv)
    jobs = [(spec, p, r) for p in points for r in range(spec['repetitions']) if (point_id(p), r) not in finished]
    if finished:
        print(f'Resuming: {len(finished)} runs already in {runs_csv}, {len(jobs)} to go')

    factor_names = list(spec['factors'])
    fields = ['point', *factor_names, 'rep', 'seed', *RUN_METRICS]
    new_file = not runs_csv.exists()
    with open(runs_csv, 'a', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if new_file:
            writer.writeheader()
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(run_one, job) for job in jobs]
            for count, future in enumerate(as_completed(futures), start=1):
                writer.writerow(future.result())
                fh.flush()
                if count % 50 == 0 or count == len(jobs):
                    print(f'  {count}/{len(jobs)} runs')
    summarize(runs_csv, out_dir / 'summary.csv', factor_names)
    print(f'Wrote {runs_csv} and {out_dir / "summary.csv"}')


if __name__ == '__main__':
    main()
