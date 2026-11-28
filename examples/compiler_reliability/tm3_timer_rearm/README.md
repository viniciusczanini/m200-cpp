# TON and fault tie on TM3DQ16T

The local trace stops at 29 ms with a pending command and resumes at the
30 ms TON deadline. The ready flag and a new fault appear on the same scan.
The native status outputs expose both conditions. The fault gate keeps the
packed expansion image clear. A fresh acknowledgement with START released
allows a new START edge and a qualified one-scan pulse on both expansion
endpoints.

Removing the fault gate causes the expansion endpoints to pulse at scan 5.
The next scan has the same clock time and the pulse is already gone. The
literal rows observe all 32 outputs, the timer value and the pending and
fault words. The regression also verifies that the mutant matches all
remaining scans.

The bounded oracle explores START, fault and ACK at 29, 30 and 31 ms, in
continuous RUN and across STOP/RUN. It tests four preceding command/ACK
levels and eight current input masks at each boundary. A new START edge
requires the previous timer activation to have reset. Removing that guard
passes the 15-scan trace and fails the expanded matrix. The minimized trace
shows an extra pulse one millisecond after the previous valid pulse, as
the old timer Q is still high when the new edge arrives.

```sh
dir=examples/compiler_reliability/tm3_timer_rearm
./m200c check "$dir/timer_rearm.cpp" \
  --template tests/fixtures/official_tm200ce40t_tm3dq16t.smbp \
  --trace "$dir/trace.json" --expect "$dir/expected.json" \
  --compare-unoptimized --compare-unshared
```

Generate the 192-case matrix with
`python3 "$dir/boundary.py" output/compiler-reliability/tm3-ton-boundaries`.
Use the generated `trace.json` and `expected.json` in the command above.

## Settled simulator observations

`native_witness.cpp` uses a one-second TON. Hold `%I0.3` to inject a fault on
the scan whose timer update first reports READY. `%Q0.12` latches that
coincidence. `%Q0.13` and `%Q0.14` latch the actual images of `%Q1.0` and
`%Q1.15` after the packed write. `%Q0.0` reports the current fault and
`%Q0.15` reports live READY. An acknowledgement requires a fresh `%I0.2`
edge with START `%I0.0` released. Keep the external fault input `%I0.1` low
throughout this test.

Start a fresh simulator RUN with all inputs low. Change one input per
row and wait three seconds after each START before recording the settled
state. The Q1 mask should be `0x0000` at every settled row.

| Panel operation | Input mask | Expected Q0 mask |
| --- | ---: | ---: |
| Neutral | `0x0` | `0x0000` |
| Raise `%I0.3` to select a fault at READY | `0x8` | `0x0000` |
| Raise START and wait for the tie | `0x9` | `0x1001` |
| Raise ACK with START held | `0xD` | `0x1001` |
| Release START with ACK held | `0xC` | `0x1001` |
| Release ACK | `0x8` | `0x1001` |
| Drop the fault selector | `0x0` | `0x1001` |
| Raise a fresh ACK | `0x4` | `0x1000` |
| Release ACK | `0x0` | `0x1000` |
| Raise a fresh START and wait for the pulse | `0x1` | `0x7000` |

The local literal trace samples 999 ms and 1000 ms on both starts and
checks the transient outputs directly. The panel protocol observes the
latched outcomes of a synthetic same-scan fault with a steady input selector.
Exact expiry time, STOP/RUN boundary behavior and physical I/O timing are
outside this panel protocol.

```sh
dir=examples/compiler_reliability/tm3_timer_rearm
template=tests/fixtures/official_tm200ce40t_tm3dq16t.smbp
build=output/compiler-reliability/tm3-ton-native-witness/build
./m200c check "$dir/native_witness.cpp" \
  --template "$template" --trace "$dir/native_witness_trace.json" \
  --expect "$dir/native_witness_expected.json" --compare-unoptimized --compare-unshared
./m200c compile "$dir/native_witness.cpp" --template "$template" -o "$build"
```
