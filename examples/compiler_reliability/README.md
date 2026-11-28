# Sorter scan-order regression

The virtual sorter combines a native rising contact, a TON, latched state, and
public memory counters. `sorter_reference.json` implements the same contract as
`sorter.cpp` using handwritten IL rungs with temporary coils. The reference
export uses the pinned official TM200CE40T timer fixture for hardware and
project configuration. `sorter_expected.json` gives hand-derived outcomes for
the 24 input frames in `sorter_trace.json`.

| Inputs | Function |
| --- | --- |
| `%I0.0` | Start on a rising edge |
| `%I0.1` | Part arrived |
| `%I0.2` | Stop an active cycle |
| `%I0.3` | Reset state and counters |

| Observation | Meaning |
| --- | --- |
| `%Q0.0`–`%Q0.3` | Waiting, complete, fault, raw timer done |
| `%MW40` | Idle (0), waiting (1), fault (2), complete (3) |
| `%MW41`–`%MW43` | Accepted starts, completed cycles, timed-out cycles |
| `%MW44` | Timer value in seconds |

In the waiting state, an arrival sampled in the scan in which the TON expires
completes the cycle. A timeout without an arrival latches the fault through
subsequent arrivals. Reset prevents a simultaneous start, and releasing STOP
with START held requires a fresh edge before the next cycle.

Run the literal-oracle regression from the repository root.

```sh
python3 -m unittest discover -s tests -p test_compiler_sequence.py -v
```

The test compares outputs and public words from the C++ SDK and both IL
implementations before and after `.smbp` export. To generate the independently
written reference project, run the following command.

```sh
python3 examples/compiler_reliability/build_reference.py output/sorter-reference.smbp
```

Compare the generated project and its unoptimized variant with that reference.

```sh
python3 -m m200 check examples/compiler_reliability/sorter.cpp \
  --trace examples/compiler_reliability/sorter_trace.json \
  --template tests/fixtures/official_tm200ce40t_timer_10ms.smbp \
  --reference output/sorter-reference.smbp \
  --watch-word 40 --watch-word 41 --watch-word 42 --watch-word 43 --watch-word 44 \
  --compare-unoptimized
```

The local tests use explicit scan timestamps to verify the exact deadline tie.
Manual simulator I/O can verify settled outputs, reset, held START and rearm.

## Advanced control regressions

- [Interlocked commands](interlock/README.md) exercises opposing requests,
  loss of permission, and deliberate rearming after a dead-time interval.
- [Supervised feedback](feedback/README.md) exercises contact debounce,
  command and feedback disagreement, latched faults, and explicit reset.

Each case publishes independent scan expectations and a hand-written IL
reference. The comparisons exercise the SDK, emitted IL, and SMBP reimported
with both frontend optimization settings. The patterns follow PLCopen's
guidance on independent actions and explicit state transitions.
[SFC programming guidelines](https://www.plcopen.org/download_file/force/5f66721e-9586-43d0-9f7c-79faa00e9ae4/342/)

The regressions exercise functional behavior with virtual I/O. Functional
safety validation for an installation covers the safety-related software,
controller, wiring, inputs, and actuators as a system.
[PLCopen safety certification scope](https://www.plcopen.org/certification/safety/)

## Compiler size and scan cost

The private Boolean self-copy cleanup removed five rungs in this case. Each
row is measured from the reimported project on the same 24-frame trace.

| Implementation | Rungs | IL instructions | Peak executed IL instructions per scan |
| --- | ---: | ---: | ---: |
| Handwritten reference | 26 | 66 | 62 |
| C++ export before cleanup | 45 | 108 | 105 |
| C++ export after cleanup | 40 | 98 | 95 |

The executed-instruction counts come from the local VM. Physical scan time
requires a measurement on the controller.

### Interlock and feedback comparison

Run the same interlock and feedback traces against the handwritten IL and both
compiler optimization settings.

```sh
python3 examples/compiler_reliability/compare_ladder.py output/ladder-comparison
```

Add `--scan-edges --compact-bits` to measure both native optimization
preferences against the same trace. Add `--scan-dispatch` to include the
phase dispatch without direct input-edge folding.

Add `--original-dir /path/to/snapshot` to compare previously exported
`interlock.smbp` and `feedback.smbp` artifacts on the same traces. The resulting
`comparison.json` records each artifact's SHA-256, native rung and IL counts,
distinct M and MW locations, and local VM peak executed instructions with the
first scan at that peak. The benchmark verifies the pinned output masks and
public words before recording measurements. The full differential check also
includes original and reconstructed C++.

The same report counts physical SMBP rungs, logic elements excluding wires,
the largest number of logic elements in one rung, jumps and rung comments
that expose C++ locations. These counts show where logic is concentrated and
where the exported project can be followed back to source. The handwritten
fixtures are IL references without C++ coordinates. Traceability counts and
layout size do not rate the clarity of handwritten comments or operator intent.
[PLCopen Software Quality Metrics](https://www.plcopen.org/download_file/force/5378acfc-c952-4d40-ad76-0ae1c008c188/342/)

For the isolated master scan, the compiler can omit a `%S13` output reset
when it proves a defined, unconditional overwrite before any observation of
that output or an instruction that might fail. The analysis includes the generated prelude
and tracks scalar bits and overlapping word and double-word cells. An
indeterminate packed assignment can leave the previous raw output image in
place, so it cannot establish an overwrite.

The analysis admits the two emitted TON block shapes when their scalar input
is proved false, so the timer cannot observe an indeterminate preset. A prior
read to capture a timer input still pins the affected output's reset. Forward
branches keep only definitions common to every incoming path. A loop back
edge, early exit, opaque instruction or potentially indeterminate read retains
resets for the outputs still awaiting a proven overwrite on that path. The STOP/RUN
regressions check the local process image through both direct IL and exported
SMBP. Physical output behavior depends on the controller and its fallback
configuration.

For TM3DQ16T, a reset of the complete expansion bank emits one
`[%Q1.0:16:=0]` operation under `%S13`. Partial resets remain scalar so
unused expansion channels and the embedded output bank keep their contents.

A series predicate followed by a private Boolean copy that inverts its
result can become one inverse coil. The proof checks the original contact
order, the first fault and the output image. A live copy of the original
value prevents that rewrite. The `NegativeCoil` series graph is pinned to
an official Machine Expert Basic save and its four-case simulator truth table.

The allocator keeps the previous backing bits of a word live when a
computation may preserve them while marking the result indeterminate.
A later direct copy transfers those bits and their indeterminate mask.
Complete direct copies and defined literal writes can still reuse storage.
The allocator also accounts for scans that stop partway through execution.
Resuming the local VM after a failure must preserve the last raw values and
quality masks visible to the resumed scan.
Before moving a jump label to the next load, the compiler also proves that
removing the private anchor write preserves the observable state. An
inconclusive proof leaves the original anchor in place.
