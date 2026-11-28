# Dynamic TOF preset at the deadline

The trace samples writes to the preset of a dynamic TOF with a 10 ms base.
Writing five ticks at 29 ms extends an active three-tick delay to 50 ms.
Following STOP at 29 ms, RUN at 30 ms observes the expired delay and writes
five ticks for the next activation. The trace then rearms at the same clock
time and observes its new 50 ms delay.

The independent literal rows observe Q, the counted value in `%MW70` and
the configured preset in `%MW71`. A source mutation that writes the preset
only while Q is high first differs at scan 10, on `%MW71`. Leaving that
word out of the oracle moves the first mismatch to scan 14, when the next
activation finishes too soon.

```sh
dir=examples/compiler_reliability/tof_deadline_preset
./m200c check "$dir/deadline_preset.cpp" \
  --template tests/fixtures/official_tm200ce40t_timer_options_behavior.smbp \
  --trace "$dir/trace.json" --expect "$dir/expected.json" \
  --compare-unoptimized --compare-unshared
```
