# Contact plans

Satellite contact windows for the gateway in the Metropolitan Region of Chile
(latitude -33.45, longitude -70.67), generated with
[`leo-contact-windows`](https://github.com/Marce3200/leo-contact-windows):

```
python scripts/export_contact_plan.py --planes P --per-plane S --days 30
```

| File | Satellites | Walker (planes x per plane) | Passes per day | Availability | Longest gap |
| --- | --- | --- | --- | --- | --- |
| `contact_plan_1sat_30d.csv` | 1 | 1 x 1 | 3.13 | 1.30 % | 13.1 h |
| `contact_plan_4sat_30d.csv` | 4 | 2 x 2 | 12.5 | 5.36 % | 5.6 h |
| `contact_plan_12sat_30d.csv` | 12 | 4 x 3 | 37.3 | 16.1 % | 1.9 h |
| `contact_plan_36sat_30d.csv` | 36 | 6 x 6 | 91.4 | 43.9 % | 25.7 min |

Orbit: sun-synchronous, 550 km; minimum elevation 10 degrees; 5 s step.
Each CSV has `window_id, start_s, end_s, duration_s, max_elevation_deg`; the
JSON next to it records the parameters and statistics. Use one with
`CONTACT_WINDOWS` (P5); `SIM_TIME` must not exceed 30 days.
