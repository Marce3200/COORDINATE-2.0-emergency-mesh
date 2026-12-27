# many_to_one.py
# Work package P1 (many-to-one traffic) for the emergency mesh extension.
#
# When MANY_TO_ONE is enabled:
#   * every message originates at a random node other than the gateway;
#   * the gateway is the only destination;
#   * each message gets its own robot (a forwarding process), created at the
#     origin and retired on delivery, with no return trip;
#   * when a relay fails after receiving the message, the previous node still
#     holds a copy (no acknowledgement was received) and the message is
#     re-forwarded from there, avoiding the failed relay while it is down.
#
# Work package P2 (failed nodes) adds, on top of P1:
#   * FAILED_NODE_FRACTION: share of non-gateway nodes destroyed at the start
#     of the run (or FAILED_NODES, an explicit list). Failed nodes neither
#     originate nor forward messages for the whole run. The sample uses its
#     own random stream, so every mechanism sees the same damage for a seed.
#   * the total message load of the regime is kept and spread over the
#     surviving nodes; messages from survivors with no route to the gateway
#     are counted as unreachable and excluded from latency.
#
# Work package P3 (E3, link times) adds, with LINK_TIMES enabled:
#   * EMIT_TIME for the sender and HOP_TIME per LoRa mesh hop;
#   * an uplink at the gateway: one radio, FCFS queue, UPLINK_SERVICE_TIME
#     per message (continuous until contact windows are added in P5);
#   * DOWNLINK_TIME to the ground, a pure delay. A message is delivered when
#     the downlink ends, so latency is end to end.
#   * LINK_DISTR applies to all four times: 'exponential' to validate against
#     the product-form queueing network (JMVA), 'deterministic' for the
#     campaign, since LoRa airtime is fixed for a given packet size.
#
# Work package P5 (E1, contact windows) adds, with CONTACT_WINDOWS set to a
# contact plan exported by leo-contact-windows (requires LINK_TIMES):
#   * the uplink transmits only inside a window and never starts a message
#     that would not finish before the window closes;
#   * CE coordination travels over the satellite: a request raised outside a
#     window waits for the next one, while ACK_TIMEOUT keeps running, so with
#     long gaps CE falls back to the timeout (as FD does);
#   * coordination messages do not consume uplink capacity.
#
# Work package P4 (E4, channel contention, minimal version) adds, with
# CHANNEL_CONTENTION enabled (requires LINK_TIMES):
#   * the whole mesh shares one channel, modelled as a single FCFS server:
#     every hop waits for the channel and holds it for HOP_TIME;
#   * the sender's first transmission (EMIT_TIME) stays a delay, as in the
#     queueing model (sender = delay centre, mesh channel = queue).
#
# The coordination mechanism decides how fast the re-forwarding starts:
#   * CE  (centralized-*):      request to the coordinator, decision, command;
#   * SD  (semi-decentralized): request to a neighbour within SD_COORDINATION_HOPS;
#   * FD  (decentralized):      no messages, only the acknowledgement timeout.
# In every mechanism the previous node retries on its own once ACK_TIMEOUT
# expires, so coordination only helps when it is faster than the timeout.

import math
import random
from collections import deque
from typing import Dict, List, Optional

import numpy as np


class Poll:
    """P8: one polling message waiting for or holding the mesh channel."""
    __slots__ = ('seq', 'requested_at')

    def __init__(self, seq: int, requested_at: float):
        self.seq = seq
        self.requested_at = requested_at


