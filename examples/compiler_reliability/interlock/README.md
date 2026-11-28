# Virtual break-before-make regression

Two simulated outputs represent mutually exclusive directions. `interlock.cpp`
and the handwritten IL in `reference.json` implement the same scan contract.
The timer fixture provides the official TM200CE40T hardware configuration.

| PLC object | Observation |
| --- | --- |
| `%I0.0`, `%I0.1`, `%I0.2` | Request A, request B, permission |
| `%Q0.0`, `%Q0.1` | Active A and B |
| `%Q0.2`, `%Q0.3`, `%Q0.4`, `%Q0.5` | Dead time, armed, conflict, TON expiry |
| `%MW50` | Idle (0), A (1), B (2), dead time (3) |
| `%MW51`, `%MW52`, `%MW53` | Armed flag, elapsed whole seconds, accepted requests |

An active direction drops when its request clears, the opposite request rises,
or permission drops. The first scan after the break starts a four-second TON.
A neutral scan with permission arms the next request. A direction may activate
on its rising edge in an armed idle scan with permission and a single request.
A request sampled on the expiry scan has arrived before the first idle scan.
Keeping that request held leaves both outputs off until a fresh eligible edge.
The previous phase controls the timer update, so the timer is reset before a
new dead-time interval even after a direction was active for only one scan.

`expected.json` gives 40 hand-derived scan results, including an edge at exact
expiry on scan 10 and an edge on the first eligible scan after a subsequent
interval on scan 29. The regression suite also checks 512 seeded scans with
mixed inputs and durations. It checks mutual exclusion, permission gating,
neutral rearming, fresh edges and minimum elapsed dead time in addition to
comparing the SDK, handwritten IL and generated SMBP.

Run these commands from the repository root.

```sh
python3 -m unittest discover -s tests -p test_compiler_interlock.py -v
python3 examples/compiler_reliability/interlock/build_reference.py output/interlock-reference.smbp
python3 -m m200 check examples/compiler_reliability/interlock/interlock.cpp \
  --trace examples/compiler_reliability/interlock/trace.json \
  --expect examples/compiler_reliability/interlock/expected.json \
  --template tests/fixtures/official_tm200ce40t_timer_10ms.smbp \
  --reference output/interlock-reference.smbp \
  --compare-unoptimized
```

The local test clock controls the exact expiry scan. The Machine Expert Basic
simulator panel can check the settled states for conflict, permission loss,
a held request and rearming.
