# Campaigns (P7)

| File | Purpose |
|---|---|
| `h1_h4.json` | Main campaign: 108 points (3 mechanisms x 1, 4, 12, 36 satellites x 200, 600, 1600 messages/day x 0, 20, 40 % failed nodes), 30 repetitions of 30 days, unlimited gateway buffer, no warm-up. |
| `fail_prob_sensitivity.json` | Sensitivity of the transient relay failure probability: `FAIL_PROB` 0.05, 0.15 and 0.30 x 3 mechanisms x 1, 4, 36 satellites x 600 messages/day x 0 and 20 % failed nodes (54 points). |
| `h5_buffer.json` | H5 sub-campaign: the points of `h1_h4` whose mean maximum buffer occupancy exceeds 156, with capacities 156 and 11,000 and the policies `block` and `drop_newest`. Run it after `h1_h4`. |

Both use the geometric mesh in `scenarios/topologies/reference_mesh_30.json` (30 nodes in 10 x 10 km, gateway at the centre, 2.5 km range; 1.80 hops and 6.2 neighbours on average), built by `scripts/generate_topology.py`, and a Meshtastic hop limit of 7 (`HOP_LIMIT`).

```bash
python scripts/run_campaign.py scenarios/campaigns/h1_h4.json --dry-run
python scripts/run_campaign.py scenarios/campaigns/h1_h4.json --workers 14
python scripts/run_campaign.py scenarios/campaigns/h5_buffer.json --workers 14
python scripts/run_campaign.py scenarios/campaigns/fail_prob_sensitivity.json --workers 14
```

Results go to `campaigns/output/<name>/`: `runs.csv` (one row per run, with its seed), `summary.csv` (mean, standard deviation and 95 % half-width per point) and `campaign.json` (the exact specification used). An interrupted campaign resumes from `runs.csv`.

Repetition `r` uses seed `base_seed + r` in every point, so the mechanisms face the same arrivals and the same failed nodes. Late fractions (`m2o_late_fraction_15min`, `30min`, `60min`, `360min`) count only messages created at least one deadline before the end; unreachable, dropped and undelivered messages count as late.

Transient relay failures: `FAIL_PROB` is 0.15 per hop in the main campaigns, with 0.05 and 0.30 in the sensitivity campaign. No study measures transient LoRa relay failures in disasters directly; the values are derived from field packet delivery ratios of LoRa mesh networks (92 % for Meshtastic in Zurich, 75 % for an urban ESP32 mesh, spread over 1.8 hops) and from cell sites out of service in disasters (17 % peak in Florida after Hurricane Ian, mostly power and backhaul; 38 % in DeSoto County; 47 % of base stations in Coquimbo, July 2026). `RECOVERY_TIME` (600 s), `COMM_FAIL_PROB` (0.1) and `COMP_TIME` (0.03 s) come from the COORDINATE 2.0 reference configuration (`scripts/leonardo/fault_reference.json`).

## H3 (P8): periodic polling

| File | Purpose |
|---|---|
| `h3_polling.json` | Polling period 5 to 900 s for 30 and 60 nodes (same density; `reference_mesh_60.json` covers 14.142 x 14.142 km), SD, 36 satellites, 200 messages/day, 10 repetitions of 1 day. |
| `h3_polling_control.json` | Periodic versus Poisson polling at 18, 30 and 60 s. |

Each surviving node polls every `POLL_PERIOD` seconds with a fixed timer, as the Meshtastic firmware schedules its periodic broadcasts; the nodes were switched on at different times, so each timer starts at an independent random phase. The sum of many such independent periodic streams behaves almost like Poisson arrivals, which is why the analytical model can use a Poisson flow; the control campaign checks that difference. Each poll holds the mesh channel as long as a data message (mean hops to the gateway x `HOP_TIME`; 0.5917 s with 30 nodes and 0.8491 s with 60). Saturated runs grow a queue of up to a million polls per day, so these campaigns simulate one day.

## H4 (P9): link cuts (Where Was I?)

| File | Purpose |
|---|---|
| `h4_validation.json` | Validation against Table 31 of the thesis: continuous uplink at the effective 4-satellite demand (40.53 s, exponential), Poisson disaster load, cuts per message with one retransmission (`CUT_PROB` 0 to 0.4), no relay failures, 10 repetitions of 200 days with 10 warm-up days. |
| `h4_cuts.json` | Cuts with real contact windows: 4, 12 and 36 satellites x 4 cut schemes x `CUT_PROB` 0 to 0.4, disaster load, SD, 30 repetitions of 30 days. |

Cut schemes (`CUT_MODE`, `ACK_EVERY`):

- `message`: each uplink transmission is cut with probability `CUT_PROB` and the message is sent once more (demand x (1 + `CUT_PROB`), as in the thesis).
- `window_ack1`, `window_ack10`, `window_ackend`: a contact is cut with probability `CUT_PROB` at a uniform time and ends there; the message being sent and every message not yet confirmed are sent again in a later window. The satellite confirms every message (as LoRaWAN confirmed uplinks, one acknowledgement per frame), every 10 messages (intermediate checkpoints) or only at the end of the contact (as the mandatory end-of-block checkpoint of the Licklider Transmission Protocol, RFC 5326). In these schemes `CUT_PROB` is a probability per contact, not per message.
