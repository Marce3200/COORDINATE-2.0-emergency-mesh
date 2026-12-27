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
        self.isolated = {room for room in self.origins if self.route(room, self.gateway, 0.0) is None}
        if self.isolated and not self.failed_nodes:
            raise ValueError('Some ORIGIN_NODES have no route to the GATEWAY')
        self.pending: Dict[int, dict] = {}
        self._rescue_idx = 0
        self.stats = {
            'failed_nodes': len(self.failed_nodes),
            'isolated_nodes': len(self.isolated),
            'unreachable_messages': 0,
            'relay_failures': 0,
            'reforwarded_by_coordination': 0,
            'reforwarded_by_timeout': 0,
            'coordination_messages_lost': 0,
            'waits_for_recovery': 0,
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

    def count_unreachable(self):
        self.stats['unreachable_messages'] += 1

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

    def route(self, start, target, now: float) -> Optional[List]:
        """Shortest hop route from start to target avoiding relays that are down.

        Returns the list of rooms after start (empty when start == target), or
        None when every route crosses a relay that is currently down.
        """
        if start == target:
            return []
        previous = {start: None}
        pending = deque([start])
        while pending:
            room = pending.popleft()
            neighbours = list(room.getAdjacentRooms())
            random.shuffle(neighbours)
            for neighbour in neighbours:
                if neighbour in previous:
                    continue
                if neighbour != target and self.is_down(neighbour, now):
                    continue
                previous[neighbour] = room
                if neighbour == target:
                    path = [target]
                    while previous[path[-1]] != start:
                        path.append(previous[path[-1]])
                    return list(reversed(path))
                pending.append(neighbour)
        return None

    def minimum_delivery_time(self, origin) -> float:
        distance = origin.getProximity().get(self.gateway)
        if distance is None:
            return 0.0
        return max(0.0, float(self.cfg.LOAD_TIME) + distance * float(self.cfg.MOVEMENT_TIME) + float(self.cfg.DROP_TIME))

    # ------------------------------------------------------------------ robots
    def spawn(self, item, room, now: float):
        """Create a forwarding robot for item at room, or wait if no route exists."""
        route = self.route(room, self.gateway, now)
        if route is None:
            self._wait_for_recovery(item, room, now)
            return None
        from .core import Robot
        bot = Robot(self.cfg, len(self.bots), False, self.space, self.logfile)
        bot.setLocation(room)
        self.bots.append(bot)
        bot.m2oLoad(item, route, now)
        return bot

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
            self.clock.scheduleEvent(
                f'm2o-coord-{rid}',
                [self.cfg.COMM_TIME, self.cfg.COMP_TIME, self.cfg.COMM_TIME],
                [self.cfg.COMM_TRACE, self.cfg.COMP_TRACE, self.cfg.COMM_TRACE],
                [self.cfg.COMM_DISTR, self.cfg.COMP_DISTR, self.cfg.COMM_DISTR],
            )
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
        kind, rid = event.split('-')[1], int(event.split('-')[2])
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
