"""Validate the emergency-mesh extension of COORDINATE 2.0 against JMVA.

The simulator runs with P1 (many-to-one), P3 (link times) and P4 (channel
contention) enabled, exponential times and a continuous uplink at the
effective service time, so that it reproduces the open queueing network of
the analytical model: sender (delay), mesh channel (queue), uplink (queue)
and downlink (delay). Each checkpoint is replicated with independent seeds
and compared with the JMVA solution stored in the .jmva files.

Usage:
    python scripts/validate_jmva.py                      # default checkpoints
    python scripts/validate_jmva.py --reps 10 --days 1000 --workers 8
"""
import argparse
import csv
import json
import math
import os
import statistics
import sys
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

STATIONS = {  # JMVA station name -> simulator station name
    'Nodo emisor': 'emitter',
    'CanalMesh': 'channel',
    'EnlaceSubida': 'uplink',
    'DescargaTierra': 'downlink',
}
MEASURES = {  # JMVA measure -> simulator metric
    'Throughput': 'throughput',
    'Utilization': 'utilization',
    'Number of Customers': 'number',
    'Residence time': 'residence_s',
}
# Default checkpoints of the analytical validation (satellites, arrival rate).
CHECKPOINTS = [(1, 0.0005), (1, 0.006), (4, 0.024)]
MEAN_HOPS = 1.8

# t quantiles (two-sided 95 %) for small samples.
T95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262,
       10: 2.228, 14: 2.145, 19: 2.093, 29: 2.045}


def t95(df):
    if df in T95:
        return T95[df]
    keys = sorted(k for k in T95 if k <= df)
    return T95[keys[-1]] if keys else 12.706


def read_jmva(path):
    """Return demands and the what-if solutions of a .jmva file."""
    root = ET.parse(path).getroot()
    demands = {}
    for station in root.find('parameters').find('stations'):
        demands[station.get('name')] = float(next(station.iter('servicetime')).text)
    solutions = {}
    for sol in root.iter('solutions'):
        rate = float(sol.get('iterationValue'))
        values = {}
        for st in sol.iter('stationresults'):
            for m in st.iter():
                if m.get('measureType') in MEASURES:
                    values[(st.get('station'), m.get('measureType'))] = float(m.get('meanValue'))
        solutions[rate] = values
    return demands, solutions


def reference_topology():
    """Gateway 0, six relays at one hop, 24 nodes at two hops: 1.8 hops on average."""
    nodes = [{'id': i} for i in range(31)]
    edges = [{'source': 0, 'target': r} for r in range(1, 7)]
    leaf = 7
    for relay in range(1, 7):
        for _ in range(4):
            edges.append({'source': relay, 'target': leaf})
            leaf += 1
    return {'nodes': nodes, 'edges': edges}


def build_config(directory, rate, demands, seed, sim_time, warmup):
    cfg = {
        'RESULTS_DIR': str(directory), 'LOGFILE': str(Path(directory) / 'events.csv'),
        'ARCHITECTURE': 'decentralized', 'TOPOLOGY_NAME': 'custom', 'CUSTOM_TOPOLOGY': reference_topology(),
        'N_ROOMS': 31, 'SOURCE': 0, 'GATEWAY': 0, 'N_ROBOTS': 1, 'N_MALICIOUS': 0,
        'RANDOM_SEED': seed, 'SIM_TIME': sim_time, 'STATS_WARMUP': warmup,
        'ITEM_SPAWNING_TIME': 1.0 / rate, 'ITEM_SPAWNING_DISTR': 'exponential',
        'IMPORTANCE_PROBABILITIES': [1.0, 0.0, 0.0],
        'EXPIRATION_TIME': [-1, -1, -1], 'EXPIRATION_DISTR': ['deterministic'] * 3,
        'FAIL_PROB': 0.0, 'COMM_FAIL_PROB': 0.0,
        'LOAD_TIME': 0.0, 'DROP_TIME': 0.0, 'MOVEMENT_TIME': 0.0, 'COMM_TIME': 0.0, 'COMP_TIME': 0.0,
        'RECOVERY_TIME': 60.0,
        'MANY_TO_ONE': True, 'LINK_TIMES': True, 'CHANNEL_CONTENTION': True, 'LINK_DISTR': 'exponential',
        'EMIT_TIME': demands['Nodo emisor'],
        'HOP_TIME': demands['CanalMesh'] / MEAN_HOPS,
        'UPLINK_SERVICE_TIME': demands['EnlaceSubida'],
        'DOWNLINK_TIME': demands['DescargaTierra'],
    }
    for activity in ('LOAD', 'DROP', 'MOVEMENT', 'COMM', 'COMP', 'RECOVERY'):
        cfg[f'{activity}_DISTR'] = 'deterministic'
    for name in ('ITEM', 'DELIVERY', 'LOAD', 'DROP', 'EXPIRE', 'MOVE', 'FAIL', 'RECOVERY', 'HELP', 'FAKE', 'RESCUE'):
        cfg[f'LOG_{name}'] = False
    path = Path(directory) / 'config.json'
    path.write_text(json.dumps(cfg), encoding='utf-8')
    return path