class ManyToOne:
    def __init__(self, cfg, space, rooms, clock, bots, logfile):
        self.cfg = cfg
        self.space = space
        self.rooms = rooms
        self.clock = clock
        self.bots = bots
        self.logfile = logfile

        gateway_idx = getattr(cfg, 'GATEWAY', None)
        if gateway_idx is None:
            gateway_idx = cfg.SOURCE
        if isinstance(gateway_idx, bool) or not isinstance(gateway_idx, int) or not 0 <= gateway_idx < len(rooms):
            raise ValueError(f'GATEWAY must be an integer room ID from 0 to {len(rooms) - 1}')
        self.gateway = rooms[gateway_idx]

        origin_ids = getattr(cfg, 'ORIGIN_NODES', None)
        if origin_ids is None:
            origin_ids = [room.getIdx() for room in rooms if room != self.gateway]
        if not isinstance(origin_ids, list) or not origin_ids:
            raise ValueError('ORIGIN_NODES must be a non-empty list of room IDs')
        for idx in origin_ids:
            if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(rooms):
                raise ValueError(f'ORIGIN_NODES must contain integer room IDs from 0 to {len(rooms) - 1}')
            if idx == self.gateway.getIdx():
                raise ValueError('ORIGIN_NODES must not include the GATEWAY')
        self.origins = [rooms[idx] for idx in origin_ids]

        self.ack_timeout = float(getattr(cfg, 'ACK_TIMEOUT', cfg.RECOVERY_TIME))
        self.down_until: Dict = {}
        # for origin in self.origins:
        #     if self.route(origin, self.gateway, 0.0) is None:
        #         raise ValueError(f'No route from origin {origin.getIdx()} to the GATEWAY')

        # P2: nodes destroyed at the start of the run stay down for the whole run.
        self.failed_nodes = self._select_failed_nodes()
        for room in self.failed_nodes:
            self.down_until[room] = math.inf
        survivors = [room for room in self.origins if room not in self.failed_nodes]
        if not survivors:
            raise ValueError('No origin node survives the failed nodes')
        self.origins = survivors
        # P7: HOP_LIMIT (Meshtastic hop limit; None = no limit) bounds the hops of each message.
        self.hop_limit = getattr(cfg, 'HOP_LIMIT', None)
        # self.isolated = {room for room in self.origins if self.route(room, self.gateway, 0.0) is None}
        self.isolated = {room for room in self.origins
                         if self.route(room, self.gateway, 0.0, self.hop_limit) is None}
        if self.isolated and not self.failed_nodes:
            raise ValueError('Some ORIGIN_NODES have no route to the GATEWAY')
        self.pending: Dict[int, dict] = {}
        self._rescue_idx = 0
        # P7: creation times of every generated message and (creation, latency) of each delivery.
        self.deadlines = [float(d) for d in getattr(cfg, 'DEADLINES', [900, 1800, 3600, 21600])]
        self.creation_times: List[float] = []
        self.delivered_created: List[float] = []
        self.delivered_latency: List[float] = []
        # P3: uplink at the gateway (single server, FCFS) and downlink delay.
        self.link_times = bool(getattr(cfg, 'LINK_TIMES', False))
        self.uplink_queue = deque()
        self.uplink_busy = None
        self._uplink_seq = 0
        self.in_downlink: Dict[int, object] = {}
        self.gateway_arrival: Dict[int, float] = {}
        # Running sums (count, total) instead of lists, so long runs use little memory.
        self.mesh_times = [0, 0.0]
        self.gateway_times = [0, 0.0]
        self.max_uplink_queue = 0
        # P6: finite gateway buffer (None keeps the unlimited buffer of P3).
        self.buffer_capacity = getattr(cfg, 'GATEWAY_BUFFER_CAPACITY', None)
        self.buffer_policy = getattr(cfg, 'BUFFER_POLICY', 'block')
        self.buffer_entry: Dict[int, float] = {}
        self.blocked = deque()
        self.buffer_stats = {
            'gateway_arrivals': 0, 'messages_blocked': 0, 'messages_dropped': 0,
            'max_buffer_occupancy': 0, 'max_blocked_at_once': 0,
        }
        self.block_times = [0, 0.0]
        self._occupancy_area = 0.0
        self._full_time = 0.0
        self._occupancy_since = 0.0
        # P5: contact windows (None keeps the continuous uplink of P3).
        self.windows = self._load_windows(getattr(cfg, 'CONTACT_WINDOWS', None))
        self.window_open = False
        self.window_end = 0.0
        self._next_window = 0
        self.ce_waiting: List[int] = []
        self.window_stats = {'windows_used': 0, 'ce_requests_deferred': 0, 'uplink_waits_for_window': 0}
        if self.windows:
            self._schedule_next_window()
        # P4: shared mesh channel (single server, FCFS).
        self.contention = bool(getattr(cfg, 'CHANNEL_CONTENTION', False))
        self.channel_holder = None
        self.channel_since = 0.0
        self.channel_queue = deque()
        self.channel_busy_time = 0.0
        self.channel_waits = [0, 0.0]
        self.max_channel_queue = 0
        # P8 (H3, Are We There Yet?): periodic polling of neighbour state on the mesh channel.
        self.poll_period = getattr(cfg, 'POLL_PERIOD', None)
        self.poll_waits = [0, 0.0]
        self.poll_residences = [0, 0.0]
        self.polls_sent = 0
        self._poll_seq = 0
        self._polls_in_service: Dict[int, 'Poll'] = {}
        if self.poll_period is not None:
            self._start_polling()
        # P9 (H4, Where Was I?): link cuts on the uplink and loss of transmission state.
        self.cut_prob = float(getattr(cfg, 'CUT_PROB', 0.0))
        self.cut_mode = getattr(cfg, 'CUT_MODE', 'message')
        self.ack_every = int(getattr(cfg, 'ACK_EVERY', 1))
        self.unacked: List = []
        self.cut_stats = {'link_cuts': 0, 'retransmissions': 0, 'window_time_lost_s': 0.0}
        seed = getattr(cfg, 'RANDOM_SEED', None)
        self._cut_rng = np.random.default_rng(None if seed is None else np.random.SeedSequence([int(seed), 4]))
        # Validation against JMVA: station statistics after STATS_WARMUP (needs P4).
        self.net = None
        if self.contention:
            from .station_stats import NetworkStats
            self.net = NetworkStats(float(getattr(cfg, 'STATS_WARMUP', 0.0)))
        self.stats = {
            'failed_nodes': len(self.failed_nodes),
            'isolated_nodes': len(self.isolated),
            'unreachable_messages': 0,
            'relay_failures': 0,
            'reforwarded_by_coordination': 0,
            'reforwarded_by_timeout': 0,
            'coordination_messages_lost': 0,
            'waits_for_recovery': 0,
            'hop_limit_losses': 0,
        }

    # ------------------------------------------------------------------ P2: failed nodes
    def _select_failed_nodes(self):
        candidates = [room for room in self.rooms if room != self.gateway]
        explicit = getattr(self.cfg, 'FAILED_NODES', None)
        if explicit is not None:
            if not isinstance(explicit, list):
                raise ValueError('FAILED_NODES must be a list of room IDs')
            for idx in explicit:
                if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(self.rooms):
                    raise ValueError(f'FAILED_NODES must contain integer room IDs from 0 to {len(self.rooms) - 1}')
                if idx == self.gateway.getIdx():
                    raise ValueError('FAILED_NODES must not include the GATEWAY')
            return {self.rooms[idx] for idx in explicit}
        fraction = float(getattr(self.cfg, 'FAILED_NODE_FRACTION', 0.0))
        if not 0.0 <= fraction < 1.0:
            raise ValueError('FAILED_NODE_FRACTION must be in [0, 1)')
        count = int(round(fraction * len(candidates)))
        if count == 0:
            return set()
        seed = getattr(self.cfg, 'RANDOM_SEED', None)
        rng = np.random.default_rng(None if seed is None else np.random.SeedSequence([int(seed), 2]))
        chosen = rng.choice(len(candidates), size=count, replace=False)
        return {candidates[int(i)] for i in chosen}

    def is_reachable(self, origin) -> bool:
        return origin not in self.isolated

    def count_unreachable(self, now: float = None):
        self.stats['unreachable_messages'] += 1
        if now is not None:
            # P7: an unreachable message is generated and never delivered.
            self.creation_times.append(now)

    # ------------------------------------------------------------------ P7: deadline metrics
    def record_creation(self, now: float):
        self.creation_times.append(now)

    def record_delivery(self, created_at: float, latency: float):
        self.delivered_created.append(created_at)
        self.delivered_latency.append(latency)

    def deadline_metrics(self, end_time: float) -> Dict[str, float]:
        """Share of generated messages not delivered within each deadline (no discard by age).

        Only messages created at least one deadline before the end are counted, so a
        message still in transit at the end is never counted as on time or as late
        before its deadline has passed. Unreachable and dropped messages count as late.
        """
        created = np.asarray(self.creation_times, dtype=float)
        delivered_created = np.asarray(self.delivered_created, dtype=float)
        latency = np.asarray(self.delivered_latency, dtype=float)
        generated = len(created)
        metrics = {
            'generated_messages': generated,
            'undelivered_fraction': 1.0 - len(latency) / generated if generated else 0.0,
        }
        for deadline in self.deadlines:
            cutoff = end_time - deadline
            eligible = int(np.count_nonzero(created <= cutoff))
            on_time = int(np.count_nonzero((delivered_created <= cutoff) & (latency <= deadline)))
            label = f'{int(round(deadline / 60))}min'
            metrics[f'late_fraction_{label}'] = 1.0 - on_time / eligible if eligible else None
            metrics[f'deadline_eligible_{label}'] = eligible
        return metrics

    def failed_node_ids(self):
        return sorted(room.getIdx() for room in self.failed_nodes)

    # ------------------------------------------------------------------ origins
    def pick_origin(self, rng=None) -> 'Room':
        if rng is None:
            return random.choice(self.origins)
        return self.origins[int(rng.integers(len(self.origins)))] if hasattr(rng, 'integers') \
            else self.origins[rng.choice(len(self.origins))]

    # ------------------------------------------------------------------ routing
    def is_down(self, room, now: float) -> bool:
        return self.down_until.get(room, -1.0) > now

    def route(self, start, target, now: float, max_hops: Optional[int] = None) -> Optional[List]:
        """Shortest hop route from start to target avoiding relays that are down.

        Returns the list of rooms after start (empty when start == target), or
        None when every route crosses a relay that is currently down or, with
        max_hops (P7, HOP_LIMIT), when every route is longer than max_hops.
        """
        if start == target:
            return []
        if max_hops is not None and max_hops < 1:
            return None
        previous = {start: None}
        depth = {start: 0}
        pending = deque([start])
        while pending:
            room = pending.popleft()
            if max_hops is not None and depth[room] >= max_hops:
                continue
            neighbours = list(room.getAdjacentRooms())
            random.shuffle(neighbours)
            for neighbour in neighbours:
                if neighbour in previous:
                    continue
                if neighbour != target and self.is_down(neighbour, now):
                    continue
                previous[neighbour] = room
                depth[neighbour] = depth[room] + 1
                if neighbour == target:
                    path = [target]
                    while previous[path[-1]] != start:
                        path.append(previous[path[-1]])
                    return list(reversed(path))
                pending.append(neighbour)
        return None

    @staticmethod
    def _add(acc, value):
        acc[0] += 1
        acc[1] += value

    def minimum_delivery_time(self, origin) -> float:
        # distance = origin.getProximity().get(self.gateway)
        if not hasattr(self, '_gateway_distance'):
            self._gateway_distance = self.gateway.getProximity()
        distance = self._gateway_distance.get(origin)
        if distance is None:
            return 0.0
        if self.link_times:
            return (float(self.cfg.EMIT_TIME) + distance * float(self.cfg.HOP_TIME)
                    + float(self.cfg.UPLINK_SERVICE_TIME) + float(self.cfg.DOWNLINK_TIME))
        return max(0.0, float(self.cfg.LOAD_TIME) + distance * float(self.cfg.MOVEMENT_TIME) + float(self.cfg.DROP_TIME))

    # ------------------------------------------------------------------ P3: uplink and downlink
    def at_gateway(self, item, now: float):
        """The message reached the gateway: queue it for the uplink."""
        if self.net is not None:
            self.net['channel'].add_residence(getattr(item, '_channel_time', 0.0), getattr(item, '_created_at', now))
            self.net['channel'].complete(now)
        #     self.net['uplink'].arrive(now)
        # self.gateway_arrival[item.getIdx()] = now
        # self.uplink_queue.append(item)
        # self.max_uplink_queue = max(self.max_uplink_queue, len(self.uplink_queue))
        # self._start_uplink(now)
        self.gateway_arrival[item.getIdx()] = now
        self.buffer_stats['gateway_arrivals'] += 1
        if self.buffer_capacity is not None and self.buffer_occupancy() >= self.buffer_capacity:
            if self.buffer_policy == 'drop_newest':
                self._drop(item, now)
                return
            # Block upstream: the last relay keeps the message until a slot frees.
            self.blocked.append((item, now))
            self.buffer_stats['messages_blocked'] += 1
            self.buffer_stats['max_blocked_at_once'] = max(self.buffer_stats['max_blocked_at_once'], len(self.blocked))
            return
        self._admit(item, now)

    # ------------------------------------------------------------------ P6: gateway buffer
    def buffer_occupancy(self) -> int:
        """Messages stored at the gateway: waiting for the uplink or being transmitted."""
        # return len(self.uplink_queue) + (1 if self.uplink_busy is not None else 0)
        # P9: sent but unacknowledged messages stay stored until the checkpoint.
        return len(self.uplink_queue) + (1 if self.uplink_busy is not None else 0) + len(self.unacked)

    def _track_occupancy(self, now: float):
        """Accumulate the time-weighted occupancy up to now (call before every change)."""
        elapsed = now - self._occupancy_since
        if elapsed > 0:
            occupancy = self.buffer_occupancy()
            self._occupancy_area += occupancy * elapsed
            if self.buffer_capacity is not None and occupancy >= self.buffer_capacity:
                self._full_time += elapsed
        self._occupancy_since = now

    def _admit(self, item, now: float):
        self._track_occupancy(now)
        if self.net is not None:
            self.net['uplink'].arrive(now)
        self.buffer_entry[item.getIdx()] = now
        self.uplink_queue.append(item)
        self.max_uplink_queue = max(self.max_uplink_queue, len(self.uplink_queue))
        self.buffer_stats['max_buffer_occupancy'] = max(self.buffer_stats['max_buffer_occupancy'], self.buffer_occupancy())
        self._start_uplink(now)

    def _admit_blocked(self, now: float):
        """A slot freed: the oldest blocked message enters the buffer."""
        while self.blocked and (self.buffer_capacity is None or self.buffer_occupancy() < self.buffer_capacity):
            item, since = self.blocked.popleft()
            self._add(self.block_times, now - since)
            self._admit(item, now)

    def _drop(self, item, now: float):
        """Drop newest: the arriving message is discarded and never delivered."""
        self.buffer_stats['messages_dropped'] += 1
        self.gateway_arrival.pop(item.getIdx(), None)
        self.clock.removeEvent(f'expire-{item.getIdx()}')
        if item in self.space.movingItems:
            self.space.movingItems.remove(item)
        if self.cfg.LOG_DELIVERY:
            item._log(now, 'drop')

    def buffer_metrics(self, end_time: float) -> Dict[str, float]:
        self._track_occupancy(end_time)
        mean = lambda acc: acc[1] / acc[0] if acc[0] else None
        arrivals = self.buffer_stats['gateway_arrivals']
        return {
            **self.buffer_stats,
            'buffer_capacity': self.buffer_capacity,
            'buffer_policy': self.buffer_policy,
            'avg_buffer_occupancy': self._occupancy_area / end_time if end_time > 0 else 0.0,
            'buffer_full_fraction': self._full_time / end_time if end_time > 0 else 0.0,
            'drop_fraction': self.buffer_stats['messages_dropped'] / arrivals if arrivals else 0.0,
            'block_fraction': self.buffer_stats['messages_blocked'] / arrivals if arrivals else 0.0,
            'avg_block_time_s': mean(self.block_times),
            'blocked_at_end': len(self.blocked),
        }

    def _start_uplink(self, now: float):
        if self.uplink_busy is not None or not self.uplink_queue:
            return
        # item = self.uplink_queue.popleft()
        # seq = self._uplink_seq
        # self._uplink_seq += 1
        # self.uplink_busy = (seq, item)
        # self.clock.scheduleEvent(f'm2o-up-{seq}', [self.cfg.UPLINK_SERVICE_TIME], ['_'], [self.cfg.LINK_DISTR])
        if self.windows:
            # P5: transmit only inside a window and only if the message fits.
            service = self._sample(self.cfg.UPLINK_SERVICE_TIME, '_', self.cfg.LINK_DISTR)
            if not self.window_open or now + service > self.window_end:
                self.window_stats['uplink_waits_for_window'] += 1
                return
        item = self.uplink_queue.popleft()
        seq = self._uplink_seq
        self._uplink_seq += 1
        self.uplink_busy = (seq, item)
        if self.windows:
            self.clock.scheduleAt(f'm2o-up-{seq}', now + service)
        else:
            self.clock.scheduleEvent(f'm2o-up-{seq}', [self.cfg.UPLINK_SERVICE_TIME], ['_'], [self.cfg.LINK_DISTR])

    # ------------------------------------------------------------------ P5: contact windows
    def _load_windows(self, path):
        if not path:
            return []
        import csv
        import json
        from pathlib import Path
        path = Path(path)
        if not path.is_absolute() and not path.exists():
            path = Path(__file__).resolve().parents[1] / path
        with open(path, newline='', encoding='utf-8') as fh:
            raw = sorted((float(r['start_s']), float(r['end_s'])) for r in csv.DictReader(fh))
        windows = []
        for start, end in raw:  # merge overlapping passes of different satellites
            if end <= start:
                continue
            if windows and start <= windows[-1][1]:
                windows[-1] = (windows[-1][0], max(windows[-1][1], end))
            else:
                windows.append((start, end))
        if not windows:
            raise ValueError(f'CONTACT_WINDOWS has no valid windows: {path}')
        horizon = windows[-1][1]
        meta = path.with_suffix('.json')
        if meta.exists():
            horizon = max(horizon, float(json.loads(meta.read_text(encoding='utf-8'))['duration_days']) * 86400.0)
        if float(self.cfg.SIM_TIME) > horizon:
            raise ValueError(f'SIM_TIME ({self.cfg.SIM_TIME} s) exceeds the contact plan ({horizon:.0f} s)')
        return windows

    def _schedule_next_window(self):
        if self._next_window < len(self.windows):
            start, _ = self.windows[self._next_window]
            self.clock.scheduleAt(f'm2o-wopen-{self._next_window}', start)

    def _open_window(self, k: int, now: float):
        start, end = self.windows[k]
        self.window_open = True
        self.window_end = end
        self.window_stats['windows_used'] += 1
        self.clock.scheduleAt(f'm2o-wclose-{k}', end)
        self._next_window = k + 1
        if self.cut_mode == 'window' and self.cut_prob > 0 and self._cut_rng.uniform() < self.cut_prob:
            # P9: this contact suffers a cut at a uniform time inside the window.
            self.clock.scheduleAt(f'm2o-cut-{k}', float(self._cut_rng.uniform(start, end)))
        # CE requests raised while no satellite was visible leave now.
        waiting, self.ce_waiting = self.ce_waiting, []
        for rid in waiting:
            if rid in self.pending:
                self._send_ce_request(rid)
        self._start_uplink(now)

    def _close_window(self, k: int, now: float):
        # P9: the last message of an uncut contact is a checkpoint; pending ones are confirmed.
        if self.window_open and self.unacked:
            self._acknowledge(self.unacked, now)
            self.unacked = []
        self.window_open = False
        self._schedule_next_window()

    def _send_ce_request(self, rid: int):
        self.clock.scheduleEvent(
            f'm2o-coord-{rid}',
            [self.cfg.COMM_TIME, self.cfg.COMP_TIME, self.cfg.COMM_TIME],
            [self.cfg.COMM_TRACE, self.cfg.COMP_TRACE, self.cfg.COMM_TRACE],
            [self.cfg.COMM_DISTR, self.cfg.COMP_DISTR, self.cfg.COMM_DISTR],
        )

    def _finish_uplink(self, seq: int, now: float):
        if self.uplink_busy is None or self.uplink_busy[0] != seq:
            return
        item = self.uplink_busy[1]
        self._track_occupancy(now)
        self.uplink_busy = None
        if (self.cut_mode == 'message' and self.cut_prob > 0 and not getattr(item, '_cut_done', False)
                and self._cut_rng.uniform() < self.cut_prob):
            # P9, CUT_MODE 'message': the transmission was cut; the gateway lost its state and
            # sends the whole message once more (one extra visit, demand x (1 + CUT_PROB)).
            item._cut_done = True
            self.cut_stats['link_cuts'] += 1
            self.cut_stats['retransmissions'] += 1
            self.uplink_queue.appendleft(item)
            self._start_uplink(now)
            return
        if self.ack_every == 1:
            self._acknowledge([item], now)
        else:
            # P9: the satellite confirms every ACK_EVERY messages (0 = at the end of the window).
            self.unacked.append(item)
            if self.ack_every > 0 and len(self.unacked) >= self.ack_every:
                self._acknowledge(self.unacked, now)
                self.unacked = []
        self._admit_blocked(now)
        self._start_uplink(now)

    def _acknowledge(self, items, now: float):
        """Confirmed messages leave the gateway and go down to the ground station."""
        self._track_occupancy(now)
        for item in items:
            if self.net is not None:
                # arrival = self.gateway_arrival[item.getIdx()]
                arrival = self.buffer_entry[item.getIdx()]
                self.net['uplink'].depart(now)
                self.net['uplink'].add_residence(now - arrival, arrival)
                self.net['downlink'].arrive(now)
                item._uplink_done = now
            self.in_downlink[item.getIdx()] = item
            self.clock.scheduleEvent(f'm2o-down-{item.getIdx()}', [self.cfg.DOWNLINK_TIME], ['_'], [self.cfg.LINK_DISTR])

    def _cut_window(self, k: int, now: float):
        """P9, CUT_MODE 'window': the link is cut and the contact ends early.

        The message being sent and every unacknowledged message are retransmitted in a
        later window, in their original order (the gateway does not know where it was).
        """
        if not self.window_open or self._next_window != k + 1:
            return
        self._track_occupancy(now)
        lost = list(self.unacked)
        self.unacked = []
        if self.uplink_busy is not None:
            seq, item = self.uplink_busy
            self.clock.removeEvent(f'm2o-up-{seq}')
            self.uplink_busy = None
            lost.append(item)
        for item in reversed(lost):
            self.uplink_queue.appendleft(item)
        self.cut_stats['link_cuts'] += 1
        self.cut_stats['retransmissions'] += len(lost)
        self.cut_stats['window_time_lost_s'] += max(0.0, self.window_end - now)
        self.window_open = False
        self.window_end = now

    def cut_metrics(self) -> Dict[str, float]:
        return {**self.cut_stats, 'cut_prob': self.cut_prob, 'cut_mode': self.cut_mode, 'ack_every': self.ack_every}

    def _finish_downlink(self, idx: int, now: float):
        item = self.in_downlink.pop(idx, None)
        if item is None:
            return None
        if self.net is not None:
            self.net['downlink'].depart(now)
            self.net['downlink'].add_residence(now - item._uplink_done, item._uplink_done)
        self.space.deliverItem(item)
        if self.cfg.LOG_DELIVERY:
            item._log(now, 'deliver')
        # arrival = self.gateway_arrival[idx]
        arrival = self.buffer_entry.pop(idx)
        self._add(self.gateway_times, now - arrival)
        return item

    def record_mesh_time(self, created_at: float, idx: int):
        arrival = self.gateway_arrival.pop(idx, None)
        if arrival is not None:
            self._add(self.mesh_times, arrival - created_at)

    def expire_at_gateway(self, item):
        idx = item.getIdx()
        now = self.clock.getTime()
        blocked = [entry for entry in self.blocked if entry[0] is item]
        if item in self.unacked:
            # P9: sent but not yet confirmed.
            self._track_occupancy(now)
            self.unacked.remove(item)
        elif blocked:
            # P6: the message expired while held at the last relay.
            self.blocked.remove(blocked[0])
        elif item in self.uplink_queue:
            self._track_occupancy(now)
            self.uplink_queue.remove(item)
            self._admit_blocked(now)
        elif self.uplink_busy is not None and self.uplink_busy[1] is item:
            self._track_occupancy(now)
            self.clock.removeEvent(f'm2o-up-{self.uplink_busy[0]}')
            self.uplink_busy = None
            # self._start_uplink(self.clock.getTime())
            self._admit_blocked(now)
            self._start_uplink(now)
        elif idx in self.in_downlink:
            self.in_downlink.pop(idx)
            self.clock.removeEvent(f'm2o-down-{idx}')
        self.gateway_arrival.pop(idx, None)
        self.buffer_entry.pop(idx, None)

    # ------------------------------------------------------------------ P4: shared channel
    def request_channel(self, bot, now: float):
        if self.net is not None:
            self.net['channel'].arrive(now)
            bot._channel_requested = now
        if self.channel_holder is None:
            self._grant_channel(bot, now, now)
        else:
            self.channel_queue.append((bot, now))
            self.max_channel_queue = max(self.max_channel_queue, len(self.channel_queue))

    def _grant_channel(self, bot, requested_at: float, now: float):
        self.channel_holder = bot
        self.channel_since = now
        if isinstance(bot, Poll):
            # P8: a polling message holds the channel for POLL_SERVICE_TIME.
            self._add(self.poll_waits, now - requested_at)
            self._polls_in_service[bot.seq] = bot
            self.clock.scheduleEvent(f'm2o-pollend-{bot.seq}', [self.poll_service_time], ['_'], [self.cfg.LINK_DISTR])
            return
        self._add(self.channel_waits, now - requested_at)
        self.clock.scheduleEvent(f'move-{bot.getIdx()}', [self.cfg.HOP_TIME], ['_'], [self.cfg.LINK_DISTR])

    # ------------------------------------------------------------------ P8: periodic polling (H3)
    def _start_polling(self):
        """Each surviving node polls every POLL_PERIOD, starting at a random phase.

        POLL_DISTR 'periodic' (default) is a fixed timer per node, as in the Meshtastic
        firmware; the nodes were switched on at different times, so their phases are
        independent (uniform in [0, POLL_PERIOD)). 'exponential' draws exponential
        intervals with the same mean (Poisson polling), as in the analytical model.
        """
        if not self.contention:
            raise ValueError('POLL_PERIOD requires CHANNEL_CONTENTION')
        period = float(self.poll_period)
        self.poll_distr = getattr(self.cfg, 'POLL_DISTR', 'periodic')
        service = getattr(self.cfg, 'POLL_SERVICE_TIME', None)
        if service is None:
            # Same channel demand as a data message: mean hops to the gateway x HOP_TIME.
            hops = [self.gateway.getProximity().get(room) for room in self.origins]
            hops = [h for h in hops if h is not None]
            service = float(self.cfg.HOP_TIME) * (sum(hops) / len(hops))
        self.poll_service_time = float(service)
        seed = getattr(self.cfg, 'RANDOM_SEED', None)
        self._poll_rng = np.random.default_rng(None if seed is None else np.random.SeedSequence([int(seed), 3]))
        self.pollers = list(self.origins)
        for k in range(len(self.pollers)):
            self.clock.scheduleAt(f'm2o-poll-{k}', float(self._poll_rng.uniform(0.0, period)))

    def _poll_interval(self) -> float:
        if self.poll_distr == 'exponential':
            return float(self._poll_rng.exponential(float(self.poll_period)))
        return float(self.poll_period)

    def _poll(self, k: int, now: float):
        self.clock.scheduleAt(f'm2o-poll-{k}', now + self._poll_interval())
        self.polls_sent += 1
        poll = Poll(self._poll_seq, now)
        self._poll_seq += 1
        if self.channel_holder is None:
            self._grant_channel(poll, now, now)
        else:
            self.channel_queue.append((poll, now))
            self.max_channel_queue = max(self.max_channel_queue, len(self.channel_queue))

    def _end_poll(self, seq: int, now: float):
        poll = self._polls_in_service.pop(seq, None)
        if poll is None or self.channel_holder is not poll:
            return
        self.channel_busy_time += now - self.channel_since
        self.channel_holder = None
        self._add(self.poll_residences, now - poll.requested_at)
        if self.channel_queue:
            nxt, requested_at = self.channel_queue.popleft()
            self._grant_channel(nxt, requested_at, now)

    def poll_metrics(self) -> Dict[str, float]:
        mean = lambda acc: acc[1] / acc[0] if acc[0] else None
        return {
            'polls_sent': self.polls_sent,
            'poll_service_time_s': self.poll_service_time,
            'avg_poll_wait_s': mean(self.poll_waits),
            'avg_poll_residence_s': mean(self.poll_residences),
            'polls_waiting_at_end': sum(1 for job, _ in self.channel_queue if isinstance(job, Poll)),
        }

    def release_channel(self, bot, now: float):
        if self.channel_holder is not bot:
            return
        self.channel_busy_time += now - self.channel_since
        self.channel_holder = None
        if self.net is not None:
            # One departure per hop; throughput counts messages (see at_gateway).
            self.net['channel'].depart(now, count=False)
            if bot.item is not None:
                bot.item._channel_time = getattr(bot.item, '_channel_time', 0.0) + now - bot._channel_requested
        if self.channel_queue:
            nxt, requested_at = self.channel_queue.popleft()
            self._grant_channel(nxt, requested_at, now)

    def on_retire(self, bot):
        """Free a retired forwarding process; its index is never used again."""
        if 0 <= bot.getIdx() < len(self.bots) and self.bots[bot.getIdx()] is bot:
            self.bots[bot.getIdx()] = None

    def channel_forget(self, bot, now: float):
        if self.channel_holder is bot:
            self.release_channel(bot, now)
            return
        for entry in list(self.channel_queue):
            if entry[0] is bot:
                self.channel_queue.remove(entry)
                if self.net is not None:
                    self.net['channel'].depart(now, count=False)

    def channel_metrics(self, end_time: float) -> Dict[str, float]:
        busy = self.channel_busy_time
        if self.channel_holder is not None:
            busy += end_time - self.channel_since
        mean = lambda acc: acc[1] / acc[0] if acc[0] else None
        return {
            'channel_utilization': busy / end_time if end_time > 0 else 0.0,
            'avg_channel_wait_s': mean(self.channel_waits),
            'max_channel_queue': self.max_channel_queue,
        }

    def link_metrics(self) -> Dict[str, float]:
        mean = lambda acc: acc[1] / acc[0] if acc[0] else None
        return {
            'avg_mesh_time_s': mean(self.mesh_times),
            'avg_gateway_time_s': mean(self.gateway_times),
            'max_uplink_queue': self.max_uplink_queue,
            'uplink_queue_at_end': len(self.uplink_queue) + (1 if self.uplink_busy else 0),
            **self.window_stats,
        }

    # ------------------------------------------------------------------ robots
    def spawn(self, item, room, now: float):
        """Create a forwarding robot for item at room, or wait if no route exists."""
        # route = self.route(room, self.gateway, now)
        budget = None if self.hop_limit is None else self.hop_limit - getattr(item, '_hops', 0)
        route = self.route(room, self.gateway, now, budget)
        if route is None:
            upcoming = [t for t in self.down_until.values() if now < t < math.inf]
            if not upcoming and budget is not None:
                # P7: no route within the remaining hops and no relay will recover.
                self._lose_to_hop_limit(item, now)
                return None
            self._wait_for_recovery(item, room, now)
            return None
        from .core import Robot
        bot = Robot(self.cfg, len(self.bots), False, self.space, self.logfile)
        bot.setLocation(room)
        self.bots.append(bot)
        if self.net is not None:
            self.net['emitter'].arrive(now)
            bot._emit_started = now
            if not hasattr(item, '_created_at'):
                item._created_at = now
        bot.m2oLoad(item, route, now)
        return bot

    def _lose_to_hop_limit(self, item, now: float):
        self.stats['hop_limit_losses'] += 1
        self.clock.removeEvent(f'expire-{item.getIdx()}')
        if item in self.space.availItems:
            self.space.availItems.remove(item)
        if self.cfg.LOG_DELIVERY:
            item._log(now, 'drop')

    def _wait_for_recovery(self, item, room, now: float):
        # upcoming = [t for t in self.down_until.values() if t > now]
        # P2: permanently failed nodes never recover; wait only for transient ones.
        upcoming = [t for t in self.down_until.values() if now < t < math.inf]
        if not upcoming:
            raise RuntimeError(f'No route from room {room.getIdx()} to the GATEWAY')
        self.stats['waits_for_recovery'] += 1
        rid = self._new_rescue(item, room)
        self.clock.scheduleAt(f'm2o-wait-{rid}', min(upcoming))

    # ------------------------------------------------------------------ failures
    def on_relay_failure(self, item, previous_room, failed_room, now: float):
        """The relay failed_room failed after receiving item; previous_room re-forwards."""
        self.stats['relay_failures'] += 1
        self.down_until[failed_room] = now + self._sample(
            self.cfg.RECOVERY_TIME, self.cfg.RECOVERY_TRACE, self.cfg.RECOVERY_DISTR,
        )
        rid = self._new_rescue(item, previous_room)
        arch = self.cfg.current_architecture
        if 'centralized-' in arch:
            # self.clock.scheduleEvent(
            #     f'm2o-coord-{rid}',
            #     [self.cfg.COMM_TIME, self.cfg.COMP_TIME, self.cfg.COMM_TIME],
            #     [self.cfg.COMM_TRACE, self.cfg.COMP_TRACE, self.cfg.COMM_TRACE],
            #     [self.cfg.COMM_DISTR, self.cfg.COMP_DISTR, self.cfg.COMM_DISTR],
            # )
            if self.windows and not self.window_open:
                # P5: no satellite visible; the request waits for the next window.
                self.ce_waiting.append(rid)
                self.window_stats['ce_requests_deferred'] += 1
            else:
                self._send_ce_request(rid)
        elif arch == 'semi-decentralized':
            self.clock.scheduleEvent(
                f'm2o-coord-{rid}',
                [self.cfg.COMM_TIME, self.cfg.COMP_TIME],
                [self.cfg.COMM_TRACE, self.cfg.COMP_TRACE],
                [self.cfg.COMM_DISTR, self.cfg.COMP_DISTR],
            )
        self.clock.scheduleEvent(f'm2o-timeout-{rid}', [self.ack_timeout], ['_'], ['deterministic'])

    def _coordination_succeeds(self, rescue, now: float) -> bool:
        loss = min(1.0, max(0.0, float(self.cfg.COMM_FAIL_PROB)))
        arch = self.cfg.current_architecture
        if 'centralized-' in arch:
            if not bool(getattr(self.cfg, 'COORDINATOR_AVAILABLE', True)):
                return False
            failure = min(1.0, max(0.0, float(getattr(self.cfg, 'COORDINATOR_FAILURE_PROB', 0.0))))
            if np.random.uniform() < failure:
                return False
            # request and command are two messages
            return np.random.uniform() >= loss and np.random.uniform() >= loss
        if arch == 'semi-decentralized':
            hops = max(1, int(getattr(self.cfg, 'SD_COORDINATION_HOPS', 1)))
            proximity = rescue['room'].getProximity()
            peers = [r for r, d in proximity.items() if 0 < d <= hops and not self.is_down(r, now)]
            if not peers:
                return False
            return np.random.uniform() >= loss
        return False

    # ------------------------------------------------------------------ events
    def handles(self, event: str) -> bool:
        return event.startswith('m2o-')

    def process(self, event: str, now: float):
        """Handle an m2o event. Returns the delivered item, if any (P3)."""
        kind, rid = event.split('-')[1], int(event.split('-')[2])
        if kind == 'up':
            self._finish_uplink(rid, now)
            return None
        if kind == 'cut':
            self._cut_window(rid, now)
            return None
        if kind == 'poll':
            self._poll(rid, now)
            return None
        if kind == 'pollend':
            self._end_poll(rid, now)
            return None
        if kind == 'wopen':
            self._open_window(rid, now)
            return None
        if kind == 'wclose':
            self._close_window(rid, now)
            return None
        if kind == 'emit':
            # P4: the sender finished its transmission; the first hop needs the channel.
            bot = self.bots[rid]
            if bot is None:
                return None
            if self.net is not None:
                self.net['emitter'].depart(now)
                self.net['emitter'].add_residence(now - bot._emit_started, bot._emit_started)
            if not bot.retired:
                self.request_channel(bot, now)
            return None
        if kind == 'down':
            return self._finish_downlink(rid, now)
        rescue = self.pending.get(rid)
        if rescue is None:
            return
        item, room = rescue['item'], rescue['room']
        if item not in self.space.availItems or item.getLocation() != room:
            self._close(rid)
            return
        if kind == 'coord':
            if not self._coordination_succeeds(rescue, now):
                self.stats['coordination_messages_lost'] += 1
                return  # the acknowledgement timeout is still pending
            self.stats['reforwarded_by_coordination'] += 1
        elif kind == 'timeout':
            self.stats['reforwarded_by_timeout'] += 1
        self._close(rid)
        self.spawn(item, room, now)

    # ------------------------------------------------------------------ helpers
    def _new_rescue(self, item, room) -> int:
        rid = self._rescue_idx
        self._rescue_idx += 1
        self.pending[rid] = {'item': item, 'room': room}
        return rid

    def _close(self, rid: int):
        self.pending.pop(rid, None)
        for kind in ('coord', 'timeout', 'wait'):
            self.clock.removeEvent(f'm2o-{kind}-{rid}')

    @staticmethod
    def _sample(avg, trace, distr) -> float:
        if distr == 'exponential':
            return float(np.random.exponential(avg))
        if distr == 'uniform':
            return float(np.random.uniform(0.0, float(avg) * 2.0))
        if distr == 'deterministic':
            return float(avg)
        raise ValueError(f'Unsupported distribution for MANY_TO_ONE recovery time: {distr}')
