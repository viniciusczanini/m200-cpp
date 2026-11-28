# Guarded TOF on the first falling input after RUN

The trace arms the off-delay and pauses the local PLC for 23 ms. After RUN,
the input falls while the guard skips the timer update. The guard permits
the first falling update in a later scan at the same clock time. A known
preset written in that scan sets the off-delay to three 10 ms ticks. The
literal observations distinguish 29 ms from expiry at 30 ms.

The independent IL reference injects an indeterminate preset while the
timer update is skipped. Removing input 4 from scan 6 skips the recovery
write. The first executed falling input then finds the indeterminate preset
and the local check reports a fault. A second injection after expiry tests
held-low updates, which have no new delay to start.

```sh
dir=examples/compiler_reliability/tof_falling_guard
out=output/compiler-reliability/tof-falling-guard
template=tests/fixtures/official_tm200ce40t_timer_options_behavior.smbp
mkdir -p "$out"
python3 -m examples.compiler_reliability.tof_falling_guard.build_reference "$template" "$out/reference.smbp"
./m200c check "$dir/falling_guard.cpp" --template "$template" \
  --reference "$out/reference.smbp" --trace "$dir/trace.json" \
  --expect "$dir/expected.json" --compare-unoptimized --compare-unshared
```

The C++ source and generated projects supply the known-preset control. The
hand-written IL reference supplies the local indeterminate-value injection.
