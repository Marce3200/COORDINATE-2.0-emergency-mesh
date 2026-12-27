# Validation against the analytical model (JMVA)

This folder checks that the emergency-mesh extension of COORDINATE 2.0
reproduces the open queueing network of the analytical model before the
model's assumptions are relaxed.

## Model

| Station | Type | Demand | Simulator |
| --- | --- | --- | --- |
| Sender | Delay | 0.3287 s | `EMIT_TIME` |
| Mesh channel | Queue, 1 server | 0.5917 s | `HOP_TIME` x 1.8 hops (P4) |
| Uplink | Queue, 1 server | 162.11 s / N | `UPLINK_SERVICE_TIME` (P3, continuous) |
| Downlink | Delay | 0.0208 s | `DOWNLINK_TIME` |

`jmva/baseline_N1.jmva` and `jmva/baseline_N4.jmva` are the JMVA models of
the analytical stage (1 and 4 satellites).

## Configuration used

- P1 (`MANY_TO_ONE`), P3 (`LINK_TIMES`) and P4 (`CHANNEL_CONTENTION`) enabled.
- Exponential times (`LINK_DISTR = exponential`) and Poisson arrivals, as
  required by the product-form network.
- Reference topology: gateway plus 30 nodes, six at one hop and 24 at two
  hops (1.8 hops on average).
- No relay failures and no failed nodes.
- Station statistics measured after a warm-up (`STATS_WARMUP`).

## Run

```
python scripts/validate_jmva.py --reps 10 --days 1000 --warmup-days 100
```

The script writes `results/validation_jmva_sim.csv` with, for each
checkpoint, station and measure: the JMVA value, the simulated mean, the
half-width of the 95 % confidence interval, the relative error and whether
the JMVA value lies inside the interval.