def run_replication(args):
    rate, demands, seed, sim_time, warmup = args
    from sim import simulator
    with tempfile.TemporaryDirectory() as d:
        result = simulator.run_with_stats(str(build_config(d, rate, demands, seed, sim_time, warmup)))
    return {k: v for k, v in result.metrics.items() if k.startswith('m2o_station_')}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--models', default=str(ROOT / 'validation' / 'jmva'))
    parser.add_argument('--reps', type=int, default=10, help='independent replications per checkpoint')
    parser.add_argument('--days', type=float, default=1000.0, help='simulated days per replication')
    parser.add_argument('--warmup-days', type=float, default=100.0, help='days discarded at the start')
    parser.add_argument('--workers', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    parser.add_argument('--tolerance', type=float, default=0.05, help='relative tolerance against JMVA')
    parser.add_argument('--out', default=str(ROOT / 'validation' / 'results' / 'validation_jmva_sim.csv'))
    args = parser.parse_args()

    models = {1: read_jmva(Path(args.models) / 'baseline_N1.jmva'), 4: read_jmva(Path(args.models) / 'baseline_N4.jmva')}
    rows = []
    sim_time, warmup = args.days * 86400.0, args.warmup_days * 86400.0
    for satellites, rate in CHECKPOINTS:
        demands, solutions = models[satellites]
        reference = solutions[min(solutions, key=lambda r: abs(r - rate))]
        jobs = [(rate, demands, 1000 * satellites + seed, sim_time, warmup) for seed in range(args.reps)]
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            reps = list(pool.map(run_replication, jobs))
        print(f'N={satellites} lambda={rate}: {len(reps)} replications done')
        for jmva_station, station in STATIONS.items():
            for jmva_measure, measure in MEASURES.items():
                values = [r[f'm2o_station_{station}_{measure}'] for r in reps]
                values = [v for v in values if v is not None]
                mean = statistics.mean(values)
                half = t95(len(values) - 1) * statistics.stdev(values) / math.sqrt(len(values)) if len(values) > 1 else float('nan')
                ref = reference[(jmva_station, jmva_measure)]
                error = abs(mean - ref) / ref if ref else float('nan')
                rows.append({
                    'satellites': satellites, 'lambda': rate, 'station': jmva_station, 'metric': jmva_measure,
                    'jmva': ref, 'sim_mean': mean, 'ci95_half': half, 'relative_error': error,
                    'jmva_inside_ci95': abs(mean - ref) <= half,
                    'within_tolerance': error <= args.tolerance,
                    'replications': len(values),
                })
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    worst = max(rows, key=lambda r: r['relative_error'])
    print(f'Results: {args.out}')
    print(f"Largest relative error: {worst['relative_error']:.4f} ({worst['station']}, {worst['metric']}, "
          f"N={worst['satellites']}, lambda={worst['lambda']})")
    print(f"Within tolerance: {sum(r['within_tolerance'] for r in rows)}/{len(rows)}; "
          f"JMVA inside the 95 % interval: {sum(r['jmva_inside_ci95'] for r in rows)}/{len(rows)}")


if __name__ == '__main__':
    main()
