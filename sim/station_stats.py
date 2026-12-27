# station_stats.py
# Station-level statistics for validating the simulator against the
# queueing network of the analytical model (JMVA).
#
# Each station of the open network (sender, mesh channel, uplink, downlink)
# reports throughput, utilization, mean number of messages and residence
# time per message, measured after STATS_WARMUP seconds.

from typing import Dict, List


class Station:
    def __init__(self, name: str, single_server: bool, warmup: float):
        self.name = name
        self.single_server = single_server
        self.warmup = warmup
        self.n = 0
        self.last = 0.0
        self.number_area = 0.0
        self.busy_area = 0.0
        self.departures = 0
        self.residence_count = 0
        self.residence_total = 0.0

    def _advance(self, now: float):
        start = max(self.last, self.warmup)
        if now > start:
            self.number_area += self.n * (now - start)
            if self.n > 0:
                self.busy_area += now - start
        self.last = now

    def arrive(self, now: float):
        self._advance(now)
        self.n += 1

    def depart(self, now: float, count: bool = True):
        self._advance(now)
        self.n -= 1
        if count and now >= self.warmup:
            self.departures += 1

    def complete(self, now: float):
        """Count a message leaving a station it visits several times (the mesh channel)."""
        if now >= self.warmup:
            self.departures += 1

    def add_residence(self, residence: float, arrived_at: float):
        if arrived_at >= self.warmup:
            self.residence_count += 1
            self.residence_total += residence

    def metrics(self, end: float) -> Dict[str, float]:
        self._advance(end)
        span = end - self.warmup
        number = self.number_area / span if span > 0 else 0.0
        return {
            'throughput': self.departures / span if span > 0 else 0.0,
            'utilization': (self.busy_area / span if span > 0 else 0.0) if self.single_server else number,
            'number': number,
            'residence_s': self.residence_total / self.residence_count if self.residence_count else None,
            'samples': self.residence_count,
        }


class NetworkStats:
    def __init__(self, warmup: float):
        self.stations = {
            'emitter': Station('emitter', False, warmup),
            'channel': Station('channel', True, warmup),
            'uplink': Station('uplink', True, warmup),
            'downlink': Station('downlink', False, warmup),
        }

    def __getitem__(self, name: str) -> Station:
        return self.stations[name]

    def metrics(self, end: float) -> Dict[str, float]:
        out = {}
        for name, station in self.stations.items():
            for key, value in station.metrics(end).items():
                out[f'station_{name}_{key}'] = value
        return out
