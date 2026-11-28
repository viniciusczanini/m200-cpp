# Retentive TOF over power and RUN transitions

The hand-written reference models a dynamic retentive TOF. The trace changes
its preset from five to seven 10 ms ticks and interrupts one delay to retain
two ticks. A 137 ms outage begins 1 ms before the next tick. Warm return
preserves both the two whole ticks and the fractional phase. STOP occurs
exactly when the delay ends. The subsequent RUN scan observes expiry at the
same trace time.

After expiry, the reference injects an indeterminate preset through a
division by zero. The next outage and warm return preserve the expired timer
and leave the preset unobserved. The C++ program supplies the independently
observable known-value behavior. The local cold event must restore the
configured preset and its known quality before the next read of P. The
fresh off-delay takes five ticks. Substituting warm for cold preserves the
indeterminate preset and makes the comparison fail on scan 15.

```sh
dir=examples/compiler_reliability/retentive_tof
out=output/compiler-reliability/retentive-tof-reference
template=tests/fixtures/official_tm200ce40t_timer_options_behavior.smbp
mkdir -p "$out"
python3 -m examples.compiler_reliability.retentive_tof.build_reference "$template" "$out/reference.smbp"
./m200c check "$dir/retentive_tof.cpp" --template "$template" \
  --reference "$out/reference.smbp" --trace "$dir/trace.json" \
  --expect "$dir/expected.json" --compare-unoptimized --compare-unshared
```

The trace measures the local SDK, IL interpreter and exported/reimported SMBP
execution. Its time scale follows the local timer model.
